"""键盘选项、服务表单和主列表选择回归；仅使用离线管理器。"""

import asyncio

import pytest
from rich.text import Text
from textual.widgets import DataTable, Input, RichLog, Static

from kiri_config import DESYNC_MODES, MODES, PROTOCOLS
from kiri_widgets import KeyboardChoice
from kiri_forms import ServiceEditor
from .tui import ChoiceApp, fill_editor, make_app, settle, visible_text


def assert_choice(field, value):
    assert isinstance(field, Static)
    assert field.can_focus
    assert isinstance(field.options, tuple)
    assert isinstance(field.value, str)
    assert field.value == value
    rendered = field.render()
    assert isinstance(rendered, Text)
    assert rendered.plain.count("[x]") == 1
    for token, label in field.options:
        marker = "[x]" if token == value else "[ ]"
        assert f"{marker} {label}" in rendered.plain


@pytest.mark.parametrize(("options", "shortcuts"), [
    (tuple((token, token) for token in MODES),
     (("t", "tls"), ("h", "http"), ("r", "raw"), ("a", "auto"))),
    (tuple((token, token.upper()) for token in PROTOCOLS),
     (("s", "socks5"), ("t", "tcp"))),
    (tuple((token, "关闭" if token == "none" else "OOB") for token in DESYNC_MODES),
     (("n", "none"), ("o", "oob"))),
    ((("n", "停用"), ("y", "启用")), (("n", "n"), ("y", "y"))),
    ((("tls", "TLS"), ("tcp", "TCP"), ("http", "HTTP")),
     (("t", "http"), ("h", "http"))),
], ids=["mode", "protocol", "desync", "boolean", "ambiguous-initial"])
def test_keyboard_choice_navigation_render_and_submission(options, shortcuts):
    async def check():
        app = ChoiceApp(options)
        async with app.run_test() as pilot:
            field = app.choice
            tokens = tuple(token for token, _ in options)
            assert app.focused is field
            assert_choice(field, tokens[0])
            for key, expected in (
                    ("home", tokens[0]), ("left", tokens[-1]),
                    ("right", tokens[0]), ("end", tokens[-1]),
                    ("space", tokens[0]), ("space", tokens[1]),
                    ("end", tokens[-1])):
                await pilot.press(key)
                assert app.focused is field
                assert_choice(field, expected)
            for key, expected in shortcuts:
                await pilot.press(key)
                assert_choice(field, expected)
            value = field.value
            await pilot.press("x")
            assert_choice(field, value)
            assert not app.submitted
            await pilot.press("enter")
            assert app.submitted == [field.value]

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_service_choices_are_visible_keyboard_reachable_and_preserved(config_dir, size):
    async def check():
        app = make_app(config_dir, names=("one", "two"), enabled=("two",))
        source = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=size) as pilot:
            original = app.store.text
            await pilot.press("enter")
            assert isinstance(app.screen, ServiceEditor)
            fields = app.screen.query_one("#form-fields")
            for key, field_type in (
                    ("name", Input), ("listen_port", Input),
                    ("target_host", Input), ("target_port", Input),
                    ("mode", KeyboardChoice), ("gap_ms", Input),
                    ("protocol", KeyboardChoice), ("match_host", Input),
                    ("desync", KeyboardChoice), ("enabled", KeyboardChoice),
                    ("fallback_hosts", Input)):
                await pilot.pause()
                field = app.screen.query_one(f"#field-{key}", field_type)
                assert app.focused is field
                assert field.region.height > 0
                assert field.content_region.height > 0
                assert field.content_region.width > 0
                assert fields.scrollable_content_region.contains_region(field.region)
                label = app.screen.query_one(f"#{field.id}-label")
                assert label.region.y == field.region.y
                assert label.region.right <= field.region.x
                assert fields.scrollable_content_region.contains_region(label.region)
                if key == "protocol":
                    assert "再按 o 添加规则" in str(
                        app.screen.query_one("#form-hint").content)
                await pilot.press("tab")
            assert app.focused is app.screen.query_one("#field-name", Input)
            await pilot.press("shift+tab")
            assert app.focused is app.screen.query_one("#field-fallback_hosts", Input)
            await pilot.press("tab")
            assert not list(app.screen.query(
                "Button, Checkbox, Select, Footer, Header, TabbedContent"))

            await fill_editor(
                app, pilot, "renamed", enabled=True, port=18443, mode="http",
                protocol="socks5", match_host="api.example.com", desync="oob",
                submit=None)
            await pilot.press("shift+tab")
            enabled = app.screen.query_one("#field-enabled", KeyboardChoice)
            assert app.focused is enabled
            assert_choice(enabled, "y")
            for expected in ("n", "y"):
                await pilot.press("space")
                assert_choice(enabled, expected)
                assert app.store.text == original
                assert app.store.enabled == ["two"]
            await pilot.press("ctrl+a", "ctrl+d")
            assert app.store.text == original
            assert_choice(enabled, "y")
            await pilot.press("enter")
            await settle(app, pilot)
            assert not isinstance(app.screen, ServiceEditor)
            assert set(app.store.names) == {"renamed", "two"}
            assert app.store.enabled == ["two", "renamed"]
            assert not app.store.dirty
            service = next(
                service for service in app.store.validate().services
                if service.name == "renamed")
            assert service.mode == "http"
            assert service.protocol == "socks5"
            assert service.match_host == "api.example.com"
            assert service.desync == "oob"
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert app.manager.config.services == ()
            assert not app.manager.servers
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.path.read_text(encoding="utf-8") != source

            submitted = app.store.text
            await pilot.press("e")
            assert isinstance(app.screen, ServiceEditor)
            assert app.screen.old_name == "renamed"
            assert app.screen.query_one("#field-name", Input).value == "renamed"
            assert app.screen.query_one("#field-match_host", Input).value == service.match_host
            for key, expected in (
                    ("mode", "http"), ("protocol", "socks5"),
                    ("desync", "oob"), ("enabled", "y")):
                assert_choice(
                    app.screen.query_one(f"#field-{key}", KeyboardChoice), expected)
            await pilot.press("escape")
            assert app.store.text == submitted
            assert app.focused is app.query_one("#services", DataTable)

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_main_table_selection_keys_only_update_draft(config_dir, size):
    async def check():
        app = make_app(config_dir, names=("one", "two"), enabled=("two",))
        source = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            table = app.query_one("#services", DataTable)
            columns = tuple(table.columns.values())
            assert tuple(column.key.value for column in columns) == (
                "enabled", "name", "state", "port", "target", "active")
            assert sum(column.get_render_width(table) for column in columns) <= (
                table.scrollable_content_region.width)
            assert table.max_scroll_x == 0
            for name, marker in (("one", "[ ]"), ("two", "[x]")):
                cell = table.get_cell(name, "enabled")
                assert isinstance(cell, Text)
                assert cell.plain == marker
            assert app.focused is table
            assert app.selected == "one"
            runtime = app.query_one("#runtime-switch", KeyboardChoice)
            await pilot.press("shift+tab")
            assert app.focused is app.query_one("#logs", RichLog)
            assert runtime.can_focus and runtime.value == "off"
            assert runtime.render().plain == "[ ] Kiri · F5"
            assert "Space 暂停" in visible_text(app, "#key-help")
            await pilot.press("tab")
            assert app.focused is table
            await pilot.press("tab")
            assert app.focused is app.query_one("#logs", RichLog)
            await pilot.press("shift+tab")
            assert app.focused is table
            assert app.selected == "one"
            await pilot.press("space")
            assert app.store.enabled == ["two", "one"]
            assert table.get_cell("one", "enabled").plain == "[x]"
            await pilot.press("x")
            assert app.store.enabled == ["two", "one"]
            await pilot.press("space")
            assert app.store.enabled == ["two"]
            assert table.get_cell("one", "enabled").plain == "[ ]"
            await pilot.press("ctrl+a")
            assert set(app.store.enabled) == {"one", "two"}
            assert len(app.store.enabled) == 2
            for name in ("one", "two"):
                assert table.get_cell(name, "enabled").plain == "[x]"
            await pilot.press("ctrl+d")
            assert app.store.enabled == []
            for name in ("one", "two"):
                assert table.get_cell(name, "enabled").plain == "[ ]"
            assert app.store.names == ["one", "two"]
            assert app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers
            assert not list(app.query(
                "Button, Checkbox, Select, Footer, Header, TabbedContent"))

    asyncio.run(check())
