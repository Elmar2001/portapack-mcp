import io
import os

import anyio
import pytest
from fake_device import FakeDevice

from portapack_mcp import PortaPack, PortaPackError, policy
from mcp import Client
from PIL import Image

from portapack_mcp import PortaPack, PortaPackError
from portapack_mcp.device import crc32_mayhem


@pytest.fixture(params=["3.0.0", "nightly"])
def fake(request):
    return FakeDevice(legacy=request.param == "3.0.0")


@pytest.fixture
def pp(fake):
    dev = PortaPack(fake.port)
    yield dev
    dev.close()


def test_crc_check_value():
    assert crc32_mayhem(b"123456789") == 0xFC891918  # published CRC-32/BZIP2 check value


def test_applist_with_missing_line_breaks(pp):
    apps = {a.id: (a.name, a.category) for a in pp.list_apps()}
    assert len(apps) == 17
    assert apps["recon"] == ("Recon", "OTHER")
    assert apps["lookingglass"] == ("Looking Glass", "OTHER")
    assert apps["audio"] == ("Audio", "RX")
    assert apps["tetris"] == ("Tetris", "OTHER")
    assert apps["rtty_rx"] == ("RTTY", "RX")


def test_open_app_and_read_ui(pp, fake):
    ui = pp.open_app("ads-b")
    assert fake.app == "adsbrx"
    assert pp.title(ui) == "ADS-B RX"
    assert [e.focused for e in ui[:2]] == [False, True]
    assert "line one\nline two" in ui[3].text


def test_writes_never_join_into_more_than_a_packet(pp, fake):
    """On 3.0.0 a USB write over 64 bytes hangs the device, and macOS joins waiting writes."""
    pp.connect()
    waiting, biggest = 0, 0
    write, flush = pp._serial.write, pp._serial.flush

    def spy_write(data):
        nonlocal waiting, biggest
        waiting += len(data)
        biggest = max(biggest, waiting)
        return write(data)

    def spy_flush():
        nonlocal waiting
        waiting = 0
        flush()

    pp._serial.write, pp._serial.flush = spy_write, spy_flush
    pp.write_file("/x.bin", bytes(5000))
    assert biggest == (64 if fake.legacy else 512)


def test_apps_open_from_the_menus_on_3_0_0(pp, fake):
    for app in ("adsbrx", "scanner", "tetris", "recon", "notepad"):
        pp.open_app(app)
        assert fake.app == app
    assert any(c.startswith("appstart ") for c in fake.log) != fake.legacy


def test_back_at_home_stays_home(pp, fake):
    pp.home()
    pp.back()
    assert fake.app is None


def test_damaged_transfers_are_repeated(pp, fake):
    fake.damage = 1
    assert pp.download("/LOGS/ADSB.TXT") == fake.files["/LOGS/ADSB.TXT"]
    fake.damage = 1
    assert pp.screenshot()
    fake.damage = 99
    with pytest.raises(PortaPackError, match="damaged"):
        pp.download("/LOGS/ADSB.TXT")


def test_unknown_app_suggests(pp):
    with pytest.raises(PortaPackError, match="pocsag"):
        pp.open_app("pocs")


@pytest.mark.parametrize("full", [False, True])
def test_screenshot(pp, full):
    img = Image.open(io.BytesIO(pp.screenshot(full)))
    assert img.size == (480, 640)
    assert img.getpixel((10, 10)) == (255, 0, 0)
    assert img.getpixel((470, 630)) == (0, 0, 255)


def test_typing_splits_long_text(pp, fake):
    pp.open_app("notepad")
    text = "The quick brown fox jumps over the lazy dog, twice in a row."
    pp.type_text(text)
    assert fake.typed == text


def test_typing_checks_the_screen_for_each_chunk(pp, fake, monkeypatch):
    pp.open_app("notepad")
    real = pp._guard_input
    calls = 0

    def guard():
        nonlocal calls
        calls += 1
        real()

    monkeypatch.setattr(pp, "_guard_input", guard)
    pp.type_text("x" * 60)  # 27 bytes per keyboard command, so three chunks
    assert calls == 3


def test_typing_refuses_non_latin1(pp):
    pp.open_app("notepad")
    with pytest.raises(PortaPackError, match="Latin-1"):
        pp.type_text("hi \U0001f642")


def test_tune(pp):
    pp.open_app("audio")
    assert "98500000" in pp.tune(98_500_000)
    with pytest.raises(PortaPackError, match="32-bit"):
        pp.tune(2_400_000_000)
    pp.open_app("scanner")
    with pytest.raises(PortaPackError, match="ignored"):
        pp.tune(98_000_000)


def test_files(pp, fake):
    assert pp.read_file("/LOGS/ADSB.TXT") == fake.files["/LOGS/ADSB.TXT"]
    assert pp.read_file("/LOGS/ADSB.TXT", -8) == b"BAW123\r\n"
    blob = os.urandom(40_000) + b"ch> \r\nok\r\n"  # contains the prompt
    pp.write_file("/my dir/a.bin", blob)
    assert fake.files["/my dir/a.bin"] == blob
    assert pp.read_file("/my dir/a.bin") == blob
    assert pp.list_dir("/my dir") == ["a.bin"]
    pp.write_file("/my dir/a.bin", b"short")
    assert fake.files["/my dir/a.bin"] == b"short"


def test_write_file_reports_unreadable_checksum(pp, monkeypatch):
    monkeypatch.setattr(pp, "_crc", lambda path, size: None)
    with pytest.raises(PortaPackError, match="could not be read"):
        pp.write_file("/x.bin", b"abc")


def test_reading_a_missing_file_does_not_create_it(pp, fake):
    with pytest.raises(PortaPackError):
        pp.read_file("/LOGS/NOPE.TXT")
    assert "/LOGS/NOPE.TXT" not in fake.files


def test_long_line_is_refused(pp):
    with pytest.raises(PortaPackError, match="limit is 63"):
        pp.list_dir("/" + "a" * 70)


def test_freeze_is_reported(pp, monkeypatch):
    pp.connect()
    real = pp._read_until_prompt
    monkeypatch.setattr(pp, "_read_until_prompt", lambda t: real(0.3))
    with pytest.raises(PortaPackError, match="did not answer"):
        pp.shell("freeze")


@pytest.mark.parametrize("app", ["bletx", "microphone", "replay", "rtty_tx"])
def test_tx_apps_blocked_by_default(pp, fake, app):
    pp.connect()
    with pytest.raises(PortaPackError, match="can transmit"):
        pp.open_app(app)
    with pytest.raises(PortaPackError, match="can transmit"):
        pp.shell(f"appstart {app}")
    # The user opened it by hand: input is refused, but leaving still works.
    fake.app = app
    for act in (lambda: pp.press(["select"]), lambda: pp.touch(1, 1), lambda: pp.shell("button 5")):
        with pytest.raises(PortaPackError, match="can transmit"):
            act()
    assert not [c for c in fake.log if c.startswith(("button", "appstart " + app, "touch"))]
    pp.back()
    assert fake.app is None


def test_shared_title_allows_the_receiver(pp):
    pp.open_app("rtty_rx")
    pp.press(["select"])


def test_receive_titles_are_not_mistaken_for_tx(pp):
    pp.open_app("recon")
    pp.press(["select"])


def test_policy_blocks_device_ids_and_session_taking_apps():
    # Real 3.0.0 ids: WAV Viewer is view_wav; the guide's older id is also covered.
    for app in ("view_wav", "wav_view", "sdusb", "sd_wipe", "hard_reset", "foxhunt_rx"):
        assert policy.check_app(app, "UTIL", False), app
    assert "do not open" in policy.check_app("foxhunt_rx", "RX", False)
    assert policy.check_screen("SD over USB", None, False)
    assert policy.check_screen("Wipe SD Card", None, False)


def test_raw_setfreq_uses_guard_and_range(pp, fake):
    pp.open_app("audio")
    assert pp.shell("setfreq 100000000") == "ok"
    assert fake.freq == 100_000_000
    with pytest.raises(PortaPackError, match="32-bit"):
        pp.shell("setfreq 2400000000")
    fake.app = "bletx"
    with pytest.raises(PortaPackError, match="can transmit"):
        pp.shell("setfreq 98000000")
    assert "setfreq 98000000" not in fake.log


def test_raw_asyncmsg_enable_blocked(pp, fake):
    with pytest.raises(PortaPackError, match="asyncmsg"):
        pp.shell("asyncmsg enable")
    assert "asyncmsg enable" not in fake.log


def test_allow_tx():
    fake = FakeDevice()
    pp = PortaPack(fake.port, allow_tx=True)
    pp.open_app("bletx")
    pp.press(["select"])
    with pytest.raises(PortaPackError, match="blocked"):
        pp.open_app("jammer")
    pp.close()


def test_allow_jammer_opt_in():
    fake = FakeDevice()
    pp = PortaPack(fake.port, allow_tx=True)
    pp.connect()
    with pytest.raises(PortaPackError, match="blocked"):
        pp.open_app("jammer")
    fake.app = "jammer"
    with pytest.raises(PortaPackError, match="blocked"):
        pp.press(["select"])
    pp.close()

    pp = PortaPack(fake.port, allow_tx=True, allow_jammer=True)
    try:
        pp.open_app("jammer")
        assert fake.app == "jammer"
        pp.press(["select"])
        pp.home()
        assert "blocked" in (policy.check_app("blespam", "TX", True, True) or "")
    finally:
        pp.close()


def test_tx_allowlist():
    fake = FakeDevice()
    pp = PortaPack(fake.port, allow_tx=True, allow_tx_apps={"bletx"})
    pp.open_app("bletx")
    pp.press(["select"])
    pp.home()
    with pytest.raises(PortaPackError, match="PORTAPACK_TX_APPS.*rtty_tx|not in PORTAPACK_TX_APPS"):
        pp.open_app("rtty_tx")
    pp.open_app("audio")
    pp.home()
    # The user can still open a non-allowed TX app by hand; input is refused.
    fake.app = "rtty_tx"
    with pytest.raises(PortaPackError, match="PORTAPACK_TX_APPS"):
        pp.press(["select"])
    pp.back()
    pp.close()


def test_allowlist_does_not_block_rx(pp):
    pp.allow_tx = True
    pp.allow_tx_apps = {"bletx"}
    pp.open_app("audio")
    pp.open_app("rtty_rx")
    pp.press(["select"])


def test_wait_helpers(pp, fake):
    pp.open_app("audio")
    assert pp.title(pp.wait_for_text("Audio RX", timeout=1)) == "Audio RX"
    with pytest.raises(PortaPackError, match="did not appear"):
        pp.wait_for_text("never on screen", timeout=0.1)
    with pytest.raises(PortaPackError, match="seconds must be"):
        pp.wait_seconds(0)
    assert pp.title(pp.wait_seconds(0.01)) == "Audio RX"


def test_core_memory_guard_blocks_apps_when_low(pp, fake):
    pp.connect()
    fake.heap = 1000
    with pytest.raises(PortaPackError, match="M0 core memory is low"):
        pp.open_app("audio")
    assert fake.app is None
    assert "Memory note: M0 core free is only 1000 bytes" in pp.status()


def test_heavy_apps_need_a_fresh_boot(pp, fake):
    pp.connect()
    fake.heap = 20000
    with pytest.raises(PortaPackError, match="lrpt_rx.*26000"):
        pp.open_app("lrpt_rx")
    assert fake.app is None
    fake.heap = 30000
    pp.open_app("lrpt_rx")
    assert fake.app == "lrpt_rx"
    pp.home()
    fake.heap = 30000
    pp.open_app("epirb_rx")
    assert fake.app == "epirb_rx"


def test_reboot_needs_dangerous_flag(pp):
    with pytest.raises(PortaPackError, match="PORTAPACK_ALLOW_DANGEROUS"):
        pp.reboot()


def test_reboot_reconnects(fake):
    pp = PortaPack(fake.port, allow_dangerous=True)
    try:
        out = pp.reboot()
        assert "Kernel:" in out
        assert pp.shell("rtcget").startswith("Current time")
    finally:
        pp.close()


@pytest.mark.parametrize("cmd", ["flash /x.bin", "write_memory 0x0 0x1", "pmemreset yes", "sendpocsag 1 5", "unlink /a", "hackrf"])
def test_raw_shell_blocks(pp, fake, cmd):
    with pytest.raises(PortaPackError):
        pp.shell(cmd)
    assert cmd not in fake.log
    assert "Current time" in pp.shell("rtcget")


def test_mcp_end_to_end(fake, monkeypatch):
    from portapack_mcp import server

    monkeypatch.setattr(server, "device", PortaPack(fake.port))

    async def run():
        async with Client(server.mcp) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert len(tools) == 20
            assert tools["read_screen"].annotations.read_only_hint is True
            r = await c.call_tool("open_app", {"name": "audio"})
            assert "> [FrequencyField]" in r.content[0].text
            r = await c.call_tool("screenshot", {})
            assert r.content[0].mime_type == "image/png"
            r = await c.call_tool("open_app", {"name": "bletx"})
            assert r.is_error and "PORTAPACK_ALLOW_TX" in r.content[0].text
            r = await c.call_tool("wait_for_text", {"text": "Audio RX", "timeout": 1})
            assert not r.is_error and "Audio RX" in r.content[0].text
            r = await c.call_tool("wait_seconds", {"seconds": 0.01})
            assert not r.is_error
            r = await c.call_tool("reboot_device", {})
            assert r.is_error and "PORTAPACK_ALLOW_DANGEROUS" in r.content[0].text

    anyio.run(run)
    server.device.close()
