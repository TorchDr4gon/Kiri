"""表单错误反馈及选项变更消息；只使用离线管理器和真实键盘操作。"""

import asyncio
from unittest.mock import patch

import pytest
from textual.widgets import Input

from kiri_forms import GroupEditor, ServiceEditor
from kiri_widgets import KeyboardChoice, MemberChecklist

from .tui import ChoiceApp, cancel_form, choose, fill_input, make_app, settle, text


async def tab_to(pilot, field):
    for _ in range(12):
        if pilot.app.focused is field:
            return
        await pilot.press("tab")
    assert pilot.app.focused is field


def test_keyboard_choice_changes_only_when_value_changes_and_still_submits():
    async def check():
        app = ChoiceApp((("tcp", "TCP"), ("socks5", "SOCKS5")), "tcp")
        async with app.run_test() as pilot:
            field = app.choice
            await pilot.pause()
            assert app.focused is field
            assert not app.changes
            with patch.object(field, "refresh", wraps=field.refresh) as refresh:
                await pilot.press("home", "t")
                refresh.assert_not_called()
                assert not app.changes

            await pilot.press("end")
            assert app.changes == [(field, "socks5")]
            with patch.object(field, "refresh", wraps=field.refresh) as refresh:
                await pilot.press("end", "s")
                refresh.assert_not_called()
                assert app.changes == [(field, "socks5")]

            await pilot.press("left", "space", "space", "x", "right", "enter")
            assert app.changes == [
                (field, "socks5"), (field, "tcp"), (field, "socks5"),
                (field, "tcp"), (field, "socks5"),
            ]
            assert app.submitted == ["socks5"]
            assert field.render().plain == "[ ] TCP   [x] SOCKS5"

    asyncio.run(check())


def test_single_option_keyboard_steps_are_noops_but_enter_still_submits():
    async def check():
        app = ChoiceApp((("n", "关闭"),), "n")
        async with app.run_test() as pilot:
            field = app.choice
            await pilot.pause()
            with patch.object(field, "refresh", wraps=field.refresh) as refresh:
                await pilot.press(
                    "left", "right", "up", "down", "space", "x",
                    "home", "end", "n", "enter")
                refresh.assert_not_called()
            assert field.value == "n"
            assert not app.changes
            assert app.submitted == ["n"]

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("edit", ["input", "choice"])
def test_service_error_survives_focus_and_noops_then_clears_on_edit(
        config_dir, size, edit):
    async def check():
        app = make_app(config_dir, names=("one",))
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            source = app.store.path.read_text(encoding="utf-8")
            await pilot.press("e")
            editor = app.screen
            assert isinstance(editor, ServiceEditor)
            name = editor.query_one("#field-name", Input)
            mode = editor.query_one("#field-mode", KeyboardChoice)
            await fill_input(pilot, name, "enable")
            await tab_to(pilot, mode)
            await pilot.press("ctrl+s")
            error = text(editor, "#form-error")
            assert "服务名称" in error
            assert editor.has_class("invalid")
            assert app.focused is name
            assert name.has_class("-invalid")

            await tab_to(pilot, mode)
            await pilot.press("end", "r")
            assert mode.value == "raw"
            assert text(editor, "#form-error") == error
            await tab_to(pilot, name)
            await pilot.press("home", "left", "ctrl+shift+a")
            assert name.value == "enable"
            assert editor.has_class("invalid")
            assert text(editor, "#form-error") == error

            if edit == "input":
                await fill_input(pilot, name, "repaired")
            else:
                await tab_to(pilot, mode)
                await pilot.press("left")
                assert mode.value == "http"
            assert not editor.has_class("invalid")
            assert text(editor, "#form-error") == ""
            assert app.store.text == original
            assert app.store.path.read_text(encoding="utf-8") == source
            assert len(app.manager.applied) == 0
            assert not app.manager.servers

            await pilot.press("ctrl+s")
            await settle(app, pilot)
            if edit == "input":
                assert not isinstance(app.screen, ServiceEditor)
                assert app.store.names == ["repaired"]
                assert not app.store.dirty
                assert app.store.path.read_text(encoding="utf-8") == app.store.text
                assert app.store.text != source
            else:
                assert app.screen is editor
                assert editor.has_class("invalid")
                assert text(editor, "#form-error") == error
                assert app.store.text == original
                await cancel_form(app, pilot)
                assert not app.store.dirty
                assert app.store.path.read_text(encoding="utf-8") == source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize(("key", "valid"), [
    ("listen_port", "18443"),
    ("target_port", "8443"),
    ("gap_ms", "7"),
])
def test_integer_conversion_error_focuses_its_input_without_changing_draft(
        config_dir, key, valid):
    async def check():
        app = make_app(config_dir, names=("one",))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            source = app.store.path.read_text(encoding="utf-8")
            await pilot.press("e")
            editor = app.screen
            field = editor.query_one(f"#field-{key}", Input)
            await tab_to(pilot, field)
            await fill_input(pilot, field, "-")
            enabled = editor.query_one("#field-enabled", KeyboardChoice)
            await tab_to(pilot, enabled)
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.focused is field
            assert field.content_region.height > 0
            assert field.content_region.width > 0
            assert editor.has_class("invalid")
            assert text(editor, "#form-error") == f"{key} 必须为整数"
            assert app.store.text == original
            assert app.store.path.read_text(encoding="utf-8") == source

            await pilot.press("home", "left", "backspace")
            assert field.value == "-"
            assert editor.has_class("invalid")
            assert text(editor, "#form-error") == f"{key} 必须为整数"
            await fill_input(pilot, field, valid)
            assert not editor.has_class("invalid")
            assert text(editor, "#form-error") == ""
            assert app.store.text == original
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not isinstance(app.screen, ServiceEditor)
            assert app.store.data["one"][key] == int(valid)
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


def test_socks5_schema_error_focuses_match_host_until_it_is_edited(config_dir):
    async def check():
        app = make_app(config_dir, names=("one",))
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            source = app.store.path.read_text(encoding="utf-8")
            await pilot.press("e")
            editor = app.screen
            protocol = editor.query_one("#field-protocol", KeyboardChoice)
            enabled = editor.query_one("#field-enabled", KeyboardChoice)
            desync = editor.query_one("#field-desync", KeyboardChoice)
            match_host = editor.query_one("#field-match_host", Input)
            await tab_to(pilot, protocol)
            await pilot.press("s")
            await tab_to(pilot, enabled)
            await pilot.press("y")
            await tab_to(pilot, desync)
            await pilot.press("ctrl+s")
            error = text(editor, "#form-error")
            assert "match_host" in error
            assert app.focused is match_host
            assert match_host.has_class("-invalid")
            assert editor.has_class("invalid")
            assert app.store.text == original

            await tab_to(pilot, desync)
            await pilot.press("home", "n")
            await tab_to(pilot, match_host)
            await pilot.press("left", "backspace")
            assert match_host.value == ""
            assert editor.has_class("invalid")
            assert text(editor, "#form-error") == error
            await fill_input(pilot, match_host, "api.example.com")
            assert not editor.has_class("invalid")
            assert text(editor, "#form-error") == ""
            assert app.store.text == original
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not isinstance(app.screen, ServiceEditor)
            service, = app.store.validate().services
            assert service.protocol == "socks5"
            assert service.match_host == "api.example.com"
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("edit", ["name", "listen_port", "learn", "enabled"])
def test_new_listener_group_duplicate_error_survives_noops_and_clears_on_field_change(
        config_dir, size, edit):
    async def check():
        app = make_app(
            config_dir, names=("one", "two"), groups={"existing": ("one",)})
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            source = app.store.path.read_text(encoding="utf-8")
            main_screen = app.screen
            await pilot.press("g")
            editor = app.query_one("#group-form", GroupEditor)
            assert editor.listener_group
            name = editor.query_one("#group-name", Input)
            port = editor.query_one("#group-listen_port", Input)
            learn = editor.query_one("#group-learn", KeyboardChoice)
            enabled = editor.query_one("#group-enabled", KeyboardChoice)
            assert app.focused is name
            assert learn.value == "y" and enabled.value == "n"
            await fill_input(pilot, name, "existing")
            await pilot.press("tab")
            assert app.focused is port
            await fill_input(pilot, port, "18443")
            await pilot.press("tab")
            assert app.focused is learn
            await pilot.press("tab")
            assert app.focused is enabled
            await pilot.press("ctrl+s")
            error = text(app, "#group-error")
            assert "已存在" in error
            assert app.focused is name
            assert name.has_class("-invalid")
            assert editor.has_class("invalid")
            assert app.store.text == original

            await tab_to(pilot, enabled)
            await pilot.press("home", "n", "shift+tab")
            assert enabled.value == "n" and app.focused is learn
            await pilot.press("end", "y", "shift+tab")
            assert learn.value == "y" and app.focused is port
            await pilot.press("home", "left", "ctrl+shift+a", "shift+tab")
            assert port.value == "18443" and app.focused is name
            await pilot.press("home", "left", "ctrl+shift+a", "shift+tab")
            assert name.value == "existing" and app.focused is enabled
            await pilot.press("tab")
            assert app.focused is name
            assert editor.has_class("invalid")
            assert text(app, "#group-error") == error

            field = {"name": name, "listen_port": port,
                     "learn": learn, "enabled": enabled}[edit]
            await tab_to(pilot, field)
            if edit in ("name", "listen_port"):
                await fill_input(pilot, field, "repaired" if edit == "name" else "18444")
            else:
                await pilot.press("left" if edit == "learn" else "right")
                assert field.value == ("n" if edit == "learn" else "y")
            assert not editor.has_class("invalid")
            assert text(app, "#group-error") == ""
            assert app.store.text == original
            assert app.store.path.read_text(encoding="utf-8") == source
            assert len(app.manager.applied) == 0
            assert not app.manager.servers

            await pilot.press("ctrl+s")
            if edit != "name":
                assert app.editing_group
                assert app.focused is name
                assert name.has_class("-invalid")
                assert editor.has_class("invalid")
                assert text(app, "#group-error") == error
                assert app.store.text == original
                await tab_to(pilot, name)
                await fill_input(pilot, name, "repaired")
                assert not editor.has_class("invalid")
                assert text(app, "#group-error") == ""
                assert app.store.text == original
                await pilot.press("ctrl+s")

            await settle(app, pilot)
            assert not app.editing_group
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.store.groups == {"existing": ("one",), "repaired": ()}
            assert app.store.is_listener_group("repaired")
            group = app.store.listener_groups["repaired"]
            assert group.listen_port == (18444 if edit == "listen_port" else 18443)
            assert group.learn is (edit != "learn")
            assert group.services == ()
            assert app.store.enabled == (["repaired"] if edit == "enabled" else [])
            assert app.store.names == ["one", "two"]
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize(("invalid_port", "error_fragment"), [
    ("-", "listen_port 必须为整数"),
    ("0", "listen_port 应为 1–65535 的整数"),
    ("65536", "listen_port 应为 1–65535 的整数"),
])
def test_new_listener_group_port_error_preserves_draft_and_clears_on_repair(
        config_dir, size, invalid_port, error_fragment):
    async def check():
        app = make_app(config_dir, names=("one",))
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            source = app.store.path.read_text(encoding="utf-8")
            main_screen = app.screen
            await pilot.press("g")
            editor = app.query_one("#group-form", GroupEditor)
            assert editor.listener_group
            name = editor.query_one("#group-name", Input)
            port = editor.query_one("#group-listen_port", Input)
            enabled = editor.query_one("#group-enabled", KeyboardChoice)
            await fill_input(pilot, name, "repaired")
            await pilot.press("tab")
            await fill_input(pilot, port, invalid_port)
            await pilot.press("tab", "tab", "y", "ctrl+s")
            error = text(app, "#group-error")
            assert error_fragment in error
            assert editor.has_class("invalid")
            assert app.focused is port
            assert port.has_class("-invalid")
            assert app.store.text == original
            assert not app.store.dirty

            await pilot.press("enter")
            assert editor.has_class("invalid")
            assert text(app, "#group-error") == error
            await tab_to(pilot, port)
            assert port.content_region.height > 0
            assert port.content_region.width > 0
            await pilot.press("home", "left", "ctrl+shift+a")
            assert port.value == invalid_port
            assert editor.has_class("invalid")
            assert text(app, "#group-error") == error
            assert app.store.text == original
            assert app.store.path.read_text(encoding="utf-8") == source
            assert len(app.manager.applied) == 0
            assert not app.manager.servers

            await fill_input(pilot, port, "18443")
            assert not editor.has_class("invalid")
            assert text(app, "#group-error") == ""
            assert app.store.text == original
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.store.groups == {"repaired": ()}
            group = app.store.listener_groups["repaired"]
            assert group.listen_port == 18443 and group.learn
            assert app.store.enabled == ["repaired"]
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_existing_legacy_group_error_clears_on_name_or_members_change_but_not_noops(
        config_dir, size):
    async def check():
        app = make_app(
            config_dir, names=("one", "two"),
            groups={"existing": ("one",), "taken": ("two",)})
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            original = app.store.text
            source = app.store.path.read_text(encoding="utf-8")
            main_screen = app.screen
            await choose(app, pilot, "group", "existing")
            await pilot.press("e")
            editor = app.query_one("#group-form", GroupEditor)
            assert not editor.listener_group
            name = editor.query_one("#group-name", Input)
            members = editor.query_one("#group-members", MemberChecklist)
            assert members.selected == ("one",)
            await fill_input(pilot, name, "taken")
            await pilot.press("tab", "ctrl+d", "ctrl+s")
            error = text(app, "#group-error")
            assert "已存在" in error
            assert app.focused is name
            assert name.has_class("-invalid")
            assert editor.has_class("invalid")

            await tab_to(pilot, members)
            await pilot.press("ctrl+d", "home", "down", "up", "tab", "home", "left")
            assert name.value == "taken"
            assert members.selected == ()
            assert editor.has_class("invalid")
            assert text(app, "#group-error") == error
            await pilot.press("tab", "space")
            assert members.selected == ("one",)
            assert not editor.has_class("invalid")
            assert text(app, "#group-error") == ""
            assert app.store.text == original

            await pilot.press("ctrl+s")
            assert editor.has_class("invalid")
            await tab_to(pilot, members)
            await pilot.press("ctrl+a")
            assert members.selected == ("one", "two")
            assert not editor.has_class("invalid")
            assert text(app, "#group-error") == ""
            await pilot.press("ctrl+s")
            await tab_to(pilot, members)
            await pilot.press("ctrl+a")
            assert editor.has_class("invalid")
            assert text(app, "#group-error") == error
            assert app.store.text == original

            await pilot.press("tab")
            await fill_input(pilot, name, "repaired")
            assert not editor.has_class("invalid")
            assert text(app, "#group-error") == ""
            assert app.store.text == original
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.store.groups == {
                "repaired": ("one", "two"), "taken": ("two",)}
            assert not app.store.is_listener_group("repaired")
            assert app.store.enabled == []
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != source
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())
