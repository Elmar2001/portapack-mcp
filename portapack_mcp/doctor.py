"""Finds out why a PortaPack does not work with this server, and says what to do."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime
from importlib import metadata

from serial.tools import list_ports

from .device import HEAVY_APPS, UNMEASURED_APP_CORE, USB_ID, PortaPack, PortaPackError


def doctor(dev: PortaPack) -> str:
    rows: list[str] = []

    def ok(text: str) -> None:
        rows.append(f"OK    {text}")

    def warn(text: str) -> None:
        rows.append(f"WARN  {text}")

    def fail(text: str) -> None:
        rows.append(f"FAIL  {text}")

    ok(f"portapack-mcp {metadata.version('portapack-mcp')}, Python {sys.version.split()[0]}, in {os.path.dirname(__file__)}")
    _settings(dev, ok, warn)

    found = [p.device for p in list_ports.comports() if (p.vid, p.pid) == USB_ID]
    if len(found) > 1 and not dev.port:
        warn(f"{len(found)} PortaPacks are connected: {', '.join(found)}. The first is used; set PORTAPACK_PORT to choose.")
    try:
        start = time.monotonic()
        dev.connect()
        info = dev.shell("info")
        ok(f"Connected to {dev.port or found[0]} in {time.monotonic() - start:.2f}s")
    except PortaPackError as e:
        fail(str(e))
        for port in [dev.port] if dev.port else found:
            if users := _users(port):
                fail(f"{port} is in use by {users}. Close it, or wait two minutes if it is an idle AI session.")
        return "\n".join(rows)

    for what, check in (("Firmware", _firmware), ("Memory", _memory), ("SD card", _card), ("Clock", _clock), ("Screen", _screen)):
        try:
            check(dev, info, ok, warn)
        except PortaPackError as e:
            fail(f"{what}: {e}")
    return "\n".join(rows)


def _settings(dev: PortaPack, ok, warn) -> None:
    if not dev.allow_tx:
        ok("Transmitting is off")
    else:
        only = f" for {', '.join(sorted(dev.allow_tx_apps))}" if dev.allow_tx_apps else ""
        limit = f"stops {dev.tx_timeout:g}s after the last input" if dev.tx_timeout else "has no time limit"
        warn(f"Transmitting is on{only}{', with the Jammer' if dev.allow_jammer else ''}; it {limit}")
    if dev.allow_dangerous:
        warn("Reboot and maintenance commands are allowed")
    raw = os.environ.get("PORTAPACK_TX_SECONDS", "").strip()
    try:
        float(raw or 0)
    except ValueError:
        warn(f"PORTAPACK_TX_SECONDS is not a number: {raw!r}. The default is used.")


def _users(port: str) -> str:
    """The programs that hold the port, if this system can tell."""
    ports = [p for p in (port, port.replace("/dev/cu.", "/dev/tty.")) if os.path.exists(p)]
    try:
        out = subprocess.run(["lsof", "-Fpc", *ports], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    pairs = re.findall(r"^p(\d+)\nc(.+)$", out, re.M)
    return ", ".join(f"{name} (process {pid})" for pid, name in pairs if int(pid) != os.getpid())


def _firmware(dev: PortaPack, info: str, ok, warn) -> None:
    m = re.search(r"Mayhem Version:\s*(\S+)", info)
    ok(f"Mayhem {m[1] if m else '(unknown version)'}" + (", with the workarounds for 3.0.0 and older" if dev.legacy else ""))


def _memory(dev: PortaPack, info: str, ok, warn) -> None:
    free, heavy = dev.core_free(), max(HEAVY_APPS.values())
    if free < UNMEASURED_APP_CORE:
        warn(f"Only {free} bytes of memory are free. Press RESET before opening larger apps.")
    else:
        ok(f"{free} bytes of memory free" + ("" if free >= heavy else f"; {' and '.join(HEAVY_APPS)} need a RESET first"))


def _card(dev: PortaPack, info: str, ok, warn) -> None:
    apps = dev.list_apps(True)
    external = [f for f in dev.list_dir("/APPS") if f.lower().endswith((".ppma", ".ppmp"))]
    if not external:
        warn("No apps in /APPS. Check that the SD card is in, and copy the files of the Mayhem release to it.")
    else:
        ok(f"SD card is readable; {len(apps)} apps")
    if unknown := (dev.allow_tx_apps or set()) - {a.id for a in apps}:
        warn(f"PORTAPACK_TX_APPS names apps that are not installed: {', '.join(sorted(unknown))}")


def _clock(dev: PortaPack, info: str, ok, warn) -> None:
    said = dev.shell("rtcget")
    m = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", said)
    try:
        off = abs((datetime.now() - datetime.strptime(m[0], "%Y-%m-%d %H:%M:%S")).total_seconds()) if m else None
    except ValueError:
        off = None
    if off is None:
        warn(f"Could not read the clock: {said!r}")
    elif off > 300:
        warn(f"The clock says {m[0]}, so the times in logs are wrong. Set it in Settings > Date/Time.")
    else:
        ok("Clock is right")


def _screen(dev: PortaPack, info: str, ok, warn) -> None:
    start = time.monotonic()
    ui = dev.read_ui()
    ok(f"Screen read in {(time.monotonic() - start) * 1000:.0f} ms: {dev.title(ui) or 'home or a full-screen app'}")
