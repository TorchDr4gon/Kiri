"""面板、搜索、历史恢复和诊断取消的离线键盘回归。"""

import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from textual.containers import VerticalScroll
from textual.widgets import ContentSwitcher, DataTable, Input

import kiri_diagnostics
from kiri_core import ConnectionSnapshot
from kiri_diagnostics import DiagnosticReport, ProbeResult
from kiri_forms import RoutesEditor
from kiri_learning import LearningSnapshot
from kiri_panels import DiagnosticsPanel, LearnPanel
from kiri_tui import KiriApp
from .helpers import make_store
from .tui import OfflineManager, fill_input, log_text, make_app, settle, text, visible_text


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("界面测试禁止创建网络连接")))


def test_undo_redo_and_disk_history_restore_only_change_draft(config_dir):
    async def check():
        app = make_app(config_dir, names=("one",))
        source = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("space")
            assert app.store.enabled == ["one"]
            await pilot.press("u")
            assert not app.store.dirty and app.store.enabled == []
            await pilot.press("ctrl+y")
            assert app.store.enabled == ["one"]
            assert app.store.path.read_bytes() == source
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            current = app.store.path.read_bytes()
            assert current != source and not app.store.dirty
            assert len(app.store.history()) == 1
            await pilot.press("h")
            assert app.focused is app.query_one("#history-table", DataTable)
            await pilot.press("enter")
            await settle(app, pilot)
            assert app.store.enabled == []
            assert app.store.dirty
            assert app.store.path.read_bytes() == current
            assert not app.manager.running and not app.manager.applied
            assert app.query_one("#bottom", ContentSwitcher).current == "diff-view"
            await pilot.press("u")
            assert app.store.enabled == ["one"] and not app.store.dirty

    asyncio.run(check())


def test_keyword_search_combines_with_filters_and_export(config_dir):
    async def check():
        app = make_app(config_dir, names=("one",))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "Needle normal", "one")
            app.manager.log("ERROR", "NEEDLE failure", "one")
            app.manager.log("ERROR", "other failure", "one")
            await pilot.press("slash", *"needle")
            assert app.focused is app.query_one("#log-search", Input)
            lines = await log_text(app, pilot)
            assert "Needle normal" in lines and "NEEDLE failure" in lines
            assert "other failure" not in lines
            await pilot.press("enter", "w", "ctrl+e")
            await settle(app, pilot)
            output = next((config_dir / "logs").glob("*.log")).read_text(encoding="utf-8")
            assert "NEEDLE failure" in output and "Needle normal" not in output
            assert "other failure" not in output
            await pilot.press("slash", "escape")
            assert not app._log_query
            assert "other failure" in await log_text(app, pilot)
            assert not app.store.dirty and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (180, 60)])
def test_connections_panel_shows_timing_route_and_counters(config_dir, monkeypatch, size):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        record = ConnectionSnapshot(
            number=7, service="one", requested="api.example:443",
            target="upstream-with-a-long-name.example.test:9443", route="api-rule", phase="转发",
            result="进行中", started_at=time.monotonic() - 2,
            connect_ms=12.5, first_byte_ms=50.0, bytes_up=123,
            bytes_down=456, last_activity=time.monotonic(), finished_at=None)
        monkeypatch.setattr(app.manager, "connections_snapshot", lambda: (record,))
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            await pilot.press("c")
            table = app.query_one("#connection-table", DataTable)
            assert app.focused is table and table.row_count == 1
            details = text(app, "#connection-detail")
            assert "api-rule" in details and "12.5 ms" in details
            assert "50.0 ms" in details and "123 B" in details and "456 B" in details
            assert not table.max_scroll_x
            assert sum(column.get_render_width(table) for column in table.ordered_columns) == (
                table.scrollable_content_region.width)
            if size[0] >= 120:
                assert record.target in visible_text(app, table)
            await pilot.press("enter")
            for width, height in ((120, 36), (80, 24), size):
                await pilot.resize_terminal(width, height)
                await settle(app, pilot)
                assert app.focused.id == "connection-details"
                assert table.cursor_row == 0 and table.row_count == 1
                assert table.get_cell_at((0, 3)).plain == record.target
                assert sum(column.get_render_width(table) for column in table.ordered_columns) == (
                    table.scrollable_content_region.width)
                assert not table.max_scroll_x
                details = app.query_one("#connection-details")
                if width >= 160:
                    assert table.region.right == details.region.x
                    assert table.region.y == details.region.y
                else:
                    assert table.region.bottom == details.region.y
            assert len(app.screen_stack) == 1

    asyncio.run(check())


def test_connection_details_shrink_and_scroll_above_footer_with_notice(
        config_dir, monkeypatch):
    async def check():
        app = make_app(
            config_dir, names=tuple(f"service{index}" for index in range(8)),
            enabled=("service0",))
        # 使用合法长域名覆盖详情换行和滚动。
        host = ".".join(
            ("upstream-service-with-a-long-dns-label",) * 4 + ("example", "test"))
        record = ConnectionSnapshot(
            7, "service0", f"{host}:443", "127.0.0.1:443", "api-rule",
            "转发", "进行中", time.monotonic(), 12.5, 50.0, 123, 456,
            time.monotonic(), None)
        monkeypatch.setattr(app.manager, "connections_snapshot", lambda: (record,))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app._show_feedback("第一行提示\n第二行提示\n第三行提示")
            await pilot.press("c")
            await pilot.pause()
            panel = app.query_one("#connections-view")
            table = app.query_one("#connection-table", DataTable)
            details = app.query_one("#connection-details", VerticalScroll)
            content = app.query_one("#connection-detail")
            assert panel.content_region.contains_region(table.region)
            assert panel.content_region.contains_region(details.region)
            assert details.max_scroll_y > 0
            assert app.query_one("#key-help").region.y >= details.region.bottom
            await pilot.press("enter", "end")
            await pilot.pause()
            assert app.focused is details
            assert details.scroll_y == details.max_scroll_y
            assert details.scrollable_content_region.bottom >= content.region.bottom
            assert "50.0 ms" in visible_text(app, details)

    asyncio.run(check())


def test_diagnostics_only_start_on_enter_and_leave_running_config_alone(
        config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        report = DiagnosticReport(
            "one", "api.example", 443, "127.0.0.1:443",
            (ProbeResult("经 Kiri 本地入口 / TLS 带 SNI", "成功", 10, "认证完成"),))
        diagnose = AsyncMock(return_value=report)
        monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            source = app.store.path.read_bytes()
            await pilot.press("t")
            diagnose.assert_not_awaited()
            assert len(app.screen_stack) == 1
            await pilot.press("enter")
            await settle(app, pilot)
            diagnose.assert_awaited_once()
            assert "认证完成" in text(app, "#diagnostic-report")
            assert not app.query_one(DiagnosticsPanel).running
            assert app.store.path.read_bytes() == source
            assert not app.store.dirty and len(app.manager.applied) == 1

    asyncio.run(check())


@pytest.mark.parametrize("change", ["service-off", "route-target", "route-off"])
def test_stale_diagnostic_targets_refresh_without_probing_old_configuration(
        config_dir, monkeypatch, change):
    async def check():
        store = make_store(config_dir, source=(
            'enable = ["one"]\n[one]\nlisten_port = 18443\nprotocol = "socks5"\n'
            '[[one.routes]]\nname = "api"\nmatch_host = "api.example"\n'
            'target_host = "127.0.0.1"\ntarget_port = 443\nmode = "tls"\n'))
        app = KiriApp(store.path, OfflineManager())
        diagnose = AsyncMock(return_value=DiagnosticReport(
            "one", "api.example", 443, "127.0.0.2:443", ()))
        monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("t", "escape")
            if change == "service-off":
                await pilot.press("space")
            elif change == "route-target":
                app.store.set_route("one", "api", "api", {"target_host": "127.0.0.2"})
            else:
                app.store.toggle_route("one", "api")
            app.refresh_view()
            await settle(app, pilot)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            await pilot.press("tab", "enter")
            await settle(app, pilot)
            diagnose.assert_not_awaited()
            assert "本次未发起诊断" in text(app, "#diagnostic-report")
            table = app.query_one("#diagnostic-targets", DataTable)
            assert table.row_count == (1 if change == "route-target" else 0)
            assert not app.query_one(DiagnosticsPanel).running
            assert not app.store.dirty and len(app.manager.applied) == 2
            if change == "route-target":
                await pilot.press("enter", "enter")
                await settle(app, pilot)
                diagnose.assert_awaited_once()
                service, route = diagnose.await_args.args
                assert service == app.manager.config.services[0]
                assert route.target_host == "127.0.0.2"

    asyncio.run(check())


def test_diagnostic_rechecks_configuration_when_worker_starts(config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        diagnose = AsyncMock()
        monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            service = app.manager.config.services[0]
            app._diagnostic_requested(DiagnosticsPanel.Requested(service, None))
            app.manager.config = replace(app.manager.config, services=())
            await settle(app, pilot)
            diagnose.assert_not_awaited()
            assert "本次未发起诊断" in text(app, "#diagnostic-report")
            assert app.query_one("#diagnostic-targets", DataTable).row_count == 0
            assert not app.query_one(DiagnosticsPanel).running
            assert app._diagnostic_worker is None

    asyncio.run(check())


def test_cancelling_diagnostic_closes_worker_and_allows_another_attempt(
        config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def diagnose(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("t", "enter")
            await asyncio.wait_for(entered.wait(), 1)
            await pilot.press("ctrl+t")
            await settle(app, pilot)
            assert cancelled.is_set()
            assert "已取消" in text(app, "#diagnostic-report")
            assert app._diagnostic_worker is None
            assert not app.query_one(DiagnosticsPanel).running
            assert not app.store.dirty and len(app.manager.applied) == 1

    asyncio.run(check())


def test_cancelling_diagnostic_before_worker_starts_resets_panel(config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        diagnose = AsyncMock()
        monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            service = app.manager.config.services[0]
            app._diagnostic_requested(DiagnosticsPanel.Requested(service, None))
            app.action_cancel_diagnostics()
            await settle(app, pilot)
            assert app._diagnostic_worker is None
            assert not app.query_one(DiagnosticsPanel).running
            assert "已取消" in text(app, "#diagnostic-report")
            diagnose.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_rules_are_managed_in_main_window_and_start_separately_from_save(config_dir, size):
    async def check():
        store = make_store(config_dir, source=(
            'enable = []\n[proxy]\nlisten_port = 18443\nprotocol = "socks5"\n'
            'match_host = "original.example"\ntarget_host = "127.0.0.1"\n'
            'target_port = 443\nmode = "tls"\n'))
        original = store.path.read_bytes()
        app = KiriApp(store.path, OfflineManager())
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            screen = app.screen
            await pilot.press("o", "a")
            assert app.editing_routes
            assert app.screen is screen and len(app.screen_stack) == 1
            for index, (name, value) in enumerate((
                    ("name", "second"), ("match_host", "second.example"),
                    ("target_host", "127.0.0.2"), ("target_port", "443"))):
                field = app.query_one(f"#route-{name}", Input)
                await fill_input(pilot, field, value)
                if index < 3:
                    await pilot.press("tab")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.query_one(RoutesEditor).editing_route
            assert len(app.store.data["proxy"]["routes"]) == 2
            assert not app.store.dirty
            assert store.path.read_text(encoding="utf-8") == app.store.text
            assert store.path.read_bytes() != original
            assert not app.manager.applied
            await pilot.press("escape")
            assert not app.editing_routes and app.screen is screen
            await pilot.press("space", "ctrl+s")
            await settle(app, pilot)
            assert not app.manager.applied
            assert not app.store.dirty
            assert store.path.read_bytes() != original
            await pilot.press("f5")
            await settle(app, pilot)
            assert len(app.manager.config.services[0].routes) == 2
            assert len(app.manager.applied) == 1

    asyncio.run(check())


@pytest.mark.parametrize("broken", [b"enable = [", b"\xff"])
def test_unreadable_config_can_be_recovered_from_history_without_manual_repair(
        config_dir, broken):
    async def check():
        store = make_store(config_dir, source="enable = []\nverbose = false\n")
        store.history_limit = 10
        store.set_verbose(True)
        store.save()
        store.path.write_bytes(broken)
        app = KiriApp(store.path, OfflineManager())
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            assert not app.store.loaded and app.error
            assert not app.manager.applied
            await pilot.press("h", "enter")
            await settle(app, pilot)
            assert app.store.loaded and app.store.dirty
            assert not app.error
            assert store.path.read_bytes() == broken
            assert not app.manager.applied
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert store.path.read_bytes() == b"enable = []\nverbose = false\n"
            assert not app.store.dirty
            assert not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_learning_panel_follows_main_groups_and_keeps_diagnostic_rows_read_only(
        config_dir, monkeypatch, size):
    async def check():
        store = make_store(config_dir, filename="learning-follow.toml", source=(
            'enable = ["first", "second"]\n'
            '[plain]\nlisten_port = 8443\ntarget_host = "127.0.0.1"\ntarget_port = 443\n'
            '[groups.first]\nlisten_port = 18443\nlearn = true\n'
            '[groups.second]\nlisten_port = 19443\nlearn = true\n'))
        source = store.path.read_bytes()
        records = [
            LearningSnapshot(
                "first", "first.example", 443, "192.0.2.1", "等待验证", 1,
                "首响应停滞，等待严格验证", False, None, 0),
            LearningSnapshot(
                "second", "second.example", 443, "", "TCP失败", 0,
                "TCP 未建连，未启动验证", False, None, 0),
        ]
        manager = OfflineManager()
        monkeypatch.setattr(
            manager, "learning_snapshot",
            lambda service=None: tuple(
                record for record in records
                if service is None or record.service == service))
        toggle = Mock(side_effect=AssertionError("没有规则的诊断行不能启停"))
        monkeypatch.setattr(manager, "toggle_learned_route", toggle)
        app = KiriApp(store.path, manager)
        adopt = Mock(wraps=app.store.adopt_routes)
        monkeypatch.setattr(app.store, "adopt_routes", adopt)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert manager.running
            services = app.query_one("#services", DataTable)
            assert app.focused is services
            assert app.selected == "first"
            await pilot.press("b")
            panel = app.query_one(LearnPanel)
            learning = app.query_one("#learning-table", DataTable)
            assert app.focused is learning
            assert panel.service_name == "first"
            assert panel.selected == records[0]
            assert "first.example:443" in text(app, "#learning-detail")

            await pilot.press("escape", "down")
            assert app.focused is services
            assert app.selected == "second"
            assert app.query_one("#bottom", ContentSwitcher).current == "learning-view"
            assert panel.service_name == "second"
            assert panel.selected == records[1]
            details = text(app, "#learning-detail")
            assert details.startswith(records[1].detail + "\n")
            assert "second.example:443" in details and "first.example" not in details
            assert "所选服务已切换" not in details
            await pilot.press("tab")
            assert app.focused is learning

            for status in ("等待验证", "验证中", "TCP失败", "观察中", "冷却中"):
                records[1] = replace(
                    records[1], status=status, detail=f"{status}：尚无已验证规则")
                app._tick()
                await pilot.pause()
                assert panel.selected == records[1]
                row = learning.get_row_at(0)
                assert row[0].plain == "—" and row[2].plain == status
                assert text(app, "#learning-detail").startswith(records[1].detail + "\n")
                for key in ("s", "space", "x"):
                    await pilot.press(key)
                    await settle(app, pilot)
                    assert "只能查看" in text(app, "#notice")
                    adopt.assert_not_called()
                    toggle.assert_not_called()
                await pilot.press("a")
                await settle(app, pilot)
                assert "暂无启用的已验证规则" in text(app, "#notice")
                assert not app.store.dirty
                assert len(manager.applied) == 1

            await pilot.press("escape", "down")
            assert app.selected == "plain" and app.focused is services
            assert panel.service_name == "plain"
            assert learning.row_count == 0 and panel.selected is None
            assert "自学习仅适用于 SOCKS5 服务" in text(app, "#learning-detail")
            assert "second.example" not in text(app, "#learning-detail")
            await pilot.press("up", "up")
            assert app.selected == "first"
            assert panel.service_name == "first" and panel.selected == records[0]
            assert app.store.path.read_bytes() == source
            assert not app.store.dirty
            assert len(manager.applied) == 1
            assert not manager.servers
            adopt.assert_not_called()
            toggle.assert_not_called()

    asyncio.run(check())
