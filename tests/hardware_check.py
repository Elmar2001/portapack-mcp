"""Checks the driver on a real PortaPack: uv run python tests/hardware_check.py [port]

Receive only: transmit stays off, and it is checked that it is refused. It writes one
file, /MCPCHECK.BIN, and deletes it again. Close other programs that use the port first.
"""

import os
import re
import sys
import time

from portapack_mcp import PortaPack, PortaPackError, signals
from portapack_mcp.doctor import doctor
from portapack_mcp.logs import read_log

FILE = "/MCPCHECK.BIN"
results: list[bool | None] = []


def check(name):
    def run(fn):
        start = time.monotonic()
        try:
            note, ok = fn(), True
        except (PortaPackError, AssertionError) as e:
            note, ok = f"{type(e).__name__}: {e}", False
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {name} ({time.monotonic() - start:.1f}s)  {note or ''}", flush=True)

    return run


def refused(fn, match):
    try:
        fn()
    except PortaPackError as e:
        assert re.search(match, str(e)), f"refused for another reason: {e}"
        return
    raise AssertionError("it was allowed")


def main() -> None:
    port = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORTAPACK_PORT")
    pp = PortaPack(port)
    try:
        print(pp.status(), "\n")
    except PortaPackError as e:
        sys.exit(f"Error: {e}")
    print(f"64 byte workarounds on: {pp.legacy}\n")
    blob = os.urandom(40_000) + b"ch> \r\nok\r\n"

    @check("app list")
    def _():
        apps = pp.list_apps()
        assert len(apps) > 20, f"only {len(apps)} apps"
        twins = {(a.name, a.category) for a in apps if sum((b.name, b.category) == (a.name, a.category) for b in apps) > 1}
        return f"{len(apps)} apps; same name and category: {sorted(twins) or 'none'}"

    @check("screenshots, 64 and full color")
    def _():
        return f"{len(pp.screenshot())} and {len(pp.screenshot(True))} bytes"

    @check("doctor finds no failure")
    def _():
        rows = doctor(pp).splitlines()
        assert not [r for r in rows if r.startswith("FAIL")], rows
        return "; ".join(r for r in rows if r.startswith("WARN"))

    @check("logs")
    def _():
        rows = [r for r in read_log(pp).splitlines() if " | " in r]
        for row in rows[:3]:
            read_log(pp, row.split(" | ")[0])
        return f"{len(rows)} with contents"

    @check("recordings")
    def _():
        rows = [r for r in signals.list_recordings(pp).splitlines() if " MHz | " in r]
        if not rows:
            return "none on the card"
        text, png = signals.analyze(signals.load(pp, rows[0].split(" | ")[0]))
        assert png.startswith(b"\x89PNG")
        return f"{len(rows)}; {text.splitlines()[0]}"

    @check("tune 20 times")
    def _():
        pp.open_app("audio")
        for i in range(20):
            pp.tune(88_000_000 + i * 1_000_000)

    def focus_tile(tile):
        ui = pp.read_ui()
        for _ in range(60):
            tiles = [e for e in ui if e.type == "NewButton"]
            at = next(i for i, e in enumerate(tiles) if e.focused)
            to = next((i for i, e in enumerate(tiles) if e.text == tile), None)
            if at == to:
                return
            ui = pp.press(["down" if to is None else "dial_right" if to > at else "dial_left"])
        raise AssertionError(f"no tile called {tile}")

    @check("transmit apps are refused, by name and from the menus")
    def _():
        refused(lambda: pp.open_app("bletx"), "can transmit")
        # Opening the receiver first must not unlock the transmitter with the same title.
        pp.open_app("rtty_rx")
        pp.press(["down"])
        pp.home()
        focus_tile("Transmit")
        pp.press(["select"])
        for tile in ("BLE Tx", "RTTY"):
            focus_tile(tile)
            refused(lambda: pp.press(["select"]), "can transmit")
            assert pp.title(pp.read_ui()) == "Transmit", "the menu was left"

    @check("the switch to HackRF mode is refused")
    def _():
        pp.home()
        focus_tile("HackRF")
        pp.press(["select"])  # Only opens the question.
        assert pp.title(pp.read_ui()) == "HackRF mode"
        try:
            refused(lambda: pp.press(["right"]), "cut the USB connection")
        finally:
            pp.back()
        assert pp._is_home(pp.read_ui()), "back did not leave the question"

    @check("touch off the screen is refused")
    def _():
        refused(lambda: pp.touch(5000, 5), "off the screen")

    @check("upload and download 40 kB")
    def _():
        t0 = time.monotonic()
        pp.write_file(FILE, blob)
        t1 = time.monotonic()
        assert pp.download(FILE) == blob, "the contents differ"
        return f"up {len(blob) / (t1 - t0) / 1000:.0f} kB/s, down {len(blob) / (time.monotonic() - t1) / 1000:.0f} kB/s"

    @check("checksums do not use up memory")
    def _():
        before = pp.core_free()
        for _ in range(10):
            pp._crc(FILE, len(blob))
        after = pp.core_free()
        assert before - after < 1000, f"{before} -> {after} bytes free after 10 checksums"
        return f"{before} -> {after} bytes free"

    @check("recovery from an upload that was cut off")
    def _():
        nonlocal pp
        pp._open_file(FILE)
        pp._write(b"fwb 16384\r")
        pp._read_exact(len("fwb 16384\r\nsend 16384 bytes\r\n"))
        pp._write(b"z" * 1000)
        pp.close()
        pp = PortaPack(port)
        assert "Current time" in pp.shell("rtcget")
        pp.write_file(FILE, blob[:5000])

    @check("the port is released when idle, and opened again")
    def _():
        nonlocal pp
        pp.close()
        pp = PortaPack(port, idle_release=1)
        pp.connect()
        time.sleep(2)
        assert pp._serial is None, "still open"
        assert "Current time" in pp.shell("rtcget")

    @check("free memory while opening apps")
    def _():
        seen = [f"start {pp.core_free()}"]
        for app in ("audio", "pocsag", "adsbrx", "audio"):
            try:
                pp.open_app(app)
            except PortaPackError as e:
                if "core memory is low" not in str(e):
                    raise
                seen.append(f"{app} refused, too little memory")
                continue
            pp.home()
            seen.append(f"{app} {pp.core_free()}")
        return ", ".join(seen)

    @check("clean up")
    def _():
        pp.home()
        pp.delete_file(FILE)
        refused(lambda: pp.file_size(FILE), "failed")

    pp.close()
    print(f"\n{sum(map(bool, results))} of {len(results)} passed")
    sys.exit(not all(results))


if __name__ == "__main__":
    main()
