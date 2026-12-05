"""真实键盘操作总开关及实时学习反馈；管理器离线且禁止网络。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from textual.geometry import Region
from textual.widgets import ContentSwitcher, DataTable, Input

from kiri_config import RouteConfig
from kiri_learning import LearningSnapshot
from kiri_panels import LearnPanel
from kiri_tui import KiriApp
from kiri_view import MainRow
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import (
    OfflineManager, cell, choose, fill_input, panel_metadata, settle, text, visible_text,
)


SOURCE = '''enable = ["uu", "vv"]
[groups.uu]
listen_port = 18443
learn = true
[[groups.uu.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
mode = "auto"
desync = "oob"
[groups.vv]
listen_port = 18444
learn = true
services = []
'''


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("实时交互测试不得监听或连接网络")))


def record(service="uu", *, host="learn.example.test", status="观察中",
           detail="上游异常且未收到业务数据；1/3 次", valid=False):
    rule = (RouteConfig(
        f"{host}:443", host, "192.0.2.20", 443, mode="tls", gap_ms=2)
        if valid else None)
    return LearningSnapshot(
        service, host, 443, "192.0.2.20", "已启用" if valid else status,
        1, detail, valid, rule, 1.0)


class InteractiveManager(OfflineManager):
    def __init__(self, records=()):
        super().__init__()
        self.records = tuple(records)
        self.toggles = []
        self.fail_apply = False
        self.fail_stop = False
        self.block_apply = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.attempted = []
        self.inflight = 0
        self.max_inflight = 0

    async def apply(self, config, store=None):
        assert store is None, "总开关不得保存配置"
        self.attempted.append(config)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.block_apply:
                self.block_apply = False
                self.entered.set()
                await self.release.wait()
            if self.fail_apply:
                self.fail_apply = False
                raise OSError("synthetic apply failure")
            await super().apply(config)
        finally:
            self.inflight -= 1

    async def stop(self):
        if self.fail_stop:
            self.fail_stop = False
            raise OSError("synthetic stop failure")
        await super().stop()

    def learning_snapshot(self, service=None):
        return tuple(item for item in self.records
                     if service is None or item.service == service)

    def toggle_learned_route(self, service, host, port):
        self.toggles.append((service, host, port))
        current = next(item for item in self.records
                       if (item.service, item.host, item.port) == (service, host, port))
        updated = replace(
            current, enabled=not current.enabled,
            status="已停用" if current.enabled else "已启用",
            updated_at=current.updated_at + 1)
        self.records = tuple(updated if item is current else item for item in self.records)
        return updated.enabled

    def learned_routes(self, service, *, enabled_only=True):
        return tuple(replace(item.rule, enabled=item.enabled)
                     for item in self.learning_snapshot(service)
                     if item.rule is not None and (item.enabled or not enabled_only))


def make_app(folder, *, source=SOURCE, records=(), manager=None):
    store = make_store(folder, source=source, filename="live-interaction.toml")
    return KiriApp(store.path, manager or InteractiveManager(records))


def control(app):
    return app.query_one("#runtime-switch", KeyboardChoice)


def visible_details(panel):
    """读取实际视口中的字符，避免只检查被裁掉的 Static 原文。"""
    container = panel.query_one("#learning-details")
    widget = panel.query_one("#learning-detail")
    region = widget.region.intersection(container.scrollable_content_region)
    crop = Region(
        region.x - widget.region.x, region.y - widget.region.y,
        region.width, region.height)
    return "\n".join(strip.text.rstrip() for strip in widget.render_lines(crop))


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_single_run_switch_space_and_f5_share_controller(config_dir, size):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            assert app.focused is app.query_one("#services")
            assert not app.manager.running and control(app).value == "off"
            assert control(app).render().plain == "[ ] Kiri · F5"
            control(app).focus()
            await pilot.pause()
            assert app.focused is control(app)
            assert "Space 切换" in text(app, "#key-help")
            assert "Enter" not in text(app, "#key-help")
            assert "F5 启停" in text(app, "#key-help")
            assert "Tab 切换区域" in text(app, "#key-help")
            selected = app.selected_row
            navigation_keys = (
                "left", "right", "up", "down", "home", "end", "enter", "x")
            for key in navigation_keys:
                await pilot.press(key)
                await settle(app, pilot)
                assert not app.manager.running and not app.manager.attempted
                assert control(app).value == "off"
                assert app.focused is control(app)
                assert app.selected_row == selected
            for key, running in (
                    ("space", True), ("space", False), ("f5", True),
                    ("f5", False)):
                await pilot.press(key)
                await settle(app, pilot)
                assert app.manager.running is running
                assert control(app).value == ("on" if running else "off")
                assert control(app).render().plain == (
                    "[x] Kiri · F5" if running else "[ ] Kiri · F5")
                assert app.focused is control(app)
                assert app.selected_row == selected
                assert app.store.enabled == ["uu", "vv"]
                applied = len(app.manager.applied)
                stopped = app.manager.stopped
                for navigation in navigation_keys:
                    await pilot.press(navigation)
                    await settle(app, pilot)
                    assert app.manager.running is running
                    assert len(app.manager.applied) == applied
                    assert app.manager.stopped == stopped
                    assert control(app).value == ("on" if running else "off")
                    assert app.focused is control(app)
                    assert app.selected_row == selected
            applied = len(app.manager.applied)
            for _ in range(3):
                app.refresh_view()
                await pilot.pause()
            assert len(app.manager.applied) == applied
            assert app.store.path.read_bytes() == disk and not app.store.dirty
            masthead = app.query_one("#masthead")
            saved = app.query_one("#save-state")
            assert control(app).content_region.height == saved.content_region.height == 1
            assert control(app).content_region.width > 0
            assert masthead.content_region.contains_region(saved.region)
            assert control(app).region.right <= saved.region.x
            assert "已保存" in text(app, "#save-state")
            assert not list(app.query("Button, Checkbox, Select"))
            await pilot.press("tab")
            assert app.focused is app.query_one("#services")

    asyncio.run(check())


def test_invalid_configuration_restores_choice_without_starting(config_dir):
    async def check():
        app = make_app(config_dir, source=SOURCE.replace("18443", "-1"))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            control(app).focus()
            await pilot.press("space")
            await settle(app, pilot)
            assert app.focused is control(app)
            assert not app.manager.running and not app.manager.attempted
            assert control(app).value == "off"
            assert "listen_port" in text(app, "#notice")
            app.refresh_view()
            await pilot.pause()
            assert not app.manager.attempted

    asyncio.run(check())


def test_failed_start_and_stop_restore_actual_choice_and_keep_save_visible(config_dir):
    async def check():
        manager = InteractiveManager()
        manager.fail_apply = True
        app = make_app(config_dir, manager=manager)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            control(app).focus()
            await pilot.press("space")
            await settle(app, pilot)
            assert not manager.running and control(app).value == "off"
            assert "synthetic apply failure" in text(app, "#notice")
            await pilot.press("space")
            await settle(app, pilot)
            actual = manager.config
            manager.fail_stop = True
            await pilot.press("space")
            await settle(app, pilot)
            assert manager.running and manager.config is actual
            assert control(app).value == "on"
            assert "synthetic stop failure" in text(app, "#notice")
            await pilot.press("tab", "space")
            await settle(app, pilot)
            assert app.store.dirty and control(app).value == "on"
            assert "未保存" in text(app, "#save-state")
            masthead = app.query_one("#masthead")
            assert masthead.content_region.contains_region(app.query_one("#save-state").region)
            app._set_busy(True)
            control(app).focus()
            await pilot.pause()
            assert "F5 启停" in text(app, "#key-help")
            await pilot.press("space")
            await settle(app, pilot)
            assert not manager.running and control(app).value == "off"
            app._set_busy(False)

    asyncio.run(check())


@pytest.mark.parametrize("fail_first", [False, True])
def test_pending_switches_keep_last_intent_and_never_apply_concurrently(
        config_dir, fail_first):
    async def check():
        manager = InteractiveManager()
        manager.block_apply = True
        manager.fail_apply = fail_first
        app = make_app(config_dir, manager=manager)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            control(app).focus()
            await pilot.press("space")
            await asyncio.wait_for(manager.entered.wait(), 1)
            try:
                assert control(app).value == "on" and not manager.running
                assert "启动中" in text(app, "#title")
                await pilot.press("space")
                assert control(app).value == "off"
                assert "停止中" in text(app, "#title")
                await pilot.press("f5")
                assert control(app).value == "on"
            finally:
                manager.release.set()
            await settle(app, pilot)
            assert manager.running and control(app).value == "on"
            assert manager.max_inflight == 1 and len(manager.attempted) == 2
            assert len(manager.applied) == (1 if fail_first else 2)
            assert not manager.stopped and not app.error
            assert not app._runtime_error and not app.store.dirty

    asyncio.run(check())


def test_failed_automatic_sync_keeps_running_choice_and_pending_configuration(config_dir):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            actual = app.manager.config
            app.manager.fail_apply = True
            await pilot.press("space")
            await settle(app, pilot)
            assert app.manager.running and app.manager.config is actual
            assert control(app).value == "on"
            assert "运行配置待更新" in text(app, "#save-state")
            assert "synthetic apply failure" in text(app, "#notice")
            assert app.store.dirty and app.store.path.read_bytes() == disk

    asyncio.run(check())


def test_start_inside_unsubmitted_group_form_explains_which_port_is_used(config_dir):
    async def check():
        app = make_app(config_dir)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("e", "tab")
            field = app.query_one("#group-listen_port", Input)
            await fill_input(pilot, field, "19443")
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.focused is field and field.value == "19443"
            assert app.manager.config.services[0].listen_port == 18443
            assert "当前表单尚未保存" in text(app, "#notice")
            assert "Enter 保存后生效" in text(app, "#notice")
            assert not app.store.dirty
            assert app.store.path.read_bytes() == disk

    asyncio.run(check())


def test_learning_follows_group_and_children_and_rejects_old_owner_events(config_dir):
    async def check():
        first = record(valid=True)
        second = record("vv", valid=True)
        app = make_app(config_dir, records=(first, second))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            panel = app.query_one(LearnPanel)
            assert panel.service_name == "uu" and panel.selected == first
            await choose(app, pilot, "group", "vv")
            assert app.query_one("#bottom", ContentSwitcher).current == "learning-view"
            assert panel.service_name == "vv" and panel.selected == second
            assert "vv" in panel_metadata(app)
            assert "2 学习" in visible_text(app, "#bottom").splitlines()[0]
            await choose(app, pilot, "learned", second.rule.name, "vv")
            assert panel.service_name == "vv" and panel.selected == second
            original = app.store.text
            with patch.object(app.store, "adopt_routes",
                              side_effect=AssertionError("旧分组事件不得写草稿")):
                for action in ("toggle", "adopt", "adopt_all"):
                    app._learning_requested(LearnPanel.Requested(action, "uu", first))
            assert not app.manager.toggles and app.store.text == original
            assert "已切换" in text(app, "#notice")
            changed = replace(second, detail="新一轮认证结果", updated_at=2.0)
            app.manager.records = (first, changed)
            with patch.object(app.store, "adopt_routes",
                              side_effect=AssertionError("过期快照不得写草稿")):
                app._learning_requested(LearnPanel.Requested("adopt", "vv", second))
            assert app.store.text == original and "已变化" in text(app, "#notice")
            await choose(app, pilot, "route", "api.example.test:443", "uu")
            assert panel.service_name == "uu"

    asyncio.run(check())


@pytest.mark.parametrize("status", ["观察中", "等待验证", "验证中", "TCP失败", "冷却中"])
def test_unverified_candidate_is_explained_and_cannot_toggle_or_be_adopted(
        config_dir, status):
    async def check():
        candidate = record(status=status, detail=f"{status}：尚未完成两轮 TLS 认证。")
        app = make_app(config_dir, records=(candidate,))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            panel = app.query_one(LearnPanel)
            assert panel.selected == candidate
            assert not list(panel.query("#learning-help"))
            assert "候选只读" in text(app, "#key-help")
            assert "查看原因" in text(app, "#key-help")
            marker = panel.query_one(DataTable).get_cell_at((0, 0))
            assert marker.plain == "—"
            original, disk = app.store.text, app.store.path.read_bytes()
            with patch.object(app.store, "adopt_routes",
                              side_effect=AssertionError("未经验证的候选不得写草稿")):
                await pilot.press("s")
                assert "已验证" in text(app, "#notice")
                assert "不能启停或纳入草稿" in text(app, "#notice")
                await pilot.press("space")
                assert not app.manager.toggles
                await pilot.press("a")
                assert "暂无启用的已验证规则" in text(app, "#notice")
            assert app.store.text == original and not app.store.dirty
            assert app.store.path.read_bytes() == disk
            assert not any(row.kind == "learned" for row in app._rows)

    asyncio.run(check())


def test_group_rows_and_summary_show_live_candidate_counts_without_child_rows(config_dir):
    async def check():
        snapshots = (
            record(host="wait.example.test", status="等待验证"),
            record(host="verify.example.test", status="验证中"),
            record(host="observe.example.test"),
            record(host="tcp.example.test", status="TCP失败"),
            record(host="cool.example.test", status="冷却中"),
            record("vv", host="other.example.test"),
            record(host="valid.example.test", valid=True),
        )
        app = make_app(config_dir, records=snapshots)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert "学习候选 6" in text(app, "#summary")
            assert "失败" not in text(app, "#summary")
            target = cell(app, MainRow("group", "uu"), "target").plain
            assert target == "学习 开 · 候选 5"
            assert cell(app, MainRow("group", "vv"), "target").plain == "学习 开 · 候选 1"
            assert [row for row in app._rows if row.kind == "learned"] == [
                MainRow("learned", "valid.example.test:443", "uu")]
            rows = tuple(app._rows)
            await pilot.press("2")
            assert "待验证 2 · 观察 1 · 未连通 1 · 冷却 1" in panel_metadata(app)
            app.manager.records = (
                replace(snapshots[0], status="TCP失败", detail="TCP 建连失败"),
                *snapshots[1:],
            )
            app._tick()
            await pilot.pause()
            assert tuple(app._rows) == rows
            assert "学习候选 6" in text(app, "#summary")
            assert "待验证 1 · 观察 1 · 未连通 2 · 冷却 1" in panel_metadata(app)
            assert cell(app, MainRow("group", "uu"), "target").plain == (
                "学习 开 · 候选 5")
            assert not app.store.dirty

    asyncio.run(check())


def test_learning_row_help_tracks_readonly_candidates_and_verified_rules(config_dir):
    async def check():
        verified = record(valid=True)
        candidate = record(host="wait.example.test", status="等待验证")
        app = make_app(config_dir, records=(verified, candidate))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            assert "Space 启停" in text(app, "#key-help")
            await pilot.press("down")
            assert "候选只读" in text(app, "#key-help")
            await pilot.press("up")
            assert "候选只读" not in text(app, "#key-help")
            assert "Space 启停" in text(app, "#key-help")
            await pilot.press("space")
            assert app.manager.toggles == [("uu", verified.host, verified.port)]
            assert app.store.enabled == ["uu", "vv"] and not app.store.dirty
            panel = app.query_one(LearnPanel)
            assert panel.query_one(DataTable).get_cell_at((0, 0)).plain == "[ ]"

    asyncio.run(check())


def test_failure_reason_is_actually_visible_in_crowded_80x24_and_resets_on_selection(
        config_dir):
    async def check():
        source = SOURCE + "".join(
            f"\n[groups.extra{index}]\nlisten_port={18500 + index}\nservices=[]\n"
            for index in range(6))
        first = record(status="TCP失败", detail="失败原因标记：TCP 建连超时。")
        second = record(host="wait.example.test", status="等待验证",
                        detail="等待原因标记：首响应停滞，等待验证。")
        app = make_app(config_dir, source=source, records=(first, second))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            app._show_feedback("第一行提示\n第二行提示\n第三行提示")
            await pilot.pause()
            panel = app.query_one(LearnPanel)
            details = panel.query_one("#learning-details")
            viewport = app.query_one("#bottom").content_region
            assert "失败原因标记" in visible_details(panel)
            for selector in ("#learning-table", "#learning-details"):
                assert viewport.contains_region(panel.query_one(selector).region)
            assert not list(panel.query("#learning-help"))
            assert not panel.query_one(DataTable).max_scroll_x
            footer = app.query_one("#key-help")
            assert footer.region.height == 1
            assert app.screen.region.contains_region(footer.region)
            await pilot.press("enter", "end")
            await pilot.pause()
            assert app.focused is details and details.max_scroll_y > 0
            assert details.is_vertical_scroll_end
            await pilot.press("escape", "tab", "down")
            await pilot.pause()
            assert panel.selected == second
            assert details.scroll_y == 0
            assert "等待原因标记" in visible_details(panel)

    asyncio.run(check())


def test_empty_learning_state_distinguishes_offline_and_running_learning_switch(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("b")
            assert "自学习 开启 · 未运行" in text(app, "#learning-detail")
            assert "入口未运行" in text(app, "#learning-detail")
            assert "F5 启动" in text(app, "#learning-detail")
            await pilot.press("f5")
            await settle(app, pilot)
            assert "自学习 开启" in text(app, "#learning-detail")
            assert "等待代理请求" in text(app, "#learning-detail")
            await pilot.press("ctrl+l")
            await settle(app, pilot)
            assert "自学习 关闭" in text(app, "#learning-detail")
            assert "自学习已关闭" in text(app, "#learning-detail")
            assert "两轮 TLS 认证通过才生成临时规则" not in text(app, "#learning-detail")
            assert "手工规则即使 [ ] 停用" not in text(app, "#learning-detail")
            await pilot.press("f5")
            await settle(app, pilot)
            assert "自学习 关闭 · 未运行" in text(app, "#learning-detail")

    asyncio.run(check())


@pytest.mark.parametrize("change", ["unreadable", "renamed"])
def test_missing_draft_owner_keeps_actual_learning_visible_but_read_only(config_dir, change):
    async def check():
        current = record(status="TCP失败", detail="原运行入口的 TCP 失败详情。")
        app = make_app(config_dir, records=(current,))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b", "escape")
            actual = app.manager.config
            if change == "unreadable":
                app.store.path.write_text("enable = [", encoding="utf-8")
                await pilot.press("r")
                await settle(app, pilot)
                assert not app.store.loaded
            else:
                app.manager.fail_apply = True
                app.store.set_listener_group("uu", "renamed", 18443, learn=True, enabled=True)
                app.refresh_view(select=MainRow("group", "uu"))
                await settle(app, pilot)
            panel = app.query_one(LearnPanel)
            assert app.manager.running and app.manager.config is actual
            assert panel.service_name == "uu" and panel.selected == current
            assert "自学习 开启 · 配置不可用" in text(app, "#learning-detail")
            assert "仅供查看" in text(app, "#learning-detail")
            assert current.detail in text(app, "#learning-detail")
            original, disk = app.store.snapshot, app.store.path.read_bytes()
            with patch.object(app.store, "adopt_routes",
                              side_effect=AssertionError("无草稿 owner 时不得导入")):
                app._learning_requested(LearnPanel.Requested("adopt", "uu", current))
            assert not app.manager.toggles and app.store.snapshot is original
            assert app.store.path.read_bytes() == disk

    asyncio.run(check())
