# portapack-mcp

Lets Claude drive a PortaPack running [Mayhem](https://github.com/portapack-mayhem/mayhem-firmware)
over its USB cable: start apps, read the screen, press buttons, tune, take screenshots and
copy files from the SD card. No firmware change is needed.

**Status:** checked against the shell code of Mayhem 3.0.0 and of the 25 December 2026 nightly,
compiled and run on a computer, and tried on a HackRF One with Mayhem 3.0.0 (23 December 2026
build). Status, screenshots, app menus, tuning, reading logs and verified file upload/download
all worked over USB. Opening the **Fox hunt** app (`foxhunt_rx`) from the Receive menu froze the
tested device: the shell stopped answering until the device was reset. **EPIRB RX** (`epirb_rx`)
and **Meteor LRPT RX** (`lrpt_rx`) do the same when another app has already used part of the
small M0 core pool: they work straight after a reboot but need about 25 KB free. The server now
checks M0 core memory before opening an app, refuses clearly instead of freezing, and can reboot
the device over USB when `PORTAPACK_ALLOW_DANGEROUS=1`. Older firmware may lack some commands.

**On 3.0.0**, the server works around three faults that later nightlies fixed. It sends USB data in
64 byte pieces, because larger writes from a Mac hang the device. It opens apps from the menus,
because the `appstart` command can crash large apps. It checks downloads and repeats damaged ones.

**M0 core memory:** `sysinfo` calls the free part of Mayhem's non-shrinking core allocator
`M0 heap`. It starts at about 30 KB on a fresh boot and is never returned after use. Cycling
through different apps raises the high-water mark; opening the same app again reuses its freed
blocks. Once it is low, a heavy app cannot get a large enough contiguous block and the device
stops with `Guru Meditation ... out of memory`. The server refuses to open an app when core
memory is too low (and requires about 26 KB for `epirb_rx` and `lrpt_rx`), includes a warning in
`status`, and provides `reboot_device` for recovery when dangerous commands are enabled.

## Set up on a Mac

1. Install [uv](https://docs.astral.sh/uv/): `brew install uv`
2. Plug the PortaPack in with a data cable, switched on and in normal mode, not HackRF mode.
   Close Mayhem Hub, because only one program can use the port.
3. Check the connection from this folder:

   ```
   uv run portapack status
   uv run portapack shot screen.png
   ```

4. Add it to Claude Code:

   ```
   claude mcp add --scope user portapack -- uv run --directory "$PWD" portapack-mcp
   ```

   For the Claude desktop app, add this under `mcpServers` in `claude_desktop_config.json`.
   Use the full path that `which uv` prints:

   ```json
   "portapack": {
     "command": "/opt/homebrew/bin/uv",
     "args": ["run", "--directory", "/full/path/to/portapack-mcp", "portapack-mcp"]
   }
   ```

Then ask, for example, "Open the ADS-B app on my PortaPack and tell me what planes you see."

## Claude skill

A skill for operating the device safely is included at `.claude/skills/portapack-sdr/SKILL.md`.
Claude Code finds it automatically when working in this repository. To use it in every project,
copy it into your personal skills folder:

```
cp -r .claude/skills/portapack-sdr ~/.claude/skills/
```

It covers the receive-first workflow, transmit and dark-app rules, the M0 core-memory limit,
preset/file handling and frozen-device recovery. The MCP server exposes the tools; the skill
teaches the model when and how to use them.

## Settings

Environment variables, passed with `claude mcp add -e NAME=value`:

| Name | Default | Effect |
| --- | --- | --- |
| `PORTAPACK_ALLOW_TX` | off | Allows apps that transmit (Jammer and BLESpam stay refused) |
| `PORTAPACK_TX_APPS` | all TX apps | With transmit on, comma-separated ids that may transmit, for example `bletx,adsbtx`. Other TX apps are refused and their screens are input-guarded |
| `PORTAPACK_ALLOW_DANGEROUS` | off | Allows raw commands that flash, reset or write memory, and the `reboot_device` tool / `portapack reboot` |
| `PORTAPACK_PORT` | found by USB id | Serial port, for example `/dev/cu.usbmodem1101` |

With transmit off, apps that can transmit do not open, and button presses are refused on their
screens. This works by recognising app names and screen titles, so treat it as a guard rail and
not a guarantee. Recon can retransmit if you turned on its repeater mode yourself. The Jammer and
BLESpam apps stay blocked either way. Raw `setfreq` goes through the same screen guard and 32-bit
range check as `tune`, and `asyncmsg enable` is always refused because it breaks command replies.

## Known limits

- Tables of decoded signals, waterfalls, file lists and pop-ups have no text form in the
  firmware. Claude reads those from screenshots.
- `tune` stops at 2147 MHz because the firmware parses the number as 32 bits. Higher
  frequencies have to be set on screen.
- Some apps ignore `tune`; the tool reports that when it happens.
- `type_text` sends keyboard events; a space or newline acts as "select" on whatever button
  currently has focus. Check `read_screen` first, and expect this on screens with no focused text field.
- `open_app` refuses **Fox hunt** (`foxhunt_rx`): on the tested Mayhem 3.0.0 device it halted the
  M0 with "Guru Meditation ... out of memory" and the shell stopped answering until a reset.
  `epirb_rx` and `lrpt_rx` are not blocked, but need a fresh boot (about 26,000 bytes of M0 core
  free); the memory check refuses them otherwise. If the screen shows **Guru Meditation** or a
  stack dump, press **LEFT** to leave the stack dump, then use `reboot_device` (with dangerous
  commands enabled) or press the device's **RESET** button / power-cycle it (unplug USB and the
  battery, wait a few seconds, plug back in). Do not hold DFU while powering on unless you mean
  to reflash. The server reconnects on its next command.

## Development

`uv run pytest` runs the tests against the simulated device.
