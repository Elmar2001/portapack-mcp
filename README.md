# portapack-mcp

Lets any MCP-capable AI client (Claude Code / Claude Desktop, Codex, OpenCode, Cursor, Cline,
Continue and other stdio MCP hosts) drive a PortaPack running
[Mayhem](https://github.com/portapack-mayhem/mayhem-firmware) over its USB cable: start apps, read
the screen, press buttons, tune, take screenshots and copy files from the SD card. No firmware
change is needed.

**Status:** checked against the shell code of Mayhem 3.0.0 and of the 25 December 2026 nightly,
compiled and run on a computer, and tried on a HackRF One with Mayhem 3.0.0 (23 December 2026
build). Status, screenshots, app menus, tuning, reading logs and verified file upload/download
all worked over USB. Opening the **Fox hunt** app (`foxhunt_rx`) from the Receive menu froze the
tested device: the shell stopped answering until the device was reset. **EPIRB RX** (`epirb_rx`)
and **Meteor LRPT RX** (`lrpt_rx`) do the same when another app has already used part of the
small M0 core pool: they work straight after a reboot but need about 25 KB free. The server now
checks M0 core memory before opening an app, and refuses clearly instead of
freezing. Older firmware may lack some commands.

**On 3.0.0**, the server works around three faults that later nightlies fixed. It sends USB data in
64 byte pieces, because larger writes from a Mac hang the device. It opens apps from the menus,
because the `appstart` command can crash large apps. It checks downloads and repeats damaged ones.

**M0 core memory:** `sysinfo` calls the free part of Mayhem's core allocator `M0 heap`. On 3.0.0
it starts at about 28 KB, and what is taken is not returned until a reboot. Opening the Receive
menu once takes 15.6 KB of it. What remains, about 12 KB, is enough for small apps (Audio, RTTY,
ERT, TPMS, Weather and ACARS took nothing more at first, though Weather took 1.1 KB later), but Scanner takes 5.3 KB and POCSAG
6.6 KB in one piece. An app that does not get its piece stops the device with `Guru Meditation ...
out of memory`. The server therefore checks the memory with the menu open, just before it opens an
app: 5,000 to 7,000 bytes for the apps that were measured, 8,000 for all others, and a fresh boot
for `epirb_rx` and `lrpt_rx`. `status` includes a warning. Press RESET to get the memory
back, and open POCSAG and other large apps first. The USB reboot (`reboot_device`) is not a
reliable substitute: in a test on a HackRF One R9 it froze the device until RESET was pressed.

## Set up on a Mac (or Linux)

1. Install [uv](https://docs.astral.sh/uv/) on macOS with `brew install uv` (on Linux use your
   package manager or the official `uv` installer).
2. Plug the PortaPack in with a data cable, switched on and in normal Mayhem mode, not HackRF
   mode. Close Mayhem Hub or anything else using the serial port.
3. Clone and check the connection:

   ```
   git clone https://github.com/Elmar2001/portapack-mcp.git
   cd portapack-mcp
   uv run portapack status
   uv run portapack shot screen.png
   ```

4. Register the MCP server with your client. Use the full path that `which uv` prints when a
   client does not inherit your shell `PATH` (common on macOS with Claude Desktop).

### Claude Code

```
claude mcp add --scope user portapack -- uv run --directory "$PWD" portapack-mcp
```

### Claude Desktop, Cursor, Cline and other `mcpServers` clients

Add this under `mcpServers` in the client's JSON config:

```json
"portapack": {
  "command": "/opt/homebrew/bin/uv",
  "args": ["run", "--directory", "/full/path/to/portapack-mcp", "portapack-mcp"]
}
```

### Codex CLI

```
codex mcp add portapack -- uv run --directory "$PWD" portapack-mcp
```

Or in `~/.codex/config.toml`:

```toml
[mcp_servers.portapack]
command = "uv"
args = ["run", "--directory", "/full/path/to/portapack-mcp", "portapack-mcp"]
```

Add environment variables (for example `--env PORTAPACK_ALLOW_TX=1` on the command line) to an
optional `[mcp_servers.portapack.env]` table:

```toml
[mcp_servers.portapack.env]
PORTAPACK_ALLOW_TX = "0"
```

### OpenCode

```
opencode mcp add --global portapack -- uv run --directory "$PWD" portapack-mcp
```

Or in `opencode.json` (OpenCode v2 uses `mcp.servers`; older versions use `mcp` directly — the
command above writes the right shape for your version):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "portapack": {
        "type": "local",
        "command": ["uv", "run", "--directory", "/full/path/to/portapack-mcp", "portapack-mcp"],
        "environment": { "PORTAPACK_ALLOW_TX": "0" }
      }
    }
  }
}
```

### Any other MCP host

The server is a standard stdio MCP server. Run it with any of these equivalent commands:

```
uv run --directory /full/path/to/portapack-mcp portapack-mcp
/full/path/to/portapack-mcp/.venv/bin/portapack-mcp
uv run --directory /full/path/to/portapack-mcp python -m portapack_mcp
```

Then ask, for example, "Open the ADS-B app on my PortaPack and tell me what planes you see."

## Logs, recordings and problems

| Tool | Command | What it does |
| --- | --- | --- |
| `read_log` | `portapack log [name]` | Shows what the apps wrote to `/LOGS` as a short list: one row per aircraft (ADSB) or ship (AIS), one row per message for the others. Without a name it lists the logs. Turn on Log in the app first |
| `analyze_recording` | `portapack analyze [path]` | Finds the signals in a recording of the Capture app: frequency, width, strength, bursts and a waterfall picture. It can save one channel as a WAV file (narrow FM, AM or wide FM) |
| `doctor` | `portapack doctor` | Checks the connection, firmware, memory, SD card, clock and settings, and names the program that holds the port |

USB carries about 270 kB per second, and a recording 500 kHz wide has 2 MB per second. For a long
recording `analyze_recording` therefore reads 128 short pieces spread over all of it, in about 2 seconds.
Give `start` and `seconds` to read a part in full, which also finds short bursts. For more than
about 12 MB, `download` the file and its `.TXT` and give the local path.

The log rows for POCSAG, APRS and the others are what the app wrote. ERT and TPMS log mostly raw
data, so their screens say more than their logs.

## Universal skill (Claude, Codex, OpenCode and other Agent Skills hosts)

A portable operator skill is included at `skills/portapack-sdr/SKILL.md` (same Agent Skills format
used by Claude Code, Codex and OpenCode). `.claude/skills/portapack-sdr` is a symlink to it so
Claude Code finds it inside this repository. Copy the skill into the folder your host reads:

```
mkdir -p ~/.claude/skills ~/.codex/skills ~/.config/opencode/skills
cp -r skills/portapack-sdr ~/.claude/skills/
cp -r skills/portapack-sdr ~/.codex/skills/
cp -r skills/portapack-sdr ~/.config/opencode/skills/
```

For hosts that read repository instructions, `AGENTS.md` at the root carries the short version
and points to the skill. The skill covers the receive-first workflow, transmit and dark-app rules,
the M0 core-memory limit, preset/file handling and frozen-device recovery. The MCP server exposes
the tools; the skill teaches the model when and how to use them.

## Settings

Environment variables. Pass them with `-e NAME=value` for `claude mcp add`, `--env NAME=value`
for `codex mcp add` and `opencode mcp add`, or in the `env` / `environment` block of your client's
JSON or TOML config.

| Name | Default | Effect |
| --- | --- | --- |
| `PORTAPACK_ALLOW_TX` | off | Allows apps that transmit (Jammer additionally needs `PORTAPACK_ALLOW_JAMMER=1`; BLESpam stays refused) |
| `PORTAPACK_ALLOW_JAMMER` | off | With `PORTAPACK_ALLOW_TX=1`, allows the Jammer app too (BLESpam stays refused) |
| `PORTAPACK_TX_APPS` | all TX apps | With transmit on, comma-separated ids that may transmit, for example `bletx,adsbtx`. Other TX apps are refused and their screens are input-guarded |
| `PORTAPACK_TX_SECONDS` | 60 | A transmit screen closes this many seconds after the last input on it, which stops the transmitter. `0` turns the limit off |
| `PORTAPACK_ALLOW_DANGEROUS` | off | Allows raw commands that flash, reset or write memory, and the `reboot_device` tool / `portapack reboot` |
| `PORTAPACK_PORT` | found by USB id | Serial port, for example `/dev/cu.usbmodem1101` |

With transmit off, apps that can transmit do not open, neither by name nor by pressing select on
their menu tile, and button presses are refused on their screens. This works by recognising app names and screen titles, so treat it as a guard rail and
not a guarantee. Recon can retransmit if you turned on its repeater mode yourself. Jammer additionally needs `PORTAPACK_ALLOW_JAMMER=1`; BLESpam stays blocked either way. Raw `setfreq` goes through the same screen guard and 32-bit
range check as `tune`, and `asyncmsg enable` is always refused because it breaks command replies.

## Known limits

- Tables of decoded signals, waterfalls, file lists and pop-ups have no text form in the
  firmware. The model reads those from screenshots.
- `tune` stops at 2147 MHz because the firmware parses the number as 32 bits. Higher
  frequencies have to be set on screen.
- Some apps ignore `tune`; the tool reports that when it happens.
- The transmit time limit works while the server runs, and the server also leaves the transmit
  screen when its client disconnects. It cannot stop a transmission if it is killed outright, if
  the USB cable is unplugged, or from the `portapack` command line tool. Check the device.
- SubGhz Chat announces itself over the air shortly after it opens, without a button press.
- Only one program can use the port at a time. Each AI session runs its own server, which lets
  the port go after two minutes without use. It then no longer knows which app is open, so a
  transmit app on the `PORTAPACK_TX_APPS` list has to be opened again with `open_app`.
- `type_text` sends keyboard events; a space or newline acts as "select" on whatever button
  currently has focus. Check `read_screen` first, and expect this on screens with no focused text field.
- `open_app` refuses **Fox hunt** (`foxhunt_rx`): on the tested Mayhem 3.0.0 device it halted the
  M0 with "Guru Meditation ... out of memory" and the shell stopped answering until a reset.
  `epirb_rx` and `lrpt_rx` are not blocked, but need a fresh boot (about 26,000 bytes of M0 core
  free); the memory check refuses them otherwise. If the screen shows **Guru Meditation** or a
  stack dump, press **LEFT** to leave the stack dump, then press the device's **RESET** button / power-cycle it (unplug USB and the
  battery, wait a few seconds, plug back in). Do not hold DFU while powering on unless you mean
  to reflash. The server reconnects on its next command.

## Development

`uv run pytest` runs the tests against the simulated device.

`uv run python tests/hardware_check.py` checks a real one. It only receives, and it writes and
deletes one file, `/MCPCHECK.BIN`. Close other programs that use the port first.
