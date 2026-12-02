"""从用户任务出发的真实键盘流程；不启动监听或访问网络。"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from textual.widgets import ContentSwitcher, Input, OptionList

from kiri_forms import ChoiceDialog, GroupEditor, RoutesEditor
from kiri_tui import KiriApp
from kiri_view import MainRow
from kiri_widgets import KeyboardChoice

from .tui import OfflineManager, fill_input, settle, table, text, visible_text


SIZES = ((80, 24), (120, 36))
pytestmark = pytest.mark.timeout(30)
SOURCE = '''enable = ["uu"]
[groups.uu]
listen_port = 18443
learn = true
[[groups.uu.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443
[plain]
listen_port = 19443
target_host = "192.0.2.20"
target_port = 443
'''


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    blockers = []
    for name in (
            "open_connection", "start_server",
            "create_subprocess_exec", "create_subprocess_shell"):
        blocker = AsyncMock(side_effect=AssertionError("交互流程不得启动网络或外部进程"))
        monkeypatch.setattr(asyncio, name, blocker)
        blockers.append(blocker)
    yield
    for blocker in blockers:
        blocker.assert_not_called()


def make_app(folder, source=SOURCE):
    path = folder / "user-flow.toml"
    path.write_text(source, encoding="utf-8")
    return KiriApp(path, OfflineManager())


def assert_visible(app, selector):
    widget = app.query_one(selector)
    visible = app.screen.find_widget(widget).visible_region
    assert visible.width > 0 and visible.height > 0
    assert app.screen.region.contains_region(visible)


async def open_editor(app, pilot, kind):
    if kind == "route":
        await pilot.press("down", "e", "enter")
        field_id = "route-target_host"
    elif kind == "service":
        await pilot.press("end", "e")
        field_id = "field-name"
    else:
        await pilot.press("e")
        field_id = "group-name"
    field = (app.screen if kind == "service" else app).query_one(f"#{field_id}", Input)
    assert app.focused is field
    return field


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("invoke", ["enter", "g"])
def test_first_group_can_be_created_from_menu_and_saved_once(config_dir, size, invoke):
    async def check():
        app = make_app(config_dir, "enable = []\n")
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            await pilot.press("?")
            actions = app.query_one("#more-actions", OptionList)
            assert app.focused is actions
            assert actions.get_option_at_index(actions.highlighted).id == "add_group"
            assert "新增分组" in visible_text(app, actions)
            await pilot.press(invoke)
            assert app.editing_group and len(app.screen_stack) == 1
            await pilot.press(*"uu", "enter")
            assert app.focused is app.query_one("#group-listen_port", Input)
            assert not app.query_one(GroupEditor).has_class("invalid")
            assert not text(app, "#group-error")
            await pilot.press(*"18443", "enter")
            assert app.focused is app.query_one("#group-learn", KeyboardChoice)
            await pilot.press("enter", "y")
            assert app.focused is app.query_one("#group-enabled", KeyboardChoice)
            assert app.store.text == original
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group and app.focused is table(app)
            assert app.selected_row == MainRow("group", "uu")
            assert not app.store.dirty and app.store.enabled == ["uu"]
            assert "[groups.uu]" in app.store.path.read_text()
            assert "已保存" in text(app, "#notice")
            assert not app.manager.running and not app.manager.applied
            assert app.query_one("#runtime-switch", KeyboardChoice).value == "off"
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running and len(app.manager.applied) == 1
            assert app.manager.config.services[0].name == "uu"
            assert len(app.query("#runtime-switch")) == 1

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("operation", ["add", "edit"])
def test_direct_rule_edit_saves_once_and_returns_to_main(
        config_dir, size, running, operation):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            if running:
                await pilot.press("f5")
                await settle(app, pilot)
            if operation == "add":
                await pilot.press("a", *"relay.example.test", "enter")
                target = "192.0.2.12"
                identity = "relay.example.test:443"
            else:
                await pilot.press("down", "enter", "enter")
                target = "192.0.2.11"
                identity = "api.example.test:443"
            field = app.query_one("#route-target_host", Input)
            assert app.focused is field
            await fill_input(pilot, field, target)
            await pilot.press("enter")
            assert app.focused is app.query_one("#route-target_port", Input)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_routes
            assert not app.query_one(RoutesEditor).editing_route
            assert app.focused is table(app)
            assert app.selected_row == MainRow("route", identity, "uu")
            assert target in app.store.path.read_text()
            assert not app.store.dirty and len(app.screen_stack) == 1
            assert app.manager.running is running
            assert not app.manager.servers
            if running:
                routes = app.manager.config.services[0].routes
                assert any(
                    route.name == identity and route.target_host == target for route in routes)
            else:
                assert not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_explicit_rules_manager_returns_to_its_list_after_saving(config_dir, size):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("o", "enter", "enter")
            field = app.query_one("#route-target_host", Input)
            assert app.focused is field
            await fill_input(pilot, field, "192.0.2.30")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.editing_routes and not app.query_one(RoutesEditor).editing_route
            assert app.focused is app.query_one("#routes-list", OptionList)
            assert "192.0.2.30" in app.store.path.read_text()
            assert not app.store.dirty
            await pilot.press("escape")
            assert not app.editing_routes and app.focused is table(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_service_editor_saves_once_and_returns_to_its_row(config_dir, size):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("end", "e", "enter", "enter")
            field = app.screen.query_one("#field-target_host", Input)
            assert app.focused is field
            await fill_input(pilot, field, "192.0.2.99")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.screen_stack) == 1
            assert app.focused is table(app)
            assert app.selected_row == MainRow("service", "plain")
            assert not app.store.dirty
            assert "192.0.2.99" in app.store.path.read_text()
            assert "已保存" in text(app, "#notice")
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["group", "route", "service"])
def test_dirty_editor_escape_and_ctrl_c_keep_input_until_discard(config_dir, size, kind):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            snapshot = app.store.snapshot
            disk = app.store.path.read_bytes()
            field = await open_editor(app, pilot, kind)
            depth = len(app.screen_stack)
            await fill_input(pilot, field, "192.0.2.90" if kind == "route" else "renamed")
            value = field.value
            await pilot.press("ctrl+c")
            assert isinstance(app.screen, ChoiceDialog)
            assert len(app.screen_stack) == depth + 1
            choices = app.screen.query_one(OptionList)
            assert choices.get_option_at_index(choices.highlighted).id == "cancel"
            await pilot.press("enter")
            assert len(app.screen_stack) == depth
            assert app.focused is field and field.value == value
            await pilot.press("escape")
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("ctrl+c")
            assert len(app.screen_stack) == depth
            assert app.focused is field and field.value == value
            await pilot.press("escape", "down", "enter")
            await pilot.pause()
            assert len(app.screen_stack) == 1 and app.focused is table(app)
            assert not app.editing_group and not app.editing_routes
            assert app.store.snapshot is snapshot
            assert app.store.path.read_bytes() == disk
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["group", "route", "service"])
def test_unchanged_editor_returns_without_confirmation(config_dir, size, kind):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            snapshot = app.store.snapshot
            await open_editor(app, pilot, kind)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1
            assert not app.editing_group and not app.editing_routes
            assert app.focused is table(app)
            assert app.store.snapshot is snapshot

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["group", "route", "service"])
def test_editor_status_distinguishes_input_from_saved_file(config_dir, size, kind):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            disk = app.store.path.read_bytes()
            app._show_feedback("已保存 user-flow.toml")
            field = await open_editor(app, pilot, kind)
            assert "正在编辑" in text(app, "#save-state")
            assert "已保存" not in text(app, "#save-state")
            assert not text(app, "#notice")
            await fill_input(pilot, field, "192.0.2.90" if kind == "route" else "renamed")
            assert "正在编辑" in text(app, "#save-state")
            assert app.store.path.read_bytes() == disk
            await pilot.press("escape", "d")
            assert app.focused is table(app)
            assert "已保存" in text(app, "#save-state")
            assert app.store.path.read_bytes() == disk

            app._show_feedback("写入失败：稍后重试", error=True)
            await pilot.press("home")
            await open_editor(app, pilot, kind)
            assert "正在编辑" in text(app, "#save-state")
            assert "写入失败：稍后重试" in text(app, "#notice")
            await pilot.press("escape")
            assert app.focused is table(app)
            assert "已保存" in text(app, "#save-state")
            assert "写入失败：稍后重试" in text(app, "#notice")

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("invoke", ["enter", "e"])
def test_menu_executes_edit_on_selected_rule_and_preserves_panel(config_dir, size, invoke):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("down", "1", "?", "down", "down")
            actions = app.query_one("#more-actions", OptionList)
            assert actions.get_option_at_index(actions.highlighted).id == "edit_selected"
            assert "api.example.test" in text(app, "#help-content")
            assert_visible(app, "#more-actions")
            await pilot.press(invoke)
            assert app.editing_routes and app.query_one(RoutesEditor).direct
            assert app.focused is app.query_one("#route-match_host", Input)
            assert app.query_one("#bottom", ContentSwitcher).current == "log-view"
            await pilot.press("escape")
            assert app.focused is table(app)
            await pilot.press("?", "tab")
            assert app.focused is app.query_one("#help-details")
            await pilot.press("escape")
            assert app.focused is table(app)
            assert app.query_one("#bottom", ContentSwitcher).current == "log-view"

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("context", ["tcp", "unreadable"])
def test_unavailable_menu_shortcuts_explain_without_leaving_or_editing(
        config_dir, size, context):
    async def check():
        app = make_app(config_dir, "enable = [" if context == "unreadable" else SOURCE)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            snapshot = app.store.snapshot
            disk = app.store.path.read_bytes()
            if context == "tcp":
                await pilot.press("end")
            await pilot.press("?")
            options = app.query_one("#more-actions", OptionList)
            assert options.get_option("edit_routes").disabled
            keys = ("g", "a", "e", "ctrl+s") if context == "unreadable" else ("o", "ctrl+l")
            for key in keys:
                await pilot.press(key)
                assert app.focused is options
                assert app.query_one("#bottom", ContentSwitcher).current == "help-view"
                assert not app.editing_group and not app.editing_routes
                assert ("配置无法读取" if context == "unreadable" else "SOCKS5") in text(
                    app, "#help-content")
            assert app.store.snapshot is snapshot
            assert app.store.path.read_bytes() == disk
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_save_failure_keeps_draft_and_same_form_can_retry_without_more_edits(
        config_dir, size):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.path.read_bytes()
            await pilot.press("down", "e", "enter")
            field = app.query_one("#route-target_host", Input)
            await fill_input(pilot, field, "192.0.2.90")
            with patch.object(app.store, "save", side_effect=PermissionError("测试写入失败")):
                await pilot.press("ctrl+s")
                await settle(app, pilot)
            assert app.store.dirty
            assert app.store.path.read_bytes() == original
            assert "测试写入失败" in text(app, "#notice")
            assert not app.manager.running
            await pilot.press("e")
            assert app.query_one("#route-target_host", Input).value == "192.0.2.90"
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert "192.0.2.90" in app.store.path.read_text()
            assert "已保存" in text(app, "#notice")

    asyncio.run(check())
