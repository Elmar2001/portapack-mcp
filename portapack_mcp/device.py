"""Driver for the Mayhem firmware's USB serial shell.

The shell echoes each command, prints its output, then prints the prompt "ch> ".
Most commands also print "ok", but several (ls, info, sysinfo, crc32...) do not,
so the prompt is the only reliable end marker.

Releases up to 3.0.0 have three faults that later nightlies fixed. The driver works
around them when `info` does not print a "USB RX Packet" line (see `legacy`):

- A USB write over 64 bytes hangs the device. macOS joins writes that wait together,
  so each 64 byte piece has to leave the Mac before the next one is written.
- `appstart` builds the app on the shell's small stack, which can crash heavy apps.
  Apps are opened from the menus instead, as a person would.
- Replies are sent from a buffer that is reused too early, so bytes can be damaged.
  Downloads are checked and repeated.
"""

from __future__ import annotations

import io
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import serial
from PIL import Image
from serial.tools import list_ports

from . import policy

USB_ID = (0x1D50, 0x6018)
USB_ID_HACKRF_MODE = (0x1D50, 0x6089)
PROMPT = b"ch> "

# Limits set by the firmware (shell.hpp): a 64 byte line buffer and 6 arguments.
# Longer lines are cut silently, so they have to be refused here.
MAX_LINE = 63
MAX_ARGS = 6
# setfreq parses with a 32-bit atol().
MAX_SETFREQ_HZ = 2**31 - 1

# M0 "core" memory (the number sysinfo calls "M0 heap") is a bump allocator:
# freed heap blocks are reused inside the heap, but core memory is never returned
# to the pool. A fresh Mayhem 3.0.0 boot has only about 30 KB. These heavy apps
# need about 25 KB in one go and crash with "Guru Meditation ... out of memory"
# (freezing the shell) if anything else has already expanded the heap.
HEAVY_APPS = {"epirb_rx": 26_000, "lrpt_rx": 26_000}
# Opening the Receive menu alone takes 15.6 KB of core on 3.0.0, so what counts is the
# number after the menu is open. Measured there on a HackRF One R9, from a fresh boot:
# scanner took 5344 bytes and pocsag 6624. pocsag with 5264 bytes free froze the device.
APP_CORE = {"scanner": 6_000, "pocsag": 7_000}
# These took no core at all; the memory that the menus gave back was enough.
APP_CORE |= dict.fromkeys(("audio", "rtty_rx", "ert", "tpmsrx", "weather", "acars_rx"), 5_000)
UNMEASURED_APP_CORE = 8_000

UPLOAD_CHUNK = 16384

BUTTONS = {
    "right": 1,
    "left": 2,
    "down": 3,
    "up": 4,
    "select": 5,
    "dial_left": 7,
    "dial_right": 8,
}


# Tiles to select from the home screen to reach the apps of each category.
MENUS = {
    "RX": [["Receive"]],
    "TX": [["Transmit"]],
    "TRX": [["Transceiver"]],
    "UTIL": [["Utilities"]],
    "DEBUG": [["Utilities", "Debug"]],
    "OTHER": [[], ["Games"], ["Settings"]],
}
# The category of the tiles on each menu screen, by its title.
MENU_TITLES = {
    "Receive": "RX",
    "Transmit": "TX",
    "Transceiver": "TRX",
    "Utilities": "UTIL",
    "Debug": "DEBUG",
    "Games": "OTHER",
    "Settings": "OTHER",
}
FROZEN = (
    "Check the device: if it shows Guru Meditation or a stack dump, press LEFT "
    "to leave the dump, then reset or power-cycle it. Otherwise the app on "
    "screen may be frozen."
)
# Commands after which the shell does not come back, and what the owner has to do.
ENDS_SESSION = {
    "dfu": "The device is restarting into its bootloader (DFU). Press RESET to return to Mayhem.",
    "hackrf": "The device is leaving Mayhem for HackRF mode. Press RESET to return to Mayhem.",
    "sd_over_usb": "The SD card is being shared over USB, which replaces the serial port. Leave that screen on the device to return.",
    "exit": "The shell has ended. It does not start again until the device is reset.",
}


class PortaPackError(Exception):
    pass


class DamagedReply(PortaPackError):
    """The reply was incomplete or malformed; asking again may work."""


@dataclass
class Element:
    type: str
    text: str
    focused: bool = False

    def __str__(self) -> str:
        return f"{'> ' if self.focused else '  '}[{self.type}] {self.text}"


@dataclass
class App:
    id: str
    name: str
    category: str


def find_port() -> str:
    hackrf_mode = False
    for p in list_ports.comports():
        if (p.vid, p.pid) == USB_ID:
            return p.device
        hackrf_mode |= (p.vid, p.pid) == USB_ID_HACKRF_MODE
    hint = (
        "It is in HackRF mode; press its reset button to go back to Mayhem."
        if hackrf_mode
        else "Check that it is switched on, not in HackRF mode, and on a USB data cable."
    )
    raise PortaPackError(f"No PortaPack found on USB. {hint}")


def save_new(target: Path, data: bytes) -> None:
    """Write a file on this computer, but never over one that exists."""
    with target.open("xb") as f:
        f.write(data)


def crc32_mayhem(data: bytes, crc: int = 0xFFFFFFFF) -> int:
    """CRC-32/BZIP2 (not reflected), which is what the shell's crc32 prints."""
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[(crc >> 24) ^ byte]
    return crc ^ 0xFFFFFFFF


def _crc_table() -> list[int]:
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7 if c & 0x80000000 else c << 1) & 0xFFFFFFFF
        table.append(c)
    return table


_CRC_TABLE = _crc_table()


class PortaPack:
    def __init__(
        self,
        port: str | None = None,
        allow_tx: bool = False,
        allow_dangerous: bool = False,
        allow_tx_apps: set[str] | None = None,
        allow_jammer: bool = False,
        idle_release: float | None = None,
        tx_timeout: float | None = None,
    ):
        """idle_release: close the port after this many unused seconds, so that other
        programs can use it. The next command opens it again.

        tx_timeout: leave a transmit screen this many seconds after the last input there,
        so that a client that stops or forgets does not leave the transmitter on."""
        self.tx_timeout = tx_timeout
        self._tx_timer: threading.Timer | None = None
        self.port = port
        self._idle_release = idle_release
        self._idle_timer: threading.Timer | None = None
        self._last_use = 0.0
        self.allow_tx = allow_tx
        self.allow_dangerous = allow_dangerous
        self.allow_jammer = allow_jammer
        self.allow_tx_apps = {a.strip().lower() for a in allow_tx_apps if a.strip()} if allow_tx_apps is not None else None
        self._serial: serial.Serial | None = None
        self._lock = threading.RLock()
        self._apps: list[App] | None = None
        self._last_app: str | None = None
        self._menu_order: dict[str, list[str]] = {}  # the tiles of each menu, as far as seen
        self._packet = 64

    @property
    def legacy(self) -> bool:
        """True for firmware up to 3.0.0, which needs the workarounds above."""
        return self._packet <= 64

    # --- connection -------------------------------------------------------

    def connect(self) -> None:
        with self._lock:
            if self._serial is not None:
                return
            port = self.port or find_port()
            try:
                self._serial = serial.Serial(port, 115200, timeout=0.05, write_timeout=5, exclusive=True)
            except (serial.SerialException, OSError) as e:
                raise PortaPackError(
                    f"Cannot open {port}: {e}. Close any other program that uses it, such as "
                    "Mayhem Hub in a browser tab or another AI session with this server."
                ) from e
            # Another program or a person may have changed the app since the last connection.
            self._last_app = None
            self._packet = 64
            try:
                self._sync()
                m = re.search(r"USB RX Packet:\s+(\d+)", self._run("info"))
                self._packet = int(m.group(1)) if m else 64
            except PortaPackError:
                self.close()
                raise

    def _sync(self) -> None:
        """Get to a fresh prompt, whatever the last program left behind."""
        self._write(b"\r")  # Finishes a half-typed line.
        if not (self._prompt_within(3) or self._finish_cut_off_upload()):
            self.close()
            raise DamagedReply(f"The PortaPack did not answer. {FROZEN}")
        self._drain()

    def _finish_cut_off_upload(self) -> bool:
        """An upload that was cut off leaves the shell waiting for the rest of its block.

        Fill the block up until the prompt returns. At a prompt these are only empty lines.
        """
        for _ in range(0, UPLOAD_CHUNK, 64):
            try:
                self._write(b"\r" * 64)
            except PortaPackError:
                raise DamagedReply(f"The PortaPack does not accept data. {FROZEN}") from None
            assert self._serial is not None
            if self._serial.in_waiting and self._prompt_within(0.5):
                return True
        return self._prompt_within(3)

    def _prompt_within(self, timeout: float) -> bool:
        tail = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self._serial is not None
            tail = (tail + self._read(max(1, self._serial.in_waiting)))[-len(PROMPT) :]
            if tail == PROMPT:
                return True
        return False

    def _used(self) -> None:
        """Note that the port was used, and make sure it is let go once it is idle."""
        self._last_use = time.monotonic()
        if self._idle_release and self._idle_timer is None:
            self._start_idle_timer(self._idle_release)

    def _start_idle_timer(self, seconds: float) -> None:
        self._idle_timer = threading.Timer(seconds, self._release_if_idle)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def _release_if_idle(self) -> None:
        with self._lock:
            self._idle_timer = None
            if self._serial is None:
                return
            left = self._last_use + self._idle_release - time.monotonic()
            if left > 0:
                self._start_idle_timer(left)
            else:
                self.close()

    def close(self) -> None:
        with self._lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                finally:
                    self._serial = None

    def _write(self, data: bytes) -> None:
        assert self._serial is not None
        port = self._serial
        stuck = threading.Event()

        def unblock() -> None:
            # flush() has no timeout of its own: a frozen device would block it for ever.
            stuck.set()
            try:
                port.reset_output_buffer()
            except (serial.SerialException, OSError, TypeError):
                pass

        watchdog = threading.Timer(5 + len(data) / 5_000, unblock)
        watchdog.daemon = True
        watchdog.start()
        try:
            for i in range(0, len(data), self._packet):
                port.write(data[i : i + self._packet])
                port.flush()  # Wait for it to leave, so that pieces are not joined.
                if stuck.is_set():
                    raise serial.SerialTimeoutException("it stopped accepting data")
        except (serial.SerialException, OSError) as e:
            self._lost(e)
        finally:
            watchdog.cancel()
            self._used()

    def _read(self, size: int) -> bytes:
        assert self._serial is not None
        try:
            return self._serial.read(size)
        except (serial.SerialException, OSError) as e:
            self._lost(e)

    def _lost(self, e: Exception):
        self.close()
        raise PortaPackError(f"Lost the USB connection to the PortaPack: {e}") from e

    def _drain(self) -> None:
        while self._read(4096):
            pass

    def _read_until_prompt(self, timeout: float) -> bytes:
        buf = bytearray()
        # The deadline moves on while data arrives, so big replies are not cut off. The
        # limit does not, so that a device that never stops sending cannot hold us for ever.
        deadline = time.monotonic() + timeout
        limit = time.monotonic() + max(30.0, 6 * timeout)
        while not buf.endswith(PROMPT):
            assert self._serial is not None
            if time.monotonic() > limit:
                self.close()
                raise PortaPackError("The PortaPack keeps sending data without finishing its reply. Try again.")
            chunk = self._read(max(1, self._serial.in_waiting))
            if chunk:
                buf += chunk
                deadline = time.monotonic() + timeout
            elif time.monotonic() > deadline:
                # The connection is out of step now; start clean next time.
                self.close()
                raise DamagedReply(f"The PortaPack did not answer within {timeout:g}s. {FROZEN}")
        return bytes(buf[: -len(PROMPT)])

    def _read_exact(self, size: int, timeout: float = 5) -> bytes:
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while len(buf) < size:
            chunk = self._read(min(65536, size - len(buf)))
            if chunk:
                buf += chunk
                deadline = time.monotonic() + timeout
            elif time.monotonic() > deadline:
                self.close()
                raise DamagedReply(f"Transfer stalled after {len(buf)} of {size} bytes.")
        return bytes(buf)

    # --- transmit time limit ----------------------------------------------

    def _limit_tx(self, seconds: float | None = None, attempts: int = 3) -> None:
        """Start the time limit again. Called for input on a transmit screen."""
        if not self.tx_timeout:
            return
        with self._lock:
            if self._tx_timer is not None:
                self._tx_timer.cancel()
            timer = threading.Timer(seconds or self.tx_timeout, lambda: self._tx_expired(timer, attempts))
            timer.daemon = True
            self._tx_timer = timer
            timer.start()

    def _tx_expired(self, timer: threading.Timer, attempts: int) -> None:
        with self._lock:
            if self._tx_timer is not timer:
                return  # There was new input while this waited for the lock.
            try:
                self.stop_tx()
            except PortaPackError:
                if attempts > 1:
                    self._limit_tx(5, attempts - 1)

    def stop_tx(self) -> None:
        """Leave a transmit screen that we used, which stops the transmitter."""
        with self._lock:
            if self._tx_timer is None:
                return
            # Not only on a transmit title: a keypad or pop-up can cover an app that is
            # still transmitting. read_ui ends the limit if the app was left already.
            self.read_ui()
            if self._tx_timer is not None:
                self.home()
                self._end_tx_limit()

    def _end_tx_limit(self) -> None:
        if self._tx_timer is not None:
            self._tx_timer.cancel()
            self._tx_timer = None

    # --- commands ---------------------------------------------------------

    @staticmethod
    def _check_line(line: str) -> bytes:
        if not line.isascii() or not line.isprintable():
            raise PortaPackError("The shell accepts printable ASCII only.")
        if len(line) > MAX_LINE:
            raise PortaPackError(f"Command is {len(line)} characters; the firmware's limit is {MAX_LINE}.")
        if len(line.split()) - 1 > MAX_ARGS:
            raise PortaPackError(f"The firmware accepts at most {MAX_ARGS} space-separated words after a command.")
        return line.encode() + b"\r"

    def _run(self, line: str, timeout: float = 10) -> str:
        data = self._check_line(line)
        with self._lock:
            self.connect()
            self._write(data)
            out = self._read_until_prompt(timeout).decode("latin-1")
        # Drop the echo.
        echo, _, rest = out.partition("\r\n")
        return (rest if echo.strip() == line.strip() else out).replace("\r\n", "\n").strip("\n")

    def _run_ok(self, line: str, timeout: float = 10) -> str:
        out = self._run(line, timeout)
        if not (out == "ok" or out.endswith("\nok")):
            raise PortaPackError(f"'{line}' failed: {out or 'no reply'}")
        return out[: -len("ok")].strip("\n")

    def shell(self, line: str) -> str:
        """Run a raw shell command, subject to the safety policy."""
        reason = policy.check_command(line, self.allow_tx, self.allow_dangerous)
        if reason:
            raise PortaPackError(reason)
        name, _, arg = line.strip().partition(" ")
        if name == "appstart":
            return "\n".join(map(str, self.open_app(arg)))
        if name == "setfreq":
            parts = line.split()
            if len(parts) != 2:
                raise PortaPackError("Usage: setfreq <hz>")
            try:
                hz = int(parts[1], 10)
            except ValueError:
                raise PortaPackError("Usage: setfreq <hz>") from None
            self.tune(hz)
            return "ok"
        if name == "reboot":
            return self.reboot()
        if name in ENDS_SESSION:
            with self._lock:
                self.connect()
                self._write(self._check_line(line))
                time.sleep(0.3)  # Let the command leave before closing the port.
                self.close()
            return ENDS_SESSION[name]
        with self._lock:
            if name == "button":
                button = next((b for b, n in BUTTONS.items() if str(n) == arg.strip()), None)
                if button:
                    self.press([button])
                    return "ok"
            if name in ("button", "touch", "keyboard"):
                self._guard_input()
            return self._run(line)

    # --- screen -----------------------------------------------------------

    def read_ui(self) -> list[Element]:
        with self._lock:
            out = self._run_ok("accessibility_readall")
            elements: list[Element] = []
            for line in out.split("\n"):
                m = re.match(r"\[([A-Za-z0-9_ ]+)(\*?)\] (.*)", line)
                if m:
                    elements.append(Element(m[1], m[3], bool(m[2])))
                elif elements:
                    elements[-1].text += "\n" + line
            ui = [e for e in elements if e.text.strip()]
            if self._menu_category(ui):
                self._last_app = None  # The app we opened has been left.
                self._end_tx_limit()
            return ui

    @staticmethod
    def title(ui: list[Element]) -> str | None:
        """The status bar title comes first, except at home and in full-screen apps."""
        return ui[0].text.strip() if ui and ui[0].type == "Text" else None

    def _menu_category(self, ui: list[Element]) -> str | None:
        """The category of the tiles if this is the home screen or a menu, else None."""
        if self._is_home(ui):
            return "OTHER"
        title = self.title(ui) or ""
        # The status bar can cut long titles short.
        return next((c for t, c in MENU_TITLES.items() if title == t or (len(title) >= 5 and t.startswith(title))), None)

    def screenshot(self, full_color: bool = False) -> bytes:
        # Hold the lock across getres plus the frame reads so another tool cannot
        # change the screen halfway through.
        with self._lock:
            return self._retry(lambda: self._screenshot(full_color))

    def _retry(self, fn, attempts: int = 3):
        for left in range(attempts - 1, -1, -1):
            try:
                return fn()
            except DamagedReply:
                if not left:
                    raise

    def _resolution(self) -> tuple[int, int]:
        try:
            w, h = map(int, self._run_ok("getres").split("x"))
            return w, h
        except DamagedReply:
            raise
        except (PortaPackError, ValueError):
            return 240, 320  # Older firmware has no getres.

    def _screenshot(self, full_color: bool) -> bytes:
        w, h = self._resolution()
        if full_color:
            rows = self._run_ok("screenframe", 20).split("\n")
            try:
                pixels = b"".join(bytes.fromhex(r) for r in rows)
            except ValueError:
                raise DamagedReply("The screen data was damaged on the way.") from None
        else:
            # One printable character per pixel: 2 bits each of R, G and B, plus 32.
            rows = self._run_ok("screenframeshort", 20).split("\n")
            lut = [bytes(((v >> s) & 3) * 85 for s in (4, 2, 0)) for v in range(64)]
            pixels = b"".join(lut[(ord(c) - 32) & 63] for r in rows for c in r)
        if len(pixels) != w * h * 3:
            raise DamagedReply(f"Bad screen data: {len(pixels)} bytes for {w}x{h}.")
        buf = io.BytesIO()
        Image.frombytes("RGB", (w, h), pixels).resize((w * 2, h * 2), Image.NEAREST).save(buf, "PNG")
        return buf.getvalue()

    # --- input ------------------------------------------------------------

    def _guard_input(self) -> list[Element]:
        """Refuse input that could key the transmitter. Returns the screen it checked."""
        ui = self.read_ui()
        title = self.title(ui)
        reason = policy.check_screen(title, self._last_app, self.allow_tx, self.allow_tx_apps, self.allow_jammer)
        if reason:
            raise PortaPackError(reason)
        if self._tx_timer is not None or policy.is_tx_screen(title, self._last_app):
            self._limit_tx()
        return ui

    def _tile_app(self, ui: list[Element]) -> App | None:
        """The app that "select" would open, if the focus is on an app's tile in a menu."""
        category = self._menu_category(ui)
        tile = next((e.text for e in ui if e.focused and e.type == "NewButton"), None)
        if category is None or tile is None:
            return None
        return next((a for a in self.list_apps() if a.name == tile and a.category == category), None)

    def press(self, buttons: list[str]) -> list[Element]:
        unknown = [b for b in buttons if b not in BUTTONS]
        if unknown:
            raise PortaPackError(f"Unknown buttons {unknown}. Use: {', '.join(BUTTONS)}")
        with self._lock:
            for b in buttons:
                # Each press can change the screen, so check before each one.
                ui = self._guard_input()
                app = self._tile_app(ui) if b == "select" else None
                if app:
                    self._check_app(app)
                self._run_ok(f"button {BUTTONS[b]}", 20 if app else 10)
                if app and self._menu_category(self.read_ui()) is None:
                    self._opened(app)
            return self.read_ui()

    def touch(self, x: int, y: int) -> list[Element]:
        with self._lock:
            w, h = self._resolution()
            if not (0 <= x < w and 0 <= y < h):
                raise PortaPackError(
                    f"({x}, {y}) is off the screen, which is {w}x{h}. "
                    "Halve the coordinates if you took them from a screenshot."
                )
            self._guard_input()
            self._run_ok(f"touch {x} {y}")
            return self.read_ui()

    def type_text(self, text: str) -> list[Element]:
        try:
            data = text.encode("latin-1", "strict").hex().upper()
        except UnicodeEncodeError:
            raise PortaPackError("The device keyboard only accepts Latin-1 characters.") from None
        step = (MAX_LINE - len("keyboard ")) // 2 * 2
        with self._lock:
            for i in range(0, len(data), step):
                # A space or newline can press a button, so the screen may change.
                self._guard_input()
                self._run_ok(f"keyboard {data[i : i + step]}")
            return self.read_ui()

    def back(self) -> list[Element]:
        # The status bar's back arrow. Leaving an app is always allowed.
        with self._lock:
            ui = self.read_ui()
            if self._is_home(ui):
                return ui  # The same spot opens the About screen here.
            self._run_ok("touch 10 8")
            return self.read_ui()

    @staticmethod
    def _is_home(ui: list[Element]) -> bool:
        tiles = {e.text for e in ui if e.type == "NewButton"}
        return {"Receive", "Transmit"} <= tiles

    def home(self) -> list[Element]:
        with self._lock:
            self._last_app = None
            if self.legacy:
                for _ in range(8):
                    ui = self.back()
                    if self._is_home(ui):
                        return ui
            # appstart goes to the home screen first, then fails to find this name.
            self._run("appstart -")
            return self.read_ui()

    def wait_seconds(self, seconds: float) -> list[Element]:
        if not 0 < seconds <= 60:
            raise PortaPackError("seconds must be greater than 0 and at most 60.")
        time.sleep(seconds)
        return self.read_ui()

    def wait_for_text(self, text: str, timeout: float = 10) -> list[Element]:
        """Poll read_ui until text appears in any element, or raise after timeout."""
        if not text.strip():
            raise PortaPackError("text must not be empty.")
        if not 0 < timeout <= 120:
            raise PortaPackError("timeout must be greater than 0 and at most 120 seconds.")
        needle = text.lower()
        deadline = time.monotonic() + timeout
        while True:
            ui = self.read_ui()
            if any(needle in e.text.lower() for e in ui):
                return ui
            left = deadline - time.monotonic()
            if left <= 0:
                raise PortaPackError(
                    f"Text {text!r} did not appear within {timeout:g}s. "
                    f"Screen: {self.title(ui) or 'unknown'}; use read_screen or screenshot to inspect it."
                )
            time.sleep(min(0.25, left))

    # --- apps -------------------------------------------------------------

    def list_apps(self, refresh: bool = False) -> list[App]:
        with self._lock:
            if self._apps is None or refresh:
                external = {f.rsplit(".", 1)[0] for f in self.list_dir("/APPS") if f.lower().endswith((".ppma", ".ppmp"))}
                self._apps = parse_applist(self._run_ok("applist", 30), external)
            return self._apps

    def core_free(self) -> int:
        """Free M0 core memory in bytes (what sysinfo labels "M0 heap")."""
        m = re.search(r"M0 heap:\s*(\d+)", self._run("sysinfo"))
        if not m:
            raise PortaPackError("Could not read M0 core memory from sysinfo.")
        return int(m[1])

    def _check_app_memory(self, app_id: str, in_menu: bool = False) -> None:
        """in_menu: our menu is open and has taken its share, which HEAVY_APPS includes."""
        free = self.core_free()
        need = APP_CORE.get(app_id, UNMEASURED_APP_CORE)
        if not in_menu:
            need = HEAVY_APPS.get(app_id, need)
        if free < need:
            raise PortaPackError(
                f"M0 core memory is low: {free} bytes free; '{app_id}' needs at least about {need}. "
                "Opening it now could crash the device with 'Guru Meditation ... out of memory' and "
                "freeze the shell. Press the PortaPack's RESET button and open this app before anything else."
            )

    def open_app(self, name: str) -> list[Element]:
        with self._lock:
            wanted = name.strip().lower()
            apps = self.list_apps()
            app = next((a for a in apps if a.id.lower() == wanted), None) or next(
                (a for a in apps if a.name.lower() == wanted), None
            )
            if app is None:
                near = [a.id for a in apps if wanted in a.id.lower() or wanted in a.name.lower()]
                raise PortaPackError(f"No app called '{name}'." + (f" Close matches: {', '.join(near)}" if near else ""))
            self._check_app(app)
            self._last_app = None
            if self.legacy:
                ui = self._open_from_menu(app)
                if ui is None:
                    raise PortaPackError(
                        f"'{app.id}' was not found in the device's menus. This firmware can crash when an app "
                        "is started any other way, so it was not opened. Open it by hand on the device."
                    )
                self._opened(app)
                return ui
            out = self._run(f"appstart {app.id}", 20)
            if not out.endswith("ok"):
                raise PortaPackError(
                    f"'{app.id}' did not start: {out or 'no reply'}. "
                    "Its file on the SD card may not match the firmware version."
                )
            self._opened(app)
            return self.read_ui()

    def _opened(self, app: App) -> None:
        self._last_app = app.id
        if app.category in ("TX", "TRX") or app.id in policy.TX_OUTSIDE_TX_MENU:
            self._limit_tx()  # Some, such as SubGhz Chat, transmit without being asked.
        else:
            self._end_tx_limit()

    def _check_app(self, app: App) -> None:
        """Refuse an app that the policy or the free memory does not allow."""
        reason = policy.check_app(app.id, app.category, self.allow_tx, self.allow_jammer)
        if reason:
            raise PortaPackError(reason)
        if self.allow_tx and self.allow_tx_apps is not None:
            can_tx = app.category in ("TX", "TRX") or app.id in policy.TX_OUTSIDE_TX_MENU
            if can_tx and app.id.lower() not in self.allow_tx_apps:
                allowed = ", ".join(sorted(self.allow_tx_apps)) or "none"
                raise PortaPackError(
                    f"'{app.id}' can transmit but is not in PORTAPACK_TX_APPS. "
                    f"Allowed transmit apps: {allowed}. Add its id to that comma-separated list to allow it."
                )
        self._check_app_memory(app.id)

    def _leave_app(self) -> list[Element]:
        """Go back only as far as the menu that the app was opened from."""
        ui = self.read_ui()
        for _ in range(8):
            if self._menu_category(ui):
                break
            ui = self.back()
        return ui

    def _open_from_menu(self, app: App) -> list[Element] | None:
        """Open an app by its menu tile. Returns None if no menu shows it."""
        here = self._leave_app()
        for path in MENUS[app.category]:
            if path and self.title(here) == path[-1]:
                # Opening a menu takes a second, so try the one we are in first.
                opened = self._open_tile(here, app)
                if opened is not None:
                    return opened
            ui = here = self.home()
            for tile in path:
                ui = here = self._select_tile(ui, tile) if ui is not None else None
            opened = self._open_tile(ui, app) if ui is not None else None
            if opened is not None:
                return opened
            here = self.read_ui()
        return None

    def _open_tile(self, ui: list[Element], app: App) -> list[Element] | None:
        try:
            self._check_app_memory(app.id, in_menu=True)
        except PortaPackError:
            self.home()
            raise
        opened = self._select_tile(ui, app.name)
        if opened is not None and self.title(opened) in ("Error", "Notice"):
            raise PortaPackError(
                f"The device could not open '{app.id}'. "
                "Its file on the SD card may not match the firmware version."
            )
        return opened

    def _learn_order(self, menu: str, tiles: list[str]) -> list[str]:
        """Add the visible part of a menu to what is known of its order, and return that."""
        order = self._menu_order.get(menu, [])
        if tiles[0] in order:
            at = order.index(tiles[0])
            order = order[:at] + tiles + order[at + len(tiles) :]
        elif order and order[0] in tiles:
            order = tiles[: tiles.index(order[0])] + order
        else:
            order = tiles
        self._menu_order[menu] = order
        return order

    def _select_tile(self, ui: list[Element], name: str) -> list[Element] | None:
        """Move to a tile, check that it has the focus, and press it. None if it is not found
        from here on down; tiles further up are found only if they were seen before."""
        menu = self.title(ui) or ""
        last, jumped = None, False
        for _ in range(60):
            tiles = [e.text for e in ui if e.type == "NewButton"]
            focus = next((e.text for e in ui if e.type == "NewButton" and e.focused), None)
            if focus is None:
                return None
            if focus == name:
                self._run_ok(f"button {BUTTONS['select']}", 20)
                return self.read_ui()
            order = self._learn_order(menu, tiles)
            if name in order:
                by = order.index(name) - order.index(focus)
                # Up and down move by a row: two tiles at home, three on a full menu page.
                row = 2 if not menu else 3 if len(tiles) == 18 else 0
                rows = abs(by) // row if row and not jumped else 0
                jumped = True  # If that misses, go tile by tile.
                steps = ["down" if by > 0 else "up"] * rows
                steps += ["dial_right" if by > 0 else "dial_left"] * (abs(by) - rows * row)
            else:
                if (tiles, focus) == last:
                    return None  # The end of the menu.
                last = (tiles, focus)
                steps = ["down"] * 5  # A page has six rows, so none is skipped.
            for step in steps:
                self._run_ok(f"button {BUTTONS[step]}")
            ui = self.read_ui()
        return None

    # --- radio ------------------------------------------------------------

    def tune(self, hz: int) -> str:
        if not 0 < hz <= MAX_SETFREQ_HZ:
            raise PortaPackError(
                f"setfreq works from 1 Hz to {MAX_SETFREQ_HZ} Hz (a 32-bit limit in the firmware). "
                "Above that, set the frequency on screen."
            )
        with self._lock:
            self._guard_input()
            self._run_ok(f"setfreq {hz}")
            # setfreq only queues a message, so the app may need a moment to act on it.
            deadline = time.monotonic() + 1.5
            while True:
                info = self._run("radioinfo")
                m = re.search(r"receiver_model.target_frequency: (\d+)", info)
                if not m or int(m[1]) == hz or time.monotonic() > deadline:
                    break
                time.sleep(0.1)
        if m and int(m[1]) != hz:
            raise PortaPackError(f"The app on screen ignored setfreq; the receiver is still at {m[1]} Hz.")
        return info

    # --- SD card ----------------------------------------------------------

    @staticmethod
    def _path(path: str) -> str:
        path = "/" + path.strip().strip("/")
        if "  " in path:
            raise PortaPackError("The shell cannot handle paths with double spaces.")
        return path

    def list_dir(self, path: str = "/") -> list[str]:
        out = self._run(f"ls {self._path(path)}", 30)
        return [line for line in out.split("\n") if line]

    def file_size(self, path: str) -> int:
        out = self._run_ok(f"filesize {self._path(path)}")
        try:
            return int(out)
        except ValueError:
            raise DamagedReply(f"Could not read the size of {path}: {out!r}") from None

    def _open_file(self, path: str) -> None:
        out = self._run(f"fopen {path}")
        if out == "file already open":  # Left over from an interrupted session.
            self._run("fclose")
            out = self._run(f"fopen {path}")
        if out != "ok":
            raise PortaPackError(f"Cannot open {path}: {out}")

    def _crc(self, path: str, size: int) -> int | None:
        # The device reads the whole file before it answers.
        m = re.search(r"CRC32: 0x([0-9A-Fa-f]+)", self._run(f"crc32 {path}", 60 + size / 50_000))
        return int(m[1], 16) if m else None

    def download(self, path: str) -> bytes:
        """Read a whole file and check it against the device's checksum."""

        def once() -> bytes:
            data = self.read_file(path)
            if data and self._crc(self._path(path), len(data)) != crc32_mayhem(data):
                raise DamagedReply(f"{path} was damaged on the way.")
            return data

        with self._lock:
            return self._retry(once)

    def read_file(self, path: str, offset: int = 0, size: int | None = None) -> bytes:
        path = self._path(path)
        with self._lock:
            # fopen creates missing files, so make sure this one exists first.
            total = self.file_size(path)
            if offset < 0:
                offset = max(0, total + offset)
            size = max(0, min(total - offset, total if size is None else size))
            return self.read_parts(path, [(offset, size)])[0] if size else b""

    def read_parts(self, path: str, parts: list[tuple[int, int]]) -> list[bytes]:
        """Read several (offset, size) parts of one file, which must exist and be long enough."""
        path = self._path(path)
        with self._lock:
            self._open_file(path)
            try:
                return [self._read_part(offset, size) for offset, size in parts]
            finally:
                if self._serial is not None:
                    self._run("fclose")

    def _read_part(self, offset: int, size: int) -> bytes:
        self._run_ok(f"fseek {offset}")
        out = bytearray()
        while len(out) < size:
            n = min(65536, size - len(out))
            line = f"frb {n}"
            self._write(self._check_line(line))
            self._read_exact(len(line) + 2)  # echo
            out += self._read_exact(n)
            self._read_until_prompt(5)
        return bytes(out)

    def write_file(self, path: str, data: bytes) -> None:
        path = self._path(path)
        with self._lock:
            self._open_file(path)
            try:
                self._run_ok("fseek 0")
                self._run_ok("ftruncate")
                for i in range(0, len(data), UPLOAD_CHUNK):
                    chunk = data[i : i + UPLOAD_CHUNK]
                    line = f"fwb {len(chunk)}"
                    self._write(self._check_line(line))
                    self._read_exact(len(line) + 2 + len(f"send {len(chunk)} bytes\r\n"))
                    self._write(chunk)
                    if b"ok" not in self._read_until_prompt(15):
                        raise PortaPackError(f"Writing {path} failed. The SD card may be full.")
            finally:
                if self._serial is not None:
                    self._run("fclose")
            got = self._crc(path, len(data))
            if got is None:
                raise PortaPackError(f"{path} was written but its checksum could not be read. Check it before trusting the file.")
            if got != crc32_mayhem(data):
                raise PortaPackError(f"{path} was written but its checksum is wrong. Upload it again.")
            if path.startswith("/APPS/"):
                self._apps = None

    def delete_file(self, path: str) -> None:
        path = self._path(path)
        self._run_ok(f"unlink {path}")
        if path.startswith("/APPS/"):
            self._apps = None

    # --- status -----------------------------------------------------------

    def reboot(self, timeout: float = 20) -> str:
        """Restart the PortaPack and wait for the shell to come back."""
        reason = policy.check_command("reboot", self.allow_tx, self.allow_dangerous)
        if reason:
            raise PortaPackError(reason)
        with self._lock:
            self.connect()
            try:
                self._write(b"reboot\r")
            except PortaPackError:
                pass  # The device resets before it can answer.
            time.sleep(0.15)  # Let the command leave before closing the port.
            self.close()
            # Do not pin the old serial path: after re-enumeration macOS can give
            # the CDC port a different /dev/cu.usbmodem* name. Leave _port as the
            # caller set it (None means find_port() on every retry).
            deadline = time.monotonic() + timeout
            last: Exception | None = None
            while time.monotonic() < deadline:
                time.sleep(0.5)
                try:
                    self.connect()
                    self._last_app = None
                    return self.status()
                except PortaPackError as e:
                    last = e
                    self.close()
            raise PortaPackError(
                f"The PortaPack did not come back after reboot: {last} Look at its screen; if it is "
                "frozen, press RESET, or switch it off and on."
            )

    def status(self) -> str:
        with self._lock:
            ui = self.read_ui()
            sysinfo = self._run("sysinfo")
            parts = [
                f"Screen: {self.title(ui) or 'home or a full-screen app'}",
                self._run("info"),
                sysinfo,
                self._run("radioinfo"),
            ]
            m = re.search(r"M0 heap:\s*(\d+)", sysinfo)
            if m and int(m[1]) < 8_000:
                parts.append(
                    f"Memory note: M0 core free is only {m[1]} bytes. "
                    "Small apps such as Audio may still open; press RESET before larger ones. The heavy apps epirb_rx and lrpt_rx "
                    "need about 26,000 bytes free and only work reliably just after a reset."
                )
            return "\n\n".join(parts)


def parse_applist(out: str, external: set[str]) -> list[App]:
    """Parse applist.

    The firmware prints "<id> <name> [RX]" but forgets the line break for home,
    game and settings apps, so several apps can share one line. Known ids are used
    to split those.
    """
    known = external | policy.INTERNAL_APPS
    apps: list[App] = []
    for line in out.split("\n"):
        m = re.match(r"(.*?)\s*\[(RX|TX|TRX|UTIL|DEBUG)\]$", line)
        body, category = (m[1], m[2]) if m else (line, "OTHER")
        group: list[list[str]] = []
        for i, word in enumerate(body.split()):
            # A name never comes before its id, so the word after an id is not an id.
            starts = i == 0 or (word in known and len(group[-1]) > 1)
            if starts:
                group.append([word])
            else:
                group[-1].append(word)
        for j, words in enumerate(group):
            last = j == len(group) - 1
            apps.append(App(words[0], " ".join(words[1:]) or words[0], category if last else "OTHER"))
    return apps
