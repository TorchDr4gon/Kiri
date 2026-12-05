"""空闲刷新缓存、日志增量读取和成员列表更新的离线回归。"""

import asyncio
from collections import deque
from unittest.mock import patch

import pytest
from textual.widgets import ContentSwitcher, DataTable, RichLog

import kiri_tui
from kiri_core import ServiceSnapshot
from kiri_widgets import KeyboardChoice, MemberChecklist
from kiri_view import MainRow
from .tui import cancel_form, make_app, settle, text, visible_text


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (180, 60)])
def test_idle_refresh_reuses_models_but_keeps_selection_status_and_rates(config_dir, size):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1", "service2"]},
                       enabled=("service1",))
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app.manager.observed["service1"] = ServiceSnapshot(
                "service1", True, 1, 2, 1024, 2048, "")
            app.manager.bytes_up, app.manager.bytes_down = 1024, 2048
            app._tick()
            await pilot.pause()
            app.rates._time -= 1
            app.rates._services["service1"] = (0, 0)
            app.rates._total = (0, 0)
            app._tick()
            assert app.rates.total[0] > 0

            def unexpected(*args, **kwargs):
                pytest.fail("空闲刷新不应重建模型、行或 Rich 单元格")

            with patch.multiple(kiri_tui, service_views=unexpected,
                                group_views=unexpected, main_rows=unexpected,
                                state_text=unexpected, selection_text=unexpected):
                app._tick()
                assert app.rates.total == (0, 0)
                assert app.rates.services["service1"] == (0, 0)
                assert "↑ 0 B/s" in text(app, "#summary")
                summary = text(app, "#summary")
                assert len(summary.splitlines()) == (2 if size[0] < 112 else 1)
                assert "连接 1" in summary
                assert "↑ 0 B/s  ↓ 0 B/s" in summary
                assert "↑ 0 B/s  ↓ 0 B/s" in visible_text(app, "#summary")
                target = MainRow("service", "service2", "uu")
                app.refresh_view(select=target)
                assert app.selected_row == target
                app.error = "配置操作失败"
                app.refresh_view()
                assert "配置操作失败" in text(app, "#notice")
                assert app.has_class("has-error")
                assert "已保存" in text(app, "#save-state")
                app.error = ""
                app._set_busy(True)
                app._set_busy(False)
                app.refresh_view()
                assert "处理中" not in text(app, "#save-state")
                assert not app.has_class("has-error")
                selected = app.selected_row
                await pilot.press("shift+tab")
                runtime = app.query_one("#runtime-switch", KeyboardChoice)
                assert app.focused is app.query_one("#logs", RichLog)
                assert runtime.value == "on"
                await pilot.press("tab")
                assert app.focused is app.query_one("#services", DataTable)
                assert app.selected_row == selected
                await pilot.pause()

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_cache_invalidates_on_edits_stats_apply_reload_collapse_and_resize(config_dir, size):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1", "service2"],
                                          "overlap": ["service2"]})
        source = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.pause()
            with patch.object(kiri_tui, "service_views",
                              wraps=kiri_tui.service_views) as build:
                app.refresh_view(select=MainRow("group", "uu"))
                assert build.call_count == 0
                await pilot.press("left")
                assert build.call_count == 0
                assert MainRow("service", "service1", "uu") not in app._rows
                await pilot.press("space")
                await settle(app, pilot)
                assert build.call_count == 1
                assert len(app.manager.applied) == 0
                assert not app.manager.running
                group = MainRow("group", "uu")
                assert app._groups["uu"].enabled == 2
                assert app.selected_row == group
                await pilot.press("right")
                assert MainRow("service", "service1", "uu") in app._rows
                assert build.call_count == 1
                await pilot.press("f5")
                await settle(app, pilot)
                assert app.manager.running
                assert len(app.manager.applied) == 1
                assert build.call_count == 2
                assert app._groups["uu"].running == 2
                assert app.store.dirty
                assert app.store.path.read_bytes() == source
                app.manager.observed["service1"] = ServiceSnapshot(
                    "service1", True, 3, 4, 10, 20, "last-error")
                app._tick()
                assert build.call_count == 2
                assert app._groups["uu"].active == 3
                assert app._views["service1"].stats.last_error == "last-error"
                table = app.query_one("#services", DataTable)
                assert table.get_cell("service1", "active") == "3"
                running = app.manager.config
                await pilot.press("ctrl+s")
                await settle(app, pilot)
                assert build.call_count == 3
                assert app.manager.config is running
                assert len(app.manager.applied) == 1
                assert app._groups["uu"].running == 2
                assert app._groups["uu"].active == 3
                assert not app.store.dirty
                assert "待更新" not in text(app, "#summary")
                await pilot.press("r")
                await settle(app, pilot)
                assert build.call_count > 3
                reload_builds = build.call_count
                assert app.manager.running
                assert app.manager.config == app.store.validate()
                target = MainRow("service", "service2", "overlap")
                app.refresh_view(select=target)
                await pilot.pause()
                resized = (120, 36) if size[0] == 80 else (80, 24)
                await pilot.resize_terminal(*resized)
                await pilot.pause()
                assert app.selected_row == target
                assert build.call_count == reload_builds
                assert table.row_count == len(app._rows)
                assert len(app._cells) == len(app._rows) * len(app.COLUMNS)
                assert table.get_cell(app._row_keys[target], "name").plain.endswith(
                    "service2")
                assert table.max_scroll_x == 0

    asyncio.run(check())


def test_hidden_details_are_refreshed_when_opened_and_rates_return_to_zero(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            before = text(app, "#details-small")
            app.manager.observed["service1"] = ServiceSnapshot(
                "service1", False, 2, 3, 1024, 2048, "new-error")
            app.manager.bytes_up, app.manager.bytes_down = 1024, 2048
            app.rates._time -= 1
            app._tick()
            assert text(app, "#details-small") == before
            await pilot.press("i")
            assert "new-error" in text(app, "#details-small")
            assert "连接  2" in text(app, "#details-small")
            assert "速率 ↑ 0 B/s" not in text(app, "#details-small")
            app._tick()
            assert "速率 ↑ 0 B/s" in text(app, "#details-small")
            assert "速率 ↓ 0 B/s" in text(app, "#details-small")
            assert app.query_one("#bottom", ContentSwitcher).current == "detail-view"

    asyncio.run(check())


class ObservedEvents(deque):
    def __init__(self, values):
        super().__init__(values, maxlen=1000)
        self.visited = 0

    def __iter__(self):
        for event in super().__iter__():
            self.visited += 1
            yield event

    def __reversed__(self):
        for event in super().__reversed__():
            self.visited += 1
            yield event


def test_logs_skip_unchanged_history_consume_new_tail_and_replay_filter(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            for number in range(1000):
                app.manager.log("INFO", f"history-{number:04}",
                                "service1" if number % 2 else "service2")
            app._refresh_logs()
            await pilot.pause()
            events = app.manager.logs = ObservedEvents(app.manager.logs)
            log = app.query_one("#logs", RichLog)
            with patch.object(log, "write", wraps=log.write) as write:
                app._refresh_logs()
                assert events.visited == 0
                assert write.call_count == 0
                app.manager.log("INFO", "new-tail", "service1")
                app._refresh_logs()
                assert events.visited == 2
                assert write.call_count == 1
                app._refresh_logs()
                assert events.visited == 2
                assert write.call_count == 1
                await pilot.press("f")
                await pilot.pause()
                lines = "\n".join(line.text for line in log.lines)
                assert "new-tail" in lines
                assert "service1" in lines and "service2" not in lines
                assert "history-0001" in lines and "history-0002" not in lines
                assert events.visited > 2

    asyncio.run(check())


def test_logs_hidden_cursor_and_overflow_recover_to_retained_history(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "before-hidden", "service1")
            app._refresh_logs()
            await pilot.pause()
            sequence = app._log_sequence
            await pilot.press("?")
            for number in range(1002):
                app.manager.log("INFO", f"overflow-{number:04}", "service1")
            app._tick()
            assert app._log_sequence == sequence
            assert len(app.manager.logs) == 1000
            await pilot.press("l")
            await pilot.pause()
            log = app.query_one("#logs", RichLog)
            lines = "\n".join(line.text for line in log.lines)
            assert "before-hidden" not in lines
            assert "overflow-0000" not in lines
            assert "overflow-0001" not in lines
            assert "overflow-0002" in lines
            assert "overflow-1001" in lines
            assert app._log_sequence == app.manager.logs[-1].sequence
            assert len(log.lines) == 1000

    asyncio.run(check())


def test_member_prompts_update_only_changes_and_preserve_member_order(config_dir):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service3", "service1"]})
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("e", "tab")
            field = app.query_one("#group-members", MemberChecklist)
            assert field.selected == ("service3", "service1")
            with patch.object(field, "replace_option_prompt_at_index",
                              wraps=field.replace_option_prompt_at_index) as replace:
                await pilot.press("space")
                assert field.selected == ("service3",)
                assert replace.call_count == 1
                await pilot.press("ctrl+a")
                assert field.selected == ("service3", "service1", "service2")
                assert replace.call_count == 3
                await pilot.press("ctrl+a")
                assert replace.call_count == 3
                await pilot.press("ctrl+d")
                assert field.selected == ()
                assert replace.call_count == 6
                await pilot.press("ctrl+d")
                assert replace.call_count == 6
            await cancel_form(app, pilot)
            assert not app.store.dirty

    asyncio.run(check())
