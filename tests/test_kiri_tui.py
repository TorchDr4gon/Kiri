"""TUI 操作、模式选择及真实伪终端退出测试。"""

import asyncio
import fcntl
import os
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from types import SimpleNamespace

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input, RichLog

import kiri as cli
import kiri_core as core
import kiri_config as config_module
from kiri_forms import ChoiceDialog, ServiceEditor
from kiri_widgets import KeyboardChoice
from kiri_tui import KiriApp
from .network import echo_server, exchange, free_port
from .helpers import values
from .helpers import ROOT
from .tui import cancel_form, settle, fill_editor, fill_listener_group_form, panel_metadata



@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_ui_create_edit_delete_and_save(config_dir, size):
    async def check():
        path = config_dir / "new.toml"
        app = KiriApp(path)
        async with app.run_test(size=size) as pilot:
            assert not path.exists()
            assert app.store.names == []
            assert not list(app.query("Button, Checkbox, Select, Footer, Header, TabbedContent"))
            table = app.query_one("#services", DataTable)
            assert table.region.height >= 5
            await pilot.press("a")
            assert not list(app.screen.query(
                "Button, Checkbox, Select, Footer, Header, TabbedContent"))
            await fill_listener_group_form(app, pilot, "one")
            assert set(app.store.groups) == {"one"}
            assert not app.store.dirty
            assert path.read_text(encoding="utf-8") == app.store.text
            await pilot.press("enter")
            await fill_listener_group_form(app, pilot, "renamed", submit="enter")
            assert set(app.store.groups) == {"renamed"}
            assert not app.store.dirty
            assert path.read_text(encoding="utf-8") == app.store.text
            assert not app.manager.servers
            table.focus()
            await pilot.press("d")
            assert "renamed" not in app.store.groups
            assert app.store.dirty
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.store.names == []
            assert not app.store.groups
            await pilot.press("q")
        assert config_module.load_config(path) == core.Config(())

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_ui_socks5_editor_preserves_protocol_and_exact_match(config_dir, size):
    async def check():
        app = KiriApp(config_dir / "socks5.toml")
        async with app.run_test(size=size) as pilot:
            app.store.set_service(None, "existing", values(), False)
            app.refresh_view(select="existing")
            await pilot.press("a")
            await fill_editor(
                app, pilot, "proxy", enabled=True, port=18443, mode="tls",
                protocol="socks5", match_host="api.example.test", desync="oob")
            service, = app.store.validate().services
            assert service.protocol == "socks5"
            assert service.match_host == "api.example.test"
            assert service.desync == "oob"
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            await pilot.press("i", "escape")
            details = str(app.query_one("#details-small").render())
            assert "入站协议  SOCKS5" in details
            assert "精确匹配  api.example.test" in details
            assert "DPI 去同步  oob" in details
            await pilot.press("enter")
            assert isinstance(app.screen, ServiceEditor)
            assert app.screen.query_one("#field-protocol", KeyboardChoice).value == "socks5"
            assert app.screen.query_one("#field-match_host", Input).value == service.match_host
            assert app.screen.query_one("#field-desync", KeyboardChoice).value == "oob"
            await pilot.press(*(["tab"] * 7), "ctrl+shift+a", "backspace", "ctrl+s")
            assert isinstance(app.screen, ServiceEditor)
            assert "match_host" in str(app.screen.query_one("#form-error").render())
            assert app.store.data["proxy"]["match_host"] == service.match_host
            assert app.store.data["proxy"]["desync"] == "oob"
            # 本测试只校验表单和保存；禁用后保存，不创建任何真实监听。
            await cancel_form(app, pilot)
            await pilot.press("space", "ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert app.store.enabled == []
            assert app.store.data["proxy"]["protocol"] == "socks5"
            assert app.store.data["proxy"]["match_host"] == service.match_host
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("cancel", ["escape", "ctrl+c"])
def test_ui_shortcuts_do_not_intercept_form_typing(config_dir, cancel):
    async def check():
        app = KiriApp(config_dir / "new.toml")
        async with app.run_test() as pilot:
            for name, port in (("one", 8443), ("two", 9443)):
                app.store.set_service(None, name, values(port), name == "two")
            app.refresh_view(select="one")
            original = app.store.text
            await pilot.press("a")
            field = app.screen.query_one("#field-name", Input)
            assert app.focused is field
            await pilot.press(*"edarqvfiljkg", "plus", "minus", "space", "a", "x")
            assert field.value == "edarqvfiljkg+- ax"
            await pilot.press("ctrl+a", "ctrl+d")
            assert field.value == "darqvfiljkg+- ax"
            assert len(app.screen_stack) == 2
            assert app.store.text == original
            assert app.store.enabled == ["two"]
            await cancel_form(app, pilot, key=cancel)
            assert not isinstance(app.screen, ServiceEditor)
            assert not app.editing_group
            assert app.store.text == original

    asyncio.run(check())


@pytest.mark.parametrize(("name", "port", "error"), [
    ("enable", 8443, "名称"),
    ("original", 0, "listen_port"),
    ("original", 65536, "listen_port"),
    ("original", "", "listen_port"),
])
def test_ui_editor_validation_preserves_draft(config_dir, name, port, error):
    async def check():
        app = KiriApp(config_dir / "new.toml")
        async with app.run_test() as pilot:
            app.store.set_service(None, "original", values(), False)
            app.refresh_view(select="original")
            original = app.store.text
            await pilot.press("enter")
            await fill_editor(app, pilot, name=name, port=port, enabled=True)
            assert isinstance(app.screen, ServiceEditor)
            assert app.screen.old_name == "original"
            assert error in str(app.screen.query_one("#form-error").render())
            assert app.store.names == ["original"]
            assert app.store.text == original
            assert app.store.enabled == []
            assert app.store.dirty
            assert not app.store.path.exists()

    asyncio.run(check())


@pytest.mark.parametrize("submit", ["enter", "ctrl+s"])
def test_ui_keyboard_editor_can_explicitly_drop_unknown_fields(config_dir, submit):
    async def check():
        path = config_dir / "config.toml"
        source = 'enable = []\n[one]\ncustom = "keep"\n'
        path.write_text(source, encoding="utf-8")
        app = KiriApp(path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await fill_editor(app, pilot, enabled=True, mode="raw",
                              drop_unknown=False, submit=submit)
            assert isinstance(app.screen, ServiceEditor)
            assert "custom" in str(app.screen.query_one("#form-error").render())
            assert not app.store.dirty
            await pilot.press("y", "ctrl+s")
            await settle(app, pilot)
            assert not isinstance(app.screen, ServiceEditor)
            assert "custom" not in app.store.data["one"]
            assert app.store.validate().services[0].mode == "raw"
            assert app.store.enabled == ["one"]
            assert not app.store.dirty
            assert path.read_text(encoding="utf-8") == app.store.text
            assert path.read_text(encoding="utf-8") != source
            assert not app.manager.config.services

    asyncio.run(check())


def test_ui_keyboard_navigation_returns_from_panels_to_service_list(config_dir):
    async def check():
        app = KiriApp(config_dir / "config.toml")
        async with app.run_test(size=(80, 24)) as pilot:
            for name, port in (("one", 8443), ("two", 9443)):
                app.store.set_service(None, name, values(port), False)
            app.refresh_view(select="one")
            table = app.query_one("#services", DataTable)
            await pilot.press("j")
            assert app.selected == "two"
            await pilot.press("k")
            assert app.selected == "one"
            await pilot.press("tab")
            assert app.focused is app.query_one("#logs", RichLog)
            await pilot.press("shift+tab")
            assert app.focused is table
            await pilot.press("i")
            assert app.focused is app.query_one("#detail-view")
            await pilot.press("escape", "enter")
            assert isinstance(app.screen, ServiceEditor)
            assert app.screen.old_name == "one"
            await pilot.press("shift+tab")
            assert app.focused is app.screen.query_one("#field-fallback_hosts", Input)
            await pilot.press("tab")
            assert app.focused is app.screen.query_one("#field-name", Input)
            await pilot.press("escape")
            assert app.focused is table

    asyncio.run(check())


def test_ui_invalid_file_can_reload_after_external_repair(config_dir):
    async def check():
        path = config_dir / "broken.toml"
        path.write_text("enable = [", encoding="utf-8")
        app = KiriApp(path)
        async with app.run_test() as pilot:
            assert app.error
            assert not app.store.loaded
            await pilot.press("a", "ctrl+s")
            assert path.read_text(encoding="utf-8") == "enable = ["
            path.write_text("enable = []\n", encoding="utf-8")
            await pilot.press("r")
            await settle(app, pilot)
            assert not app.error
            assert app.store.loaded
            await pilot.press("a")
            assert app.editing_group and len(app.screen_stack) == 1

    asyncio.run(check())


def test_ui_save_conflict_and_reload_confirmation(config_dir):
    async def check():
        path = config_dir / "config.toml"
        path.write_text("enable = []\n", encoding="utf-8")
        app = KiriApp(path)
        async with app.run_test() as pilot:
            app.store.set_service(None, "one", values(), False)
            app.refresh_view()
            external = "enable = [] # external\n"
            path.write_text(external, encoding="utf-8")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert "外部修改" in app.error
            assert path.read_text(encoding="utf-8") == external
            assert app.store.dirty
            await pilot.press("r")
            assert isinstance(app.screen, ChoiceDialog)
            assert not list(app.screen.query("Button, Footer"))
            await pilot.press("s")        # 重载对话框没有保存选项，不能误触保存
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("escape")
            assert app.store.names == ["one"]
            await pilot.press("r")
            await pilot.press("d")
            await settle(app, pilot)
            assert app.store.names == []
            assert not app.store.dirty
            assert not app.error

    asyncio.run(check())


@pytest.mark.parametrize("choice", ["save", "discard", "cancel"])
def test_ui_unsaved_quit_choices(config_dir, choice):
    async def check():
        path = config_dir / "new.toml"
        app = KiriApp(path)
        async with app.run_test() as pilot:
            app.store.set_service(None, "one", values(), False)
            app.refresh_view()
            await pilot.press("q")
            assert isinstance(app.screen, ChoiceDialog)
            assert not list(app.screen.query("Button, Footer"))
            await pilot.press({"save": "s", "discard": "d", "cancel": "escape"}[choice])
            await settle(app, pilot)
            if choice == "cancel":
                assert app.is_running
                assert app.store.dirty
                assert not path.exists()
            else:
                assert path.exists() is (choice == "save")
        assert not app.manager.tasks

    asyncio.run(check())


def test_ui_keyboard_log_filter_and_narrow_details(config_dir):
    async def check():
        app = KiriApp(config_dir / "new.toml")
        async with app.run_test(size=(80, 24)) as pilot:
            app.store.set_service(None, "one", values(), False)
            app.refresh_view(select="one")
            draft = app.store.snapshot
            original = app.store.text
            app.manager.log("ERROR", "one-error", "one")
            app.manager.log("INFO", "other-message", "other")
            app._refresh_logs()
            log = app.query_one("#logs", RichLog)
            await pilot.pause()
            assert "other-message" in "\n".join(line.text for line in log.lines)
            assert "全部服务" in panel_metadata(app)
            assert "已选 0 个入口" in str(app.query_one("#summary").render())
            assert "? 操作" in str(app.query_one("#key-help").render())
            await pilot.press("f")
            await pilot.pause()
            assert app.filter_selected
            assert "服务 one" in panel_metadata(app)
            assert "one-error" in "\n".join(line.text for line in log.lines)
            assert "other-message" not in "\n".join(line.text for line in log.lines)
            await pilot.press("i", "v")
            await pilot.pause()
            assert app.query_one("#bottom", ContentSwitcher).current == "detail-view"
            assert not app.raw_logs
            assert app.store.snapshot is draft and app.store.text == original
            assert app.store.dirty
            await pilot.press("l", "v")
            assert app.focused is log
            assert app.raw_logs
            await pilot.press("f", "v", "escape")
            assert not app.filter_selected
            assert not app.raw_logs
            assert app.store.snapshot is draft and app.store.text == original
            assert app.focused is app.query_one("#services", DataTable)

    asyncio.run(check())


def test_ui_running_checkbox_stops_existing_connections_without_saving(config_dir, run_loop):
    async def check():
        async with echo_server() as target:
            port = free_port()
            store = config_module.ConfigStore(config_dir / "config.toml")
            store.load()
            store.set_service(None, "one", values(port, "127.0.0.1", target), True)
            store.save()
            app = KiriApp(store.path)
            writer = None
            try:
                async with app.run_test() as pilot:
                    assert not app.manager.servers
                    await pilot.press("f5")
                    await settle(app, pilot)
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    await exchange(reader, writer)
                    await pilot.press("space")
                    await settle(app, pilot)
                    assert await asyncio.wait_for(reader.read(), 1) == b""
                    assert not app.manager.servers
                    assert app.manager.running
                    assert config_module.load_config(store.path).services
                    await pilot.press("ctrl+s")
                    await settle(app, pilot)
                    assert config_module.load_config(store.path) == core.Config(())
            finally:
                await core._close_writers(writer)
            assert not app.manager.tasks

    run_loop(check())


def test_ui_reloaded_file_syncs_running_configuration(config_dir, run_loop):
    async def check():
        port = free_port()
        store = config_module.ConfigStore(config_dir / "config.toml")
        store.load()
        store.set_service(None, "one", values(port, "127.0.0.1", 443), True)
        store.save()
        app = KiriApp(store.path)
        async with app.run_test() as pilot:
            await pilot.press("f5")
            await settle(app, pilot)
            store.path.write_text(store.path.read_text(encoding="utf-8").replace(
                'target_host = "127.0.0.1"', 'target_host = "example.org"'),
                encoding="utf-8")
            await pilot.press("r")
            await settle(app, pilot)
            assert not app.store.dirty
            assert app.manager.runtimes["one"].config.target_host == "example.org"
            assert app.query_one("#services", DataTable).get_cell("one", "state").plain == "运行"
            assert "待应用" not in str(app.query_one("#summary").render())

    run_loop(check())


def test_ui_f5_releases_port_and_can_restart_with_same_draft(config_dir, run_loop):
    async def check():
        async with echo_server() as target:
            port = free_port()
            store = config_module.ConfigStore(config_dir / "restart.toml")
            store.load()
            store.set_service(None, "one", values(port, "127.0.0.1", target), True)
            store.save()
            disk = store.path.read_bytes()
            app = KiriApp(store.path)
            writers = []
            try:
                async with app.run_test() as pilot:
                    assert not app.manager.running and not app.manager.servers
                    for _ in range(2):
                        await pilot.press("f5")
                        await settle(app, pilot)
                        assert app.manager.running and port in app.manager.servers
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        writers.append(writer)
                        await exchange(reader, writer)
                        await pilot.press("f5")
                        await settle(app, pilot)
                        assert await asyncio.wait_for(reader.read(), 1) == b""
                        assert not app.manager.running
                        assert not app.manager.servers and not app.manager.tasks
                        assert app.store.enabled == ["one"]
                        assert store.path.read_bytes() == disk
            finally:
                await core._close_writers(*writers)
            assert not app.manager.tasks

    run_loop(check())


@pytest.mark.parametrize("grouped", [False, True])
def test_ui_unchanged_refresh_does_not_reparse_config(config_dir, monkeypatch, grouped):
    async def check():
        app = KiriApp(config_dir / "new.toml")
        async with app.run_test() as pilot:
            app.store.set_service(None, "one", values(), False)
            if grouped:
                app.store.set_group(None, "uu", ["one"])
            app.refresh_view()
            await pilot.pause()

            def unexpected_parse(*args, **kwargs):
                pytest.fail("未改变的配置不应在界面刷新时重新解析")

            with monkeypatch.context() as patch:
                patch.setattr(config_module.tomllib, "loads", unexpected_parse)
                patch.setattr(app.store._toml, "dumps", unexpected_parse)
                patch.setattr(config_module, "parse_config", unexpected_parse)
                app._tick()
                app.refresh_view(select="one")
                await pilot.pause()
                assert app.query_one("#services", DataTable).get_cell("one", "state").plain == "未运行"

    asyncio.run(check())


def test_ui_late_refresh_after_teardown_is_ignored(config_dir):
    async def check():
        path = config_dir / "new.toml"
        app = KiriApp(path)
        async with app.run_test() as pilot:
            await pilot.press("a")
            assert app.editing_group and len(app.screen_stack) == 1
        app._tick()
        app.refresh_view()
        assert not path.exists()
        assert not app.manager.tasks

    asyncio.run(check())


@pytest.mark.parametrize("interactive", [False, True])
def test_entry_reports_missing_tomlkit_only_for_interactive_mode(
        config_dir, monkeypatch, capsys, interactive):
    path = config_dir / "empty.toml"
    path.write_text("enable = []\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_use_tui", lambda _: interactive)
    monkeypatch.setitem(sys.modules, "tomlkit", None)
    if interactive:
        with pytest.raises(SystemExit) as exc:
            cli.main(["--config", str(path)])
        assert exc.value.code == 2
        assert "TUI 依赖未安装" in capsys.readouterr().err
    else:
        assert cli.main(["--config", str(path), "--no-tui"]) == 0
        assert "没有启用服务" in capsys.readouterr().out


@pytest.mark.parametrize(("stdin", "stdout", "term", "disabled", "expected"), [
    (True, True, "xterm-256color", False, True),
    (True, False, "xterm", False, False),
    (False, True, "xterm", False, False),
    (True, True, "dumb", False, False),
    (True, True, "xterm", True, False),
])
def test_entry_mode_detection(monkeypatch, stdin, stdout, term, disabled, expected):
    monkeypatch.setenv("TERM", term)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: stdin))
    monkeypatch.setattr(cli.sys, "stdout", SimpleNamespace(isatty=lambda: stdout))
    assert cli._use_tui(disabled) is expected


def test_redirected_empty_config_exits_without_tui(config_dir):
    path = config_dir / "empty.toml"
    path.write_text("enable = []\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "kiri.py"), "--config", str(path)],
        cwd=ROOT, capture_output=True, timeout=5)
    assert result.returncode == 0
    assert "没有启用服务" in result.stdout.decode()
    assert b"\x1b[" not in result.stdout


def test_headless_missing_file_is_not_created(config_dir):
    path = config_dir / "missing.toml"
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "kiri.py"), "--config", str(path), "--no-tui"],
        cwd=ROOT, capture_output=True, timeout=5)
    assert result.returncode == 2
    assert not path.exists()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("quit_action", ["q", "ctrl-c", "sigterm", "headless"])
def test_real_terminal_restored_on_exit(config_dir, quit_action):
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)
    path = config_dir / "terminal.toml"
    args = [sys.executable, "-B", str(ROOT / "kiri.py"), "--config", str(path)]
    if quit_action == "headless":
        path.write_text("enable = []\n", encoding="utf-8")
        args.append("--no-tui")
    env = {**os.environ, "TERM": "xterm-256color"}
    process = subprocess.Popen(args, cwd=ROOT, stdin=slave, stdout=slave,
                               stderr=slave, env=env)
    output = bytearray()

    def read_ready(timeout):
        if select.select([master], [], [], timeout)[0]:
            try:
                output.extend(os.read(master, 65536))
            except OSError:
                pass

    try:
        if quit_action != "headless":
            ready = "编辑中".encode("utf-8")
            deadline = time.monotonic() + 6
            while ready not in output and time.monotonic() < deadline:
                read_ready(0.1)
                if process.poll() is not None:
                    break
            assert ready in output, output[-4000:].decode(errors="replace")
            if quit_action == "sigterm":
                process.send_signal(signal.SIGTERM)
            else:
                os.write(master, b"q" if quit_action == "q" else b"\x03")
        deadline = time.monotonic() + 6
        while process.poll() is None and time.monotonic() < deadline:
            read_ready(0.05)
        assert process.poll() == 0, output[-4000:].decode(errors="replace")
        read_ready(0.05)
        assert termios.tcgetattr(slave) == before
        if quit_action == "headless":
            assert b"\x1b[?1049h" not in output
        else:
            assert b"\x1b[?1049h" in output
            assert b"\x1b[?1049l" in output
            for mouse_mode in (1000, 1003, 1015, 1006):
                assert f"\x1b[?{mouse_mode}h".encode() not in output
            assert not path.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        os.close(master)
        os.close(slave)
