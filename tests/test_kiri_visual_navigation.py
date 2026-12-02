"""主屏导航的当前面板、可见几何及焦点回归；全程离线。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from rich.text import Text
from textual.widgets import ContentSwitcher, DataTable, OptionList, RichLog, Static

import kiri_diagnostics
from kiri_tui import KiriApp
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import OfflineManager, panel_metadata, settle, text, visible_text


PANELS = (
    ("log-view", "1", "日志"),
    ("learning-view", "2", "学习"),
    ("connections-view", "3", "连接"),
    ("detail-view", "4", "详情"),
    ("help-view", "?", "更多"),
)
ADVANCED_PANELS = {
    "diff-view": "差异",
    "diagnostics-view": "诊断",
    "history-view": "历史",
}


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("导航测试不得创建监听或网络连接")))


@pytest.fixture
def navigation_app(config_dir):
    store = make_store(config_dir, filename="visual-navigation.toml", source=(
        'enable = ["uu"]\n'
        '[groups.uu]\nlisten_port = 18443\nlearn = true\n'
        '[[groups.uu.services]]\nmatch_host = "api.example.test"\n'
        'target_host = "192.0.2.10"\ntarget_port = 443\n'))
    return KiriApp(store.path, OfflineManager())


def assert_current_panel(app):
    navigation = app.query_one("#panel-nav", Static)
    assert not navigation.can_focus
    rendered = navigation.content
    assert isinstance(rendered, Text)
    current = app.query_one("#bottom", ContentSwitcher).current
    active_panel = "help-view" if current in ADVANCED_PANELS else current
    positions = []
    for panel, key, label in PANELS:
        token = f"{key} {label}"
        offset = rendered.plain.index(token)
        positions.append(offset)
        for index in range(offset, offset + len(token)):
            highlighted = rendered.get_style_at_offset(
                app.console, index).bgcolor is not None
            assert highlighted is (panel == active_panel)
    assert positions == sorted(positions)
    assert len(rendered.plain.split()) == 10
    title = ADVANCED_PANELS.get(current) or next(
        label for panel, _, label in PANELS if panel == current)
    assert app.query_one("#bottom", ContentSwitcher).border_title == title


def assert_visible_layout(app):
    for selector in (
            "#masthead", "#summary", "#services", "#panel-nav",
            "#bottom", "#key-help"):
        widget = app.query_one(selector)
        assert widget.visible and widget.display
        assert widget.region.width > 0 and widget.region.height > 0
        assert app.screen.region.contains_region(widget.region)
    masthead = app.query_one("#masthead")
    assert masthead.region.height == 1
    assert masthead.content_region.height == 1
    assert app.query_one("#summary").region.height == 2
    services = app.query_one("#services", DataTable)
    navigation = app.query_one("#panel-nav", Static)
    bottom = app.query_one("#bottom", ContentSwitcher)
    help_line = app.query_one("#key-help")
    assert services.region.height >= 6
    assert services.region.x == bottom.region.x
    assert services.region.right == bottom.region.right
    assert services.region.bottom <= navigation.region.y
    assert navigation.region.height == 1
    assert navigation.content.cell_len <= navigation.content_region.width
    assert not list(app.query("#bottom-label"))
    assert navigation.region.bottom <= bottom.region.y
    assert bottom.region.bottom <= help_line.region.y
    assert help_line.region.height == 1
    assert "\n" not in text(app, "#key-help")
    assert "\n" not in panel_metadata(app)
    assert panel_metadata(app)
    assert bottom.content_region.height >= 5
    current = app.query_one(f"#{bottom.current}")
    assert current.visible and current.region.height >= 5
    assert bottom.content_region.contains_region(current.region)
    if bottom.current == "log-view":
        assert app.query_one("#logs", RichLog).region.height >= 5
    elif bottom.current == "help-view":
        actions = app.query_one("#more-actions", OptionList)
        details = app.query_one("#help-details")
        assert actions.scroll_y == 0
        assert actions.option_count == 14 and actions.highlighted is not None
        assert current.content_region.contains_region(actions.region)
        assert current.content_region.contains_region(details.region)
        assert actions.region.bottom <= details.region.y
        assert text(app, "#help-content").strip()
        assert visible_text(app, actions).strip()
    visible_navigation = visible_text(app, navigation)
    for _, key, label in PANELS:
        assert f"{key} {label}" in visible_navigation
    visible_bottom = visible_text(app, bottom).splitlines()
    assert str(bottom.border_title) in visible_bottom[0]
    assert panel_metadata(app).split(" · ")[0] in visible_bottom[-1]


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_navigation_and_resize_preserve_focus_draft_and_stopped_runtime(
        navigation_app, size):
    async def check():
        app = navigation_app
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            services = app.query_one("#services", DataTable)
            assert app.focused is services
            await pilot.press("space")
            await settle(app, pilot)
            draft = app.store.snapshot
            original_text = app.store.text
            assert app.store.dirty
            assert app.store.enabled == []
            selected = app.selected_row

            def unchanged():
                assert app.store.snapshot is draft
                assert app.store.text == original_text
                assert app.store.path.read_bytes() == disk
                assert app.store.dirty
                assert not app.manager.running and not app.manager.applied
                assert not app.manager.servers and app.manager.stopped == 0
                assert app.query_one("#runtime-switch", KeyboardChoice).value == "off"
                assert app.selected_row == selected
                assert len(app.screen_stack) == 1

            for key, panel, focus in (
                    ("l", "log-view", "logs"),
                    ("c", "connections-view", "connection-table"),
                    ("b", "learning-view", "learning-table"),
                    ("i", "detail-view", "detail-view"),
                    ("p", "diff-view", "diff-view"),
                    ("h", "history-view", "history-table"),
                    ("?", "help-view", "more-actions"),
                    ("l", "log-view", "logs")):
                await pilot.press(key)
                await settle(app, pilot)
                assert app.query_one("#bottom", ContentSwitcher).current == panel
                focused = app.query_one(f"#{focus}")
                assert app.focused is focused
                assert_current_panel(app)
                assert_visible_layout(app)
                unchanged()

                resized = (120, 36) if app.size.height < 30 else (80, 24)
                await pilot.resize_terminal(*resized)
                await settle(app, pilot)
                assert app.focused is focused
                assert app.query_one("#bottom", ContentSwitcher).current == panel
                assert_current_panel(app)
                assert_visible_layout(app)
                unchanged()

            await pilot.press("t")
            await settle(app, pilot)
            assert app.query_one("#bottom", ContentSwitcher).current == "log-view"
            assert app.focused is app.query_one("#logs", RichLog)
            assert_current_panel(app)
            assert_visible_layout(app)
            unchanged()

            await pilot.press("escape", "shift+tab")
            runtime = app.query_one("#runtime-switch", KeyboardChoice)
            assert app.focused is runtime
            resized = (120, 36) if app.size.height < 30 else (80, 24)
            await pilot.resize_terminal(*resized)
            await settle(app, pilot)
            assert app.focused is runtime
            await pilot.press("tab")
            assert app.focused is services
            await pilot.press("tab")
            assert app.focused is app.query_one("#logs", RichLog)
            assert_current_panel(app)
            assert_visible_layout(app)
            unchanged()

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_diagnostic_navigation_only_views_an_already_running_offline_entry(
        navigation_app, monkeypatch, size):
    async def check():
        app = navigation_app
        diagnose = AsyncMock(
            side_effect=AssertionError("切换诊断面板不得自动发起诊断"))
        monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            runtime = app.manager.config
            applied = tuple(app.manager.applied)
            draft = app.store.snapshot
            selected = app.selected_row
            await pilot.press("t")
            await settle(app, pilot)
            assert app.query_one("#bottom", ContentSwitcher).current == "diagnostics-view"
            targets = app.query_one("#diagnostic-targets", DataTable)
            assert app.focused is targets
            assert_current_panel(app)
            assert_visible_layout(app)
            resized = (120, 36) if size == (80, 24) else (80, 24)
            await pilot.resize_terminal(*resized)
            await settle(app, pilot)
            assert app.focused is targets
            assert app.query_one("#bottom", ContentSwitcher).current == "diagnostics-view"
            assert_current_panel(app)
            assert_visible_layout(app)
            diagnose.assert_not_awaited()
            assert app.manager.config is runtime and app.manager.running
            assert tuple(app.manager.applied) == applied
            assert app.manager.stopped == 0 and not app.manager.servers
            assert app.store.snapshot is draft and not app.store.dirty
            assert app.store.path.read_bytes() == disk
            assert app.selected_row == selected and len(app.screen_stack) == 1

    asyncio.run(check())
