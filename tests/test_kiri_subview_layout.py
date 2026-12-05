"""子界面空状态、窄屏表格及宽屏说明区的离线交互回归。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from textual.widgets import DataTable

from kiri_panels import DiagnosticsPanel
from .tui import make_app, settle, visible_text


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("子界面测试不得创建网络连接")))


@pytest.mark.parametrize("size", [(80, 24), (180, 60)])
def test_empty_history_explains_state_without_a_selectable_fake_version(config_dir, size):
    async def check():
        app = make_app(config_dir, names=("one",))
        source = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            draft = app.store.snapshot
            await pilot.press("h")
            table = app.query_one("#history-table", DataTable)
            for width, height in (size, (120, 36), (80, 24)):
                await pilot.resize_terminal(width, height)
                await settle(app, pilot)
                assert app.focused is table and table.row_count == 0
                assert not table.max_scroll_x
                assert "暂无历史版本" in visible_text(app, "#history-note")
                assert "自动保留此前版本" in visible_text(app, "#history-note")
                await pilot.press("enter")
                assert app.store.snapshot is draft
                assert app.store.path.read_bytes() == source
            await pilot.press("escape")
            assert app.focused.id == "services"
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", [(120, 36), (180, 60)])
def test_more_and_diagnostics_details_reflow_without_losing_focus_or_running_state(
        config_dir, size):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        source = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            runtime = app.manager.config
            for key, panel_id, list_id, detail_id in (
                    ("?", "help-view", "more-actions", "help-details"),
                    ("t", "diagnostics-view", "diagnostic-targets", "diagnostic-results")):
                await pilot.press(key)
                await pilot.pause()
                details = app.query_one(f"#{detail_id}")
                if key == "t":
                    app.query_one(DiagnosticsPanel).show_report(
                        "\n".join(f"诊断观察第 {index} 行" for index in range(50)))
                    details.focus()
                    await pilot.pause()
                focused = app.focused
                assert focused is (details if key == "t" else app.query_one(f"#{list_id}"))
                for width, height in (size, (80, 24), (180, 60)):
                    await pilot.resize_terminal(width, height)
                    await settle(app, pilot)
                    assert app.focused is focused
                    panel = app.query_one(f"#{panel_id}")
                    table = app.query_one(f"#{list_id}")
                    assert panel.content_region.contains_region(table.region)
                    assert panel.content_region.contains_region(details.region)
                    if width >= 160:
                        assert table.region.right == details.region.x
                        assert table.region.y == details.region.y
                    else:
                        assert table.region.bottom == details.region.y
                    if key == "t":
                        assert not table.max_scroll_x
                        await pilot.press("end")
                        await pilot.pause()
                        assert "诊断观察第 49 行" in visible_text(app, details)
                    assert app.manager.config is runtime and app.manager.running
                    assert len(app.manager.applied) == 1
                    assert app.store.path.read_bytes() == source
                await pilot.press("escape")
                assert app.focused.id == "services"
            assert not app.query_one(DiagnosticsPanel).running

    asyncio.run(check())
