"""Analyses the recordings of the Capture app (.C16 and .C8 files with raw samples).

Reading over USB is slow (about 270 kB/s), so a long recording is not read whole: short
pieces spread over all of it give the overview, and a part of it can be read in full.
"""

from __future__ import annotations

import io
import re
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .device import PortaPack, PortaPackError

FOLDER = "/CAPTURES"
SAMPLE_BYTES = {".C16": 4, ".C8": 2}
OVERVIEW_BYTES = 512 * 1024  # about 2 seconds
MOST_BYTES = 12 * 1024 * 1024  # about 45 seconds; AI clients give up after a minute or so
PIECE = 1024  # samples
SIGNAL_DB = 6  # above the noise
BURST_DB = 9  # higher, because a burst is averaged over fewer samples
MODES = {"nfm": 12_500, "am": 10_000, "wfm": 200_000}  # channel width in Hz
AUDIO_RATE = 48_000


@dataclass
class Recording:
    name: str
    center: int
    rate: int
    length: float  # seconds, of the whole file
    start: float
    iq: np.ndarray  # one row per piece; a part read in full is one row
    times: np.ndarray  # when each row starts, in seconds

    @property
    def whole(self) -> bool:
        return len(self.iq) == 1


class _Local:
    """A recording that was already copied to this computer."""

    def file_size(self, path: str) -> int:
        return Path(path).stat().st_size

    def read_file(self, path: str) -> bytes:
        return Path(path).read_bytes()

    def read_parts(self, path: str, parts: list[tuple[int, int]]) -> list[bytes]:
        out = []
        with open(path, "rb") as f:
            for offset, size in parts:
                f.seek(offset)
                out.append(f.read(size))
        return out


def list_recordings(dev: PortaPack) -> str:
    rows = []
    for name in dev.list_dir(FOLDER):
        if Path(name).suffix.upper() in SAMPLE_BYTES:
            try:
                center, rate = _settings(dev, f"{FOLDER}/{name}")
                seconds = dev.file_size(f"{FOLDER}/{name}") / SAMPLE_BYTES[Path(name).suffix.upper()] / rate
                rows.append(f"{name} | {center / 1e6:.4f} MHz | {rate / 1000:g} kHz wide | {seconds:.2f} s")
            except PortaPackError:
                rows.append(f"{name} | no settings file")
    return "\n".join(rows) or f"No recordings in {FOLDER}. The Capture app makes them."


def _settings(source, path: str) -> tuple[int, int]:
    text = Path(path).with_suffix(".TXT").as_posix()
    try:
        said = dict(re.findall(r"(\w+)=(\d+)", source.read_file(text).decode("utf-8", "replace")))
        center, rate = int(said["center_frequency"]), int(said["sample_rate"])
    except (PortaPackError, OSError, KeyError):
        center = rate = 0
    if rate <= 0:
        raise PortaPackError(f"{text} is missing or damaged. It holds the frequency and sample rate, which are needed.")
    return center, rate


def load(dev: PortaPack, path: str, start: float = 0, seconds: float = 0) -> Recording:
    """seconds: 0 reads an overview of everything after start."""
    source = dev
    if Path(path).expanduser().is_file():
        source, path = _Local(), str(Path(path).expanduser())
    elif "/" not in path:
        path = f"{FOLDER}/{path}"
    if source is dev and not Path(path).suffix:
        folder, _, stem = path.rpartition("/")
        match = [f for f in dev.list_dir(folder or "/") if Path(f).stem == stem and Path(f).suffix.upper() in SAMPLE_BYTES]
        if not match:
            raise PortaPackError(f"No recording {path} (.C16 or .C8).")
        path = f"{folder}/{match[0]}"
    width = SAMPLE_BYTES.get(Path(path).suffix.upper())
    if not width:
        raise PortaPackError("This reads recordings of the Capture app, which end in .C16 or .C8.")

    center, rate = _settings(source, path)
    total = source.file_size(path) // width
    first = round(max(0, start) * rate)
    count = min(total - first, round(seconds * rate)) if seconds > 0 else total - first
    if count < PIECE:
        raise PortaPackError(f"Too little to analyse: the recording is {total / rate:.2f} s long, and at least {PIECE / rate:.3f} s are needed.")
    if seconds > 0 or count * width <= OVERVIEW_BYTES:
        if count * width > MOST_BYTES and source is dev:
            raise PortaPackError(
                f"{count / rate:.1f} s of this recording take too long to read over USB. Ask for at most "
                f"{MOST_BYTES / width / rate:.1f} s, or download the file and its .TXT and give the local path."
            )
        firsts, size = [first], count
    else:
        pieces = OVERVIEW_BYTES // width // PIECE
        firsts, size = [first + i * (count - PIECE) // (pieces - 1) for i in range(pieces)], PIECE
    raw = source.read_parts(path, [(f * width, size * width) for f in firsts])
    kind, full = ("<i2", 32768) if width == 4 else ("i1", 128)
    values = np.frombuffer(b"".join(raw), kind).astype(np.float32).reshape(len(firsts), size, 2) / full
    return Recording(Path(path).name, center, rate, total / rate, first / rate, values[..., 0] + 1j * values[..., 1], np.array(firsts) / rate)


def _spectra(iq: np.ndarray, size: int, hop: int) -> np.ndarray:
    """Power over time (rows) and frequency (columns, lowest first)."""
    rows = np.lib.stride_tricks.sliding_window_view(iq, size)[::hop]
    window = np.hanning(size).astype(np.float32)
    out = np.empty(rows.shape, np.float32)
    for i in range(0, len(rows), 4096):  # keeps the memory use low
        out[i : i + 4096] = np.abs(np.fft.fft(rows[i : i + 4096] * window)) ** 2
    return np.fft.fftshift(out, 1) / window.sum() ** 2 + 1e-14


def _db(power):
    return 10 * np.log10(power)


def _runs(mask: np.ndarray, gap: int) -> list[tuple[int, int]]:
    """Start and end of each run of true values; runs at most `gap` apart become one."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(np.int8), [0]))))
    out: list[tuple[int, int]] = []
    for a, b in edges.reshape(-1, 2).tolist():
        if out and a - out[-1][1] <= gap:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def find_signals(power: np.ndarray, rate: int) -> tuple[float, list[dict]]:
    """The noise level in dB and the parts of the spectrum that stand out of it, strongest first."""
    size = power.shape[1]
    mean = power.mean(0)
    # The filter makes the edges quieter, so the noise is measured in the middle.
    noise = float(np.percentile(mean[size // 10 : -size // 10], 30))
    out = []
    for a, b in _runs(mean > noise * 10 ** (SIGNAL_DB / 10), size // 100):
        band = mean[a:b]
        level = power[:, a:b].mean(1)
        out.append(
            {
                "offset": float((np.arange(a, b) * band).sum() / band.sum() - size / 2) * rate / size,
                "width": (b - a) * rate / size,
                "snr": float(_db(band.max() / noise)),
                "on": float((level > noise * 10 ** (SIGNAL_DB / 10)).mean()),
            }
        )
    return float(_db(noise)), sorted(out, key=lambda s: -s["snr"])


def find_bursts(iq: np.ndarray, rate: int) -> list[dict]:
    """Transmissions that start or stop during the recording. A steady signal is not a burst."""
    size = int(np.clip(2 ** round(np.log2(rate * 0.00025)), 32, 256))
    power = _spectra(iq, size, size)
    # Averages of 16 values, so that noise alone does not reach the limit.
    rows, cols = len(power) // 4, size // 4
    if rows < 4:
        return []
    cells = power[: rows * 4].reshape(rows, 4, cols, 4).mean((1, 3))
    usual = np.percentile(cells, 25, axis=0)
    ratio = cells / np.maximum(usual, np.median(usual) / 2)
    step = 4 * size / rate
    out = []
    loud = ratio > 10 ** (BURST_DB / 10)
    for a, b in _runs(loud.any(1), max(2, round(0.005 / step))):
        col = int(ratio[a:b].mean(0).argmax())  # the mean, so that one click does not decide
        out.append(
            {
                "start": a * step,
                "length": (b - a) * step,
                "offset": (col * 4 + 1.5 - size / 2) * rate / size,
                "snr": float(_db(ratio[a:b].max())),
                # Raised over nearly the whole width at once: a click, not a transmission.
                "click": bool((ratio[a:b].max(0) > 10 ** (BURST_DB / 20)).mean() > 0.8 and (b - a) * step < 0.03),
            }
        )
    return out


def _own_signal(rec: Recording, s: dict, bin_width: float) -> str:
    """Receivers add thin steady lines of their own at known places."""
    if s["width"] > 8 * bin_width or s["on"] < 0.9:
        return ""
    if abs(s["offset"]) < 1.5 * bin_width:
        return " (exactly in the center, so perhaps made by the receiver)"
    hz = rec.center + s["offset"]
    if abs(hz - round(hz, -7)) < 1.5 * bin_width:
        return " (a multiple of 10 MHz, so perhaps made by the HackRF's own clock)"
    return ""


def analyze(rec: Recording) -> tuple[str, bytes]:
    """A description and a PNG with the spectrum and waterfall."""
    if rec.whole:
        iq = rec.iq[0]
        size = 1024
        while size > 128 and len(iq) / size < 128:
            size //= 2
        hop = size // 2
        power = _spectra(iq, size, hop)
        times = rec.start + np.arange(len(power)) * hop / rec.rate
    else:
        power, times = np.concatenate([_spectra(p, PIECE, PIECE) for p in rec.iq]), rec.times
    noise, found = find_signals(power, rec.rate)

    def mhz(offset: float) -> str:
        return f"{(rec.center + offset) / 1e6:.4f} MHz"

    seen = rec.iq.size / rec.rate
    text = [f"{rec.name}: {rec.center / 1e6:.4f} MHz, {rec.rate / 1000:g} kHz wide, {rec.length:.2f} s long."]
    if rec.whole:
        text.append(f"Read {rec.start:.3f} to {rec.start + seen:.3f} s in full.")
    else:
        text.append(
            f"Overview: {len(rec.iq)} pieces of {PIECE / rec.rate * 1000:.2g} ms, spread from {rec.start:.2f} s to the end. "
            "Short bursts can be missed; give start and seconds to read a part in full."
        )
    loud = float((np.maximum(abs(rec.iq.real), abs(rec.iq.imag)) > 0.98).mean())
    if loud > 0.0001:
        text.append(f"Overloaded: {loud:.2%} of the samples are at the limit. Record again with less gain.")
    if found:
        text.append(f"Signals at least {SIGNAL_DB} dB above the noise ({noise:.0f} dBFS), strongest first:")
        for s in found[:10]:
            note = _own_signal(rec, s, rec.rate / power.shape[1])
            text.append(f"  {mhz(s['offset'])} | {s['width'] / 1000:.3g} kHz wide | {s['snr']:.0f} dB | present {s['on']:.0%} of the time{note}")
        if len(found) > 10:
            text.append(f"  and {len(found) - 10} weaker ones")
    else:
        text.append("No signal stands out of the noise on average.")
    if rec.whole:
        bursts = find_bursts(rec.iq[0], rec.rate)
        clicks = sum(b["click"] for b in bursts)
        bursts = [b for b in bursts if not b["click"]]
        text.append(f"Bursts: {len(bursts) or 'none'}" + (", the first 20:" if len(bursts) > 20 else ":" if bursts else "."))
        for b in bursts[:20]:
            text.append(f"  at {rec.start + b['start']:.3f} s for {b['length'] * 1000:.3g} ms | about {mhz(b['offset'])} | {b['snr']:.0f} dB")
        if clicks:
            text.append(f"Also {clicks} short clicks over the whole width, which are usually interference.")
    return "\n".join(text), _draw(rec, power, times, noise)


# Dark blue to yellow, readable for people who are color blind.
_COLORS = np.array([[8, 8, 32], [59, 40, 120], [40, 110, 142], [53, 183, 121], [253, 231, 37]], float)


def _pool(power: np.ndarray, count: int, axis: int) -> np.ndarray:
    """At most `count` values along the axis; keeps the highest, so that short signals stay visible."""
    n = power.shape[axis]
    if n <= count:
        return power
    return np.maximum.reduceat(power, np.arange(count) * n // count, axis=axis)


def _draw(rec: Recording, power: np.ndarray, times: np.ndarray, noise: float) -> bytes:
    width, top, height, left, foot = 640, 100, 360, 56, 24
    low = noise - 5
    mean = _db(power.mean(0))
    high = max(noise + 25, float(_db(np.percentile(power, 99.9))))
    level = np.clip((_db(_pool(power, height, 0)) - low) / (high - low), 0, 1)
    stops = np.linspace(0, 1, len(_COLORS))
    rgb = np.stack([np.interp(level, stops, _COLORS[:, c]) for c in range(3)], -1).astype(np.uint8)
    image = Image.new("RGB", (left + width + 8, top + height + foot), "black")
    image.paste(Image.fromarray(rgb).resize((width, height), Image.Resampling.NEAREST), (left, top))

    draw = ImageDraw.Draw(image)
    peak = max(float(mean.max()), noise + 10)
    xs = left + np.arange(len(mean)) * (width - 1) / (len(mean) - 1)
    ys = 14 + (top - 20) * (1 - np.clip((mean - low) / (peak - low), 0, 1))
    draw.line(list(zip(xs.tolist(), ys.tolist())), fill="white")
    draw.text((left, 0), f"Average, peak {float(mean.max()) - noise:.0f} dB above the noise. Below: time in seconds, downwards.", fill="gray")
    for i in range(5):
        x, y = left + i * (width - 1) / 4, top + i * (height - 1) / 4
        label = f"{(rec.center + (i / 4 - 0.5) * rec.rate) / 1e6:.4f}"
        at = x - (0 if i == 0 else 0.5 if i < 4 else 1) * draw.textlength(label)
        draw.line((x, top + height, x, top + height + 4), fill="white")
        draw.text((at, top + height + 6), label, fill="white")
        draw.text((4, min(y, top + height - 12)), f"{np.interp(i / 4, np.linspace(0, 1, len(times)), times):.3f}", fill="white")
    out = io.BytesIO()
    image.quantize(64).save(out, "PNG", optimize=True)
    return out.getvalue()


def demodulate(rec: Recording, mode: str, mhz: float = 0) -> bytes:
    """The sound of one channel as a WAV file. mhz: 0 is the center of the recording."""
    if mode not in MODES:
        raise PortaPackError(f"Unknown mode {mode!r}. Use {', '.join(MODES)}.")
    if not rec.whole:
        raise PortaPackError("Sound needs a part without gaps: give start and seconds.")
    offset = mhz * 1e6 - rec.center if mhz else 0
    if abs(offset) > rec.rate / 2:
        raise PortaPackError(f"{mhz:g} MHz is outside this recording, which covers {rec.rate / 1000:g} kHz around {rec.center / 1e6:.4f} MHz.")
    rate = 240_000 if mode == "wfm" else AUDIO_RATE
    channel = _shift_and_resample(rec.iq[0], rec.rate, offset, MODES[mode], rate)
    if mode == "am":
        sound = np.abs(channel)
    else:
        sound = np.angle(channel[1:] * np.conj(channel[:-1]))
    sound = _shift_and_resample(sound - sound.mean(), rate, 0, 30_000 if mode == "wfm" else 8_000, AUDIO_RATE).real
    peak = float(np.percentile(abs(sound), 99.9)) or 1.0
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_RATE)
        w.writeframes((np.clip(sound / peak, -1, 1) * 30_000).astype("<i2").tobytes())
    return out.getvalue()


def _shift_and_resample(x: np.ndarray, rate: int, offset: float, width: float, new_rate: int) -> np.ndarray:
    """Moves `offset` to 0 Hz, keeps `width` Hz around it, and changes the sample rate."""
    n = len(x)
    spectrum = np.fft.fft(x)
    m = max(2, round(n * new_rate / rate))
    keep = min(int(width / 2 * n / rate), m // 2 - 1, n // 2 - 1)
    middle = round(offset * n / rate)
    out = np.zeros(m, complex)
    bins = np.arange(-keep, keep + 1)
    inside = abs(bins + middle) <= n // 2  # nothing wraps around from the other edge
    out[bins[inside] % m] = spectrum[(bins[inside] + middle) % n]
    return np.fft.ifft(out) * (m / n)
