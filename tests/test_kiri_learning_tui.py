"""学习面板的键盘、草稿边界及过期上下文；不创建监听或主动探测。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input

from kiri_config import Config, RouteConfig
from kiri_forms import ServiceEditor
from kiri_learning import LearningSnapshot
from kiri_panels import LearnPanel
from kiri_tui import KiriApp
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import OfflineManager, fill_input, settle, text


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("学习界面测试禁止创建网络连接")))


def snapshot(host="api.example.test", *, service="one", enabled=True,
             valid=True, status=None, port=443):
    rule = (RouteConfig(
        f"learn-{host}", host, "192.0.2.10", port,
        mode="tls", gap_ms=2, desync="oob") if valid else None)
    state = status or ("已启用" if enabled else "已停用") if valid else status or "观察中"
    return LearningSnapshot(
        service, host, port, "192.0.2.99",
        state,
        3, "验证详情\n仍需保留用于排查的最后一行", enabled if valid else False, rule, 1.0)


class LearningManager(OfflineManager):
    """只提供确定的学习快照；验证及网络行为留给核心测试。"""

    def __init__(self, records):
        super().__init__()
        self.records = tuple(records)
        self.reads = []
        self.toggles = []
        self.route_reads = []

    def learning_snapshot(self, service=None):
        self.reads.append(service)
        return tuple(record for record in self.records
                     if service is None or record.service == service)

    def toggle_learned_route(self, service, host, port):
        self.toggles.append((service, host, port))
        record = next(record for record in self.records
                      if (record.service, record.host, record.port) == (service, host, port))
        updated = replace(
            record, enabled=not record.enabled,
            status="已停用" if record.enabled else "已启用", updated_at=record.updated_at + 1)
        self.records = tuple(updated if item is record else item for item in self.records)
        return updated.enabled

    def learned_routes(self, service, *, enabled_only=True):
        self.route_reads.append((service, enabled_only))
        return tuple(replace(record.rule, enabled=record.enabled)
                     for record in self.records
                     if record.service == service and record.rule is not None
                     and (record.enabled or not enabled_only))


def make_learning_app(folder, *, records=(), names=("one",), enabled=None,
                      learn=True, legacy=False, unknown=False):
    enabled = names if enabled is None else enabled
    source = f"enable = {list(enabled)!r}\n"
    for index, name in enumerate(names):
        source += (
            f"\n[{name}]\nlisten_port = {18443 + index}\nprotocol = 'socks5'\n"
            f"learn = {str(learn).lower()} # keep learning\n")
        source += (
            "match_host = 'manual.example.test'\n"
            "target_host = '192.0.2.20'\ntarget_port = 443\n"
            if legacy else "routes = []\n")
        if unknown:
            source += "old_option = 'keep until explicit deletion'\n"
    store = make_store(folder, source=source, filename="learning.toml")
    return KiriApp(store.path, LearningManager(records))


async def tab_to(pilot, field):
    for _ in range(16):
        if pilot.app.focused is field:
            return
        await pilot.press("tab")
    assert pilot.app.focused is field


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_learning_keyboard_toggle_syncs_while_running_and_saves_separately(config_dir, size):
    async def check():
        records = (snapshot(), snapshot("waiting.example.test", valid=False))
        app = make_learning_app(config_dir, records=records)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            assert not app.manager.reads
            assert not app.manager.running
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            panel = app.query_one(LearnPanel)
            table = panel.query_one(DataTable)
            assert app.focused is table
            assert app.query_one("#bottom", ContentSwitcher).current == "learning-view"
            assert len(app.screen_stack) == 1
            assert not list(panel.query("Button, Checkbox, Select"))
            assert table.get_cell_at((0, 0)).plain == "[x]"
            assert "api.example.test:443" in table.get_cell_at((0, 1)).plain
            assert "观察中" in table.get_cell_at((1, 2)).plain
            detail = text(app, "#learning-detail")
            assert "192.0.2.99" in detail and "192.0.2.10" in detail
            assert records[0].detail in detail
            assert "api.example.test:443" in detail
            assert "自学习 开启" in detail
            assert "草稿学习" not in detail
            assert "两轮 TLS 认证通过才生成临时规则" not in detail
            await pilot.press("space")
            assert table.get_cell_at((0, 0)).plain == "[ ]"
            assert app.store.text == original
            await pilot.press("x")
            assert table.get_cell_at((0, 0)).plain == "[ ]"
            assert len(app.manager.toggles) == 1
            await pilot.press("space")
            assert table.get_cell_at((0, 0)).plain == "[x]"
            assert len(app.manager.toggles) == 2
            await pilot.press("down", "space", "s")
            assert len(app.manager.toggles) == 2
            assert not app.store.dirty
            assert "已验证" in text(app, "#notice")
            await pilot.press("ctrl+l")
            await settle(app, pilot)
            assert app.store.data["one"]["learn"] is False
            assert app.manager.config.services[0].learn is False
            assert len(app.manager.applied) == 2
            assert app.store.path.read_bytes() == disk
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.manager.config.services[0].learn is False
            assert len(app.manager.applied) == 2
            assert not app.store.dirty
            await pilot.press("escape")
            assert app.focused is app.query_one("#services", DataTable)

    asyncio.run(check())


def test_single_import_preserves_disabled_status_legacy_and_one_undo(config_dir):
    async def check():
        record = snapshot(enabled=False)
        assert record.rule.enabled is True
        app = make_learning_app(config_dir, records=(record,), legacy=True)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            original = app.store.text
            with patch.object(app.store, "adopt_routes", wraps=app.store.adopt_routes) as adopt, \
                    patch.object(app.store, "save", side_effect=AssertionError("导入不得落盘")):
                await pilot.press("b", "s")
                await settle(app, pilot)
                adopt.assert_called_once()
                service_name, routes = adopt.call_args.args
                assert service_name == "one" and isinstance(routes, tuple)
                assert routes[0].enabled is False
                service, = app.store.validate().services
                manual, learned = service.routes
                assert manual.match_host == "manual.example.test"
                assert learned.match_host == record.host and learned.enabled is False
                assert len(app.manager.applied) == 2
                assert app.manager.config.services[0] == service
                assert app.store.path.read_bytes() == disk
                await pilot.press("u")
                await settle(app, pilot)
                assert app.store.text == original
                assert not app.store.undo()

    asyncio.run(check())


def test_bulk_import_uses_only_active_rules_in_one_draft_operation(config_dir):
    async def check():
        records = (
            snapshot(), snapshot("second.example.test"),
            snapshot("disabled.example.test", enabled=False),
            snapshot("unverified.example.test", valid=False))
        app = make_learning_app(config_dir, records=records)
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            original = app.store.text
            with patch.object(app.store, "adopt_routes", wraps=app.store.adopt_routes) as adopt:
                await pilot.press("b", "a")
                await settle(app, pilot)
                adopt.assert_called_once()
                assert app.manager.route_reads == [("one", True)]
                assert tuple(route.match_host for route in adopt.call_args.args[1]) == (
                    "api.example.test", "second.example.test")
                service, = app.store.validate().services
                assert len(service.routes) == 2
                assert app.manager.config.services[0] == service
                assert app.store.path.read_bytes() == disk
                await pilot.press("u")
                await settle(app, pilot)
                assert app.store.text == original
                assert not app.store.undo()
                await pilot.press("ctrl+y")
                await settle(app, pilot)
                assert len(app.store.validate().services[0].routes) == 2

    asyncio.run(check())


def test_visible_learning_refresh_preserves_selection_and_equal_snapshot_cache(config_dir):
    async def check():
        records = (snapshot(), snapshot("second.example.test"))
        app = make_learning_app(config_dir, records=records)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app._tick()
            assert not app.manager.reads
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b", "down")
            panel = app.query_one(LearnPanel)
            table = panel.query_one(DataTable)
            app.manager.records = tuple(replace(record) for record in records)
            with patch.object(table, "clear", side_effect=AssertionError("相等快照不得重建")):
                app._tick()
                assert panel.selected.host == "second.example.test"
            app.manager.records = (snapshot("new.example.test"), *app.manager.records)
            app._tick()
            await pilot.pause()
            assert panel.selected.host == "second.example.test"
            await pilot.press("l")
            reads = len(app.manager.reads)
            app._tick()
            assert len(app.manager.reads) == reads
            await pilot.press("escape", "enter")
            assert isinstance(app.screen, ServiceEditor)
            app._tick()
            assert len(app.manager.reads) == reads

    asyncio.run(check())


@pytest.mark.parametrize("change", ["selection", "disabled", "stopped", "renamed", "protocol"])
def test_stale_learning_context_cannot_toggle_or_import_stale_records(config_dir, change):
    async def check():
        record = snapshot()
        app = make_learning_app(config_dir, records=(record,), names=("one", "two"))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            if change == "selection":
                await pilot.press("escape", "down")
            elif change == "disabled":
                app.store.toggle_service("one")
            elif change == "stopped":
                app.manager.config = Config(())
                app.manager.running = False
                app.manager.records = ()
            elif change == "renamed":
                app.store.set_service(
                    "one", "renamed", dict(app.store.data["one"]), True)
            else:
                app.store.set_service(
                    "one", "one", dict(
                        app.store.data["one"], protocol="tcp", learn=False,
                        routes=[], target_host="192.0.2.10", target_port=443), True)
            before = app.store.text
            with patch.object(app.store, "adopt_routes",
                              side_effect=AssertionError("旧上下文不得导入")):
                actions = ("toggle",) if change == "disabled" else (
                    "toggle", "adopt", "adopt_all")
                for action in actions:
                    app._learning_requested(LearnPanel.Requested(action, "one", record))
            assert not app.manager.toggles
            assert app.manager.route_reads == (
                [("one", True)] if change == "stopped" else [])
            assert app.store.text == before
            reason = {
                "selection": "已切换", "disabled": "取消勾选", "stopped": "暂无启用",
                "renamed": "重命名", "protocol": "SOCKS5",
            }[change]
            assert reason in text(app, "#notice")

    asyncio.run(check())


def test_still_valid_record_can_be_adopted_to_disabled_entry_as_draft_only(config_dir):
    async def check():
        record = snapshot()
        app = make_learning_app(config_dir, records=(record,), enabled=())
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("b", "space")
            assert not app.manager.toggles
            await pilot.press("s")
            assert app.store.enabled == []
            route, = app.store.data["one"]["routes"]
            assert route["match_host"] == record.host
            assert app.store.dirty and app.store.path.read_bytes() == disk
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("change", ["expired", "replaced"])
def test_learning_action_rechecks_selected_record_before_using_it(config_dir, change):
    async def check():
        record = snapshot()
        app = make_learning_app(config_dir, records=(record,))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            app.manager.records = (
                replace(record, status="已过期", enabled=False, rule=None, updated_at=2.0)
                if change == "expired" else
                replace(record, rule=replace(record.rule, target_host="192.0.2.11"),
                        updated_at=2.0),)
            original = app.store.text
            for action in ("adopt", "toggle"):
                app._learning_requested(LearnPanel.Requested(action, "one", record))
            assert app.store.text == original and not app.store.dirty
            assert not app.manager.toggles
            assert any(token in text(app, "#notice") for token in ("有效", "已变化"))

    asyncio.run(check())


def test_learning_layout_scrolls_details_and_keeps_footer_visible_at_80x24(config_dir):
    async def check():
        records = tuple(snapshot(f"host{index}.example.test") for index in range(10))
        app = make_learning_app(
            config_dir, records=records, names=("one", *(f"service{i}" for i in range(7))))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            app._show_feedback("第一行提示\n第二行提示\n第三行提示")
            await pilot.pause()
            bottom = app.query_one("#bottom", ContentSwitcher)
            panel = app.query_one(LearnPanel)
            table = panel.query_one(DataTable)
            details = panel.query_one("#learning-details")
            footer = app.query_one("#key-help")
            viewport = bottom.content_region
            assert viewport.contains_region(table.region)
            assert viewport.contains_region(details.region)
            assert not list(panel.query("#learning-help"))
            assert bottom.region.bottom <= footer.region.y
            assert footer.region.height == footer.content_region.height == 1
            assert app.screen.region.contains_region(footer.region)
            assert not table.max_scroll_x
            await pilot.press(*(["down"] * 9))
            assert panel.selected.host == "host9.example.test"
            await pilot.press("enter", "end")
            await pilot.pause()
            assert app.focused is details
            assert details.max_scroll_y > 0 and details.is_vertical_scroll_end
            assert app.screen.region.contains_region(footer.region)
            for width, height in ((120, 36), (180, 60), (80, 24)):
                await pilot.resize_terminal(width, height)
                await settle(app, pilot)
                assert app.focused is details
                assert panel.selected.host == "host9.example.test"
                assert table.row_count == len(records)
                assert sum(column.get_render_width(table) for column in table.ordered_columns) == (
                    table.scrollable_content_region.width)
                assert not table.max_scroll_x
                if width >= 160:
                    assert table.region.right == details.region.x
                    assert table.region.y == details.region.y
                else:
                    assert table.region.bottom == details.region.y

    asyncio.run(check())


def test_service_editor_keeps_learning_and_original_last_field_navigation(config_dir):
    async def check():
        app = make_learning_app(config_dir, enabled=(), unknown=True)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            await pilot.press("enter")
            editor = app.screen
            assert isinstance(editor, ServiceEditor)
            assert not list(editor.query("#field-learn"))
            assert "learn" not in editor.unknown
            await pilot.press("shift+tab")
            assert app.focused is editor.query_one("#field-fallback_hosts", Input)
            await pilot.press("tab")
            await fill_input(pilot, editor.query_one("#field-name", Input), "renamed")
            await pilot.press("ctrl+l")
            assert app.store.text == original
            unknown = editor.query_one("#field-drop-unknown", KeyboardChoice)
            await tab_to(pilot, unknown)
            await pilot.press("y", "ctrl+s")
            await settle(app, pilot)
            assert not isinstance(app.screen, ServiceEditor)
            assert app.store.data["renamed"]["learn"] is True
            assert "old_option" not in app.store.data["renamed"]
            assert "# keep learning" in app.store.text
            assert not app.store.dirty
            assert app.store.path.read_bytes() != disk
            assert app.store.path.read_text(encoding="utf-8") == app.store.text

    asyncio.run(check())
