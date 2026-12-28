"""Command line access to the same driver, for scripts and quick checks."""

import argparse
import os
import sys
from pathlib import Path

from .device import PortaPack, PortaPackError, save_new


def main() -> None:
    p = argparse.ArgumentParser(prog="portapack", description="Control a PortaPack over USB.")
    p.add_argument("--port", default=os.environ.get("PORTAPACK_PORT"))
    p.add_argument("--allow-tx", action="store_true", help="allow apps that transmit")
    p.add_argument("--allow-dangerous", action="store_true", help="allow reboot and other maintenance")
    p.add_argument("--tx-apps", default=os.environ.get("PORTAPACK_TX_APPS"), help="comma-separated ids allowed to transmit")
    p.add_argument("--allow-jammer", action="store_true", help="allow the Jammer app as well as transmit apps")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("apps")
    sub.add_parser("screen", help="read the screen as text")
    sub.add_parser("home")
    sub.add_parser("back")
    sub.add_parser("open").add_argument("app")
    sub.add_parser("press").add_argument("buttons", nargs="+")
    sub.add_parser("tune").add_argument("mhz", type=float)
    s = sub.add_parser("shot", help="save a screenshot")
    s.add_argument("file", type=Path)
    s.add_argument("--full-color", action="store_true")
    sub.add_parser("ls").add_argument("path", nargs="?", default="/")
    g = sub.add_parser("get", help="copy a file from the SD card")
    g.add_argument("path")
    g.add_argument("local", type=Path)
    u = sub.add_parser("put", help="copy a file to the SD card and verify it")
    u.add_argument("local", type=Path)
    u.add_argument("path")
    sub.add_parser("rm", help="delete a file from the SD card").add_argument("path")
    sub.add_parser("reboot", help="restart the PortaPack and wait for it to return")
    sub.add_parser("sh", help="run a raw shell command").add_argument("words", nargs="+")
    a = p.parse_args()

    tx_apps = {x.strip() for x in a.tx_apps.split(",") if x.strip()} if a.tx_apps else None
    dev = PortaPack(a.port, allow_tx=a.allow_tx, allow_dangerous=a.allow_dangerous, allow_tx_apps=tx_apps, allow_jammer=a.allow_jammer)
    try:
        match a.cmd:
            case "status":
                print(dev.status())
            case "apps":
                for app in dev.list_apps():
                    print(f"{app.id:22} {app.name:16} {app.category}")
            case "screen":
                print(*dev.read_ui(), sep="\n")
            case "home":
                print(*dev.home(), sep="\n")
            case "back":
                print(*dev.back(), sep="\n")
            case "open":
                print(*dev.open_app(a.app), sep="\n")
            case "press":
                print(*dev.press(a.buttons), sep="\n")
            case "tune":
                print(dev.tune(round(a.mhz * 1_000_000)))
            case "shot":
                a.file.write_bytes(dev.screenshot(a.full_color))
            case "ls":
                print(*dev.list_dir(a.path), sep="\n")
            case "get":
                if a.local.exists():
                    sys.exit(f"Error: {a.local} already exists.")
                save_new(a.local, dev.download(a.path))
            case "put":
                dev.write_file(a.path, a.local.read_bytes())
                print(f"Wrote {a.path}; checksum matches.")
            case "rm":
                dev.delete_file(a.path)
                print(f"Deleted {a.path}")
            case "reboot":
                print(dev.reboot())
            case "sh":
                print(dev.shell(" ".join(a.words)))
    except (PortaPackError, OSError) as e:
        sys.exit(f"Error: {e}")
    finally:
        dev.close()


if __name__ == "__main__":
    main()
