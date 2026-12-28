import io
import os
import threading
import time

import anyio
import pytest
from fake_device import FakeDevice
from mcp import Client
from PIL import Image

from portapack_mcp import PortaPack, PortaPackError, policy
from portapack_mcp.device import crc32_mayhem, save_new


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
    # The home screen's HackRF tile asks "Switch to HackRF mode?"; Yes ends the USB session.
    assert policy.check_screen("HackRF mode", None, True)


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


# --- the guard must follow the app that is really open -----------------------


def select_tile(pp, name):
    """Walk to a menu tile with button presses, as a client could."""
    for _ in range(60):
        tiles = [e for e in pp.read_ui() if e.type == "NewButton"]
        at = next(i for i, e in enumerate(tiles) if e.focused)
        to = next(i for i, e in enumerate(tiles) if e.text == name)
        if at == to:
            return pp.press(["select"])
        pp.press(["dial_right" if to > at else "dial_left"])


def test_leaving_the_receiver_ends_its_shared_title_exemption(pp, fake):
    """RTTY RX and RTTY TX share a title. Having opened the receiver once must not
    unlock the transmitter that is opened later."""
    pp.open_app("rtty_rx")
    pp.back()
    fake.app = "rtty_tx"
    with pytest.raises(PortaPackError, match="can transmit"):
        pp.press(["select"])


def test_tx_apps_cannot_be_opened_from_the_menus_with_buttons(pp, fake):
    pp.home()
    select_tile(pp, "Transmit")
    with pytest.raises(PortaPackError, match="can transmit"):
        select_tile(pp, "RTTY")
    assert fake.app is None
    with pytest.raises(PortaPackError, match="can transmit"):
        pp.shell("button 5")
    assert fake.app is None


def test_receiver_opened_from_the_menus_is_known(pp, fake):
    pp.home()
    select_tile(pp, "Receive")
    select_tile(pp, "RTTY")
    assert fake.app == "rtty_rx"
    pp.press(["select"])


def test_menu_presses_respect_the_tx_allowlist(pp, fake):
    pp.allow_tx, pp.allow_tx_apps = True, {"bletx"}
    pp.open_app("bletx")
    pp.home()
    select_tile(pp, "Transmit")
    with pytest.raises(PortaPackError, match="not in PORTAPACK_TX_APPS"):
        select_tile(pp, "RTTY")
    assert fake.app is None
    fake.app = "rtty_tx"  # Opened by hand.
    with pytest.raises(PortaPackError, match="PORTAPACK_TX_APPS"):
        pp.press(["select"])


def test_menu_presses_check_memory(pp, fake):
    pp.home()
    select_tile(pp, "Receive")
    fake.heap = 20_000
    with pytest.raises(PortaPackError, match="M0 core memory is low"):
        select_tile(pp, "LRPT RX")
    assert fake.app is None


# --- connection ---------------------------------------------------------------


def test_idle_port_is_released_for_other_programs(fake):
    a, b = PortaPack(fake.port, idle_release=0.3), PortaPack(fake.port)
    try:
        a.open_app("rtty_rx")
        with pytest.raises(PortaPackError, match="another AI session"):
            b.connect()
        time.sleep(1)
        assert "Current time" in b.shell("rtcget")
        b.close()
        assert "Current time" in a.shell("rtcget")
        assert a._last_app is None  # The other program may have opened something else.
    finally:
        a.close()
        b.close()


def test_port_is_kept_while_in_use(fake):
    pp = PortaPack(fake.port, idle_release=0.5)
    try:
        pp.connect()
        first = pp._serial
        for _ in range(10):
            time.sleep(0.12)
            pp.shell("rtcget")
        assert pp._serial is first
    finally:
        pp.close()


@pytest.mark.parametrize("sent", [0, 1000, 16383])
def test_recovers_from_an_upload_that_was_cut_off(pp, fake, sent):
    pp.write_file("/x.bin", b"old")
    pp._run("fopen /x.bin")
    pp._write(b"fwb 16384\r")
    pp._read_exact(len("fwb 16384\r\nsend 16384 bytes\r\n"))
    pp._write(b"z" * sent)
    pp.close()  # The client was killed here.
    new = PortaPack(fake.port)
    try:
        assert "Current time" in new.shell("rtcget")
        new.write_file("/x.bin", b"new")
        assert fake.files["/x.bin"] == b"new"
    finally:
        new.close()


def test_write_to_a_device_that_stopped_reading_ends(monkeypatch):
    """flush() blocks for ever on its own when the other side takes no data."""
    import pty

    from portapack_mcp import device

    real = threading.Timer
    monkeypatch.setattr(device.threading, "Timer", lambda s, fn: real(0.5, fn))
    master, slave = pty.openpty()
    pp = PortaPack(os.ttyname(slave))
    pp._serial = device.serial.Serial(os.ttyname(slave), timeout=0.05, write_timeout=2)
    done = threading.Event()

    def write():
        with pytest.raises(PortaPackError, match="Lost the USB connection"):
            pp._write(b"x" * 100_000)
        done.set()

    threading.Thread(target=write, daemon=True).start()
    assert done.wait(10)
    os.close(master)
    os.close(slave)


def test_a_device_that_never_stops_sending_is_given_up(pp, monkeypatch):
    from portapack_mcp import device

    pp.connect()
    clock = [0.0]
    monkeypatch.setattr(device.time, "monotonic", lambda: clock[0])

    def endless(size):
        clock[0] += 1
        return b"noise"

    monkeypatch.setattr(pp, "_read", endless)
    with pytest.raises(PortaPackError, match="keeps sending"):
        pp._read_until_prompt(5)
    assert clock[0] < 40


# --- commands -----------------------------------------------------------------


def test_shell_commands_that_end_the_session_return_at_once(pp, fake):
    with pytest.raises(PortaPackError, match="ALLOW_DANGEROUS"):
        pp.shell("dfu")
    pp.allow_dangerous = True
    fake.do_dfu = lambda: setattr(fake, "hang", True)
    start = time.monotonic()
    assert "RESET" in pp.shell("dfu")
    assert time.monotonic() - start < 3
    assert pp._serial is None


def test_shell_reboot_waits_for_the_device(pp):
    pp.allow_dangerous = True
    assert "Kernel:" in pp.shell("reboot")


def test_legacy_never_falls_back_to_appstart(fake, pp, monkeypatch):
    """On 3.0.0 appstart can overflow the shell's stack and freeze the device."""
    if not fake.legacy:
        pytest.skip("appstart is safe here")
    tiles = fake.tiles
    monkeypatch.setattr(fake, "tiles", lambda: [t for t in tiles() if t[1] != "Scanner"])
    with pytest.raises(PortaPackError, match="not found in the device's menus"):
        pp.open_app("scanner")
    assert "appstart scanner" not in fake.log
    assert "Current time" in pp.shell("rtcget")


def test_tune_waits_for_the_app(pp, fake, monkeypatch):
    pp.open_app("audio")

    def later(hz):
        threading.Timer(0.3, lambda: setattr(fake, "freq", int(hz))).start()
        fake.out("ok\r\n")

    monkeypatch.setattr(fake, "do_setfreq", later, raising=False)
    assert "98500000" in pp.tune(98_500_000)


@pytest.mark.parametrize("x,y", [(480, 640), (240, 0), (0, 320), (-1, 5)])
def test_touch_off_the_screen_is_refused(pp, fake, x, y):
    pp.open_app("audio")
    with pytest.raises(PortaPackError, match="off the screen"):
        pp.touch(x, y)
    assert not [c for c in fake.log if c.startswith("touch") and c != "touch 10 8"]
    pp.touch(239, 319)


def test_damaged_size_is_a_clean_error(pp, fake, monkeypatch):
    monkeypatch.setattr(fake, "do_filesize", lambda *p: fake.out("1x\r\nok\r\n"), raising=False)
    with pytest.raises(PortaPackError, match="size"):
        pp.read_file("/LOGS/ADSB.TXT")


def test_widget_types_with_digits(pp, fake, monkeypatch):
    monkeypatch.setattr(fake, "do_accessibility_readall", lambda: fake.out("[Text] A\r\n[Edit2*] b\r\nok\r\n"))
    assert [(e.type, e.text, e.focused) for e in pp.read_ui()] == [("Text", "A", False), ("Edit2", "b", True)]


def test_download_checks_the_target_before_the_transfer(fake, monkeypatch, tmp_path):
    from portapack_mcp import server

    monkeypatch.setattr(server, "device", PortaPack(fake.port))
    with pytest.raises(Exception, match="does not exist"):
        server.download("/LOGS/ADSB.TXT", str(tmp_path / "missing" / "a.txt"))
    assert not fake.log  # Nothing was transferred.
    (tmp_path / "a.txt").write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        save_new(tmp_path / "a.txt", b"other")
    assert (tmp_path / "a.txt").read_bytes() == b"mine"


# --- memory, with the numbers measured on a real 3.0.0 device ----------------------


def test_app_that_froze_the_real_device_is_refused(pp, fake):
    fake.heap, fake.app_core = 5264, {"pocsag": 6624}
    with pytest.raises(PortaPackError, match="M0 core memory is low.*pocsag"):
        pp.open_app("pocsag")
    pp.open_app("audio")  # Needs no more core, so it still opens.
    assert fake.app == "audio"


def test_memory_is_checked_after_the_menu_took_its_share(fake, pp):
    if not fake.legacy:
        pytest.skip("apps are not opened from the menus here")
    pp.home()
    fake.heap, fake.menu_cost, fake.app_core = 20_000, 15_664, {"pocsag": 6624}
    with pytest.raises(PortaPackError, match="M0 core memory is low"):
        pp.open_app("pocsag")
    assert pp._is_home(pp.read_ui())


def test_heavy_app_opens_on_a_fresh_boot(fake, pp):
    fake.heap, fake.menu_cost = 28_680, 15_664
    pp.open_app("epirb_rx")
    assert fake.app == "epirb_rx"


# --- transmitting ----------------------------------------------------------------


@pytest.fixture
def tx(fake):
    dev = PortaPack(fake.port, allow_tx=True, tx_timeout=0.8)
    yield dev
    dev.close()


def wait_until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    return condition()


def test_transmitting_stops_by_itself(tx, fake):
    tx.open_app("bletx")
    tx.press(["select"])
    assert fake.on_air
    assert wait_until(lambda: not fake.on_air)
    assert tx._is_home(tx.read_ui())


def test_reading_does_not_extend_a_transmission_but_input_does(tx, fake):
    tx.open_app("bletx")
    tx.press(["select"])
    start = time.monotonic()
    while time.monotonic() - start < 0.6:
        tx.read_ui()
        time.sleep(0.05)
    tx.press(["down"])
    time.sleep(0.5)
    assert fake.on_air  # 1.1 s after START, but 0.5 s after the last input.
    while fake.on_air and time.monotonic() - start < 4:
        tx.read_ui()  # Must not keep it on.
    assert not fake.on_air


def test_unused_tx_screen_closes_too(tx, fake):
    tx.open_app("bletx")  # Some apps transmit without a press.
    assert wait_until(lambda: fake.app is None)


def test_receivers_are_not_closed(tx, fake):
    tx.open_app("bletx")
    tx.open_app("audio")
    tx.press(["down"])
    time.sleep(1.2)
    assert fake.app == "audio"


def test_no_limit_when_turned_off(fake):
    dev = PortaPack(fake.port, allow_tx=True, tx_timeout=0)
    dev.open_app("bletx")
    dev.press(["select"])
    assert dev._tx_timer is None
    dev.close()


@pytest.mark.parametrize("how", ["terminate", "stdin"])
def test_server_exit_stops_transmitting(fake, how):
    import json
    import subprocess
    import sys

    env = os.environ | {"PORTAPACK_PORT": fake.port, "PORTAPACK_ALLOW_TX": "1"}
    p = subprocess.Popen([sys.executable, "-m", "portapack_mcp"], stdin=-1, stdout=-1, env=env, text=True)

    def send(**msg):
        p.stdin.write(json.dumps({"jsonrpc": "2.0"} | msg) + "\n")
        p.stdin.flush()

    try:
        hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
        send(id=1, method="initialize", params=hello)
        p.stdout.readline()
        send(method="notifications/initialized")
        for i, (name, args) in enumerate([("open_app", {"name": "bletx"}), ("press", {"buttons": ["select"]})]):
            send(id=i + 2, method="tools/call", params={"name": name, "arguments": args})
            p.stdout.readline()
        assert fake.on_air
        p.terminate() if how == "terminate" else p.stdin.close()
        p.wait(10)
        assert wait_until(lambda: not fake.on_air)
    finally:
        p.kill()


def test_limit_holds_while_a_keypad_covers_the_transmitter(tx, fake, monkeypatch):
    tx.open_app("bletx")
    tx.press(["select"])
    normal = fake.do_accessibility_readall
    covered = lambda: fake.out("[Text] Frequency\r\n[Button*] 1\r\nok\r\n") if fake.app == "bletx" else normal()
    monkeypatch.setattr(fake, "do_accessibility_readall", covered, raising=False)
    tx.press(["down"])
    assert fake.on_air
    assert wait_until(lambda: not fake.on_air)


def test_next_app_opens_from_the_same_menu(pp, fake):
    """Every trip home and back costs about two seconds on the device."""
    if not fake.legacy:
        pytest.skip("apps are not opened from the menus here")
    fake.filler = 40  # Three pages.
    for app in ("audio", "adsbrx", "rtty_rx", "audio", "scanner", "pocsag", "epirb_rx"):
        fake.log.clear()
        pp.open_app(app)
        assert fake.app == app
        if app != "audio" or "touch 10 8" in fake.log:
            assert fake.log.count("touch 10 8") == 1  # Back to the menu, not all the way home.
            assert fake.log.count("button 5") == 1


def test_menu_order_that_changed_is_noticed(pp, fake):
    if not fake.legacy:
        pytest.skip("apps are not opened from the menus here")
    pp.open_app("scanner")
    fake.filler = 40  # Another SD card, for example.
    for app in ("audio", "scanner", "pocsag"):
        pp.open_app(app)
        assert fake.app == app
