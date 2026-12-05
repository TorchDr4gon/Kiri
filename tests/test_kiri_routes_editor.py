"""内嵌路由及备用目标表单；仅使用配置草稿和独立 App，不创建端口。"""

import asyncio
from unittest.mock import patch

import pytest
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Input, OptionList, Static

from kiri_forms import RoutesEditor, ServiceEditor
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import cancel_form


SERVICE = (
    'enable = ["proxy"]\n'
    '[proxy]\nlisten_port = 18443\nprotocol = "socks5"\n'
    'target_host = "192.0.2.10"\ntarget_port = 443\n'
    'mode = "raw"\ngap_ms = 0\n'
)
EMPTY = SERVICE + 'routes = []\n'
LEGACY = (
    SERVICE + 'match_host = "Game.Example." # keep legacy match\n'
    'fallback_hosts = ["192.0.2.11", "2001:db8::11"] # keep legacy backups\n'
)
RULE = (
    '\n[[proxy.routes]] # keep rule\nname = "first"\n'
    'match_host = "api.example.test"\n'
    'target_host = "192.0.2.20"\ntarget_port = 8443\n'
    'mode = "http"\ngap_ms = 3\ndesync = "oob"\n'
    'fallback_hosts = ["192.0.2.21", "192.0.2.22"]\n'
)


def rule(store, name):
    return next(route for route in store.data["proxy"]["routes"] if route["name"] == name)


class RoutesApp(App):
    BINDINGS = [Binding("ctrl+s", "outer_save", show=False)]

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.editor = RoutesEditor(store, id="routes-form")
        self.changes = []
        self.closed = 0
        self.outer_saves = 0

    def compose(self) -> ComposeResult:
        yield self.editor

    def on_mount(self):
        self.editor.edit("proxy")

    @on(RoutesEditor.Changed)
    def route_changed(self, event):
        event.stop()
        self.changes.append(self.store.text)

    @on(RoutesEditor.Closed)
    def route_closed(self, event):
        event.stop()
        self.closed += 1

    @on(RoutesEditor.SaveRequested)
    def route_save_requested(self, event):
        event.stop()
        self.action_outer_save()

    def action_outer_save(self):
        self.outer_saves += 1


class ServiceApp(App):
    def __init__(self, store, name="proxy"):
        super().__init__()
        self.store = store
        self.service_name = name
        self.submitted = []

    def compose(self) -> ComposeResult:
        yield Static("服务表单测试容器")

    def on_mount(self):
        self.push_screen(
            ServiceEditor(self.store, self.service_name), self.submitted.append)


async def tab_to(pilot, field):
    for _ in range(16):
        if pilot.app.focused is field:
            return
        await pilot.press("tab")
    assert pilot.app.focused is field


async def replace(pilot, field, value):
    await tab_to(pilot, field)
    await pilot.press("ctrl+shift+a", *(tuple(value) if value else ("backspace",)))
    assert field.value == value


async def select(pilot, field, value):
    await tab_to(pilot, field)
    tokens = tuple(token for token, _ in field.options)
    await pilot.press("home", *(["right"] * tokens.index(value)))
    assert field.value == value


async def fill_rule(app, pilot, *, name="first", match_host="api.example.test",
                    target_host="192.0.2.20", target_port="8443", gap_ms="3",
                    enabled="y", fallback_hosts="192.0.2.21, 192.0.2.22",
                    submit="ctrl+s", advance="tab"):
    fields = {
        "name": name, "match_host": match_host, "target_host": target_host,
        "target_port": target_port, "mode": "http", "gap_ms": gap_ms,
        "desync": "oob", "enabled": enabled, "fallback_hosts": fallback_hosts,
    }
    for key, value in fields.items():
        field = app.editor.query_one(f"#route-{key}")
        if key != "name":
            await pilot.press(advance)
        if isinstance(field, KeyboardChoice):
            await select(pilot, field, value)
        else:
            await replace(pilot, field, value)
        await pilot.pause()
        assert app.focused is field
        assert field.content_region.height > 0
        assert field.content_region.width > 0
        assert app.editor.query_one("#route-fields").scrollable_content_region.contains_region(
            field.region)
    if submit is not None:
        await pilot.press(submit)


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("submit", ["enter", "ctrl+s"])
def test_empty_rule_list_keyboard_crud_toggle_and_ordered_fallbacks(
        config_dir, size, submit):
    advance = "tab"
    async def check():
        store = make_store(config_dir, source=EMPTY)
        source = store.path.read_bytes()
        app = RoutesApp(store)
        with patch.object(store, "save", side_effect=AssertionError("表单不得保存")):
            async with app.run_test(size=size) as pilot:
                main_screen = app.screen
                options = app.editor.query_one("#routes-list", OptionList)
                assert app.focused is options
                assert options.highlighted is None
                assert not list(app.query("Button, Checkbox, Select"))
                await pilot.press("ctrl+s")
                assert app.outer_saves == 1
                assert not store.dirty

                await pilot.press("a")
                assert app.editor.editing_route
                assert app.focused is app.editor.query_one("#route-name", Input)
                await fill_rule(app, pilot, submit=submit, advance=advance)
                assert not app.editor.editing_route
                assert app.closed == 1
                app.editor.edit("proxy")
                await pilot.pause()
                assert app.focused is options
                first = rule(store, "first")
                assert first["match_host"] == "api.example.test"
                assert first["target_host"] == "192.0.2.20"
                assert first["target_port"] == 8443
                assert first["mode"] == "http"
                assert first["gap_ms"] == 3
                assert first["desync"] == "oob"
                assert first.get("enabled", True) is True
                assert tuple(first["fallback_hosts"]) == ("192.0.2.21", "192.0.2.22")
                assert len(app.changes) == 1
                assert store.dirty
                assert store.path.read_bytes() == source

                await pilot.press("space")
                assert rule(store, "first")["enabled"] is False
                assert len(app.changes) == 2
                await pilot.press("x")
                assert rule(store, "first")["enabled"] is False
                assert len(app.changes) == 2
                await pilot.press("space")
                assert rule(store, "first")["enabled"] is True
                assert len(app.changes) == 3
                assert options.get_option_at_index(0).prompt.plain.startswith("[x]")

                await pilot.press("enter")
                assert app.editor.editing_key == "first"
                assert app.editor.query_one("#route-mode", KeyboardChoice).value == "http"
                assert app.editor.query_one("#route-desync", KeyboardChoice).value == "oob"
                assert app.editor.query_one("#route-fallback_hosts", Input).value == (
                    "192.0.2.21, 192.0.2.22")
                await replace(
                    pilot, app.editor.query_one("#route-name", Input), "renamed")
                await tab_to(pilot, app.editor.query_one("#route-enabled", KeyboardChoice))
                await pilot.press("ctrl+s")
                assert not app.editor.editing_route
                assert tuple(route["name"] for route in store.data["proxy"]["routes"]) == (
                    "renamed",)
                assert len(app.changes) == 4
                assert app.closed == 2
                app.editor.edit("proxy")
                await pilot.pause()
                await pilot.press("enter", "ctrl+s")
                assert not app.editor.editing_route
                assert len(app.changes) == 4
                assert app.closed == 3
                app.editor.edit("proxy")
                await pilot.pause()
                await pilot.press("d")
                assert not store.data["proxy"].get("routes", {})
                assert options.highlighted is None
                assert len(app.changes) == 5
                assert store.path.read_bytes() == source
                assert app.outer_saves == 4
                assert app.screen is main_screen
                assert len(app.screen_stack) == 1
                await pilot.press("escape")
                assert app.closed == 4

    asyncio.run(check())


@pytest.mark.parametrize(("key", "valid"), [
    ("match_host", "api.example.test"),
    ("target_host", "192.0.2.20"),
    ("target_port", "8443"),
])
def test_existing_rule_cleared_field_is_validated_instead_of_restoring_old_value(
        config_dir, key, valid):
    async def check():
        store = make_store(config_dir, source=SERVICE + RULE)
        original = store.text
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            field = app.editor.query_one(f"#route-{key}", Input)
            await replace(pilot, field, "")
            await pilot.press("ctrl+s")
            assert app.editor.editing_route
            assert app.editor.has_class("invalid")
            assert key in app.editor.query_one("#routes-error", Static).content
            assert field.value == ""
            assert store.text == original
            assert not app.changes
            await replace(pilot, field, valid)
            assert not app.editor.has_class("invalid")
            await pilot.press("ctrl+s")
            assert not app.editor.editing_route
            assert store.path.read_text(encoding="utf-8") == original

    asyncio.run(check())


@pytest.mark.parametrize("operation", ["edit", "toggle", "delete"])
def test_legacy_rule_is_visible_without_editing_and_first_change_migrates_atomically(
        config_dir, operation):
    async def check():
        store = make_store(config_dir, source=LEGACY)
        original = store.validate().services[0]
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            options = app.editor.query_one("#routes-list", OptionList)
            assert options.option_count == 1
            assert "Game.Example." in options.get_option_at_index(0).prompt.plain
            assert "192.0.2.10:443" in options.get_option_at_index(0).prompt.plain
            assert not store.dirty
            assert not store.undo()
            await pilot.press("escape")
            assert app.closed == 1
            assert store.text == LEGACY
            assert not app.changes
            app.editor.edit("proxy")
            await pilot.pause()
            if operation == "edit":
                await pilot.press("enter")
                assert app.editor.query_one("#route-name", Input).value == "default"
                await pilot.press("ctrl+s")
            else:
                await pilot.press("space" if operation == "toggle" else "d")
            error = app.editor.query_one("#routes-error", Static).content
            assert not app.editor.editing_route, error
            assert "match_host" not in store.data["proxy"], error
            assert len(app.changes) == 1
            converted = store.validate().services[0]
            if operation == "delete":
                assert not converted.routes
            else:
                migrated, = converted.routes
                assert migrated.name == "default"
                assert migrated.enabled is (operation == "edit")
                for key in (
                        "match_host", "target_host", "target_port", "mode",
                        "gap_ms", "desync", "fallback_hosts"):
                    assert getattr(migrated, key) == getattr(original, key)
            assert store.path.read_text(encoding="utf-8") == LEGACY
            assert store.undo()
            assert store.text == LEGACY
            assert not store.undo()

    asyncio.run(check())


@pytest.mark.parametrize("name", ["second", "default"])
def test_new_rule_on_legacy_service_retains_original_match_and_handles_name_collision(
        config_dir, name):
    async def check():
        store = make_store(config_dir, source=LEGACY)
        original = store.validate().services[0]
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await fill_rule(app, pilot, name=name)
            assert not app.editor.editing_route
            service = store.validate().services[0]
            assert tuple(route.name for route in service.routes) == (
                "legacy" if name == "default" else "default", name)
            kept, added = service.routes
            assert kept.match_host == original.match_host
            assert kept.target_host == original.target_host
            assert kept.target_port == original.target_port
            assert kept.fallback_hosts == original.fallback_hosts
            assert added.match_host == "api.example.test"
            assert len(app.changes) == 1
            assert store.path.read_text(encoding="utf-8") == LEGACY
            assert store.undo()
            assert store.text == LEGACY

    asyncio.run(check())


def test_route_form_letters_and_cancel_do_not_run_list_actions_or_mutate_draft(config_dir):
    async def check():
        store = make_store(config_dir, source=SERVICE + RULE)
        original = store.text
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("e")
            assert app.editor.editing_route
            with patch.object(store, "set_route", wraps=store.set_route) as submit, \
                    patch.object(store, "delete_route", wraps=store.delete_route) as delete, \
                    patch.object(store, "toggle_route", wraps=store.toggle_route) as toggle:
                name = app.editor.query_one("#route-name", Input)
                await replace(pilot, name, "aedx rql+-")
                assert app.editor.editing_key == "first"
                assert app.editor.editing_route
                mode = app.editor.query_one("#route-mode", KeyboardChoice)
                await tab_to(pilot, mode)
                await pilot.press("d", "e")
                assert mode.value == "http"
                assert app.editor.editing_route
                assert store.text == original
                assert not submit.called
                assert not delete.called
                assert not toggle.called
                await cancel_form(app, pilot)
            assert not app.editor.editing_route
            assert app.closed == 1
            assert not app.changes
            assert store.text == original
            assert not store.dirty
            app.editor.edit("proxy")
            await pilot.pause()
            await pilot.press("ctrl+s")
            assert app.outer_saves == 1
            app.editor.action_cancel()
            await pilot.pause()
            assert app.closed == 2

    asyncio.run(check())


def test_route_errors_keep_fields_and_draft_until_keyboard_repair(config_dir):
    async def check():
        store = make_store(config_dir, source=EMPTY)
        original = store.text
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await fill_rule(app, pilot, match_host="*", target_port="-")
            field = app.editor.query_one("#route-target_port", Input)
            error = app.editor.query_one("#routes-error", Static)
            assert app.focused is field
            assert field.content_region.height > 0
            assert error.content == "target_port 必须为整数"
            assert app.editor.editing_route
            assert app.editor.query_one("#route-name", Input).value == "first"
            assert app.editor.query_one("#route-match_host", Input).value == "*"
            assert store.text == original
            assert not app.changes
            await pilot.press("home", "left", "backspace")
            assert field.value == "-"
            assert app.editor.has_class("invalid")
            await replace(pilot, field, "8443")
            assert not app.editor.has_class("invalid")
            assert error.content == ""
            await pilot.press("ctrl+s")
            assert app.editor.has_class("invalid")
            assert "match_host" in error.content
            assert app.focused is app.editor.query_one("#route-match_host", Input)
            assert store.text == original
            assert not app.changes
            await replace(
                pilot, app.editor.query_one("#route-match_host", Input),
                "api.example.test")
            assert not app.editor.has_class("invalid")
            await pilot.press("ctrl+s")
            assert not app.editor.editing_route
            assert len(app.changes) == 1
            assert rule(store, "first")["match_host"] == "api.example.test"
            assert store.path.read_text(encoding="utf-8") == original

    asyncio.run(check())


def test_disabled_incomplete_rule_can_be_drafted_and_repaired_before_enabling(config_dir):
    async def check():
        store = make_store(config_dir, source=EMPTY)
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            await replace(pilot, app.editor.query_one("#route-name", Input), "unfinished")
            await select(pilot, app.editor.query_one("#route-enabled", KeyboardChoice), "n")
            await pilot.press("ctrl+s")
            assert not app.editor.editing_route
            assert rule(store, "unfinished")["enabled"] is False
            assert len(app.changes) == 1
            previous = store.text
            app.editor.edit("proxy")
            await pilot.pause()
            await pilot.press("space")
            assert app.editor.has_class("invalid")
            assert store.text == previous
            assert len(app.changes) == 1
            await pilot.press("e")
            await fill_rule(app, pilot, name="unfinished")
            assert not app.editor.editing_route
            assert rule(store, "unfinished")["enabled"] is True
            assert len(app.changes) == 2

    asyncio.run(check())


def test_service_fallback_input_preserves_order_routes_and_only_changes_draft(config_dir):
    async def check():
        store = make_store(
            config_dir,
            source=SERVICE + 'fallback_hosts = ["192.0.2.11", "2001:db8::11"]\n' + RULE)
        original_routes = store.data["proxy"]["routes"]
        source = store.path.read_bytes()
        app = ServiceApp(store)
        with patch.object(store, "save", side_effect=AssertionError("表单不得保存")):
            async with app.run_test(size=(80, 24)) as pilot:
                assert isinstance(app.screen, ServiceEditor)
                field = app.screen.query_one("#field-fallback_hosts", Input)
                assert field.value == "192.0.2.11, 2001:db8::11"
                await replace(
                    pilot, field, " backup.example.test , 2001:db8::12 , 192.0.2.20 ")
                await pilot.press("ctrl+s")
                assert app.submitted == ["proxy"]
                assert tuple(store.data["proxy"]["fallback_hosts"]) == (
                    "backup.example.test", "2001:db8::12", "192.0.2.20")
                assert store.data["proxy"]["routes"] == original_routes
                assert "# keep rule" in store.text
                assert store.path.read_bytes() == source
                assert store.dirty

                app.push_screen(ServiceEditor(store, "proxy"), app.submitted.append)
                await pilot.pause()
                field = app.screen.query_one("#field-fallback_hosts", Input)
                assert field.value == "backup.example.test, 2001:db8::12, 192.0.2.20"
                await replace(pilot, field, "")
                await pilot.press("ctrl+s")
                assert app.submitted == ["proxy", "proxy"]
                assert not store.data["proxy"].get("fallback_hosts", ())
                assert store.data["proxy"]["routes"] == original_routes
                assert store.path.read_bytes() == source

    asyncio.run(check())


@pytest.mark.parametrize("clear_existing", [False, True])
def test_service_with_routes_allows_empty_legacy_destination_fields(
        config_dir, clear_existing):
    async def check():
        source = SERVICE if clear_existing else (
            'enable = ["proxy"]\n[proxy]\nlisten_port = 18443\nprotocol = "socks5"\n')
        store = make_store(config_dir, source=source + RULE)
        original_routes = store.data["proxy"]["routes"]
        disk = store.path.read_bytes()
        app = ServiceApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            for key in ("target_host", "target_port", "match_host"):
                field = app.screen.query_one(f"#field-{key}", Input)
                await replace(pilot, field, "")
            await pilot.press("ctrl+s")
            assert app.submitted == ["proxy"]
            assert not isinstance(app.screen, ServiceEditor)
            assert store.data["proxy"]["routes"] == original_routes
            assert not store.data["proxy"].get("target_host")
            assert not store.data["proxy"].get("target_port")
            assert not store.data["proxy"].get("match_host")
            store.validate()
            assert store.path.read_bytes() == disk

    asyncio.run(check())


def test_new_socks5_entry_allows_empty_destinations_then_drafts_named_rules(config_dir):
    async def check():
        store = make_store(config_dir, source="enable = []\n")
        disk = store.path.read_bytes()
        app = ServiceApp(store, name=None)
        with patch.object(store, "save", side_effect=AssertionError("表单不得保存")):
            async with app.run_test(size=(80, 24)) as pilot:
                editor = app.screen
                await replace(pilot, editor.query_one("#field-name", Input), "proxy")
                await replace(
                    pilot, editor.query_one("#field-listen_port", Input), "18443")
                await select(
                    pilot, editor.query_one("#field-protocol", KeyboardChoice), "socks5")
                assert "再按 o 添加规则" in str(
                    editor.query_one("#form-hint", Static).content)
                await select(
                    pilot, editor.query_one("#field-enabled", KeyboardChoice), "y")
                for key in ("target_host", "target_port", "match_host"):
                    assert editor.query_one(f"#field-{key}", Input).value == ""
                await pilot.press("ctrl+s")
                assert app.submitted == ["proxy"]
                assert not isinstance(app.screen, ServiceEditor)
                assert store.enabled == ["proxy"]
                assert store.data["proxy"]["routes"] == ()
                assert not {"match_host", "target_host", "target_port"} & (
                    store.data["proxy"].keys())
                service, = store.validate().services
                assert service.protocol == "socks5"
                assert service.listen_port == 18443
                assert service.match_host is None
                assert not service.routes
                assert store.dirty
                assert store.path.read_bytes() == disk

            routes_app = RoutesApp(store)
            async with routes_app.run_test(size=(80, 24)) as pilot:
                options = routes_app.editor.query_one("#routes-list", OptionList)
                assert options.highlighted is None
                assert options.get_option_at_index(0).disabled
                assert "暂无规则" in options.get_option_at_index(0).prompt
                await pilot.press("a")
                await fill_rule(routes_app, pilot)
                assert not routes_app.editor.editing_route
                service, = store.validate().services
                assert tuple(route.name for route in service.routes) == ("first",)
                assert len(routes_app.changes) == 1
                assert store.path.read_bytes() == disk

    asyncio.run(check())


@pytest.mark.parametrize("existing", [False, True])
def test_empty_match_does_not_convert_partial_or_existing_legacy_service(
        config_dir, existing):
    async def check():
        store = make_store(config_dir, source=LEGACY if existing else "enable = []\n")
        original = store.text
        app = ServiceApp(store, name="proxy" if existing else None)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen
            if existing:
                for key in ("target_host", "target_port", "match_host"):
                    await replace(pilot, editor.query_one(f"#field-{key}", Input), "")
            else:
                for key, value in (
                        ("name", "proxy"), ("listen_port", "18443"),
                        ("target_host", "192.0.2.10"), ("target_port", "443")):
                    await replace(pilot, editor.query_one(f"#field-{key}", Input), value)
                await select(
                    pilot, editor.query_one("#field-protocol", KeyboardChoice), "socks5")
                await select(
                    pilot, editor.query_one("#field-enabled", KeyboardChoice), "y")
            await pilot.press("ctrl+s")
            assert app.screen is editor
            assert editor.has_class("invalid")
            error = editor.query_one("#form-error", Static).content
            if existing:
                assert "target_host" in error
                assert "target_port" in error
                for key in ("target_host", "target_port", "match_host"):
                    assert editor.query_one(f"#field-{key}", Input).value == ""
            else:
                assert "match_host" in error
                assert editor.query_one("#field-target_host", Input).value == "192.0.2.10"
                assert editor.query_one("#field-target_port", Input).value == "443"
            assert not app.submitted
            assert store.text == original
            assert not store.dirty
            assert "routes" not in store.data.get("proxy", {})
            assert store.path.read_text(encoding="utf-8") == original

    asyncio.run(check())
