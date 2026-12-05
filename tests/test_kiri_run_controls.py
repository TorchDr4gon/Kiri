"""保存、草稿同步与运行启停独立；所有管理器均离线，不创建监听。"""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from textual.widgets import Input

from kiri_config import RouteConfig
from kiri_forms import GroupEditor, RoutesEditor
from kiri_learning import LearningSnapshot
from kiri_tui import KiriApp
from kiri_view import MainRow
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import OfflineManager, cell, choose, fill_input, settle, text


SOURCE = '''enable = ["uu"]
[groups.uu]
listen_port = 18443
learn = true
[[groups.uu.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443
'''
CHILD = MainRow("route", "api.example.test:443", "uu")


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("运行控制测试不得连接网络或创建监听")))


def make_app(folder, *, source=SOURCE, manager=None):
    store = make_store(folder, source=source, filename="run-controls.toml")
    return KiriApp(store.path, manager if manager is not None else OfflineManager())


class FailingManager(OfflineManager):
    def __init__(self):
        super().__init__()
        self.fail_next = False
        self.attempted = []

    async def apply(self, config, store=None):
        assert store is None, "运行应用不得隐式保存"
        self.attempted.append(config)
        if self.fail_next:
            self.fail_next = False
            raise OSError("synthetic port busy")
        await super().apply(config)


class GatedManager(OfflineManager):
    def __init__(self):
        super().__init__()
        self.block_next = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.inflight = 0
        self.max_inflight = 0

    async def apply(self, config, store=None):
        assert store is None
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.block_next:
                self.block_next = False
                self.entered.set()
                await self.release.wait()
            await super().apply(config)
        finally:
            self.inflight -= 1


async def tab_to(pilot, field):
    for _ in range(16):
        if pilot.app.focused is field:
            return
        await pilot.press("tab")
    assert pilot.app.focused is field


async def edit_gap(app, pilot, value):
    editor = app.query_one(RoutesEditor)
    if not editor.editing_route:
        await pilot.press("enter")
    field = editor.query_one("#route-gap_ms", Input)
    await tab_to(pilot, field)
    await fill_input(pilot, field, str(value))
    await pilot.press("ctrl+s")
    assert not editor.editing_route and not editor.has_class("invalid")


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_mount_and_save_only_edit_configuration_without_starting(config_dir, size):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            assert not app.manager.running and not app.manager.applied
            assert "编辑中" in text(app, "#title")
            assert cell(app, MainRow("group", "uu"), "state") == "未运行"
            assert "运行配置待更新" not in text(app, "#save-state")
            await pilot.press("ctrl+l")
            assert not app.store.snapshot.listener_groups["uu"].learn
            assert app.store.dirty and app.store.path.read_bytes() == disk
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.manager.running and not app.manager.applied
            assert not app.store.dirty and app.store.path.read_bytes() != disk
            assert "已保存" in text(app, "#save-state")
            assert "编辑中" in text(app, "#title")
            assert not list(app.query("Button, Checkbox, Select"))
            await pilot.press("i")
            assert "实际监听  未运行" in text(app, "#details-small")
            assert "保存并应用" not in text(app, "#help-content")

    asyncio.run(check())


@pytest.mark.parametrize("exit_after_save", [False, True], ids=["save", "save-and-exit"])
@pytest.mark.parametrize("failure", ["file", "history"])
def test_save_distinguishes_write_failure_from_history_warning(
        config_dir, exit_after_save, failure):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            original = app.store.path.read_bytes()
            await pilot.press("space")
            expected = app.store.text
            operation = "save" if failure == "file" else "_backup_source"
            with patch.object(app.store, operation,
                              side_effect=PermissionError("测试保存失败")):
                if exit_after_save:
                    await pilot.press("q", "s")
                else:
                    await pilot.press("ctrl+s")
                await settle(app, pilot)
            errors = [event.message for event in app.manager.logs if event.level == "ERROR"]
            assert len(errors) == 1 and "测试保存失败" in errors[0]
            assert not app.busy and not app.manager.running and not app.manager.applied
            if failure == "file":
                assert app.is_running and app.store.dirty
                assert app.store.path.read_bytes() == original
                assert app.store.text == expected
                assert "测试保存失败" in text(app, "#notice")
            else:
                assert not app.store.dirty
                assert app.store.path.read_text(encoding="utf-8") == expected
                assert "配置已保存，历史备份失败" in errors[0]
                if exit_after_save:
                    assert app.return_value == 0
                else:
                    assert app.is_running and not app.error
                    assert errors[0] in text(app, "#notice")

    asyncio.run(check())


@pytest.mark.parametrize("enabled", [True, False])
def test_f5_restarts_and_distinguishes_running_zero_entries_from_stopped(config_dir, enabled):
    async def check():
        source = SOURCE if enabled else SOURCE.replace('["uu"]', "[]")
        app = make_app(config_dir, source=source)
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            for cycle in range(3):
                await pilot.press("f5")
                await settle(app, pilot)
                assert app.manager.running
                assert len(app.manager.config.services) == int(enabled)
                assert "运行中" in text(app, "#title")
                assert f"运行 {int(enabled)} 个入口" in text(app, "#summary")
                assert len(app.manager.applied) == cycle + 1
                await pilot.press("f5")
                await settle(app, pilot)
                assert not app.manager.running and not app.manager.config.services
                assert app.manager.stopped == cycle + 1
                assert "编辑中" in text(app, "#title")
                assert app.store.path.read_bytes() == disk and not app.store.dirty

    asyncio.run(check())


def test_f6_never_starts_but_explicitly_reapplies_a_running_empty_configuration(config_dir):
    async def check():
        app = make_app(config_dir, source=SOURCE.replace('["uu"]', "[]"))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f6", "ctrl+s")
            await settle(app, pilot)
            assert not app.manager.running and not app.manager.applied
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running and not app.manager.config.services
            await pilot.press("f6")
            await settle(app, pilot)
            assert app.manager.running and len(app.manager.applied) == 2
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.manager.applied) == 2
            await pilot.press("f5", "f6")
            await settle(app, pilot)
            assert not app.manager.running and len(app.manager.applied) == 2

    asyncio.run(check())


def test_running_checkboxes_sync_without_saving_and_preserve_child_selection(config_dir):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await choose(app, pilot, "route", CHILD.name, "uu")
            await pilot.press("space")
            await settle(app, pilot)
            assert app.manager.running and not app.manager.config.services[0].routes[0].enabled
            assert app.store.enabled == ["uu"] and app.selected_row == CHILD
            assert app.store.dirty and app.store.path.read_bytes() == disk
            await choose(app, pilot, "group", "uu")
            await pilot.press("space")
            await settle(app, pilot)
            assert app.manager.running and not app.manager.config.services
            await pilot.press("space")
            await settle(app, pilot)
            assert app.manager.running and len(app.manager.config.services) == 1
            assert not app.manager.config.services[0].routes[0].enabled
            assert not app.store.snapshot.listener_groups["uu"].services[0].enabled
            assert app.store.path.read_bytes() == disk
            applied = len(app.manager.applied)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.manager.applied) == applied and not app.store.dirty

    asyncio.run(check())


def test_invalid_group_can_be_unchecked_without_rewriting_its_metadata(config_dir):
    async def check():
        app = make_app(config_dir, source=SOURCE.replace("18443", '"broken"'))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            assert app.store.loaded and app.store.snapshot.config is None
            await pilot.press("space")
            assert not app.store.enabled
            assert app.store.data["groups"]["uu"]["listen_port"] == "broken"
            assert app.store.data["groups"]["uu"]["learn"] is True
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


def test_inline_ctrl_s_commits_and_saves_without_changing_running_switch(config_dir):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await choose(app, pilot, "route", CHILD.name, "uu")
            await pilot.press("o")
            await edit_gap(app, pilot, 7)
            await settle(app, pilot)
            assert not app.store.dirty and app.store.path.read_bytes() != disk
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert not app.manager.running and not app.manager.applied
            await pilot.press("escape", "f5")
            await settle(app, pilot)
            assert app.manager.config.services[0].routes[0].gap_ms == 7
            await pilot.press("o")
            await edit_gap(app, pilot, 9)
            await settle(app, pilot)
            assert not app.editing_routes and app.focused.id == "services"
            assert app.manager.config.services[0].routes[0].gap_ms == 9
            assert app.selected_row == CHILD
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert len(app.manager.applied) == 2 and not app.store.dirty

    asyncio.run(check())


def test_group_inline_submit_saves_without_starting(config_dir):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("e")
            editor = app.query_one(GroupEditor)
            await fill_input(pilot, editor.query_one("#group-name", Input), "renamed")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group
            assert "renamed" in app.store.listener_groups
            assert app.store.path.read_bytes() != disk and not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


def test_apply_failure_keeps_runtime_and_save_preserves_pending_error_until_f6(config_dir):
    async def check():
        manager = FailingManager()
        app = make_app(config_dir, manager=manager)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            actual = manager.config
            manager.fail_next = True
            await pilot.press("space")
            await settle(app, pilot)
            assert manager.running and manager.config is actual
            assert not app.store.enabled and app.store.dirty
            assert "运行配置待更新" in text(app, "#save-state")
            assert "synthetic port busy" in text(app, "#notice")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            app._tick()
            assert not app.store.dirty and manager.config is actual
            assert len(manager.attempted) == 2 and len(manager.applied) == 1
            assert "已保存" in text(app, "#save-state")
            assert "运行配置待更新" in text(app, "#save-state")
            assert "synthetic port busy" in text(app, "#notice")
            await pilot.press("f6")
            await settle(app, pilot)
            assert manager.running and not manager.config.services
            assert len(manager.attempted) == 3 and not app.error
            assert "运行配置待更新" not in text(app, "#save-state")

    asyncio.run(check())


@pytest.mark.parametrize("operation", ["load", "save-conflict"])
def test_pending_apply_does_not_erase_newer_configuration_error(config_dir, operation):
    async def check():
        manager = GatedManager()
        manager.block_next = True
        app = make_app(config_dir, manager=manager)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            if operation == "save-conflict":
                await pilot.press("ctrl+l")
                assert app.store.dirty
            desired = app.store.validate()
            await pilot.press("f5")
            await asyncio.wait_for(manager.entered.wait(), 1)
            try:
                external = ("enable = [" if operation == "load" else
                            SOURCE + "# externally edited while apply is pending\n")
                app.store.path.write_text(external, encoding="utf-8")
                completed = asyncio.Event()
                method = "_load" if operation == "load" else "_save_config"
                original = getattr(app, method)

                async def complete_operation():
                    try:
                        await original()
                    finally:
                        completed.set()

                with patch.object(app, method, new=complete_operation):
                    await pilot.press("r" if operation == "load" else "ctrl+s")
                    await asyncio.wait_for(completed.wait(), 1)
                error = app.error
                assert error and error in text(app, "#notice")
                assert app.store.loaded is (operation != "load")
                if operation == "load":
                    assert error == app.store.error
                else:
                    assert "外部修改" in error and app.store.dirty
                assert manager.applied == []
            finally:
                manager.release.set()
            await settle(app, pilot)
            assert manager.running and manager.config == desired
            assert len(manager.applied) == 1
            assert app.error == error
            assert error in text(app, "#notice") and app.has_class("has-error")
            assert app.store.loaded is (operation != "load")
            assert app.store.path.read_text(encoding="utf-8") == external
            assert not app._runtime_error
            if operation == "save-conflict":
                assert app.store.dirty

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_persistent_run_switch_leaves_save_status_visible_across_sizes(config_dir, size):
    async def check():
        manager = FailingManager()
        app = make_app(config_dir, manager=manager)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            switch = app.query_one("#runtime-switch", KeyboardChoice)
            assert switch.value == "off"
            assert switch.render().plain == "[ ] Kiri · F5"
            assert "编辑中" in text(app, "#title")
            assert "F5" not in text(app, "#title")
            await pilot.press("f5")
            await settle(app, pilot)
            assert switch.value == "on"
            assert switch.render().plain == "[x] Kiri · F5"
            assert "运行中" in text(app, "#title")
            assert "F5" not in text(app, "#title")
            manager.fail_next = True
            await pilot.press("space")
            await settle(app, pilot)
            assert "未保存" in text(app, "#save-state")
            assert "运行配置待更新" in text(app, "#save-state")
            title, saved = app.query_one("#title"), app.query_one("#save-state")
            masthead = app.query_one("#masthead")
            assert masthead.region.height == 1
            assert masthead.content_region.height == 1
            assert title.content_region.height == saved.content_region.height == 1
            assert title.content_region.width > 0
            assert masthead.content_region.contains_region(switch.region)
            assert masthead.content_region.contains_region(saved.region)
            assert title.region.right <= switch.region.x
            assert switch.region.right <= saved.region.x
            assert "运行中" in text(app, "#title")
            assert "F5" not in text(app, "#title")
            assert not list(masthead.query("Button, Checkbox"))

    asyncio.run(check())


def test_failed_start_and_later_save_do_not_implicitly_start_again(config_dir):
    async def check():
        manager = FailingManager()
        manager.fail_next = True
        app = make_app(config_dir, manager=manager)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert not manager.running and not manager.applied
            assert "编辑中" in text(app, "#title")
            await pilot.press("ctrl+l", "ctrl+s", "f6")
            await settle(app, pilot)
            assert len(manager.attempted) == 1 and not manager.running
            await pilot.press("f5")
            await settle(app, pilot)
            assert manager.running and len(manager.applied) == 1
            assert not manager.config.services[0].learn

    asyncio.run(check())


def test_f5_stops_with_unreadable_configuration_even_when_ui_is_busy(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            app.store.path.write_text("enable = [", encoding="utf-8")
            await pilot.press("r")
            await settle(app, pilot)
            assert not app.store.loaded and app.manager.running
            app._set_busy(True)
            await pilot.press("f5")
            await settle(app, pilot)
            assert not app.manager.running and app.manager.stopped == 1
            assert "编辑中" in text(app, "#title")
            app._set_busy(False)
            await pilot.press("f5")
            await settle(app, pilot)
            assert not app.manager.running and len(app.manager.applied) == 1

    asyncio.run(check())


def test_inline_updates_are_serial_and_coalesce_to_latest_valid_draft(config_dir):
    async def check():
        manager = GatedManager()
        app = make_app(config_dir, manager=manager)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            manager.block_next = True
            await choose(app, pilot, "route", CHILD.name, "uu")
            await pilot.press("o")
            await edit_gap(app, pilot, 3)
            await asyncio.wait_for(manager.entered.wait(), 1)
            try:
                await edit_gap(app, pilot, 4)
                await edit_gap(app, pilot, 5)
                assert app.store.snapshot.listener_groups["uu"].services[0].gap_ms == 5
                assert manager.config.services[0].routes[0].gap_ms == 2
                assert not app.busy and manager.max_inflight == 1
            finally:
                manager.release.set()
            await settle(app, pilot)
            assert [config.services[0].routes[0].gap_ms
                    for config in manager.applied] == [2, 3, 5]
            assert manager.config == app.store.validate()
            assert manager.max_inflight == 1 and manager.inflight == 0
            assert app.store.path.read_bytes() != disk
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert not app.store.dirty
            assert manager.running and manager.stopped == 0

    asyncio.run(check())


def test_f5_during_start_queues_stop_without_a_later_automatic_restart(config_dir):
    async def check():
        manager = GatedManager()
        manager.block_next = True
        app = make_app(config_dir, manager=manager)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await asyncio.wait_for(manager.entered.wait(), 1)
            try:
                await pilot.press("f5")
                assert "停止中" in text(app, "#title")
            finally:
                manager.release.set()
            await settle(app, pilot)
            assert not manager.running and manager.stopped == 1
            assert len(manager.applied) == 1 and manager.max_inflight == 1
            app._tick()
            await pilot.press("f6", "ctrl+s")
            await settle(app, pilot)
            assert not manager.running and len(manager.applied) == 1

    asyncio.run(check())


def test_stop_cancels_active_diagnostics(config_dir):
    async def check():
        app = make_app(config_dir)
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def diagnose(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch("kiri_diagnostics.diagnose", new=diagnose):
            async with app.run_test() as pilot:
                app._refresh_timer.stop()
                await pilot.press("f5")
                await settle(app, pilot)
                await choose(app, pilot, "route", CHILD.name, "uu")
                await pilot.press("t", "enter")
                await asyncio.wait_for(entered.wait(), 1)
                await pilot.press("f5")
                await settle(app, pilot)
                assert cancelled.is_set() and app._diagnostic_worker is None
                assert not app.manager.running
                assert "已取消" in text(app, "#diagnostic-report")

    asyncio.run(check())


def test_offline_learning_panel_shows_state_and_adopts_only_to_draft(config_dir):
    async def check():
        app = make_app(config_dir)
        rule = RouteConfig(
            "learn.example.test:443", "learn.example.test", "192.0.2.20", 443)
        record = LearningSnapshot(
            "uu", rule.match_host, 443, rule.target_host, "已启用", 3,
            "TLS 验证通过", True, rule, 1)
        app.manager.learning_snapshot = Mock(return_value=(record,))
        app.manager.toggle_learned_route = Mock()
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("b")
            details = text(app, "#learning-detail")
            assert "自学习 开启 · 未运行" in details
            assert record.detail in details
            assert "learn.example.test:443" in details
            assert "192.0.2.20" in details
            assert "手工规则即使 [ ] 停用" not in details
            assert "保存应用" not in details
            await pilot.press("space")
            app.manager.toggle_learned_route.assert_not_called()
            await pilot.press("s")
            assert len(app.store.snapshot.listener_groups["uu"].services) == 2
            assert app.store.dirty and app.store.path.read_bytes() == disk
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


def test_unchecked_entry_rejects_runtime_toggle_but_allows_explicit_draft_adoption(config_dir):
    async def check():
        manager = FailingManager()
        app = make_app(config_dir, manager=manager)
        rule = RouteConfig(
            "learn.example.test:443", "learn.example.test", "192.0.2.20", 443)
        record = LearningSnapshot(
            "uu", rule.match_host, 443, rule.target_host, "已启用", 3,
            "TLS 验证通过", True, rule, 1)
        manager.learning_snapshot = Mock(return_value=(record,))
        manager.toggle_learned_route = Mock()
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            actual = manager.config
            manager.fail_next = True
            await pilot.press("space")
            await settle(app, pilot)
            assert not app.store.enabled and manager.config is actual and manager.running
            await pilot.press("b", "space")
            manager.toggle_learned_route.assert_not_called()
            assert "取消勾选" in text(app, "#notice")
            assert manager.config is actual
            await pilot.press("s")
            await settle(app, pilot)
            assert len(app.store.snapshot.listener_groups["uu"].services) == 2
            assert not app.store.enabled and manager.running and not manager.config.services
            assert app.store.path.read_bytes() == disk and app.store.dirty
            manager.toggle_learned_route.assert_not_called()

    asyncio.run(check())
