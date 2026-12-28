"""Turns the logs that Mayhem apps write in /LOGS into short lists."""

from __future__ import annotations

import re

STAMP = re.compile(r"(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)(?: |$)")
FIELD = re.compile(r"(\w+):(\S+)")


def entries(text: str) -> list[tuple[str, str]]:
    """(time, message) of each entry. Lines without a time belong to the entry above them."""
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        if m := STAMP.match(line):
            out.append(("{}-{}-{} {}:{}:{}".format(*m.groups()), line[m.end() :].strip()))
        elif out and line.strip():
            when, said = out[-1]
            out[-1] = (when, f"{said} / {line.strip()}" if said else line.strip())
        elif line.strip():
            out.append(("", line.strip()))
    return out


def summarize(name: str, text: str, limit: int = 50, contains: str = "") -> str:
    """The newest `limit` rows of a log, with one row per aircraft or ship where that is possible."""
    found = [e for e in entries(text) if contains.lower() in e[1].lower()]
    if not found:
        return f"No entries{f' with {contains!r}' if contains else ''}."
    base = name.rsplit("/", 1)[-1].upper()
    if base.startswith("ADSB"):
        kind, rows = "aircraft", _aircraft(found)
    elif base.startswith("AIS"):
        kind, rows = "ships and stations", _ships(found)
    else:
        kind, rows = "messages", _messages(found)
    more = f", the newest {limit} shown" if len(rows) > limit else ""
    head = f"{len(found)} entries, {found[0][0] or '?'} to {found[-1][0] or '?'}; {len(rows)} {kind}{more}:"
    return "\n".join([head, *rows[-limit:]])


def _messages(found: list[tuple[str, str]]) -> list[str]:
    """Repeats become one row, at the place of the last one."""
    seen: dict[str, tuple[str, int]] = {}
    raw = 0
    for when, said in found:
        if said.startswith("Raw: F:"):  # POCSAG code words; the decoded text has its own entry.
            raw += 1
            continue
        _, n = seen.pop(said, ("", 0))
        seen[said] = (when, n + 1)
    rows = [f"{when} | {said}{f' (x{n})' if n > 1 else ''}" for said, (when, n) in seen.items()]
    return ([f"({raw} entries with raw code words left out)"] if raw else []) + rows


def _merge(found: list[tuple[str, dict[str, str]]]) -> list[str]:
    """One row per "id": the newest value of each field."""
    seen: dict[str, dict] = {}
    for when, fields in found:
        who = fields.pop("id")
        old = seen.pop(who, {"first": when, "count": 0, "fields": {}})
        seen[who] = {"first": old["first"], "last": when, "count": old["count"] + 1, "fields": old["fields"] | fields}
    first = ("callsign", "name")
    return [
        f"{who} | {' | '.join(f'{k} {v}' for k, v in sorted(s['fields'].items(), key=lambda f: f[0] not in first)) or 'no details'} | "
        f"{s['count']} received, {s['first']} to {s['last'][11:] if s['last'][:10] == s['first'][:10] else s['last']}"
        for who, s in seen.items()
    ]


def _aircraft(found: list[tuple[str, str]]) -> list[str]:
    # Example: 8DA77B6F... ICAO:A77B6F Squawk:2534 UPS224   Alt:32000 Lat:52.36 Lon:4.68
    names = {"Alt": "alt ft", "Hdg": "heading", "Vrate": "climb ft/min", "Spd": "speed kt", "Squawk": "squawk", "Lat": "lat", "Lon": "lon"}
    rows = []
    for when, said in found:
        _, _, said = said.partition(" ")  # the raw message
        fields = dict(FIELD.findall(said))
        if "ICAO" not in fields:
            continue
        row = {"id": fields.pop("ICAO")}
        if callsign := FIELD.sub("", said).strip():
            row["callsign"] = callsign
        rows.append((when, row | {names.get(k, k): v for k, v in fields.items() if k != "Type"}))
    return _merge(rows)


def _ships(found: list[tuple[str, str]]) -> list[str]:
    rows = []
    for when, said in found:
        try:
            if ship := decode_ais(said):
                rows.append((when, ship))
        except ValueError:
            continue  # damaged or cut off
    return _merge(rows)


def decode_ais(message: str) -> dict[str, str] | None:
    """The main fields of an AIS message in hex, as defined by ITU-R M.1371."""
    size = len(message) * 4
    value = int(message, 16)

    def bits(start: int, length: int, signed: bool = False) -> int:
        if start + length > size:
            raise ValueError("message too short")
        v = value >> (size - start - length) & ((1 << length) - 1)
        return v - (1 << length) if signed and v >> (length - 1) else v

    def text(start: int, chars: int) -> str:
        return "".join(chr((bits(start + 6 * i, 6) ^ 32) + 32) for i in range(chars)).split("@")[0].strip()

    kind, out = bits(0, 6), {"id": f"{bits(8, 30):09d}"}

    def position(lon: int, lat: int) -> None:
        x, y = bits(lon, 28, True) / 600_000, bits(lat, 27, True) / 600_000
        if abs(x) <= 180 and abs(y) <= 90:  # 181 and 91 mean "not available"
            out.update(lat=f"{y:.5f}", lon=f"{x:.5f}")

    def motion(speed: int, course: int) -> None:
        if bits(speed, 10) != 1023:
            out["speed kt"] = f"{bits(speed, 10) / 10:g}"
        if bits(course, 12) < 3600:
            out["course"] = f"{bits(course, 12) / 10:g}"

    if kind in (1, 2, 3):
        position(61, 89)
        motion(50, 116)
    elif kind == 18:
        position(57, 85)
        motion(46, 112)
    elif kind == 4:
        out["type"] = "base station"
        position(79, 107)
    elif kind == 5:
        out.update(name=text(112, 20), callsign=text(70, 7), destination=text(302, 20))
    elif kind == 21:
        out.update(type="navigation aid", name=text(43, 20))
        position(164, 192)
    elif kind == 24:
        out.update({"name": text(40, 20)} if bits(38, 2) == 0 else {"callsign": text(90, 7)})
    else:
        return None
    return {k: v for k, v in out.items() if v}


FOLDER = "/LOGS"
MOST_BYTES = 400_000  # the end of a log; about 1.5 seconds


def read_log(dev, name: str = "", limit: int = 50, contains: str = "") -> str:
    """Without a name: which logs there are."""
    files = [f for f in dev.list_dir(FOLDER) if f.upper().endswith((".TXT", ".CSV"))]
    if not name:
        sizes = [(f, dev.file_size(f"{FOLDER}/{f}")) for f in files]
        empty = sum(not size for _, size in sizes)
        rows = [f"{f} | {size} bytes" for f, size in sizes if size]
        return "\n".join(rows + ([f"({empty} empty logs left out)"] if empty else [])) or f"No logs in {FOLDER}."
    path = name
    if "/" not in name:
        match = [f for f in files if name.upper() in (f.upper(), f.rsplit(".", 1)[0].upper())]
        path = f"{FOLDER}/{match[0] if match else name}"
    size = dev.file_size(path)
    text = dev.read_file(path, -MOST_BYTES).decode("utf-8", "replace")
    if size > MOST_BYTES:
        text = text.partition("\n")[2]  # The first line is cut off.
    note = f"(only the last {MOST_BYTES // 1000} kB of {size // 1000} kB)\n" if size > MOST_BYTES else ""
    return note + summarize(path, text, max(1, min(limit, 500)), contains)
