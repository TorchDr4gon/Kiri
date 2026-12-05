"""简洁控制台的键盘流程；使用离线管理器及真实 Textual 布局。"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input, RichLog

from kiri_forms import RoutesEditor, ServiceEditor
from kiri_tui import KiriApp

from .helpers import make_store
from .tui import (
    OfflineManager, cancel_form, fill_input, log_text, make_app, panel_metadata, settle,
    text, visible_text,
)


SOURCE = '''enable = ["uu"]
verbose = false
[groups.uu]
listen_port = 18443
learn = true
[[groups.uu.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443
'''


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    blockers = []
    for name in ("open_connection", "start_server"):
        blocker = AsyncMock(side_effect=AssertionError("控制台测试禁止监听或连接网络"))
        monkeypatch.setattr(asyncio, name, blocker)
        blockers.append(blocker)
    yield
    for blocker in blockers:
        blocker.assert_not_called()


def make_console_app(folder, *, verbose=False):
    source = SOURCE.replace("verbose = false", f"verbose = {str(verbose).lower()}")
    store = make_store(folder, source=source, filename="console.toml")
    return KiriApp(store.path, OfflineManager())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("running", [False, True])
def test_number_navigation_and_legacy_keys_preserve_configuration_and_runtime(
        config_dir, size, running):
    async def check():
        app = make_console_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            if running:
                await pilot.press("f5")
                await settle(app, pilot)
            draft, actual = app.store.snapshot, app.manager.config
            applied = tuple(app.manager.applied)
            selected = app.selected_row
            navigation = visible_text(app, "#bottom").splitlines()[0]
            for token in ("1 日志", "2 学习", "3 连接", "4 详情", "? 操作"):
                assert token in navigation
            for key, panel, focus in (
                    ("1", "log-view", "logs"),
                    ("2", "learning-view", "learning-table"),
                    ("3", "connections-view", "connection-table"),
                    ("4", "detail-view", "detail-view"),
                    ("?", "help-view", "more-actions"),
                    ("l", "log-view", "logs"),
                    ("b", "learning-view", "learning-table"),
                    ("c", "connections-view", "connection-table"),
                    ("i", "detail-view", "detail-view"),
                    ("p", "diff-view", "diff-view"),
                    ("h", "history-view", "history-table"),
                    ("t", "diagnostics-view" if running else "history-view",
                     "diagnostic-targets" if running else "history-table"),
                    ("1", "log-view", "logs")):
                await pilot.press(key)
                await settle(app, pilot)
                assert app.query_one("#bottom", ContentSwitcher).current == panel
                assert app.focused is app.query_one(f"#{focus}")
                assert app.query_one("#key-help").region.height == 1
                assert "\n" not in text(app, "#key-help")
                assert app.store.snapshot is draft and not app.store.dirty
                assert app.store.path.read_bytes() == disk
                assert app.manager.config is actual
                assert app.manager.running is running
                assert tuple(app.manager.applied) == applied
                assert not app.manager.servers and app.manager.stopped == 0
                assert app.selected_row == selected and len(app.screen_stack) == 1

    asyncio.run(check())


@pytest.mark.parametrize("context", ["service", "group", "routes", "search"])
def test_number_keys_type_into_inputs_without_switching_panels(config_dir, context):
    async def check():
        app = (make_app(config_dir, names=("one",)) if context in ("service", "group")
               else make_console_app(config_dir))
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            draft = app.store.snapshot
            main_screen = app.screen
            if context == "service":
                await pilot.press("a")
                editor = app.screen
                assert isinstance(editor, ServiceEditor)
                await fill_input(pilot, editor.query_one("#field-name", Input), "1234")
                await pilot.press("tab")
                await fill_input(
                    pilot, editor.query_one("#field-listen_port", Input), "12345")
                assert app.screen is editor and len(app.screen_stack) == 2
            else:
                if context == "group":
                    await pilot.press("g")
                    fields = ("group-name", "group-listen_port")
                elif context == "routes":
                    await pilot.press("o", "a")
                    assert app.query_one(RoutesEditor).editing_route
                    fields = ("route-match_host", "route-target_host", "route-target_port")
                else:
                    await pilot.press("slash")
                    fields = ("log-search",)
                bottom = app.query_one("#bottom", ContentSwitcher)
                current = bottom.current
                for index, field in enumerate(fields):
                    if index:
                        await pilot.press("tab")
                    await fill_input(pilot, app.query_one(f"#{field}", Input), "1234")
                    assert bottom.current == current
                    assert app.screen is main_screen and len(app.screen_stack) == 1
                if context == "search":
                    await pilot.press("space", "v", "space", "1", "2", "3", "4")
                    assert app.query_one("#log-search", Input).value == "1234 v 1234"
                    assert app._paused_logs is None
            assert not app.raw_logs
            assert app.store.snapshot is draft and not app.store.dirty
            assert app.store.path.read_bytes() == disk
            assert not app.manager.running and not app.manager.applied
            if context == "search":
                await pilot.press("escape")
            else:
                await cancel_form(app, pilot)
            if context in ("routes", "search"):
                await pilot.press("escape")
            assert app.focused is app.query_one("#services", DataTable)
            assert not app.editing_group and not app.editing_routes
            assert app.store.snapshot is draft

    asyncio.run(check())


@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("running", [False, True])
def test_v_only_changes_log_presentation_and_default_hides_info_details(
        config_dir, verbose, dirty, running):
    async def check():
        app = make_console_app(config_dir, verbose=verbose)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            if dirty:
                await pilot.press("space")
            if running:
                await pilot.press("f5")
            await settle(app, pilot)
            draft, actual = app.store.snapshot, app.manager.config
            original = app.store.text
            applied, stopped = tuple(app.manager.applied), app.manager.stopped
            assert app.manager.capture_details
            assert app.store.data["verbose"] is verbose
            assert not app.raw_logs
            app.manager.log("INFO", "raw-started", "uu", summary="ready-summary")
            app.manager.log("INFO", "fallback-message", "uu")
            app.manager.log("INFO", "hidden-detail", "uu", detail=True,
                            summary="hidden-summary")
            app.manager.log("ERROR", "raw-failed", "uu", detail=True,
                            summary="failure-summary")
            await pilot.press("1")
            concise = await log_text(app, pilot)
            assert "ready-summary" in concise and "fallback-message" in concise
            assert "failure-summary" in concise
            assert "raw-started" not in concise and "raw-failed" not in concise
            assert "hidden-detail" not in concise and "hidden-summary" not in concise
            assert any(event.message == "hidden-detail" for event in app.manager.logs)
            with patch.object(app.store, "set_verbose", side_effect=AssertionError(
                    "v 不得修改 verbose")), patch.object(
                    app.store, "save", side_effect=AssertionError("v 不得保存配置")):
                await pilot.press("v")
                await settle(app, pilot)
                assert app.raw_logs and "原始" in panel_metadata(app)
                raw = await log_text(app, pilot)
                for message in ("raw-started", "fallback-message", "hidden-detail",
                                "raw-failed"):
                    assert message in raw
                assert "ready-summary" not in raw and "failure-summary" not in raw
                assert "hidden-summary" not in raw
                await pilot.press("4", "v")
                assert app.raw_logs
                assert app.query_one("#bottom").current == "detail-view"
                await pilot.press("1", "v")
                await settle(app, pilot)
                assert not app.raw_logs and "简洁" in panel_metadata(app)
                assert await log_text(app, pilot) == concise
                assert app.store.snapshot is draft and app.store.text == original
                assert app.store.data["verbose"] is verbose
                assert app.store.dirty is dirty
                assert app.store.path.read_bytes() == disk
                assert app.manager.config is actual and app.manager.running is running
                assert tuple(app.manager.applied) == applied
                assert app.manager.stopped == stopped and not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("running", [False, True])
def test_space_selects_in_table_and_pauses_only_with_log_focus(config_dir, running):
    async def check():
        app = make_console_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            if running:
                await pilot.press("f5")
                await settle(app, pilot)
            assert app.focused is app.query_one("#services", DataTable)
            await pilot.press("space")
            await settle(app, pilot)
            assert app.store.enabled == [] and app.store.dirty
            assert app._paused_logs is None
            draft, actual = app.store.snapshot, app.manager.config
            applied = tuple(app.manager.applied)
            app.manager.log("INFO", "before-pause", "uu")
            await pilot.press("1", "space")
            await settle(app, pilot)
            assert app.focused is app.query_one("#logs", RichLog)
            assert app._paused_logs is not None
            assert "Space 继续" in visible_text(app, "#key-help")
            assert "已暂停" in panel_metadata(app)
            before = await log_text(app, pilot)
            app.manager.log("INFO", "arrived-while-paused", "uu")
            app._tick()
            assert await log_text(app, pilot) == before
            await pilot.press("z")
            assert app._paused_logs is None
            assert "arrived-while-paused" in await log_text(app, pilot)
            await pilot.press("space", "space")
            assert app._paused_logs is None
            assert "Space 暂停" in visible_text(app, "#key-help")
            assert app.store.snapshot is draft and app.store.enabled == []
            assert app.store.path.read_bytes() == disk
            assert app.manager.config is actual and app.manager.running is running
            assert tuple(app.manager.applied) == applied and not app.manager.servers
            await pilot.press("escape", "space")
            await settle(app, pilot)
            assert app.store.enabled == ["uu"] and not app.store.dirty
            assert app._paused_logs is None
            assert app.store.path.read_bytes() == disk

    asyncio.run(check())


def test_raw_export_retains_original_events_and_paused_search_scope(config_dir):
    async def check():
        app = make_console_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "original needle", "uu", summary="brief needle")
            app.manager.log("INFO", "detail needle", "uu", detail=True)
            app.manager.log("ERROR", "failure needle", "uu", detail=True)
            app.manager.log("INFO", "outside needle", "outside", detail=True)
            app.manager.log("INFO", "wrong-query", "uu")
            await pilot.press("1", "f", "slash", *"needle", "enter", "space", "v")
            await settle(app, pilot)
            assert app.raw_logs and app.filter_selected
            assert app._paused_logs is not None and app._log_query == "needle"
            retained = app._paused_logs
            assert "original needle" in await log_text(app, pilot)
            assert "detail needle" in await log_text(app, pilot)
            app.manager.log("ERROR", "too-late needle", "uu")
            await pilot.press("ctrl+e")
            await settle(app, pilot)
            exports = tuple((config_dir / "logs").glob("*.log"))
            assert len(exports) == 1
            exported = exports[0].read_text(encoding="utf-8")
            expected = tuple(event for event in retained
                             if event.service == "uu" and "needle" in event.message)
            assert exported.splitlines() == [str(event) for event in expected]
            assert len(expected) == 3
            assert "brief needle" not in exported and "too-late" not in exported
            assert "outside" not in exported and "wrong-query" not in exported
            await pilot.press("w", "ctrl+e")
            await settle(app, pilot)
            exports = tuple((config_dir / "logs").glob("*.log"))
            assert len(exports) == 2
            error_export, = (path for path in exports if path.read_text(
                encoding="utf-8") != exported)
            assert error_export.read_text(encoding="utf-8").splitlines() == [
                str(event) for event in expected if event.level == "ERROR"]
            assert app._paused_logs is retained
            assert app.store.path.read_bytes() == disk and not app.store.dirty
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())
