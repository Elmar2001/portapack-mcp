"""What an AI client may do on the device.

Receiving is always allowed. Transmitting and risky maintenance commands are off
until the owner turns them on. Lists come from the firmware source, checked against 3.0.0.

This is a guard rail, not a guarantee: it recognises transmit screens by their
title. When nothing may go out over the air, use a dummy load.
"""

import re

# Ids of the apps built into the firmware, used to split applist output.
INTERNAL_APPS = {
    "recon", "capture", "replay", "lookingglass", "audio", "adsbrx", "aprsrx", "aisrx", "odidrx",
    "analogtv", "protoview", "blerx", "pocsag", "radiosonde", "search", "subghzd", "weather",
    "bletx", "ooktx", "rdstx", "touchtune", "flippertx", "microphone", "filemanager", "freqman",
    "iqtrim", "notepad",
}

# These can transmit but applist does not label them TX or TRX.
# wav_view is the id some builds / the guide use; view_wav is the id 3.0.0 reports.
TX_OUTSIDE_TX_MENU = {"replay", "remote", "battleship", "shoppingcart_lock", "view_wav", "wav_view"}
# Apps that cut the USB connection or erase data, even though they are not TX apps.
BLOCKED_APPS = {
    "sd_wipe": "erases the SD card; use it by hand on the device if you mean to",
    "hard_reset": "erases data and settings; use it by hand on the device if you mean to",
    "sdusb": "takes over the USB port and ends the connection to this server; use it by hand on the device",
    # Opened from the Receive menu on Mayhem 3.0.0, Fox hunt halted the M0 with
    # "Guru Meditation ... out of memory" and the shell stopped answering.
    "foxhunt_rx": "crashed the tested Mayhem 3.0.0 device (M0 out of memory); do not open it until the firmware bug is fixed",
}

# Refused even with transmit on: their only purpose is to disrupt other people's
# devices, and running a jammer is illegal in most countries.
NEVER = {"jammer", "blespam"}

TX_TITLES = {
    "2-Tone TX", "ADS-B TX", "ANT+ TX", "APRS TX", "Adult Toys", "BHT TX", "BLE Comm", "BLE TX",
    "BLESpam", "Battleship", "Bug.K", "BurgerPgrTX", "CVS Spam", "Cart Lock", "Chat Config",
    "EPIRB TX", "Edit Button", "FLEX Params", "FLEX TX", "File Share", "FlipperTx", "GPS L1 TX", "GPS Sim TX",
    "Hopper", "Jammer TX", "KISS TNC", "KeeLoqTX", "Key fob TX", "LGE tool TX", "MDC-1200 TX",
    "Microphone", "Morse TX", "OOK TX", "OOKBrute", "OOKEditor", "P25 TX", "POCSAG TX", "RDS TX", "RTTY",
    "Recon setup", "Remote", "Replay", "SAME TX", "SSTV TX", "Security+", "Signal gen",
    "Soundbrd TX", "Spec.Painter", "SubGhz Chat", "TEDI/LCR TX", "TPMS TX", "TV TX", "TouchTunes",
    "VOR TX", "WAV viewer", "Wi-Fi TX",
}
# A receiver and a transmitter share this title.
SHARED_TITLES = {"RTTY": "rtty_rx"}
# Receive screens whose title is also the start of a transmit title.
RX_TITLES = {"Morse", "Recon"}

TX_COMMANDS = {"sendpocsag", "sendflex"}
DANGEROUS_COMMANDS = {
    "flash": "rewrites the firmware",
    "dfu": "reboots into the bootloader",
    "cpld_write": "rewrites the CPLD",
    "cpld_info": "can reboot the device",
    "cpld_read": "can reboot the device",
    "write_memory": "changes raw memory",
    "read_memory": "can crash the device on a bad address",
    "pmemreset": "erases the device settings",
    "settingsreset": "erases all app settings",
    "hackrf": "leaves Mayhem until the reset button is pressed",
    "sd_over_usb": "takes the serial connection away",
    "reboot": "restarts the device",
    "exit": "ends the shell",
    "mkdir": "creates folders on the SD card",
}

ENABLE_TX = "Transmitting is turned off. The owner can turn it on by setting PORTAPACK_ALLOW_TX=1 for this server."


def check_app(app_id: str, category: str, allow_tx: bool, allow_jammer: bool = False) -> str | None:
    if app_id in NEVER and not (app_id == "jammer" and allow_jammer):
        return f"'{app_id}' is blocked: it only disrupts other people's devices."
    if (category in ("TX", "TRX") or app_id in TX_OUTSIDE_TX_MENU) and not allow_tx:
        return f"'{app_id}' can transmit. {ENABLE_TX}"
    if app_id in BLOCKED_APPS:
        return f"'{app_id}' {BLOCKED_APPS[app_id]}."
    return None


def is_tx_screen(title: str | None, last_app: str | None) -> bool:
    """Whether a screen can transmit, going by its title."""
    if not title or title in RX_TITLES or SHARED_TITLES.get(title) == (last_app or ""):
        return False
    # The status bar cuts long titles to make room for icons.
    cut = len(title) >= 5 and any(t.startswith(title) for t in TX_TITLES)
    return title in TX_TITLES or cut or bool(re.search(r"TX\b", title, re.I))


def check_screen(
    title: str | None,
    last_app: str | None,
    allow_tx: bool,
    allow_tx_apps: set[str] | None = None,
    allow_jammer: bool = False,
) -> str | None:
    if not title:
        return None
    if title.startswith("BLESpam") or (title.startswith("Jammer") and not allow_jammer):
        return f"'{title}' is blocked. Use back or home."
    if title in ("Wipe SD Card", "Hard Reset", "Flash Utility", "SD over USB", "HackRF mode"):
        return f"'{title}' can erase data or cut the USB connection. Use it by hand on the device, or use back or home."
    looks_tx = is_tx_screen(title, last_app)
    if not allow_tx:
        if looks_tx:
            return f"'{title}' can transmit, so input is blocked here; back and home still work. {ENABLE_TX}"
        return None
    if looks_tx and allow_tx_apps is not None:
        if (last_app or "").lower() not in allow_tx_apps:
            allowed = ", ".join(sorted(allow_tx_apps)) or "none"
            return (
                f"'{title}' can transmit, but it is not known to be one of the apps in PORTAPACK_TX_APPS "
                f"({allowed}). If it is, open it again with open_app. Otherwise use back or home."
            )
    return None


def check_command(line: str, allow_tx: bool, allow_dangerous: bool) -> str | None:
    name = (line.split() or [""])[0]
    if name in TX_COMMANDS:
        # These wait for raw bytes after the command, which shell() does not send.
        return f"'{name}' is not available as a raw command. Use the app on screen instead."
    if name in ("fread", "frb", "fwrite", "fwb", "fopen", "fclose", "fseek", "ftruncate", "notif"):
        return f"'{name}' needs several steps. Use the file tools instead."
    if name == "unlink":
        return "Use the delete_file tool to delete files."
    if name == "asyncmsg" and "enable" in line.split()[1:]:
        return "'asyncmsg enable' sends unsolicited messages that break command replies; leave it off."
    if name in DANGEROUS_COMMANDS and not allow_dangerous:
        return (
            f"'{name}' {DANGEROUS_COMMANDS[name]}. "
            "The owner can allow it by setting PORTAPACK_ALLOW_DANGEROUS=1 for this server."
        )
    return None
