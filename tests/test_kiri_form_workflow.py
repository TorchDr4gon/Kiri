"""独立离线 App 验证表单键盘流程；不加载真实配置，也不启动转发器。"""

import asyncio
from unittest.mock import Mock, patch

import pytest
from textual import on
from textual.app import App
from textual.binding import Binding
from textual.widgets import Button, Input, OptionList, Static

from kiri_config import ConfigStore
from kiri_forms import ChoiceDialog, GroupEditor, RoutesEditor, ServiceEditor
from kiri_widgets import KeyboardChoice, KeyboardToggle, MemberChecklist


SIZES = [(80, 24), (120, 36)]
KINDS = ["service", "listener", "legacy", "named", "anonymous"]
SOURCE = """\
enable = ["proxy", "team"]
verbose = false

[proxy]
listen_port = 18443
protocol = "socks5"
target_host = "192.0.2.10"
target_port = 443
mode = "raw"
gap_ms = 0
desync = "none"
fallback_hosts = []

[[proxy.routes]]
name = "first"
match_host = "api.example.test"
target_host = "192.0.2.20"
target_port = 8443
mode = "http"
gap_ms = 3
desync = "oob"
enabled = true
fallback_hosts = ["192.0.2.21"]

[groups]
legacy = ["proxy"]

[groups.team]
listen_port = 18444
learn = true

[[groups.team.services]]
match_host = "team.example.test"
target_host = "192.0.2.30"
target_port = 8443
mode = "http"
gap_ms = 3
desync = "none"
enabled = true
fallback_hosts = []
"""


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("表单流程测试禁止网络连接或监听")

    monkeypatch.setattr("socket.socket.connect", fail)
    monkeypatch.setattr("socket.create_connection", fail)
    monkeypatch.setattr("socket.getaddrinfo", fail)
    monkeypatch.setattr("asyncio.start_server", fail)
    monkeypatch.setattr("asyncio.open_connection", fail)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "workflow.toml"
    path.write_text(SOURCE, encoding="utf-8")
    result = ConfigStore(path)
    result.load()
    result.save = Mock(side_effect=AssertionError("表单不得写磁盘"))
    return result


class WorkflowApp(App):
    """模拟主应用消费编辑结果；不执行真实保存或其它业务。"""

    BINDINGS = [
        Binding("ctrl+c", "request_quit", priority=True, show=False),
        Binding("ctrl+s", "outer_save", show=False),
    ]

    def __init__(self, store, kind, *, direct=False, add=False):
        super().__init__()
        self.store = store
        self.kind = kind
        self.direct = direct
        self.add = add
        self.results = []
        self.messages = []
        self.editing = True
        self.owner = "team" if kind == "anonymous" else "proxy"
        self.key = "team.example.test:8443" if kind == "anonymous" else "first"
        self.editor = (
            ServiceEditor(store, None if add else "proxy") if kind == "service" else
            GroupEditor(store) if kind in {"listener", "legacy"} else
            RoutesEditor(store))

    def compose(self):
        yield Input(id="main-list")
        if self.kind != "service":
            yield self.editor

    def on_mount(self):
        self.query_one("#main-list").focus()
        if self.kind == "service":
            self.push_screen(self.editor, self.service_finished)
        elif self.kind in {"listener", "legacy"}:
            self.editor.edit(
                None if self.add else "team" if self.kind == "listener" else "legacy")
        else:
            self.editor.edit(
                self.owner, None if self.add else self.key,
                add=self.add, direct=self.direct)

    def service_finished(self, name):
        self.editing = False
        self.results.append(name)

    @on(GroupEditor.Submitted)
    def group_finished(self, event):
        event.stop()
        self.results.append(event.name)
        self.editing = False
        self.editor.display = False
        self.query_one("#main-list").focus()

    @on(RoutesEditor.Changed)
    def route_changed(self, event):
        event.stop()
        self.messages.append(("changed", event.owner, event.key))

    @on(RoutesEditor.Closed)
    def route_closed(self, event):
        event.stop()
        self.messages.append(("closed", event.owner, event.key))
        self.editing = False
        self.editor.display = False
        self.query_one("#main-list").focus()

    @on(RoutesEditor.SaveRequested)
    def save_requested(self, event):
        event.stop()
        self.messages.append(("save", self.editing))

    def action_outer_save(self):
        self.messages.append(("outer-save", self.editing))

    def action_request_quit(self):
        if isinstance(self.screen, ChoiceDialog):
            self.screen.action_cancel()
        elif self.editing:
            self.editor.action_cancel()


def values(editor):
    return {
        field.id: field.selected if isinstance(field, MemberChecklist) else field.value
        for field in editor.query("Input, KeyboardChoice, MemberChecklist")
    }


def visible_fields(app):
    return [field for field in app.screen.focus_chain
            if field in app.editor.query("Input, KeyboardChoice, MemberChecklist")]


def assert_visible(app, field):
    region = app.screen.find_widget(field).visible_region
    assert region.width > 0 and region.height > 0
    assert region.intersection(app.screen.region) == region


async def replace(pilot, field, value):
    field.focus()
    await pilot.pause()
    await pilot.press("ctrl+shift+a", *(tuple(value) if value else ("backspace",)))
    assert field.value == value


def assert_no_disk_write(store):
    store.save.assert_not_called()
    assert store.path.read_text(encoding="utf-8") == SOURCE


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", KINDS)
def test_enter_tab_and_shift_tab_use_native_visible_field_navigation(store, size, kind):
    async def check():
        app = WorkflowApp(store, kind)
        async with app.run_test(size=size) as pilot:
            editor = app.editor
            if kind == "service":
                editor.query_one("#field-mode").disabled = True
                editor.query_one("#field-target_port").display = False
            elif kind == "listener":
                editor.query_one("#group-learn").disabled = True
                editor.query_one("#group-listen_port").display = False
            elif kind in {"named", "anonymous"}:
                editor.query_one("#route-mode").disabled = True
                editor.query_one("#route-gap_ms").display = False
            await pilot.pause()
            fields = visible_fields(app)
            assert fields and app.focused is fields[0]
            if kind == "anonymous":
                assert editor.query_one("#route-name") not in fields
            if kind == "legacy":
                assert [field.id for field in fields] == ["group-name", "group-members"]
            baseline = values(editor)
            draft = store.text
            with patch.object(app.screen, "focus_next",
                              wraps=app.screen.focus_next) as next_field:
                for field in [*fields[1:], fields[0]]:
                    await pilot.press("enter")
                    assert app.focused is field
                    assert_visible(app, field)
                assert next_field.call_count == len(fields)
            for field in [*fields[1:], fields[0]]:
                await pilot.press("tab")
                assert app.focused is field
            for field in [*reversed(fields[1:]), fields[0]]:
                await pilot.press("shift+tab")
                assert app.focused is field
            assert values(editor) == baseline
            assert not editor.has_class("invalid")
            assert app.results == [] and app.messages == [] and app.editing
            assert store.text == draft
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", KINDS)
def test_ctrl_s_submits_valid_form_without_writing_disk(store, size, kind):
    async def check():
        app = WorkflowApp(store, kind)
        async with app.run_test(size=size) as pilot:
            field_id = ("field-name" if kind == "service" else
                        "group-name" if kind in {"listener", "legacy"} else
                        "route-match_host")
            changed = ("renamed" if kind in {"service", "listener", "legacy"} else
                       "changed.example.test")
            await replace(pilot, app.editor.query_one(f"#{field_id}", Input), changed)
            before = store.text
            await pilot.press("enter")
            assert app.results == [] and app.messages == []
            assert store.text == before
            await pilot.press("ctrl+s")
            assert store.text != before
            assert store.dirty
            if kind in {"service", "listener", "legacy"}:
                assert app.results == [changed] and not app.editing
            else:
                key = "changed.example.test:8443" if kind == "anonymous" else "first"
                assert app.messages == [("changed", app.owner, key), ("save", True)]
                assert not app.editor.editing_route and app.editing
                assert app.focused is app.editor.query_one("#routes-list")
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", KINDS)
def test_dirty_cancel_can_continue_with_input_focus_and_errors_then_discard(
        store, size, kind):
    async def check():
        app = WorkflowApp(store, kind, direct=kind in {"named", "anonymous"})
        async with app.run_test(size=size) as pilot:
            field_id, invalid, error_id = (
                ("field-name", "enable", "form-error") if kind == "service" else
                ("group-listen_port", "0", "group-error") if kind == "listener" else
                ("group-name", "", "group-error") if kind == "legacy" else
                ("route-target_port", "0", "routes-error"))
            field = app.editor.query_one(f"#{field_id}", Input)
            await replace(pilot, field, invalid)
            await pilot.press("ctrl+s")
            assert app.focused is field and field.has_class("-invalid")
            error = str(app.editor.query_one(f"#{error_id}", Static).content)
            assert error and app.editor.has_class("invalid")
            before = values(app.editor)
            draft = store.text

            for cancel, resume in [
                ("escape", "enter"), ("ctrl+c", "c"),
                ("escape", "escape"), ("escape", "ctrl+c"),
            ]:
                await pilot.press(cancel)
                dialog = app.screen
                assert isinstance(dialog, ChoiceDialog)
                choices = dialog.query_one("#dialog-choices", OptionList)
                assert app.focused is choices
                assert choices.get_option_at_index(choices.highlighted).id == "cancel"
                assert not list(dialog.query(Button))
                assert "继续编辑" in dict(dialog.choices).values()
                assert "放弃本次编辑" in dict(dialog.choices).values()
                await pilot.press(resume)
                assert not isinstance(app.screen, ChoiceDialog)
                assert app.focused is field
                assert_visible(app, field)
                assert values(app.editor) == before
                assert field.has_class("-invalid") and app.editor.has_class("invalid")
                assert str(app.editor.query_one(f"#{error_id}", Static).content) == error
                assert app.results == [] and app.messages == [] and app.editing
                assert store.text == draft

            await pilot.press("ctrl+c")
            choices = app.screen.query_one("#dialog-choices", OptionList)
            await pilot.press("down")
            assert choices.get_option_at_index(choices.highlighted).id == "discard"
            await pilot.press("enter")
            if kind in {"service", "listener", "legacy"}:
                assert app.results == [None]
            else:
                assert app.messages == [("closed", app.owner, app.key)]
            assert not app.editing
            assert app.focused is app.query_one("#main-list")
            assert store.text == draft
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("revert", [False, True], ids=["initial", "reverted"])
def test_clean_cancel_needs_no_confirmation_even_after_reverting_edits(
        store, size, kind, revert):
    async def check():
        app = WorkflowApp(store, kind, direct=kind in {"named", "anonymous"})
        async with app.run_test(size=size) as pilot:
            if revert:
                field = visible_fields(app)[0]
                original = field.value
                await pilot.press("end", "z", "backspace")
                assert field.value == original
                if kind == "legacy":
                    await pilot.press("tab", "space", "space")
                    assert app.focused is app.editor.query_one("#group-members")
                else:
                    choice = next(field for field in visible_fields(app)
                                  if isinstance(field, KeyboardChoice))
                    choice.focus()
                    await pilot.pause()
                    initial = choice.value
                    await pilot.press("right", "left")
                    assert choice.value == initial
            before = store.text
            with patch.object(app, "push_screen", wraps=app.push_screen) as push:
                await pilot.press("ctrl+c" if revert else "escape")
                push.assert_not_called()
            assert not isinstance(app.screen, ChoiceDialog)
            if kind in {"service", "listener", "legacy"}:
                assert app.results == [None]
            else:
                assert app.messages == [("closed", app.owner, app.key)]
            assert not app.editing and store.text == before
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["named", "anonymous"])
@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
def test_direct_route_submit_closes_before_save_and_saves_other_drafts(
        store, size, kind, changed):
    async def check():
        app = WorkflowApp(store, kind, direct=True)
        async with app.run_test(size=size) as pilot:
            store.set_group("legacy", "another-draft", ["proxy"])
            draft = store.text
            if changed:
                await replace(pilot, app.editor.query_one("#route-match_host", Input),
                              "changed.example.test")
            key = ("changed.example.test:8443" if changed and kind == "anonymous"
                   else app.key)
            with patch.object(app.editor, "_show_list",
                              wraps=app.editor._show_list) as show_list:
                await pilot.press("ctrl+s")
                show_list.assert_not_called()
            expected = ([("changed", app.owner, key)] if changed else [])
            assert app.messages == [*expected, ("closed", app.owner, key), ("save", False)]
            assert store.text != draft if changed else store.text == draft
            assert not app.editing and not app.editor.editing_route
            assert app.focused is app.query_one("#main-list")
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["named", "anonymous"])
def test_route_list_cancel_and_save_keep_default_component_contract(store, size, kind):
    async def check():
        app = WorkflowApp(store, kind)
        async with app.run_test(size=size) as pilot:
            await replace(pilot, app.editor.query_one("#route-target_host", Input),
                          "192.0.2.99")
            await pilot.press("escape", "d")
            assert app.editor.direct is False
            assert not app.editor.editing_route
            assert app.messages == [] and app.editing
            assert app.focused is app.editor.query_one("#routes-list")
            assert store.text == SOURCE
            await pilot.press("ctrl+s")
            assert app.messages == [("save", True)]
            await pilot.press("enter", "ctrl+s")
            assert app.messages == [("save", True), ("save", True)]
            await pilot.press("escape")
            assert app.messages == [
                ("save", True), ("save", True), ("closed", app.owner, app.key)]
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["named", "anonymous"])
def test_direct_add_submits_new_key_and_returns_to_main_list(store, size, kind):
    async def check():
        app = WorkflowApp(store, kind, direct=True, add=True)
        async with app.run_test(size=size) as pilot:
            fields = {
                "match_host": "new.example.test",
                "target_host": "192.0.2.99",
                "target_port": "443",
            }
            if kind == "named":
                fields["name"] = "new-rule"
            for key, value in fields.items():
                await replace(pilot, app.editor.query_one(f"#route-{key}", Input), value)
            await pilot.press("ctrl+s")
            key = "new-rule" if kind == "named" else "new.example.test:443"
            assert app.messages == [
                ("changed", app.owner, key), ("closed", app.owner, key), ("save", False)]
            assert app.focused is app.query_one("#main-list")
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["service", "listener", "named", "anonymous"])
def test_new_form_defaults_are_clean_after_mount_or_programmatic_setup(store, size, kind):
    async def check():
        app = WorkflowApp(store, kind, direct=True, add=True)
        async with app.run_test(size=size) as pilot:
            assert not app.editor.has_class("invalid")
            with patch.object(app, "push_screen", wraps=app.push_screen) as push:
                await pilot.press("escape")
                push.assert_not_called()
            assert not isinstance(app.screen, ChoiceDialog)
            if kind in {"service", "listener"}:
                assert app.results == [None]
            else:
                assert app.messages == [("closed", app.owner, None)]
            assert store.text == SOURCE
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("kind", ["listener", "legacy", "named", "anonymous"])
def test_reopening_embedded_editor_rebases_values_and_clears_previous_error(
        store, size, kind):
    async def check():
        app = WorkflowApp(store, kind, direct=True)
        async with app.run_test(size=size) as pilot:
            field = app.editor.query_one(
                "#group-name" if kind in {"listener", "legacy"} else "#route-target_port",
                Input)
            await replace(pilot, field, "" if kind in {"listener", "legacy"} else "0")
            await pilot.press("ctrl+s")
            assert app.editor.has_class("invalid")
            if kind == "listener":
                app.editor.edit(None)
            elif kind == "legacy":
                store.set_group(None, "second", [])
                app.editor.edit("second")
            else:
                app.editor.edit(app.owner, add=True, direct=True)
            await pilot.pause()
            assert not app.editor.has_class("invalid")
            assert not list(app.editor.query(".-invalid"))
            draft = store.text
            with patch.object(app, "push_screen", wraps=app.push_screen) as push:
                await pilot.press("escape")
                push.assert_not_called()
            assert not isinstance(app.screen, ChoiceDialog)
            assert not app.editing
            assert store.text == draft
            assert_no_disk_write(store)

    asyncio.run(check())


@pytest.mark.parametrize("size", SIZES)
def test_member_selection_change_asks_before_cancel_and_resumes_without_loss(store, size):
    async def check():
        app = WorkflowApp(store, "legacy")
        async with app.run_test(size=size) as pilot:
            members = app.editor.query_one(MemberChecklist)
            await pilot.press("enter")
            assert app.focused is members and members.selected == ("proxy",)
            await pilot.press("space", "enter")
            assert members.selected == () and app.results == []
            assert app.focused is app.editor.query_one("#group-name")
            await pilot.press("shift+tab", "escape")
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("enter")
            assert app.focused is members and members.selected == ()
            await pilot.press("escape", "d")
            assert app.results == [None]
            assert store.text == SOURCE
            assert_no_disk_write(store)

    asyncio.run(check())


class DialogApp(App):
    def __init__(self):
        super().__init__()
        self.results = []

    def compose(self):
        yield Input(id="opener")

    def open_dialog(self):
        self.push_screen(ChoiceDialog(
            "草稿", "选择后执行",
            [("discard", "放弃"), ("save", "保存"), ("cancel", "取消")]),
            self.results.append)


@pytest.mark.parametrize("size", SIZES)
def test_choice_dialog_arrows_enter_shortcuts_and_focus_restore(size):
    async def check():
        app = DialogApp()
        async with app.run_test(size=size) as pilot:
            opener = app.query_one("#opener")
            for keys, expected in [
                (("enter",), "cancel"),
                (("up", "enter"), "save"),
                (("up", "up", "enter"), "discard"),
                (("home", "down", "down", "enter"), "cancel"),
                (("s",), "save"), (("d",), "discard"),
                (("escape",), "cancel"), (("c",), "cancel"),
            ]:
                app.open_dialog()
                await pilot.pause()
                choices = app.screen.query_one(OptionList)
                assert choices.get_option_at_index(choices.highlighted).id == "cancel"
                assert app.focused is choices
                assert not list(app.screen.query(Button))
                await pilot.press(*keys)
                assert app.results[-1] == expected
                assert app.focused is opener
                assert len(app.screen_stack) == 1

    asyncio.run(check())


def test_top_keyboard_toggle_uses_space_only():
    class ToggleApp(App):
        def compose(self):
            yield KeyboardToggle("运行", id="runtime")
            yield Static("运行开关保持独立")

    async def check():
        app = ToggleApp()
        async with app.run_test(size=(80, 24)) as pilot:
            toggle = app.query_one(KeyboardToggle)
            assert toggle.value == "off"
            for value, marker in (("on", "[x]"), ("off", "[ ]")):
                await pilot.press("space")
                assert toggle.value == value and app.focused is toggle
                assert toggle.render().plain == f"{marker} 运行"
                await pilot.press("enter", "x")
                assert toggle.value == value and app.focused is toggle

    asyncio.run(check())
