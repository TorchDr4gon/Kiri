"""独立组入口、共享端口与自动学习子行；全部使用离线管理器。"""

import asyncio
import tomllib
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from textual.widgets import DataTable, Input, OptionList

from kiri_config import RouteConfig
from kiri_forms import GroupEditor, RoutesEditor
from kiri_learning import LearningSnapshot
from kiri_panels import DiagnosticsPanel, LearnPanel
from kiri_tui import KiriApp
from kiri_view import MainRow
from kiri_widgets import KeyboardChoice, MemberChecklist

from .helpers import make_store
from .tui import OfflineManager, cancel_form, cell, choose, fill_input, settle, text


SOURCE = '''enable = ["uu"]
[groups.uu]
listen_port = 18443
learn = true
services = []
'''
MANUAL = '''
[[groups.uu.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443
'''
WORK = '''
[groups.work]
listen_port = 19443
learn = true
services = []
'''


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("组入口界面测试不得创建网络连接")))


def learned(group="uu", name="learned-api", host="learn.example.test"):
    route = RouteConfig(name, host, "192.0.2.50", 443, mode="tls")
    return LearningSnapshot(
        group, host, 443, "192.0.2.50", "已启用", 3,
        "TLS 验证通过", True, route, 1.0)


def make_app(folder, *, source=SOURCE, records=()):
    store = make_store(folder, source=source, filename="listeners.toml")
    manager = OfflineManager()
    manager.learning_records = tuple(records)
    manager.learning_snapshot = Mock(side_effect=lambda service=None: tuple(
        record for record in manager.learning_records
        if service is None or record.service == service))

    def toggle(service, host, port):
        current = next(record for record in manager.learning_records
                       if (record.service, record.host, record.port) == (service, host, port))
        updated = replace(
            current, enabled=not current.enabled,
            status="已停用" if current.enabled else "已启用",
            updated_at=current.updated_at + 1)
        manager.learning_records = tuple(
            updated if record is current else record for record in manager.learning_records)
        return updated.enabled

    manager.toggle_learned_route = Mock(side_effect=toggle)
    manager.learned_routes = Mock(side_effect=lambda service, enabled_only=True: tuple(
        replace(record.rule, enabled=record.enabled)
        for record in manager.learning_records
        if record.service == service and record.rule is not None
        and (record.enabled or not enabled_only)))
    return KiriApp(store.path, manager)


async def tab_to(pilot, field):
    for _ in range(16):
        if pilot.app.focused is field:
            return
        await pilot.press("tab")
    assert pilot.app.focused is field


async def replace_input(pilot, field, value):
    await tab_to(pilot, field)
    await fill_input(pilot, field, value)


async def fill_route(app, pilot, *, match_host="second.example.test",
                     target_host="192.0.2.11", target_port="8443"):
    for key, value in (
            ("match_host", match_host), ("target_host", target_host),
            ("target_port", target_port)):
        await replace_input(pilot, app.query_one(f"#route-{key}", Input), value)
    await pilot.press("ctrl+s")
    await settle(app, pilot)


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_empty_group_checkbox_saves_offline_and_runs_only_after_f5(config_dir, size):
    async def check():
        app = make_app(config_dir, source=SOURCE.replace('["uu"]', "[]"))
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            group = MainRow("group", "uu")
            original = app.store.text
            assert app._rows == [group]
            assert cell(app, group, "enabled") == "[ ]"
            assert cell(app, group, "port") == "18443"
            assert "学习 开" in cell(app, group, "target").plain
            await pilot.press("right", "left", "enter", "enter", "tab", "escape")
            assert app.store.text == original
            assert not app.store.enabled and not app.manager.config.services
            await pilot.press("space")
            assert app.store.enabled == ["uu"]
            assert cell(app, group, "enabled") == "[x]"
            assert not app.manager.config.services
            assert app.store.path.read_bytes() == disk
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.manager.running and not app.manager.config.services
            assert not app.store.dirty
            await pilot.press("f5")
            await settle(app, pilot)
            actual, = app.manager.config.services
            assert actual.name == "uu" and actual.listen_port == 18443
            assert actual.protocol == "socks5" and actual.learn and not actual.routes
            assert app._rows == [group]
            assert "运行 1 个入口" in text(app, "#summary")
            assert "临时服务" not in text(app, "#summary")
            app.manager.log("INFO", "empty group learning", "uu")
            app.manager.log("INFO", "other entry", "other")
            await pilot.press("f")
            assert app._selected_services() == ("uu",)
            await pilot.press("space", "ctrl+s")
            await settle(app, pilot)
            assert not app.manager.config.services
            assert app._rows == [group] and cell(app, group, "enabled") == "[ ]"
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_new_group_form_has_port_learning_enabled_and_keyboard_visible_fields(config_dir, size):
    async def check():
        app = make_app(config_dir, source="enable = []\n")
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            screen = app.screen
            await pilot.press("g")
            form = app.query_one(GroupEditor)
            assert form.listener_group and app.screen is screen
            assert len(app.screen_stack) == 1
            assert not list(form.query("Button, Checkbox, Select"))
            assert form.query_one("#group-learn", KeyboardChoice).value == "y"
            assert form.query_one("#group-enabled", KeyboardChoice).value == "n"
            await fill_input(pilot, form.query_one("#group-name", Input), "学习入口")
            await pilot.press("ctrl+s")
            assert app.editing_group and form.has_class("invalid")
            port = form.query_one("#group-listen_port", Input)
            assert app.focused is port
            await fill_input(pilot, port, "18443")
            assert not form.has_class("invalid")
            for selector in ("#group-learn", "#group-enabled"):
                await pilot.press("tab")
                field = form.query_one(selector, KeyboardChoice)
                assert app.focused is field
                await pilot.pause()
                assert field.content_region.height > 0 and field.content_region.width > 0
                assert form.content_region.contains_region(field.region)
            await pilot.press("y", "tab")
            assert app.focused is form.query_one("#group-name", Input)
            await pilot.press("shift+tab")
            assert app.focused is form.query_one("#group-enabled", KeyboardChoice)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group
            group = MainRow("group", "学习入口")
            assert app.selected_row == group
            configured = app.store.snapshot.listener_groups["学习入口"]
            assert configured.listen_port == 18443 and configured.learn
            assert not configured.services and app.store.enabled == ["学习入口"]
            assert app.store.path.read_bytes() != disk
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert not app.manager.config.services
            await pilot.press("e")
            assert form.listener_group
            assert port.value == "18443"
            assert form.query_one("#group-enabled", KeyboardChoice).value == "y"
            before = app.store.text
            await pilot.press("escape")
            assert app.store.text == before

    asyncio.run(check())


def test_existing_group_without_learning_field_keeps_learning_off_after_edit(config_dir):
    async def check():
        app = make_app(config_dir, source=SOURCE.replace("learn = true\n", ""))
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            assert not app.store.snapshot.listener_groups["uu"].learn
            await pilot.press("e")
            form = app.query_one(GroupEditor)
            assert form.query_one("#group-learn", KeyboardChoice).value == "n"
            await fill_input(pilot, form.query_one("#group-name", Input), "renamed")
            await pilot.press("tab")
            await fill_input(pilot, form.query_one("#group-listen_port", Input), "19443")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group
            configured = app.store.snapshot.listener_groups["renamed"]
            assert configured.listen_port == 19443 and not configured.learn
            assert app.store.enabled == ["renamed"]
            assert not app.manager.config.services
            assert app.store.path.read_bytes() != disk
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text

    asyncio.run(check())


def test_learning_panel_survives_unreadable_reload_and_keeps_running_group_visible(config_dir):
    async def check():
        app = make_app(config_dir, records=(learned(),))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            assert app.query_one(LearnPanel).service_name == "uu"
            active = app.manager.config
            app.store.path.write_text("enable = [", encoding="utf-8")
            await pilot.press("r")
            await settle(app, pilot)
            assert not app.store.loaded and app.error
            assert app.manager.config is active
            assert MainRow("group", "uu") in app._rows
            assert MainRow("service", "uu") not in app._rows
            assert "分组 uu" in text(app, "#learning-detail")
            assert len(app.manager.applied) == 1

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_manual_children_share_port_toggle_individually_and_edit_inline(config_dir, size):
    async def check():
        app = make_app(config_dir, source=SOURCE.replace("services = []\n", "") + MANUAL)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            group = MainRow("group", "uu")
            child = MainRow("route", "api.example.test:443", "uu")
            assert app._rows == [group, child]
            assert cell(app, child, "port") == cell(app, group, "port") == "18443"
            assert cell(app, child, "name").plain.endswith("api.example.test:443")
            assert cell(app, child, "target").plain == "192.0.2.10:443"
            await pilot.press("down", "space")
            await settle(app, pilot)
            assert app.store.enabled == ["uu"]
            assert cell(app, child, "enabled") == "[ ]"
            assert cell(app, group, "enabled") == "[x]"
            assert app.manager.config.services[0].routes[0].enabled is False
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.manager.config.services[0].routes[0].enabled is False
            assert len(app.manager.config.services) == 1
            await pilot.press("e")
            editor = app.query_one(RoutesEditor)
            assert app.editing_routes and editor.editing_route
            assert editor.direct
            assert editor.editing_key == child.name and editor.listener_group
            assert len(app.screen_stack) == 1
            assert not editor.query_one("#route-name").display
            assert not editor.query_one("#route-name-label").display
            assert not list(editor.query("Button, Checkbox, Select"))
            first = editor.query_one("#route-match_host", Input)
            for key in (
                    "match_host", "target_host", "target_port", "mode", "gap_ms",
                    "desync", "enabled", "fallback_hosts"):
                field = editor.query_one(f"#route-{key}")
                assert app.focused is field
                await pilot.pause()
                assert field.content_region.height > 0 and field.content_region.width > 0
                assert editor.query_one("#route-fields").scrollable_content_region.contains_region(
                    field.region)
                await pilot.press("tab")
            assert app.focused is first
            await pilot.press("shift+tab")
            assert app.focused is editor.query_one("#route-fallback_hosts", Input)
            await pilot.press("tab")
            assert app.focused is first
            await replace_input(pilot, first, "renamed.example.test")
            await replace_input(pilot, editor.query_one("#route-target_port", Input), "9443")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_routes
            assert app.focused is app.query_one("#services", DataTable)
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            updated = "renamed.example.test:9443"
            assert app.store.snapshot.listener_groups["uu"].services[0].name == updated
            selected = MainRow("route", updated, "uu")
            assert app.selected_row == selected
            assert MainRow("route", updated, "uu") in app._rows
            assert child not in app._rows
            await pilot.press("space")
            assert app.selected_row == selected
            assert app.store.enabled == ["uu"]
            assert app.store.snapshot.listener_groups["uu"].services[0].enabled
            await choose(app, pilot, "group", "uu")
            disk = app.store.path.read_bytes()
            await pilot.press("a")
            assert app.editing_routes and editor.editing_route
            assert editor.editing_key is None and editor.owner == "uu"
            await fill_route(app, pilot)
            await settle(app, pilot)
            assert len(app.store.snapshot.listener_groups["uu"].services) == 2
            assert app.store.path.read_bytes() != disk
            assert not app.store.dirty and not app.editing_routes
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert len(app.manager.config.services[0].routes) == 2
            second = "second.example.test:8443"
            await choose(app, pilot, "route", second, "uu")
            await pilot.press("o")
            assert not editor.editing_route and not editor.direct
            await pilot.press("enter")
            assert editor.editing_route and editor.editing_key == second
            assert app.focused is first
            await pilot.press("escape")
            options = editor.query_one("#routes-list", OptionList)
            assert options.get_option_at_index(options.highlighted).id == second
            await pilot.press("d")
            assert len(app.store.snapshot.listener_groups["uu"].services) == 1
            assert MainRow("route", second, "uu") not in app._rows
            assert app.store.path.read_text(encoding="utf-8") != app.store.text
            assert app.store.dirty
            await pilot.press("escape", "u")
            assert len(app.store.snapshot.listener_groups["uu"].services) == 2
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.manager.config.services) == 1
            assert len(app.manager.config.services[0].routes) == 2
            assert not app.store.names and not app.manager.servers
            saved = tomllib.loads(app.store.path.read_text(encoding="utf-8"))
            assert all("name" not in section for section in saved["groups"]["uu"]["services"])

    asyncio.run(check())


def test_group_targets_on_multiple_ports_have_no_alias_in_list_or_diagnostics(config_dir):
    async def check():
        source = (
            SOURCE.replace('["uu"]', '["uu", "vv", "root"]').replace("services = []\n", "")
            + MANUAL.replace('match_host =', 'name = "old-alias"\nmatch_host =')
            + '''
[[groups.uu.services]]
name = "other-alias"
match_host = "api.example.test"
target_host = "2001:db8::11"
target_port = 8443
[groups.vv]
listen_port = 20443
[[groups.vv.services]]
match_host = "api.example.test"
target_host = "192.0.2.30"
target_port = 8443
[root]
listen_port = 19443
protocol = "socks5"
[[root.routes]]
name = "root-rule"
match_host = "root.example.test"
target_host = "192.0.2.90"
target_port = 443
''')
        app = make_app(config_dir, source=source)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            original = app.store.text
            first = MainRow("route", "api.example.test:443", "uu")
            second = MainRow("route", "api.example.test:8443", "uu")
            assert first in app._rows and second in app._rows
            assert cell(app, first, "name").plain.endswith(first.name)
            assert cell(app, second, "name").plain.endswith(second.name)
            assert cell(app, first, "target").plain == "192.0.2.10:443"
            assert cell(app, second, "target").plain == "[2001:db8::11]:8443"
            await pilot.press("o")
            editor = app.query_one(RoutesEditor)
            assert not editor.editing_route and editor.listener_group
            assert text(app, "#routes-title") == "分组 uu · 子服务"
            options = editor.query_one("#routes-list", OptionList)
            for index, identity in enumerate((first.name, second.name)):
                option = options.get_option_at_index(index)
                assert option.id == identity
                assert option.prompt.plain.count("api.example.test") == 1
                assert identity in option.prompt.plain and "alias" not in option.prompt.plain
            await pilot.press("down", "enter")
            assert app.focused is editor.query_one("#route-match_host", Input)
            await replace_input(pilot, editor.query_one("#route-target_port", Input), "443")
            await pilot.press("ctrl+s")
            assert editor.has_class("invalid") and editor.editing_route
            assert "冲突" in text(app, "#routes-error")
            assert app.store.text == original
            assert editor.query_one("#route-target_port", Input).value == "443"
            await cancel_form(app, pilot)
            await pilot.press("escape")
            await choose(app, pilot, "route", second.name, "uu")
            diagnose = AsyncMock(return_value="离线诊断结果")
            with patch("kiri_diagnostics.diagnose", new=diagnose):
                await pilot.press("t")
                diagnose.assert_not_awaited()
                targets = app.query_one("#diagnostic-targets", DataTable)
                assert [column.label.plain for column in targets.columns.values()] == [
                    "端口", "精确域名", "主上游"]
                assert targets.cursor_row == 1
                assert [value.plain for value in targets.get_row_at(0)] == [
                    "443", "api.example.test", "192.0.2.10:443"]
                assert [value.plain for value in targets.get_row_at(1)] == [
                    "8443", "api.example.test", "[2001:db8::11]:8443"]
                await pilot.press("enter")
                await settle(app, pilot)
                diagnose.assert_awaited_once()
                service, route = diagnose.await_args.args
                assert service.name == "uu" and route.name == second.name
                assert route.target_port == 8443
                await choose(app, pilot, "service", "root")
                await pilot.press("t")
                assert next(iter(targets.columns.values())).label.plain == "规则"
                assert targets.get_row_at(0)[0].plain == "root-rule"
                await choose(app, pilot, "route", first.name, "uu")
                await pilot.press("t")
                assert next(iter(targets.columns.values())).label.plain == "端口"
                assert targets.cursor_row == 0
                await pilot.press("enter")
                await settle(app, pilot)
                assert diagnose.await_args.args[0].name == "uu"
                assert diagnose.await_args.args[1].name == first.name
                assert diagnose.await_args.args[1].target_port == 443
                await choose(app, pilot, "route", second.name, "vv")
                await pilot.press("t", "enter")
                await settle(app, pilot)
                assert diagnose.await_args.args[0].name == "vv"
                assert diagnose.await_args.args[1].name == second.name
                assert diagnose.await_args.args[1].target_host == "192.0.2.30"
                assert diagnose.await_count == 3
                assert app.store.text == original and not app.store.dirty
                await choose(app, pilot, "route", first.name, "uu")
                await pilot.press("space")
                assert app.store.enabled == ["uu", "vv", "root"]
                assert cell(app, first, "enabled") == "[ ]"
                assert cell(app, second, "enabled") == "[x]"
                assert cell(app, MainRow("route", second.name, "vv"), "enabled") == "[x]"
                await pilot.press("ctrl+s")
                await settle(app, pilot)
                await pilot.press("t")
                assert "已停用" in text(app, "#notice")
                assert diagnose.await_count == 3
                await choose(app, pilot, "route", second.name, "uu")
                await pilot.press("t", "enter")
                await settle(app, pilot)
                assert diagnose.await_count == 4
                assert diagnose.await_args.args[0].name == "uu"
                assert diagnose.await_args.args[1].target_port == 8443
                assert not app.query_one(DiagnosticsPanel).running
            assert not app.store.dirty

    asyncio.run(check())


def test_editing_domain_and_port_keeps_selection_in_original_group(config_dir):
    async def check():
        source = (
            SOURCE.replace('["uu"]', '["uu", "vv"]').replace("services = []\n", "")
            + MANUAL + '''
[groups.vv]
listen_port = 19443
[[groups.vv.services]]
match_host = "moved.example.test"
target_host = "192.0.2.21"
target_port = 8443
''')
        app = make_app(config_dir, source=source)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await choose(app, pilot, "route", "api.example.test:443", "uu")
            await pilot.press("e")
            editor = app.query_one(RoutesEditor)
            await fill_route(
                app, pilot, match_host="Moved.Example.Test.", target_port="8443")
            identity = "moved.example.test:8443"
            assert not editor.editing_route and not editor.has_class("invalid")
            assert not app.editing_routes and editor.direct
            assert MainRow("route", identity, "uu") in app._rows
            assert MainRow("route", identity, "vv") in app._rows
            assert MainRow("route", "api.example.test:443", "uu") not in app._rows
            selected = MainRow("route", identity, "uu")
            assert app.selected_row == selected
            assert not app.store.dirty
            assert app.store.path.read_bytes() != disk
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            await pilot.press("o")
            option = editor.query_one("#routes-list", OptionList).get_option_at_index(0)
            assert option.id == identity
            assert identity in option.prompt.plain
            assert "Moved.Example.Test." not in option.prompt.plain
            await pilot.press("escape", "space")
            assert app.store.enabled == ["uu", "vv"]
            assert app.selected_row == selected
            assert not app.store.snapshot.listener_groups["uu"].services[0].enabled
            assert cell(app, selected, "enabled") == "[ ]"
            assert cell(app, MainRow("group", "vv"), "enabled") == "[x]"
            assert cell(app, MainRow("route", identity, "vv"), "enabled") == "[x]"
            assert not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("delete_first", [False, True])
def test_positional_children_follow_actual_selected_entry_after_delete_and_completion(
        config_dir, delete_first):
    async def check():
        source = SOURCE.replace("services = []\n", "") + "".join(
            f"\n[[groups.uu.services]]\nenabled = false\ngap_ms = {gap}\n"
            for gap in (3, 7, 9))
        app = make_app(config_dir, source=source)
        disk = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await choose(app, pilot, "route", "@1", "uu")
            assert app._row_route(app.selected_row).gap_ms == 7
            await pilot.press("o")
            editor = app.query_one(RoutesEditor)
            assert not editor.editing_route and not editor.direct
            if delete_first:
                await pilot.press("home", "d")
                assert not editor.editing_route
                assert editor._selected_key() == "@0"
                assert app.selected_row == MainRow("route", "@0", "uu")
                assert app._row_route(app.selected_row).gap_ms == 7
                assert [route.gap_ms for route in app.store.snapshot.listener_groups[
                    "uu"].services] == [7, 9]
                await pilot.press("escape")
                assert app.selected_row == MainRow("route", "@0", "uu")
                assert app._row_route(app.selected_row).gap_ms == 7
                await pilot.press("e")
            else:
                await pilot.press("enter")
            assert editor.query_one("#route-gap_ms", Input).value == "7"
            await fill_route(app, pilot, match_host="completed.example.test")
            identity = "completed.example.test:8443"
            selected = MainRow("route", identity, "uu")
            assert app.selected_row == selected
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            if delete_first:
                assert not app.editing_routes and editor.direct
            else:
                assert app.editing_routes and not editor.direct
                assert editor._selected_key() == identity
            assert app._row_route(app.selected_row).gap_ms == 7
            third = MainRow("route", "@1" if delete_first else "@2", "uu")
            assert app._row_route(third).gap_ms == 9
            assert not app._row_route(third).enabled
            if app.editing_routes:
                await pilot.press("escape")
            saved = app.store.path.read_bytes()
            await pilot.press("space")
            assert app.selected_row == selected
            assert app._row_route(selected).enabled
            assert app._row_route(selected).gap_ms == 7
            assert not app._row_route(third).enabled
            assert app._row_route(third).gap_ms == 9
            assert app.store.enabled == ["uu"]
            assert saved != disk
            assert app.store.path.read_bytes() == saved and app.store.dirty
            assert not app.manager.applied

    asyncio.run(check())


def test_group_child_without_port_edits_and_submits_with_default_443(config_dir):
    async def check():
        source = (
            SOURCE.replace("services = []\n", "")
            + MANUAL.replace("target_port = 443\n", ""))
        app = make_app(config_dir, source=source)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            disk = app.store.path.read_bytes()
            row = MainRow("route", "api.example.test:443", "uu")
            assert cell(app, row, "name").plain.endswith("api.example.test:443")
            assert cell(app, row, "target").plain == "192.0.2.10:443"
            await choose(app, pilot, "route", row.name, "uu")
            await pilot.press("e")
            editor = app.query_one(RoutesEditor)
            assert editor.query_one("#route-target_port", Input).value == "443"
            assert app.focused is editor.query_one("#route-match_host", Input)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not editor.editing_route and not editor.has_class("invalid")
            assert not app.editing_routes and editor.direct
            assert app.selected_row == row
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            await pilot.press("o")
            assert editor._selected_key() == row.name
            prompt = editor.query_one("#routes-list", OptionList).get_option_at_index(0).prompt
            assert prompt.plain == "[x] api.example.test:443 → 192.0.2.10:443"
            await pilot.press("escape")
            assert app.selected_row == row
            assert app.store.snapshot.listener_groups["uu"].services[0].target_port == 443
            assert app.store.path.read_bytes() != disk
            entry, = tomllib.loads(
                app.store.path.read_text(encoding="utf-8"))["groups"]["uu"]["services"]
            assert "name" not in entry
            assert entry.get("target_port", 443) == 443
            await pilot.press("a")
            assert editor.query_one("#route-target_port", Input).value == "443"

    asyncio.run(check())


def test_closing_unchanged_list_restores_selected_child_and_expands_its_group(config_dir):
    async def check():
        source = (
            SOURCE.replace("services = []\n", "") + MANUAL
            + MANUAL.replace("target_port = 443", "target_port = 8443"))
        app = make_app(config_dir, source=source)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            await pilot.press("left", "o", "down")
            editor = app.query_one(RoutesEditor)
            assert editor._selected_key() == "api.example.test:8443"
            assert not editor.editing_route
            assert app._rows == [MainRow("group", "uu")]
            await pilot.press("escape")
            selected = MainRow("route", "api.example.test:8443", "uu")
            assert app.selected_row == selected
            assert "uu" not in app._collapsed
            assert app.store.text == original and not app.store.dirty
            await pilot.press("space")
            first, second = app.store.snapshot.listener_groups["uu"].services
            assert first.enabled and not second.enabled
            assert app.store.enabled == ["uu"] and app.selected_row == selected
            assert not app.manager.running and not app.manager.config.services

    asyncio.run(check())


def test_incomplete_disabled_group_child_can_be_created_and_repaired_without_name(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            disk = app.store.path.read_bytes()
            await pilot.press("a")
            editor = app.query_one(RoutesEditor)
            assert app.focused is editor.query_one("#route-match_host", Input)
            enabled = editor.query_one("#route-enabled", KeyboardChoice)
            await tab_to(pilot, enabled)
            await pilot.press("n", "ctrl+s")
            await settle(app, pilot)
            assert not editor.editing_route and not editor.has_class("invalid")
            assert not app.editing_routes and editor.direct
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            entry, = app.store.data["groups"]["uu"]["services"]
            assert "name" not in entry and entry["enabled"] is False
            pending = MainRow("route", "@0", "uu")
            assert pending in app._rows
            assert "@0" not in cell(app, pending, "name").plain
            assert cell(app, pending, "name").plain.endswith("—:443")
            await pilot.press("o")
            options = editor.query_one("#routes-list", OptionList)
            assert "@0" not in options.get_option_at_index(0).prompt.plain
            await pilot.press("enter")
            assert app.focused is editor.query_one("#route-match_host", Input)
            await fill_route(app, pilot)
            assert not editor.editing_route and not editor.has_class("invalid")
            identity = "second.example.test:8443"
            assert pending not in app._rows
            assert MainRow("route", identity, "uu") in app._rows
            assert app.editing_routes and not editor.direct
            assert not app.store.dirty
            saved = app.store.path.read_bytes()
            assert saved != disk and saved == app.store.text.encode("utf-8")
            await pilot.press("space")
            assert app.store.snapshot.listener_groups["uu"].services[0].enabled
            assert all("name" not in row for row in app.store.data["groups"]["uu"]["services"])
            assert app.store.path.read_bytes() == saved and app.store.dirty
            assert not app.manager.running and not app.manager.config.services

    asyncio.run(check())


def test_learning_changes_add_scoped_children_even_while_group_collapsed(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("left")
            app.manager.learning_records = (learned(),)
            with patch("kiri_tui.service_views",
                       side_effect=AssertionError("学习变化不得重建根服务视图")):
                app._tick()
            assert app._rows == [MainRow("group", "uu")]
            assert app._groups["uu"].total == 1
            assert "临时服务 1" in text(app, "#summary")
            await pilot.press("right")
            assert app._rows == [
                MainRow("group", "uu"), MainRow("learned", "learned-api", "uu")]
            assert cell(app, app._rows[1], "name").plain.endswith("learn.example.test:443")
            assert "learned-api" not in cell(app, app._rows[1], "name").plain
            assert cell(app, app._rows[1], "target").plain == "192.0.2.50:443"
            await pilot.press("down", "i")
            assert "临时学习服务  learn.example.test:443" in text(app, "#details-small")
            assert "learned-api" not in text(app, "#details-small")
            assert "所属分组  uu" in text(app, "#details-small")
            assert "共享入口  127.0.0.1:18443" in text(app, "#details-small")

    asyncio.run(check())


@pytest.mark.parametrize("action", ["s", "e"])
def test_learned_children_toggle_temporarily_and_adopt_only_their_group(config_dir, action):
    async def check():
        source = SOURCE.replace('["uu"]', '["uu", "work"]') + WORK
        app = make_app(config_dir, source=source, records=(
            learned(), learned("work", host="work.example.test")))
        disk = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            original = app.store.text
            await choose(app, pilot, "learned", "learned-api", "uu")
            await pilot.press("space")
            app.manager.toggle_learned_route.assert_called_once_with(
                "uu", "learn.example.test", 443)
            assert app.store.text == original
            assert cell(app, MainRow("learned", "learned-api", "uu"), "enabled") == "[ ]"
            assert cell(app, MainRow("learned", "learned-api", "work"), "enabled") == "[x]"
            with patch.object(app.store, "adopt_routes", wraps=app.store.adopt_routes) as adopt:
                await pilot.press(action)
                await settle(app, pilot)
                adopt.assert_called_once()
                assert adopt.call_args.args[0] == "uu"
                assert adopt.call_args.args[1][0].enabled is False
            assert not app.store.snapshot.listener_groups["work"].services
            route, = app.store.snapshot.listener_groups["uu"].services
            assert route.match_host == "learn.example.test" and not route.enabled
            assert app.store.path.read_bytes() == disk and len(app.manager.applied) == 2
            assert MainRow("learned", "learned-api", "uu") not in app._rows
            adopted = MainRow("route", "learn.example.test:443", "uu")
            assert adopted in app._rows and app.selected_row == adopted
            assert all("name" not in section
                       for section in app.store.data["groups"]["uu"]["services"])
            if action == "e":
                editor = app.query_one(RoutesEditor)
                assert editor.editing_route and editor.direct
                assert not editor.query_one("#route-name").display
                assert app.focused is editor.query_one("#route-match_host", Input)
                await pilot.press("escape")
                assert not app.editing_routes
                assert app.focused is app.query_one("#services", DataTable)
            await pilot.press("u")
            await settle(app, pilot)
            assert app.store.text == original
            assert MainRow("learned", "learned-api", "uu") in app._rows
            await choose(app, pilot, "learned", "learned-api", "uu")
            await pilot.press("s", "ctrl+s")
            await settle(app, pilot)
            saved = tomllib.loads(app.store.path.read_text(encoding="utf-8"))
            entry, = saved["groups"]["uu"]["services"]
            assert "name" not in entry and entry["enabled"] is False
            assert entry["match_host"] == "learn.example.test" and entry["target_port"] == 443
            assert app.manager.config.services[0].routes[0].name == "learn.example.test:443"

    asyncio.run(check())


@pytest.mark.parametrize("kind", ["group", "route", "learned"])
def test_learning_panel_and_draft_switch_resolve_the_group_from_every_row(config_dir, kind):
    async def check():
        source = SOURCE.replace("services = []\n", "") + MANUAL
        app = make_app(config_dir, source=source, records=(learned(),))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            name = {
                "group": "uu", "route": "api.example.test:443", "learned": "learned-api"}[kind]
            await choose(app, pilot, kind, name, None if kind == "group" else "uu")
            await pilot.press("b")
            panel = app.query_one(LearnPanel)
            assert panel.service_name == "uu"
            assert "分组 uu" in text(app, "#learning-detail")
            await pilot.press("ctrl+l")
            await settle(app, pilot)
            assert not app.store.snapshot.listener_groups["uu"].learn
            assert not app.manager.config.services[0].learn
            assert len(app.manager.applied) == 2
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.manager.config.services[0].learn
            assert "learn" not in app.store.data

    asyncio.run(check())


def test_stale_group_learning_request_cannot_act_on_another_selected_group(config_dir):
    async def check():
        record = learned()
        source = SOURCE.replace('["uu"]', '["uu", "work"]') + WORK
        app = make_app(config_dir, source=source, records=(record,))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await pilot.press("b")
            await choose(app, pilot, "group", "work")
            before = app.store.text
            with patch.object(app.store, "adopt_routes",
                              side_effect=AssertionError("旧分组上下文不得写草稿")):
                app._learning_requested(LearnPanel.Requested("adopt", "uu", record))
            assert app.store.text == before
            app.manager.toggle_learned_route.assert_not_called()
            assert "已切换" in text(app, "#notice")

    asyncio.run(check())


def test_hidden_learned_row_returns_to_parent_instead_of_same_name_in_another_group(config_dir):
    async def check():
        source = SOURCE.replace('["uu"]', '["uu", "vv"]') + WORK.replace("work", "vv")
        app = make_app(config_dir, source=source, records=(
            learned(), learned("vv")))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await choose(app, pilot, "learned", "learned-api", "uu")
            await pilot.press("ctrl+l")
            assert not app.store.snapshot.listener_groups["uu"].learn
            assert MainRow("learned", "learned-api", "uu") not in app._rows
            assert MainRow("learned", "learned-api", "vv") in app._rows
            assert app.selected_row == MainRow("group", "uu")
            await pilot.press("space")
            assert app.store.enabled == ["vv"]
            assert cell(app, MainRow("group", "vv"), "enabled") == "[x]"
            assert cell(app, MainRow("learned", "learned-api", "vv"), "enabled") == "[x]"
            app.manager.toggle_learned_route.assert_not_called()

    asyncio.run(check())


def test_legacy_group_editor_remains_member_mode_without_automatic_migration(config_dir):
    async def check():
        source = '''enable = []
[groups]
old = ["one"]
[one]
listen_port = 8443
target_host = "192.0.2.10"
target_port = 443
'''
        app = make_app(config_dir, source=source)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("e")
            form = app.query_one(GroupEditor)
            assert not form.listener_group
            members = form.query_one("#group-members", MemberChecklist)
            assert members.selected == ("one",) and members.region.height > 0
            await pilot.press("tab", "space", "ctrl+s")
            assert not app.editing_group
            assert app.store.groups["old"] == ()
            assert not app.store.is_listener_group("old")
            assert not app.store.snapshot.listener_groups
            assert not app.store.enabled

    asyncio.run(check())
