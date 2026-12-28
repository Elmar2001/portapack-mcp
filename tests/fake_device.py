"""A stand-in for a PortaPack on a pseudo terminal.

It copies the shell's behaviour from the firmware source, including its quirks:
echo, the silent 64 byte line limit, commands that never print "ok", fopen creating
missing files, and applist forgetting line breaks for home apps.
"""

import os
import pty
import threading
import tty

from portapack_mcp.device import crc32_mayhem

INTERNAL = [
    ("recon", "Recon", ""), ("capture", "Capture", ""), ("replay", "Replay", ""),
    ("lookingglass", "Looking Glass", ""), ("audio", "Audio", "RX"), ("pocsag", "POCSAG", "RX"),
    ("bletx", "BLE Tx", "TX"), ("microphone", "Mic", "TRX"), ("notepad", "Notepad", "UTIL"),
]  # fmt: skip
EXTERNAL = [
    ("adsbrx", "ADS-B", "RX"), ("jammer", "Jammer", "TX"), ("tetris", "Tetris", ""),
    ("rtty_rx", "RTTY", "RX"), ("rtty_tx", "RTTY", "TX"), ("scanner", "Scanner", "RX"),
    ("lrpt_rx", "LRPT RX", "RX"), ("epirb_rx", "EPIRB RX", "RX"),
]  # fmt: skip
TITLES = {
    "audio": "Audio RX", "pocsag": "POCSAG RX", "bletx": "BLE TX", "microphone": "Microphone",
    "replay": "Replay", "recon": "Recon", "adsbrx": "ADS-B RX", "jammer": "Jammer TX",
    "rtty_rx": "RTTY", "rtty_tx": "RTTY", "lrpt_rx": "LRPT RX", "epirb_rx": "EPIRB RX",
}  # fmt: skip


class FakeDevice:
    W, H = 240, 320

    def __init__(self, legacy=False):
        self.legacy = legacy  # behave like 3.0.0, before the USB fixes
        self.damage = 0  # number of transfers to damage
        self.master, slave = pty.openpty()
        tty.setraw(self.master)
        tty.setraw(slave)
        self._slave = slave
        self.port = os.ttyname(slave)
        self.files = {"/LOGS/ADSB.TXT": b"20261226 A1B2C3 BAW123\r\n" * 5000}
        for app, _, _ in EXTERNAL:
            self.files[f"/APPS/{app}.ppma"] = b"x"
        self.app = None
        self.menu = None
        self.focus = 0
        self.offset = 0  # the first visible tile
        self.filler = 0  # more tiles at the top of the Receive menu
        self.heap = 30000
        self.menu_cost = 0  # core that opening a menu takes the first time
        self.on_air = False  # the transmitter is on
        self.app_core = {}  # core that an app needs in one piece; less freezes the device
        self.freq = 100_000_000
        self.typed = ""
        self.log = []
        self.file = None
        self.pos = 0
        self.hang = False
        self._buf = b""
        threading.Thread(target=self._loop, daemon=True).start()

    # --- terminal ---

    def _getc(self):
        if not self._buf:
            self._buf = os.read(self.master, 4096)
        c, self._buf = self._buf[:1], self._buf[1:]
        return c

    def out(self, data):
        data = data.encode("latin-1") if isinstance(data, str) else data
        while data:
            data = data[os.write(self.master, data) :]

    def _loop(self):
        self.out("\r\nChibiOS/RT Shell\r\nch> ")
        line = b""
        while True:
            try:
                c = self._getc()
            except OSError:
                return
            if c == b"\r":
                self.out("\r\n")
                words = line.decode("latin-1").split()
                line = b""
                if len(words) > 7:
                    self.out("too many arguments\r\n")
                elif words:
                    self.log.append(" ".join(words))
                    getattr(self, "do_" + words[0], lambda *a: self.out(f"{words[0]} ?\r\n"))(*words[1:])
                if self.hang:
                    return
                self.out("ch> ")
            elif c >= b" " and len(line) < 63:
                line += c
                self.out(c)

    # --- commands ---

    def do_info(self):
        self.out("Kernel:           2.6.8\r\nMayhem Version:   v3.0.0\r\n")
        if not self.legacy:
            self.out("USB RX Packet:    512\r\n")

    def do_sysinfo(self):
        self.out(f"M0 heap: {self.heap}\r\nuptime: 12\r\n")

    def do_reboot(self):
        self.app = self.menu = None
        self.focus = 0
        self.heap = 30000
        self.out("ok\r\n")

    def do_radioinfo(self):
        self.out(f"receiver_model.target_frequency: {self.freq}\r\nreceiver_model.sampling_rate: 3072000\r\n")

    def do_setfreq(self, hz):
        if self.app == "audio":
            self.freq = int(hz)
        self.out("ok\r\n")

    def do_getres(self):
        self.out(f"{self.W}x{self.H}\r\nok\r\n")

    def do_screenframeshort(self):
        # Left half red, right half blue.
        if self.damage:
            self.damage -= 1
            return self.out("P" * 100 + "\r\nok\r\n")
        self.out((chr(32 + 48) * 120 + chr(32 + 3) * 120 + "\r\n") * self.H + "\r\nok\r\n")

    def do_screenframe(self):
        self.out(("FF0000" * 120 + "0000FF" * 120 + "\r\n") * self.H + "ok\r\n")

    def do_applist(self):
        for app, name, cat in INTERNAL + EXTERNAL:
            self.out(f"{app} {name} " + (f"[{cat}]\r\n" if cat else ""))
        self.out("ok\r\n")

    def do_appstart(self, app):
        self.on_air = False
        self.app = self.menu = None
        self.focus = 0
        if self.legacy and app != "-":
            self.hang = True  # The app overflowed the shell's stack.
        elif app in {a[0] for a in INTERNAL + EXTERNAL}:
            self.app = app
            self.out("ok\r\n")
        else:
            self.out("error\r\n")

    def do_accessibility_readall(self):
        if self.app is None:
            self.out(f"[Text] {self.menu}\r\n" if self.menu else "")
            self.out("[ImageToggle] unchecked\r\n")
            for i, (_, name) in list(enumerate(self.tiles()))[self.offset : self.offset + 6 * self.columns()]:
                self.out(f"[NewButton{'*' if i == self.focus else ''}] {name}\r\n")
        elif self.app in TITLES:
            self.out(f"[Text] {TITLES[self.app]}\r\n[FrequencyField*] {self.freq}\r\n")
            self.out("[Labels] LNA:, VGA:, \r\n[Console] {line one\nline two}\r\n[TextEdit] " + self.typed + "\r\n")
        self.out("ok\r\n")

    def tiles(self):
        if self.menu is None:
            menus = [(None, m) for m in ("Receive", "Transmit", "Utilities", "Games")]
            return menus + [(i, n) for i, n, _ in INTERNAL[:4]]
        cat = {"Receive": "RX", "Transmit": "TX", "Utilities": "UTIL", "Games": ""}[self.menu]
        filler = [(f"f{i}", f"Filler {i}") for i in range(self.filler)] if self.menu == "Receive" else []
        return [(None, "..")] + filler + [(i, n) for i, n, c in INTERNAL[4:] + EXTERNAL if c == cat]

    def columns(self):
        return 3 if self.menu else 2

    def do_button(self, n):
        if self.app in {a for a, _, c in INTERNAL + EXTERNAL if c in ("TX", "TRX")} and n == "5":
            self.on_air = not self.on_air  # START has the focus
        if self.app is None:
            tiles = self.tiles()
            row = self.columns()
            step = {"1": 1, "2": -1, "3": row, "4": -row, "7": -1, "8": 1}.get(n, 0)
            if self.focus + step >= 0:
                self.focus = min(self.focus + step, len(tiles) - 1)
            if self.focus >= self.offset + 6 * row:
                self.offset = (self.focus // row - 5) * row
            elif self.focus < self.offset:
                self.offset = self.focus // row * row
            if n == "5":
                app, name = tiles[self.focus]
                if not app:
                    self.focus = self.offset = 0
                if app:
                    self.app = app
                    if self.heap < self.app_core.get(app, 0):
                        self.hang = True  # Guru Meditation: out of memory
                        return
                else:
                    self.menu = name if name != ".." else None
                    if self.menu:
                        self.heap, self.menu_cost = self.heap - self.menu_cost, 0
        self.out("ok\r\n")

    def do_touch(self, x, y):
        if (int(x), int(y)) == (10, 8):
            at_home = self.app is None and self.menu is None
            if self.app and self.menu:  # The menu is still under the app, where it was.
                self.app = None
            else:
                self.app = "about" if at_home else None
                self.menu = None
                self.focus = self.offset = 0
            self.on_air = False
        self.out("ok\r\n")

    def do_keyboard(self, data):
        self.typed += bytes.fromhex(data).decode()
        self.out("ok\r\n")

    def do_rtcget(self):
        self.out("Current time: 2026-12-26 12:00:00\r\n")

    def do_freeze(self):
        self.hang = True

    # --- files ---

    def do_ls(self, *path):
        folder = " ".join(path).rstrip("/") + "/"
        for name in sorted({f[len(folder) :].split("/")[0] for f in self.files if f.startswith(folder)}):
            self.out(name + ("" if folder + name in self.files else "/") + "\r\n")

    def do_filesize(self, *path):
        f = self.files.get(" ".join(path))
        self.out("Error calling delete_file: 4 not found\r\n" if f is None else f"{len(f)}\r\nok\r\n")

    def do_fopen(self, *path):
        if self.file:
            return self.out("file already open\r\n")
        self.file = " ".join(path)
        self.files.setdefault(self.file, b"")
        self.pos = len(self.files[self.file])
        self.out("ok\r\n")

    def do_fclose(self):
        self.out("ok\r\n" if self.file else "no open file\r\n")
        self.file = None

    def do_fseek(self, n):
        self.pos = int(n)
        self.out("ok\r\n")

    def do_ftruncate(self):
        self.files[self.file] = self.files[self.file][: self.pos]
        self.out("ok\r\n")

    def do_frb(self, n):
        data = self.files[self.file][self.pos : self.pos + int(n)]
        self.pos += len(data)
        if self.damage:
            self.damage -= 1
            data = bytes([data[0] ^ 1]) + data[1:]
        self.out(data)
        if len(data) == int(n):
            self.out("\r\nok\r\n")

    def do_fwb(self, n):
        self.out(f"send {n} bytes\r\n")
        data = b"".join(self._getc() for _ in range(int(n)))
        self.files[self.file] = self.files[self.file][: self.pos] + data
        self.pos += len(data)
        self.out("ok\r\n")

    def do_crc32(self, *path):
        self.out(f"CRC32: 0x{crc32_mayhem(self.files[' '.join(path)]):08X}\r\n")

    def do_unlink(self, *path):
        self.files.pop(" ".join(path))
        self.out("ok\r\n")
