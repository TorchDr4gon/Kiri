"""主屏上下文、精确焦点返回和逐层 Esc 的真实键盘回归；全程离线。"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from textual.containers import VerticalScroll
from textual.widgets import ContentSwitcher, DataTable, Input, OptionList, RichLog

import kiri_diagnostics
from kiri_core import ConnectionSnapshot
from kiri_learning import LearningSnapshot
from kiri_panels import DiagnosticsPanel
from kiri_tui import KiriApp
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import (
    OfflineManager, cell, choose, log_text, make_app, panel_metadata, settle, table,
    text, visible_text,
)


SIZES = ((80, 24), (120, 36))
SOURCE = '''enable = ["uu"]

[plain]
listen_port = 8443
target_host = "127.0.0.1"
target_port = 443

[groups.uu]
listen_port = 18443
learn = true

[[groups.uu.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443

[[groups.uu.services]]
match_host = "relay.example.test"
target_host = "192.0.2.11"
target_port = 443
'''
PANELS = (
    ("1", "log-view", "logs"),
    ("2", "learning-view", "learning-table"),
    ("3", "connections-view", "connection-table"),
    ("4", "detail-view", "detail-view"),
    ("p", "diff-view", "diff-view"),
    ("t", "diagnostics-view", "diagnostic-targets"),
    ("h", "history-view", "history-table"),
)
DETAILS = (
    ("2", "learning-view", "learning-table", "learning-details"),
    ("3", "connections-view", "connection-table", "connection-details"),
    ("t", "diagnostics-view", "diagnostic-targets", "diagnostic-results"),
)


@pytest.fixture(autouse=True)
def block_network_and_probes(monkeypatch):
    blockers = []
    for name in (
            "open_connection", "start_server",
            "create_subprocess_exec", "create_subprocess_shell"):
        blocker = AsyncMock(side_effect=AssertionError(
            "主屏交互测试禁止真实监听、网络和外部命令"))
        monkeypatch.setattr(asyncio, name, blocker)
        blockers.append(blocker)
    diagnose = AsyncMock(side_effect=AssertionError("导航不得隐式启动诊断"))
    monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
    blockers.append(diagnose)
    yield
    for blocker in blockers:
        blocker.assert_not_called()


@pytest.fixture
def navigation_app(config_dir, monkeypatch):
    store = make_store(config_dir, source=SOURCE, filename="navigation.toml")
    manager = OfflineManager()
    now = time.monotonic()
    long_host = ".".join(
        ("long-upstream-for-scrolling-navigation",) * 4 + ("example", "test"))
    connections = tuple(
        ConnectionSnapshot(
            number, "uu" if number == 1 else "plain",
            f"{long_host}:443", f"{long_host}:443", "api.example.test",
            "转发", "进行中", now - 2, 12.5, 50.0,
            123, 456, now, None)
        for number in (1, 2))
    learning = (
        LearningSnapshot(
            "uu", "candidate.example.test", 443, "192.0.2.99", "TCP失败", 1,
            "\n".join(
                ["TCP 未建连，只能查看观察结果"]
                + [f"诊断证据第 {index} 行" for index in range(20)]),
            False, None, now),
    )
    monkeypatch.setattr(manager, "connections_snapshot", lambda: connections)
    monkeypatch.setattr(
        manager, "learning_snapshot",
        lambda service=None: tuple(
            item for item in learning if service is None or item.service == service))
    return KiriApp(store.path, manager)


def current_panel(app):
    return app.query_one("#bottom", ContentSwitcher).current


def assert_main_geometry(app):
    """检查最终合成画面，不能用 Widget 原始内容替代裁切后的可见文字。"""
    for selector in (
            "#masthead", "#summary", "#services", "#panel-nav", "#bottom",
            "#key-help"):
        widget = app.query_one(selector)
        assert widget.display and widget.visible
        assert widget.region.width > 0 and widget.region.height > 0
        assert app.screen.region.contains_region(widget.region)
    masthead = app.query_one("#masthead")
    bottom = app.query_one("#bottom", ContentSwitcher)
    footer = app.query_one("#key-help")
    assert masthead.region.height == 1
    assert len(app.query("#runtime-switch")) == 1
    assert app.query_one("#runtime-switch", KeyboardChoice).region.height == 1
    assert footer.region.height == 1
    assert bottom.region.bottom <= footer.region.y
    assert table(app).region.right == bottom.region.right
    assert not list(app.query("#bottom-label"))
    visible_navigation = visible_text(app, "#panel-nav")
    for token in ("1 日志", "2 学习", "3 连接", "4 详情", "? 更多"):
        assert token in visible_navigation
    assert str(bottom.border_title) in visible_text(app, bottom).splitlines()[0]
    assert panel_metadata(app)
    assert visible_text(app, footer).strip()
    assert "\n" not in text(app, "#key-help")


def remember_state(app):
    return (
        app.store.snapshot, app.store.path.read_bytes(),
        app.manager.config, app.manager.running,
        tuple(app.manager.applied), app.manager.stopped, app.selected_row,
    )


def assert_unchanged(app, state):
    draft, disk, runtime, running, applied, stopped, selected = state
    assert app.store.snapshot is draft
    assert app.store.path.read_bytes() == disk
    assert app.manager.config is runtime
    assert app.manager.running is running
    assert tuple(app.manager.applied) == applied
    assert app.manager.stopped == stopped
    assert not app.manager.servers
    assert app.selected_row == selected
    assert len(app.screen_stack) == 1


async def start_offline(app, pilot):
    app._refresh_timer.stop()
    await pilot.press("f5")
    await settle(app, pilot)
    assert app.manager.running
    await choose(app, pilot, "group", "uu")


@pytest.mark.parametrize("size", SIZES)
def test_contextual_filter_only_changes_logs_and_connections(navigation_app, size):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            await start_offline(app, pilot)
            state = remember_state(app)
            for key, panel, _ in (*PANELS, ("?", "help-view", "more-actions")):
                await pilot.press(key)
                await settle(app, pilot)
                assert current_panel(app) == panel
                before = app.filter_selected
                await pilot.press("f")
                await pilot.pause()
                allowed = panel in ("log-view", "connections-view")
                assert app.filter_selected is (not before if allowed else before)
                assert current_panel(app) == panel
                assert_unchanged(app, state)
                assert_main_geometry(app)

            await pilot.press("1", "f")
            assert app.filter_selected
            await pilot.press("3")
            assert app.query_one("#connection-table", DataTable).row_count == 1
            await pilot.press("f")
            assert not app.filter_selected
            assert app.query_one("#connection-table", DataTable).row_count == 2
            assert_unchanged(app, state)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_search_keeps_navigation_characters_and_protects_draft_actions(
        navigation_app, size):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await choose(app, pilot, "group", "uu")
            await pilot.press("space")
            changed = app.store.text
            await pilot.press("u")
            assert not app.store.dirty and app.store.enabled == ["uu"]
            state = remember_state(app)
            await pilot.press("slash")
            search = app.query_one("#log-search", Input)
            typed = "1234lbcipthfuvwx?"
            await pilot.press(*typed)
            assert app.focused is search
            assert search.value == typed
            assert current_panel(app) == "log-view"
            assert not app.raw_logs and not app.filter_selected
            assert not app.errors_only and app._paused_logs is None
            await pilot.press("ctrl+y")
            await settle(app, pilot)
            assert app.focused is search
            assert current_panel(app) == "log-view"
            assert_unchanged(app, state)
            await pilot.press("u")
            assert app.focused is search
            assert search.value.endswith("u")
            assert_unchanged(app, state)
            await pilot.press("ctrl+l")
            await settle(app, pilot)
            assert app.focused is search
            assert app.store.data["groups"]["uu"]["learn"] is True
            assert_unchanged(app, state)
            await pilot.press("escape", "escape", "ctrl+y")
            assert app.focused is table(app)
            assert app.store.text == changed and app.store.enabled == []
            await pilot.press("u")
            assert not app.store.dirty and app.store.enabled == ["uu"]
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("running", [False, True])
def test_ctrl_s_in_search_explicitly_saves_and_keeps_search_focus_and_runtime(
        navigation_app, size, running):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            if running:
                await start_offline(app, pilot)
            await choose(app, pilot, "service", "plain")
            original = app.store.path.read_bytes()
            await pilot.press("space")
            await settle(app, pilot)
            assert app.store.dirty
            draft = app.store.text
            runtime = app.manager.config
            applied = tuple(app.manager.applied)
            stopped = app.manager.stopped
            selected = app.selected_row
            await pilot.press("slash", *"needle", "ctrl+s")
            await settle(app, pilot)
            search = app.query_one("#log-search", Input)
            assert app.focused is search and search.display
            assert search.value == app._log_query == "needle"
            assert current_panel(app) == "log-view"
            assert not app.store.dirty and app.store.text == draft
            assert app.store.path.read_bytes() != original
            assert "保存" in text(app, "#notice")
            assert app.manager.config is runtime
            assert app.manager.running is running
            assert tuple(app.manager.applied) == applied
            assert app.manager.stopped == stopped and not app.manager.servers
            assert app.selected_row == selected and len(app.screen_stack) == 1
            assert app.query_one("#runtime-switch", KeyboardChoice).value == (
                "on" if running else "off")
            assert_main_geometry(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("query", ["", "needle"])
@pytest.mark.parametrize("submit", [False, True], ids=["search-input", "log-focus"])
def test_escape_closes_open_search_before_returning_to_main_list(
        navigation_app, size, query, submit):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("down")
            state = remember_state(app)
            app.manager.log("INFO", "needle included", "uu")
            app.manager.log("INFO", "other included after clear", "uu")
            await pilot.press("slash", *query)
            search = app.query_one("#log-search", Input)
            logs = app.query_one("#logs", RichLog)
            assert search.display
            if submit:
                await pilot.press("enter")
                assert app.focused is logs
            else:
                assert app.focused is search
            await pilot.press("escape")
            await pilot.pause()
            assert app.focused is logs
            assert current_panel(app) == "log-view"
            assert search.value == "" and app._log_query == ""
            assert not search.display
            assert not app.has_class("searching-logs")
            assert "other included after clear" in await log_text(app, pilot)
            assert_unchanged(app, state)
            assert_main_geometry(app)
            await pilot.press("escape")
            assert app.focused is table(app)
            assert current_panel(app) == "log-view"
            assert_unchanged(app, state)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("enable = []\n", "选择"),
        (
            'enable = ["plain"]\n[plain]\nlisten_port = 8443\n'
            'target_host = "127.0.0.1"\ntarget_port = 443\n',
            "SOCKS5",
        ),
        (SOURCE.replace("listen_port = 18443", "listen_port = 0"), "配置"),
        ("enable = [\n", "配置"),
    ],
    ids=["empty-selection", "tcp-entry", "invalid-config", "unreadable-config"],
)
def test_learning_always_opens_with_a_read_only_context_reason(
        config_dir, size, source, reason):
    async def check():
        path = config_dir / "learning-context.toml"
        path.write_text(source, encoding="utf-8")
        app = KiriApp(path, OfflineManager())
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            state = remember_state(app)
            await pilot.press("2")
            await settle(app, pilot)
            assert current_panel(app) == "learning-view"
            learning = app.query_one("#learning-table", DataTable)
            assert app.focused is learning and learning.row_count == 0
            assert reason in text(app, "#learning-detail")
            assert reason in visible_text(app, "#learning-details")
            for key in ("space", "s", "a", "ctrl+l"):
                await pilot.press(key)
                await settle(app, pilot)
                assert app.focused is learning
                assert current_panel(app) == "learning-view"
                assert_unchanged(app, state)
            assert_main_geometry(app)
            await pilot.press("escape")
            assert app.focused is table(app)
            assert_unchanged(app, state)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("close_key", ["?", "escape"])
@pytest.mark.parametrize(
    ("open_key", "tabs", "origin_id"),
    [
        ("1", ("escape",), "services"),
        ("1", ("escape", "shift+tab"), "runtime-switch"),
        ("1", (), "logs"),
        ("2", ("tab",), "learning-details"),
        ("3", ("tab",), "connection-details"),
        ("t", ("tab",), "diagnostic-results"),
    ],
    ids=["main-table", "runtime-switch", "logs", "learning-detail",
         "connection-detail", "diagnostic-detail"],
)
def test_more_is_temporary_and_restores_the_exact_previous_focus(
        navigation_app, size, close_key, open_key, tabs, origin_id):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            await start_offline(app, pilot)
            await pilot.press("down", open_key, *tabs)
            origin = app.query_one(f"#{origin_id}")
            assert app.focused is origin
            before = current_panel(app)
            state = remember_state(app)
            await pilot.press("?")
            await pilot.pause()
            help_view = app.query_one("#help-view")
            actions = app.query_one("#more-actions", OptionList)
            details = app.query_one("#help-details", VerticalScroll)
            assert current_panel(app) == "help-view"
            assert app.focused is actions and details.scroll_y == 0
            assert actions.highlighted is not None
            assert actions.option_count == 14
            assert help_view.content_region.contains_region(actions.region)
            assert help_view.content_region.contains_region(details.region)
            assert text(app, "#help-content").strip()
            assert_main_geometry(app)
            first = actions.highlighted
            await pilot.press("end")
            await pilot.pause()
            assert actions.highlighted > first
            assert app.focused is actions
            assert actions.is_vertical_scroll_end
            await pilot.press("tab")
            assert app.focused is details
            await pilot.press("end")
            await pilot.pause()
            assert details.is_vertical_scroll_end
            await pilot.press(close_key)
            await pilot.pause()
            assert current_panel(app) == before
            assert app.focused is origin
            assert_unchanged(app, state)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize(("key", "panel", "focus"), PANELS)
def test_direct_navigation_from_more_discards_its_previous_return_target(
        navigation_app, size, key, panel, focus):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            await start_offline(app, pilot)
            state = remember_state(app)
            await pilot.press("3", "tab")
            assert app.focused is app.query_one("#connection-details")
            await pilot.press("?", key)
            await settle(app, pilot)
            assert current_panel(app) == panel
            assert app.focused is app.query_one(f"#{focus}")
            await pilot.press("escape")
            assert app.focused is table(app)
            assert current_panel(app) == panel
            await pilot.press("escape")
            assert app.focused is table(app)
            assert current_panel(app) == panel
            await pilot.press("?", "?")
            assert app.focused is table(app)
            assert current_panel(app) == panel
            assert_unchanged(app, state)
            assert_main_geometry(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize(
    ("key", "tabs", "panel", "focus"),
    [
        ("1", (), "log-view", "logs"),
        ("2", ("tab",), "learning-view", "learning-details"),
        ("3", ("tab",), "connections-view", "connection-details"),
        ("p", (), "diff-view", "diff-view"),
    ],
    ids=["logs", "learning-detail", "connection-detail", "draft-diff"],
)
def test_more_rules_entry_manages_the_selected_group_inline_and_restores_its_panel(
        navigation_app, size, key, tabs, panel, focus):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await choose(app, pilot, "group", "uu")
            await pilot.press(key, *tabs)
            assert current_panel(app) == panel
            assert app.focused is app.query_one(f"#{focus}")
            state = remember_state(app)
            screen = app.screen
            await pilot.press("?")
            assert current_panel(app) == "help-view"
            actions = app.query_one("#more-actions", OptionList)
            assert any(
                "规则" in actions.get_option_at_index(index).prompt.plain
                for index in range(actions.option_count))
            await pilot.press("o")
            await settle(app, pilot)
            assert app.editing_routes
            assert app.screen is screen and len(app.screen_stack) == 1
            assert current_panel(app) == panel
            assert app.query_one("#routes-form").display
            assert not app.query_one("#bottom").display
            assert not app.query_one("#panel-nav").display
            routes = app.query_one("#routes-list", OptionList)
            assert app.focused is routes and routes.option_count == 2
            assert "uu" in visible_text(app, "#routes-title")
            for target in ("api.example.test", "relay.example.test"):
                assert target in visible_text(app, routes)
            assert app.screen.region.contains_region(routes.region)
            assert_unchanged(app, state)
            await pilot.press("escape")
            await settle(app, pilot)
            assert not app.editing_routes
            assert current_panel(app) == panel
            assert app.focused is table(app)
            assert app.selected_row.name == "uu" or app.selected_row.group == "uu"
            draft, disk, runtime, running, applied, stopped, _ = state
            assert app.store.snapshot is draft and not app.store.dirty
            assert app.store.path.read_bytes() == disk
            assert app.manager.config is runtime
            assert app.manager.running is running
            assert tuple(app.manager.applied) == applied
            assert app.manager.stopped == stopped and not app.manager.servers
            await pilot.press("?", "?")
            assert current_panel(app) == panel and app.focused is table(app)
            assert_main_geometry(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize(("key", "panel", "table_id", "details_id"), DETAILS)
def test_detail_escape_first_returns_to_its_own_table_then_main_list(
        navigation_app, size, key, panel, table_id, details_id):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            await start_offline(app, pilot)
            await pilot.press("down", key)
            if panel == "diagnostics-view":
                app.query_one(DiagnosticsPanel).show_report(
                    "\n".join(f"离线诊断结果第 {index} 行" for index in range(25)))
            local_table = app.query_one(f"#{table_id}", DataTable)
            assert app.focused is local_table
            cursor = local_table.cursor_coordinate
            state = remember_state(app)
            await pilot.press("tab", "end")
            await pilot.pause()
            details = app.query_one(f"#{details_id}", VerticalScroll)
            assert app.focused is details
            assert details.max_scroll_y > 0 and details.is_vertical_scroll_end
            assert_main_geometry(app)
            await pilot.press("escape")
            assert app.focused is local_table
            assert current_panel(app) == panel
            assert local_table.cursor_coordinate == cursor
            assert_unchanged(app, state)
            await pilot.press("escape")
            assert app.focused is table(app)
            assert current_panel(app) == panel
            assert_unchanged(app, state)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_native_tab_order_preserves_panel_selection_and_returns_through_runtime(
        navigation_app, size):
    async def check():
        app = navigation_app
        details_by_panel = {panel: detail for _, panel, _, detail in DETAILS}
        async with app.run_test(size=size) as pilot:
            await start_offline(app, pilot)
            await pilot.press("down")
            state = remember_state(app)
            for key, panel, focus in PANELS:
                await pilot.press(key, "escape", "shift+tab")
                assert app.focused is app.query_one("#runtime-switch", KeyboardChoice)
                order = ["services", focus]
                if panel in details_by_panel:
                    order.append(details_by_panel[panel])
                order.append("runtime-switch")
                for widget_id in order:
                    await pilot.press("tab")
                    assert app.focused is app.query_one(f"#{widget_id}")
                    assert current_panel(app) == panel
                for widget_id in reversed(order[:-1]):
                    await pilot.press("shift+tab")
                    assert app.focused is app.query_one(f"#{widget_id}")
                assert_unchanged(app, state)
                assert_main_geometry(app)

    asyncio.run(check())


def short_paused_timers(app, monkeypatch):
    """使用真实 Textual Timer，先暂停以确定性地观察提示，再加速自动清除。"""
    timers = []
    original = app.set_timer

    def create_timer(interval, callback, **kwargs):
        timer = original(0.05, callback, **kwargs)
        timer.pause()
        timers.append(timer)
        return timer

    monkeypatch.setattr(app, "set_timer", create_timer)
    return timers


@pytest.mark.parametrize("size", SIZES)
def test_save_success_feedback_expires_without_starting_or_stopping_kiri(
        config_dir, monkeypatch, size):
    async def check():
        app = make_app(config_dir, names=("one",))
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            timers = short_paused_timers(app, monkeypatch)
            await pilot.press("space", "ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty and app.store.path.read_bytes() != disk
            notice = visible_text(app, "#notice")
            assert "保存" in notice and app.has_class("has-feedback")
            assert timers, "保存成功提示必须设置自动清除"
            assert not app.manager.running and not app.manager.applied
            assert app.query_one("#runtime-switch", KeyboardChoice).value == "off"
            saved = app.store.path.read_bytes()
            for timer in timers:
                timer.resume()
            await pilot.pause(0.15)
            assert not app.has_class("has-feedback")
            assert not text(app, "#notice")
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running and len(app.manager.applied) == 1
            assert app.query_one("#runtime-switch", KeyboardChoice).value == "on"
            await pilot.press("f5")
            await settle(app, pilot)
            assert not app.manager.running and app.manager.stopped == 1
            assert app.query_one("#runtime-switch", KeyboardChoice).value == "off"
            assert app.store.path.read_bytes() == saved

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_error_feedback_survives_timers_and_panel_escape_until_main_escape(
        navigation_app, monkeypatch, size):
    async def check():
        app = navigation_app

        def fail_export(events):
            raise PermissionError("测试目录不可写")

        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            timers = short_paused_timers(app, monkeypatch)
            monkeypatch.setattr(app, "_write_log_export", fail_export)
            state = remember_state(app)
            app.manager.log("INFO", "可导出的离线日志", "uu")
            await pilot.press("1", "ctrl+e")
            await settle(app, pilot)
            message = text(app, "#notice")
            assert "日志导出失败" in message and "测试目录不可写" in message
            for timer in timers:
                timer.resume()
            await pilot.pause(0.15)
            assert text(app, "#notice") == message
            assert app.has_class("has-feedback")
            await pilot.press("3", "escape")
            assert app.focused is table(app)
            assert text(app, "#notice") == message
            assert_main_geometry(app)
            await pilot.press("escape")
            assert app.focused is table(app)
            assert not app.has_class("has-feedback")
            assert not text(app, "#notice")
            assert_unchanged(app, state)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["service", "group", "route"])
def test_delete_feedback_names_the_target_and_exposes_keyboard_undo(
        navigation_app, size, kind):
    async def check():
        app = navigation_app
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            row = next(row for row in app._rows if row.kind == kind)
            await choose(app, pilot, row.kind, row.name, row.group)
            original = app.store.text
            disk = app.store.path.read_bytes()
            await pilot.press("d")
            await settle(app, pilot)
            assert app.store.dirty
            if kind == "service":
                assert row.name not in app.store.names
                assert row in app._rows and cell(app, row, "state") == "未运行"
                await pilot.press("p")
                assert "-[plain]" in text(app, "#draft-diff")
                await pilot.press("escape")
            else:
                assert row not in app._rows
            notice = visible_text(app, "#notice")
            assert "删除" in notice and "撤销" in notice and "u" in notice
            label = "api.example.test" if kind == "route" else row.name
            assert label in text(app, "#notice")
            assert app.focused is table(app)
            assert not app.manager.running and not app.manager.applied
            assert_main_geometry(app)
            await pilot.press("u")
            await settle(app, pilot)
            assert row in app._rows
            assert app.store.text == original and not app.store.dirty
            assert app.store.path.read_bytes() == disk

    asyncio.run(check())


def test_panel_context_changes_keep_cached_rows_and_incremental_log_display(
        navigation_app):
    async def check():
        app = navigation_app
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "已渲染的日志尾部", "uu")
            await pilot.press("1")
            await pilot.pause()
            logs = app.query_one("#logs", RichLog)
            assert "已渲染的日志尾部" in await log_text(app, pilot)
            state = remember_state(app)
            with (
                patch.object(table(app), "clear", side_effect=AssertionError(
                    "仅切换上下文不应重建主列表")),
                patch.object(logs, "clear", side_effect=AssertionError(
                    "未改变日志筛选不应清空日志")),
                patch.object(logs, "write", side_effect=AssertionError(
                    "未新增事件不应重复写入日志")),
            ):
                await pilot.press(
                    "3", "tab", "escape", "escape", "?", "?",
                    "1", "escape", "shift+tab", "tab", "tab")
                app._tick()
                await settle(app, pilot)
                assert app.focused is logs
                assert current_panel(app) == "log-view"
                assert_unchanged(app, state)

    asyncio.run(check())
