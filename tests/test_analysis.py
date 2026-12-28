"""read_log, analyze_recording and doctor, on signals and logs whose content is known."""

import io
import subprocess
import sys
import wave

import anyio
import numpy as np
import pytest
from fake_device import FakeDevice
from mcp import Client
from PIL import Image

from portapack_mcp import PortaPack, PortaPackError, signals
from portapack_mcp.doctor import doctor
from portapack_mcp.logs import decode_ais, entries, read_log, summarize

CENTER = 433_920_000


@pytest.fixture
def fake():
    return FakeDevice()


@pytest.fixture
def pp(fake):
    p = PortaPack(fake.port)
    yield p
    p.close()


def noise(n, level=0.005, seed=1):
    rng = np.random.default_rng(seed)
    return (rng.normal(size=n) + 1j * rng.normal(size=n)) * level


def tone(n, rate, hz, level=0.05):
    return level * np.exp(2j * np.pi * hz * np.arange(n) / rate)


def put(fake, iq, rate, name="REC", kind=".C16"):
    full, dtype = (32767, "<i2") if kind == ".C16" else (127, "i1")
    raw = np.stack([iq.real, iq.imag], -1) * full
    fake.files[f"/CAPTURES/{name}{kind}"] = np.clip(raw, -full, full).round().astype(dtype).tobytes()
    fake.files[f"/CAPTURES/{name}.TXT"] = f"center_frequency={CENTER}\r\nsample_rate={rate}\r\n".encode()


# --- recordings ---


@pytest.mark.parametrize("kind", [".C16", ".C8"])
def test_finds_signals(fake, pp, kind):
    n, rate = 100_000, 500_000
    put(fake, noise(n) + tone(n, rate, 100_000) + tone(n, rate, -60_000, 0.02), rate, kind=kind)
    rec = signals.load(pp, "REC")
    assert rec.whole and rec.length == n / rate
    size = 1024
    _, found = signals.find_signals(signals._spectra(rec.iq[0], size, size), rate)
    assert [round(s["offset"], -3) for s in found] == [100_000, -60_000]
    assert found[0]["snr"] - found[1]["snr"] == pytest.approx(8, abs=1)  # 0.05 against 0.02
    assert all(s["on"] == 1 for s in found)
    text, png = signals.analyze(rec)
    assert "434.0200 MHz" in text and "433.8600 MHz" in text and "Bursts: none." in text
    assert Image.open(io.BytesIO(png)).width > 640


def test_finds_bursts(fake, pp):
    n, rate = 250_000, 500_000
    iq = noise(n) + tone(n, rate, -100_000)  # steady: not a burst
    for start, stop in ((50_000, 60_000), (150_000, 170_000)):
        iq[start:stop] += tone(stop - start, rate, 80_000)
    put(fake, iq, rate)
    found = signals.find_bursts(signals.load(pp, "REC", 0, 0.5).iq[0], rate)
    assert len(found) == 2
    for burst, start, length in zip(found, (0.1, 0.3), (0.02, 0.04)):
        assert burst["start"] == pytest.approx(start, abs=0.003)
        assert burst["length"] == pytest.approx(length, abs=0.004)
        assert burst["offset"] == pytest.approx(80_000, abs=8_000)
        assert not burst["click"]


@pytest.mark.parametrize("rate, n", [(500_000, 1_000_000), (12_500, 70_000)])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_noise_alone_gives_nothing(rate, n, seed):
    iq = noise(n, seed=seed)
    assert signals.find_bursts(iq, rate) == []
    assert signals.find_signals(signals._spectra(iq, 1024, 512), rate)[1] == []


def test_clicks_are_not_bursts():
    iq = noise(500_000)
    iq[200_000:200_003] += 1
    found = signals.find_bursts(iq, 500_000)
    assert [b["click"] for b in found] == [True]


def test_long_recording_is_sampled_not_read_whole(fake, pp):
    n, rate = 2_000_000, 500_000  # 8 MB
    iq = noise(n)
    iq[n // 2 :] += tone(n - n // 2, rate, 30_000)
    put(fake, iq, rate)
    rec = signals.load(pp, "REC")
    assert not rec.whole and rec.iq.size * 4 <= signals.OVERVIEW_BYTES
    assert rec.times[0] == 0 and rec.times[-1] == pytest.approx(4, abs=0.01)
    text, _ = signals.analyze(rec)
    assert "Overview" in text and "present 50% of the time" in text
    with pytest.raises(PortaPackError, match="give start and seconds"):
        signals.demodulate(rec, "nfm")


def test_recording_errors(fake, pp, monkeypatch):
    put(fake, noise(50_000), 500_000)
    fake.files["/CAPTURES/BARE.C16"] = b"\0" * 9000
    before = set(fake.files)
    with pytest.raises(PortaPackError, match="No recording"):
        signals.load(pp, "NOPE")
    with pytest.raises(PortaPackError, match="BARE.TXT is missing"):
        signals.load(pp, "BARE.C16")
    with pytest.raises(PortaPackError, match="Too little"):
        signals.load(pp, "REC", 5)
    with pytest.raises(PortaPackError, match="C16 or .C8"):
        signals.load(pp, "/LOGS/ADSB.TXT")
    monkeypatch.setattr(signals, "MOST_BYTES", 1000)
    with pytest.raises(PortaPackError, match="too long to read"):
        signals.load(pp, "REC", 0, 0.05)
    assert set(fake.files) == before  # fopen creates files that are missing
    assert signals.list_recordings(pp).splitlines() == ["BARE.C16 | no settings file", "REC.C16 | 433.9200 MHz | 500 kHz wide | 0.10 s"]


@pytest.mark.parametrize("mode, deviation, rate", [("nfm", 2_500, 500_000), ("nfm", 2_500, 12_500), ("wfm", 50_000, 500_000), ("am", 0, 500_000)])
def test_sound(fake, pp, mode, deviation, rate):
    n = rate // 2
    t = np.arange(n) / rate
    offset = 0 if rate == 12_500 else 70_000
    audio = np.sin(2 * np.pi * 1000 * t)
    x = (1 + 0.5 * audio) if mode == "am" else np.exp(1j * deviation / 1000 * -np.cos(2 * np.pi * 1000 * t))
    put(fake, 0.3 * x * np.exp(2j * np.pi * offset * t) + noise(n, 0.001), rate)
    rec = signals.load(pp, "REC", 0, 0.5)
    with wave.open(io.BytesIO(signals.demodulate(rec, mode, (CENTER + offset) / 1e6))) as w:
        assert (w.getframerate(), w.getnchannels()) == (48_000, 1)
        sound = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(float)
    assert len(sound) / 48_000 == pytest.approx(0.5, abs=0.01)
    level = abs(np.fft.rfft(sound * np.hanning(len(sound)))) ** 2
    peak = level.argmax()
    assert peak * 48_000 / len(sound) == pytest.approx(1000, abs=5)
    assert level[peak - 3 : peak + 4].sum() > 0.9 * level.sum()  # and little else
    with pytest.raises(PortaPackError, match="outside this recording"):
        signals.demodulate(rec, mode, 500)


def test_own_signals_are_marked(fake, pp):
    n, rate = 100_000, 500_000
    put(fake, noise(n) + tone(n, rate, 0) + tone(n, rate, 80_000) + tone(n, rate, 150_000), rate)
    rec = signals.load(pp, "REC")
    lines = signals.analyze(rec)[0].splitlines()
    assert "made by the receiver" in next(x for x in lines if "433.9200 MHz |" in x)
    assert "own clock" not in "".join(lines)
    rec.center = 429_920_000  # The second tone is now at 430 MHz.
    lines = signals.analyze(rec)[0].splitlines()
    assert "own clock" in next(x for x in lines if "430.0000 MHz |" in x)
    assert "perhaps" not in next(x for x in lines if "430.0700 MHz |" in x)


# --- logs ---

ADSB = b"""\
20260122200606 A0001498EAAA6134200C0049E321 ICAO:A77B6F Alt:32000\r
20260122200611 8DA77B6F990DAB235804A677C3B4 ICAO:A77B6F Type:1 Hdg:303 Spd:520 Vrate:0\r
20260122200614 8DA77B6F58A58653A2E948D425EB ICAO:A77B6F Alt:32100 Lat:52.3627471 Lon:4.6864538\r
20260122200617 8D4AC9F358AD62C794FC973FDF44 ICAO:4AC9F3\r
20260123200619 A8001623205504F2CB4820909551 ICAO:A77B6F Squawk:2534 UPS224  \r
"""


def test_adsb_log_has_one_row_per_aircraft(fake, pp):
    fake.files["/LOGS/ADSB.TXT"] = ADSB
    head, other, plane = read_log(pp, "adsb").splitlines()
    assert "5 entries" in head and "2 aircraft" in head
    assert other.startswith("4AC9F3 | no details | 1 received")
    assert plane == (
        "A77B6F | callsign UPS224 | alt ft 32100 | heading 303 | speed kt 520 | climb ft/min 0 | "
        "lat 52.3627471 | lon 4.6864538 | squawk 2534 | 4 received, 2026-01-22 20:06:06 to 2026-01-23 20:06:19"
    )
    assert "UPS224" not in read_log(pp, "ADSB.TXT", 50, "4ac9f3")
    assert read_log(pp, "ADSB", 50, "nothing") == "No entries with 'nothing'."


def test_list_of_logs(fake, pp):
    fake.files |= {"/LOGS/ADSB.TXT": ADSB, "/LOGS/AIS.TXT": b""}
    assert read_log(pp).splitlines() == [f"ADSB.TXT | {len(ADSB)} bytes", "(1 empty logs left out)"]
    with pytest.raises(PortaPackError):
        read_log(pp, "missing")
    assert "/LOGS/missing" not in fake.files


def test_message_logs():
    text = (
        "20261228110000 Raw: F:466075000Hz 1200 Codewords:7A89C197\n"
        "20261228110000 1234567 F3 TEST PAGE\n"
        "20261228110001 7654321 F0\n"
        "20261228110002 1234567 F3 TEST PAGE\n"
    )
    _, left_out, tone_only, page = summarize("POCSAG.TXT", text).splitlines()
    assert left_out == "(1 entries with raw code words left out)"
    assert tone_only == "2026-12-28 11:00:01 | 7654321 F0"
    assert page == "2026-12-28 11:00:02 | 1234567 F3 TEST PAGE (x2)"
    acars = "20261228110000 ACARS Decoded Result\nCRC: OK\nFlightID: BA123\n\n20261228110001 next\n"
    assert entries(acars)[0][1] == "ACARS Decoded Result / CRC: OK / FlightID: BA123"
    assert len(summarize("X", "".join(f"20261228110000 m{i}\n" for i in range(90)), 10).splitlines()) == 11


def test_long_log_reads_only_the_end(fake, pp, monkeypatch):
    from portapack_mcp import logs

    monkeypatch.setattr(logs, "MOST_BYTES", 100)
    fake.files["/LOGS/APRS.TXT"] = b"".join(b"20261228110000 message %d\r\n" % i for i in range(1000))
    note, _, *rows = read_log(pp, "aprs").splitlines()
    assert "only the last" in note
    assert rows[-1] == "2026-12-28 11:00:00 | message 999" and all("message" in r and r.startswith("2026-") for r in rows)


def ais_hex(armored):
    """The payload of a !AIVDM sentence, as the AIS app logs it."""
    bits = "".join(f"{(ord(c) - 48 if ord(c) < 88 else ord(c) - 56):06b}" for c in armored)
    bits = bits[: len(bits) // 8 * 8]
    return f"{int(bits, 2):0{len(bits) // 4}x}"


def test_ais():
    # Well-known example sentences from the AIVDM documentation (gpsd) and its test data.
    ship = decode_ais(ais_hex("177KQJ5000G?tO`K>RA1wUbN0TKH"))
    assert ship["id"] == "477553000" and ship["speed kt"] == "0" and ship["course"] == "51"
    assert float(ship["lat"]) == pytest.approx(47.58283, abs=1e-4) and float(ship["lon"]) == pytest.approx(-122.34583, abs=1e-4)
    voyage = decode_ais(ais_hex("55?MbV02;H;s<HtKR20EHE:0@T4@Dn2222222216L961O5Gf0NSQEp6ClRp888888888880"))
    assert voyage["id"] == "351759000" and voyage["name"] == "EVER DIADEM" and voyage["callsign"] == "3FOF8" and voyage["destination"] == "NEW YORK"
    log = f"20261228110000 {ais_hex('177KQJ5000G?tO`K>RA1wUbN0TKH')}\n20261228110001 04\n20261228110002 zz\n"
    assert "1 ships and stations" in summarize("AIS.TXT", log)


# --- doctor ---


def test_doctor(fake, pp, monkeypatch):
    monkeypatch.setenv("PORTAPACK_TX_SECONDS", "soon")
    text = doctor(pp)
    assert "FAIL" not in text and "OK    Transmitting is off" in text
    assert "PORTAPACK_TX_SECONDS is not a number" in text
    assert "The clock says 2026-12-26 12:00:00" in text  # the simulator's clock stands still
    fake.heap = 5000
    pp.allow_tx, pp.allow_tx_apps = True, {"siggen", "sigen"}
    text = doctor(pp)
    assert "Only 5000 bytes" in text and "Transmitting is on for sigen, siggen; it has no time limit" in text
    assert "not installed: " in text and "sigen" in text.split("not installed: ")[1]


def test_doctor_without_device(tmp_path):
    p = PortaPack(str(tmp_path / "none"))
    assert "FAIL  Cannot open" in doctor(p)


def test_doctor_names_the_program_that_has_the_port(fake, monkeypatch):
    from portapack_mcp import doctor as _  # noqa: F401
    import portapack_mcp.doctor as module

    monkeypatch.setattr(module, "_users", lambda port: "Google Chrome (process 1)")
    first, second = PortaPack(fake.port), PortaPack(fake.port)
    first.connect()
    try:
        assert "is in use by Google Chrome (process 1)" in doctor(second)
    finally:
        first.close()


# --- the MCP tools ---


def test_tools(fake, monkeypatch, tmp_path):
    from portapack_mcp import server

    monkeypatch.setattr(server, "device", PortaPack(fake.port))
    n, rate = 100_000, 500_000
    put(fake, noise(n) + tone(n, rate, 100_000), rate)
    wav = tmp_path / "a.wav"

    async def run():
        async with Client(server.mcp) as c:
            r = await c.call_tool("analyze_recording", {})
            assert "REC.C16" in r.content[0].text
            r = await c.call_tool("analyze_recording", {"path": "REC", "wav_path": str(wav), "mode": "am"})
            assert not r.is_error and "434.0200 MHz" in r.content[0].text and r.content[1].mime_type == "image/png"
            assert wav.read_bytes()[:4] == b"RIFF"
            r = await c.call_tool("analyze_recording", {"path": "REC", "wav_path": str(wav)})
            assert r.is_error and "already exists" in r.content[0].text
            r = await c.call_tool("read_log", {})
            assert "ADSB.TXT" in r.content[0].text
            r = await c.call_tool("doctor", {})
            assert "OK    Mayhem" in r.content[0].text

    anyio.run(run)
    server.device.close()


def test_numpy_does_not_slow_down_the_start():
    code = "import sys, portapack_mcp.server, portapack_mcp.cli; print('numpy' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "False"
