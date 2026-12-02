"""主界面分组与内嵌表单回归；全部使用离线管理器和项目内临时配置。"""

import asyncio

import pytest
from rich.text import Text
from textual.containers import Vertical
from textual.widgets import Input, OptionList

from kiri_core import ServiceSnapshot
from kiri_forms import ChoiceDialog, ServiceEditor
from kiri_tui import KiriApp
from kiri_view import MainRow
from kiri_widgets import KeyboardChoice
from .tui import (
    OfflineManager, cancel_form, cell, choose, fill_group_form, fill_listener_group_form,
    log_text, make_app, settle, table, text, toggle_member,
)


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_group_rows_are_integrated_and_expanded_by_default(config_dir, size):
    async def check():
        app = make_app(config_dir, names=("one", "two", "three", "solo"), groups={
            "uu": ["one", "two"], "overlap": ["two", "three"], "empty": [],
        })
        async with app.run_test(size=size):
            assert not app.manager.running and not app.manager.applied
            assert app._rows == [
                MainRow("group", "uu"),
                MainRow("service", "one", "uu"),
                MainRow("service", "two", "uu"),
                MainRow("group", "overlap"),
                MainRow("service", "two", "overlap"),
                MainRow("service", "three", "overlap"),
                MainRow("group", "empty"),
                MainRow("service", "solo"),
            ]
            assert len(set(app._row_keys.values())) == len(app._rows)
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert app.query_one("#group-form", Vertical).is_attached
            assert not app.query_one("#group-form", Vertical).display
            assert table(app).region.height >= 5
            assert table(app).region.width == app.query_one("#workspace").content_region.width
            assert "? 操作" in text(app, "#key-help")
            assert not list(app.query(
                "Button, Checkbox, Select, Footer, Header, TabbedContent"))
            assert tuple(column.key.value for column in table(app).columns.values()) == (
                "enabled", "name", "state", "port", "target", "active",
            )
            for name in ("uu", "overlap", "empty"):
                row = MainRow("group", name)
                assert isinstance(cell(app, row, "name"), Text)
                assert cell(app, row, "name").plain.startswith("▾")
            for row in (MainRow("group", "uu"), MainRow("service", "one", "uu")):
                assert isinstance(
                    table(app).get_cell(app._row_keys[row], "enabled"), Text)
                assert cell(app, row, "enabled") == "[ ]"
            assert cell(app, MainRow("group", "uu"), "target").plain == (
                "已选 0/2 · 运行 0/2")
            assert cell(app, MainRow("service", "one", "uu"), "name").plain == "  ├─ one"
            assert cell(app, MainRow("service", "two", "uu"), "name").plain == "  └─ two"
            assert cell(app, MainRow("service", "two", "overlap"), "name").plain == "  ├─ two"
            assert cell(app, MainRow("service", "three", "overlap"), "name").plain == "  └─ three"
            assert cell(app, MainRow("group", "empty"), "state") == "未运行"
            assert app._groups["empty"].state == "空分组"
            assert cell(app, MainRow("group", "empty"), "enabled") == "[ ]"
            assert cell(app, MainRow("group", "empty"), "target").plain == (
                "已选 0/0 · 运行 0/0")
            assert "3 组" in text(app, "#summary")

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_inline_legacy_group_form_keyboard_crud_special_names_and_save(config_dir, size):
    async def check():
        name = "uu, [蓝组]"
        names = (name, 'service, [2] "二"', "solo")
        app = make_app(config_dir, names=names, groups={"draft": []})
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=size) as pilot:
            main_screen = app.screen
            form = app.query_one("#group-form", Vertical)
            await pilot.press("e")
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.editing_group
            assert form.display
            assert table(app).region.height >= 5
            assert app.query_one("#group-name", Input).region.height > 0
            available = text(app, "#group-available-services")
            assert available.strip()
            assert app.query_one("#group-members", OptionList).names == names
            assert not all(item in available for item in names)
            assert not list(form.query("Button, Checkbox, Select, Footer"))
            await fill_group_form(app, pilot, name, names[:2])
            group = MainRow("group", name)
            member = MainRow("service", name, name)
            assert not app.editing_group
            assert app.screen is main_screen
            assert app.query_one("#group-form", Vertical) is form
            assert not form.display
            assert table(app).region.width == app.query_one("#workspace").content_region.width
            assert app.store.groups[name] == names[:2]
            assert app.selected_row == group
            assert app.focused is table(app)
            assert app._row_keys[group] != app._row_keys[member]
            assert name in cell(app, group, "name").plain
            assert name in cell(app, member, "name").plain
            assert not app.store.dirty
            assert "未保存" not in text(app, "#save-state")
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != original
            assert not app.manager.applied
            await pilot.press("e")
            assert app.editing_group
            assert app.query_one("#group-name", Input).value == name
            renamed = "重命名 [组], uu"
            await fill_group_form(app, pilot, renamed, names[:2], advance="enter")
            group = MainRow("group", renamed)
            assert name not in app.store.groups
            assert app.store.groups[renamed] == names[:2]
            assert app.selected_row == group
            assert not app.editing_group
            assert not app.manager.applied
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.selected_row == group
            assert not app.manager.applied
            assert "[groups]" in app.store.path.read_text(encoding="utf-8")
            await pilot.press("plus", "d")
            assert not app.store.groups
            assert app.store.enabled == list(names[:2])
            assert app.store.names == list(names)
            assert not app.manager.config.services
            assert app.store.dirty
            assert all(row.kind == "service" and row.group is None for row in app._rows)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert {service.name for service in app.store.validate().services} == set(names[:2])
            assert not app.manager.config.services
            assert not app.manager.applied and not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_group_collapse_expand_parent_navigation_and_stable_selection(config_dir, size):
    async def check():
        app = make_app(config_dir, groups={
            "uu": ["service1", "service2"], "other": ["service2"], "empty": [],
        })
        async with app.run_test(size=size) as pilot:
            group = await choose(app, pilot, "group", "uu")
            initial = list(app._rows)
            await pilot.press("left")
            assert app.selected_row == group
            assert not any(row.group == "uu" for row in app._rows)
            assert MainRow("service", "service2", "other") in app._rows
            assert cell(app, group, "name").plain.startswith("▸")
            assert not app.store.dirty
            assert not app.editing_group
            app._tick()
            assert app.selected_row == group
            assert not any(row.group == "uu" for row in app._rows)
            await pilot.press("right")
            assert app._rows == initial
            assert app.selected_row == group
            await pilot.press("enter")
            assert not any(row.group == "uu" for row in app._rows)
            assert app.selected_row == group
            assert not app.editing_group
            await pilot.press("enter")
            assert app._rows == initial
            assert app.selected_row == group
            await pilot.press("right")
            assert app.selected_row == MainRow("service", "service1", "uu")
            await pilot.press("left")
            assert app.selected_row == group
            await pilot.press("j", "k")
            assert app.selected_row == group
            await choose(app, pilot, "service", "service2", "uu")
            await pilot.press("left")
            assert app.selected_row == group
            member = await choose(app, pilot, "service", "service2", "other")
            app._tick()
            app.refresh_view()
            assert app.selected_row == member
            app.refresh_view(select=MainRow("service", "service1", "uu"))
            assert app.selected_row == MainRow("service", "service1", "uu")
            app.refresh_view(select="service2")
            assert app.selected_row.kind == "service"
            assert app.selected == "service2"
            assert app.focused is table(app)
            empty = await choose(app, pilot, "group", "empty")
            await pilot.press("left", "right")
            assert app.selected_row == empty
            assert app._rows == initial
            await pilot.press("right", "enter", "enter")
            assert app.selected_row == empty
            assert app._rows == initial
            assert not app.store.dirty
            assert not app.editing_group
            assert len(app.screen_stack) == 1
            assert not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_group_and_member_keyboard_enable_share_draft_state(config_dir, size):
    async def check():
        app = make_app(config_dir, groups={
            "uu": ["service1", "service2"], "shared": ["service2", "service3"],
            "empty": [],
        }, enabled=("service1",))
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=size) as pilot:
            uu = await choose(app, pilot, "group", "uu")
            shared = MainRow("group", "shared")
            assert cell(app, uu, "state") == "未运行"
            assert app._groups["uu"].state == "部分启用"
            assert cell(app, uu, "enabled") == "[-]"
            assert cell(app, uu, "target").plain == "已选 1/2 · 运行 0/2"
            await pilot.press("space")
            assert app.store.enabled == ["service1", "service2"]
            assert cell(app, uu, "state") == "未运行"
            assert app._groups["uu"].state == "全部启用"
            assert cell(app, uu, "enabled") == "[x]"
            assert cell(app, uu, "target").plain == "已选 2/2 · 运行 0/2"
            assert cell(app, shared, "state") == "未运行"
            assert app._groups["shared"].state == "部分启用"
            assert cell(app, shared, "enabled") == "[-]"
            await choose(app, pilot, "service", "service2", "uu")
            await pilot.press("x")
            assert app.store.enabled == ["service1", "service2"]
            await pilot.press("space")
            assert app.store.enabled == ["service1"]
            assert cell(app, uu, "state") == "未运行"
            assert app._groups["uu"].state == "部分启用"
            for parent in ("uu", "shared"):
                assert cell(app, MainRow("service", "service2", parent), "enabled") == "[ ]"
            await pilot.press("plus", "+")
            assert app.store.enabled == ["service1", "service2"]
            await choose(app, pilot, "group", "shared")
            await pilot.press("minus", "+", "-")
            assert app.store.enabled == ["service1"]
            await choose(app, pilot, "group", "uu")
            await pilot.press("space", "space")
            assert not app.store.enabled
            assert cell(app, uu, "state") == "未运行"
            assert app._groups["uu"].state == "全部停用"
            assert cell(app, uu, "enabled") == "[ ]"
            assert cell(app, uu, "target").plain == "已选 0/2 · 运行 0/2"
            empty = await choose(app, pilot, "group", "empty")
            before = app.store.text
            await pilot.press("space", "space", "plus", "minus")
            assert app.store.text == before
            assert cell(app, empty, "state") == "未运行"
            assert app._groups["empty"].state == "空分组"
            assert cell(app, empty, "enabled") == "[ ]"
            assert cell(app, empty, "target").plain == "已选 0/0 · 运行 0/0"
            assert app.store.path.read_text(encoding="utf-8") == original
            assert not app.manager.config.services
            assert not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_main_bulk_selection_ignores_groups_and_deleted_runtime_rows(config_dir, size):
    async def check():
        app = make_app(config_dir, groups={
            "service1": ["service2"], "shared": ["service1", "service2"], "empty": [],
        }, enabled=("service3",))
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=size) as pilot:
            assert not app.manager.applied and not app.manager.running
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running and len(app.manager.applied) == 1
            assert [service.name for service in app.manager.config.services] == ["service3"]
            await choose(app, pilot, "service", "service3")
            await pilot.press("d")
            await settle(app, pilot)
            assert app.store.names == ["service1", "service2"]
            assert MainRow("service", "service3") in app._rows
            assert not app.manager.config.services
            await choose(app, pilot, "group", "service1")
            await pilot.press("left")
            group = await choose(app, pilot, "group", "shared")
            await pilot.press("left", "ctrl+a")
            await settle(app, pilot)
            assert set(app.store.enabled) == {"service1", "service2"}
            assert {service.name for service in app.manager.config.services} == {
                "service1", "service2"}
            assert len(app.store.enabled) == 2
            assert app.selected_row == group
            for name in ("service1", "shared"):
                assert cell(app, MainRow("group", name), "enabled") == "[x]"
            assert cell(app, MainRow("group", "empty"), "enabled") == "[ ]"
            selected_text = app.store.text
            selected_applies = len(app.manager.applied)
            await pilot.press("ctrl+a")
            await settle(app, pilot)
            assert app.store.text == selected_text
            assert app.store.path.read_text(encoding="utf-8") == original
            assert len(app.manager.applied) == selected_applies

            await pilot.press("ctrl+d")
            await settle(app, pilot)
            assert not app.store.enabled
            assert app.selected_row == group
            assert cell(app, group, "enabled") == "[ ]"
            assert app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == original
            assert not app.manager.config.services and app.manager.running
            cleared_text = app.store.text
            cleared_applies = len(app.manager.applied)
            await pilot.press("ctrl+d")
            await settle(app, pilot)
            assert app.store.text == cleared_text
            assert len(app.manager.applied) == cleared_applies
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert not app.manager.config.services
            assert len(app.manager.applied) == cleared_applies
            assert app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("cancel", ["escape", "ctrl+c"])
def test_inline_group_input_shortcuts_focus_cycle_refresh_and_cancel(config_dir, cancel):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1", "service2"]})
        async with app.run_test(size=(80, 24)) as pilot:
            selected = await choose(app, pilot, "service", "service2", "uu")
            original_rows = list(app._rows)
            original_text = app.store.text
            main_screen = app.screen
            await pilot.press("g")
            keys = "gxaedarqvfiljk"
            await pilot.press(*keys, "plus", "minus", "space", "[", "]", "left", "right")
            name = app.query_one("#group-name", Input)
            port = app.query_one("#group-listen_port", Input)
            learn = app.query_one("#group-learn", KeyboardChoice)
            enabled = app.query_one("#group-enabled", KeyboardChoice)
            assert name.value == keys + "+- []"
            assert app.screen is main_screen
            assert app.editing_group
            assert len(app.screen_stack) == 1
            assert app._rows == original_rows
            assert not app.filter_selected
            assert app.store.text == original_text
            app._tick()
            app.refresh_view()
            await pilot.pause(0.6)
            assert name.value == keys + "+- []"
            assert app.focused is name
            assert app.selected_row == selected
            await pilot.press("shift+tab")
            assert app.focused is enabled
            await pilot.press("tab")
            assert app.focused is name
            await pilot.press("ctrl+shift+a", "backspace", *"uu", "tab")
            assert app.focused is port
            await pilot.press(*"18443", "tab")
            assert app.focused is learn
            await pilot.press("y", "tab", "y", "ctrl+a", "ctrl+d")
            assert app.focused is enabled
            assert learn.value == enabled.value == "y"
            await pilot.press("ctrl+s")
            assert app.editing_group
            assert text(app, "#group-error").strip()
            error = text(app, "#group-error")
            app._tick()
            app.refresh_view()
            await pilot.pause(0.6)
            assert port.value == "18443" and learn.value == enabled.value == "y"
            assert text(app, "#group-error") == error
            assert app.focused is name
            assert app.store.text == original_text
            assert not app.manager.applied
            await cancel_form(app, pilot, key=cancel)
            assert not app.editing_group
            assert app.screen is main_screen
            assert app.selected_row == selected
            assert app.focused is table(app)
            assert not app.store.dirty
            await pilot.press("g")
            assert app.query_one("#group-name", Input).value == ""
            assert port.value == ""
            assert learn.value == "y" and enabled.value == "n"
            assert not text(app, "#group-error").strip()
            await pilot.press(cancel)
            assert app.is_running
            assert len(app.screen_stack) == 1

    asyncio.run(check())


@pytest.mark.parametrize(("name", "members"), [
    ("", ()),
    ("   ", ("service1",)),
    ("existing", ()),
    ("existing", ("service2",)),
])
def test_inline_group_validation_preserves_draft(config_dir, name, members):
    async def check():
        app = make_app(config_dir, groups={"existing": ["service1"], "draft": []})
        async with app.run_test() as pilot:
            original = app.store.text
            await choose(app, pilot, "group", "draft")
            await pilot.press("e")
            await fill_group_form(app, pilot, name, members)
            assert app.editing_group
            assert len(app.screen_stack) == 1
            assert text(app, "#group-error").strip()
            assert app.store.text == original
            assert app.store.groups == {"existing": ("service1",), "draft": ()}
            assert set(app.query_one("#group-members", OptionList).selected) == set(members)
            assert not app.store.dirty
            assert not app.manager.applied

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_member_checklist_navigation_bulk_keys_and_member_order(config_dir, size):
    async def check():
        names = tuple(f"service{index:02d}" for index in range(30))
        original_members = (names[7], names[2])
        app = make_app(config_dir, names=names, groups={"ordered": original_members})
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=size) as pilot:
            main_screen = app.screen
            await choose(app, pilot, "group", "ordered")
            await pilot.press("e", "tab")
            members = app.query_one("#group-members", OptionList)
            assert app.focused is members
            assert members.names == names
            assert members.selected == original_members
            assert isinstance(members.selected, tuple)
            await pilot.press("home", "down")
            assert members.highlighted == 1
            await pilot.press("up")
            assert members.highlighted == 0
            await pilot.press("end")
            await pilot.pause()
            assert members.highlighted == len(names) - 1
            assert members.scroll_y > 0
            await pilot.press("pageup")
            page_up = members.highlighted
            assert 0 <= page_up < len(names) - 1
            await pilot.press("pagedown")
            assert page_up < members.highlighted <= len(names) - 1
            assert members.selected == original_members
            await pilot.press("end", "space")
            assert members.selected == (*original_members, names[-1])
            await pilot.press("x")
            assert members.selected == (*original_members, names[-1])
            await pilot.press("space")
            assert members.selected == original_members

            await pilot.press("ctrl+a")
            assert set(members.selected) == set(names)
            assert len(members.selected) == len(names)
            assert members.selected[:2] == original_members
            await pilot.press("ctrl+d")
            assert members.selected == ()
            assert not app.store.enabled
            assert app.store.groups["ordered"] == original_members
            assert not app.store.dirty
            for name in (*original_members, names[-1]):
                await toggle_member(pilot, members, name)
            expected = (*original_members, names[-1])
            assert members.selected == expected
            await pilot.press("enter")
            assert app.editing_group
            assert app.focused is app.query_one("#group-name", Input)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert app.store.groups["ordered"] == expected
            assert not app.store.dirty
            assert app.focused is table(app)
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != original
            assert not app.manager.applied
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("cancel", ["escape", "ctrl+c"])
def test_missing_old_member_remains_visible_and_can_be_unchecked_to_repair(
        config_dir, cancel):
    async def check():
        path = config_dir / "missing-member.toml"
        source = (
            'enable = []\n[service1]\n[service2]\n[groups]\n'
            'legacy = ["service2", "missing", "service1"]\n')
        path.write_text(source, encoding="utf-8")
        app = KiriApp(path, OfflineManager())
        async with app.run_test(size=(80, 24)) as pilot:
            assert app.store.loaded
            assert "missing" in app.error
            original = app.store.text
            original_members = ("service2", "missing", "service1")
            group = await choose(app, pilot, "group", "legacy")
            await pilot.press("e", "tab")
            members = app.query_one("#group-members", OptionList)
            assert members.selected == original_members
            assert {"service1", "service2", "missing"} == set(members.names)
            option = members.get_option_at_index(members.names.index("missing"))
            assert isinstance(option.prompt, Text)
            assert option.prompt.plain.startswith("[x]")
            assert "missing" in option.prompt.plain
            assert "服务不存在" in option.prompt.plain
            await toggle_member(pilot, members, "missing")
            assert members.selected == ("service2", "service1")
            assert members.get_option_at_index(
                members.names.index("missing")).prompt.plain.startswith("[ ]")
            await cancel_form(app, pilot, key=cancel)
            assert not app.editing_group
            assert app.selected_row == group
            assert app.focused is table(app)
            assert app.store.groups["legacy"] == original_members
            assert app.store.text == original
            assert not app.store.dirty
            assert path.read_text(encoding="utf-8") == source
            assert not app.manager.applied

            await pilot.press("e", "tab", "ctrl+s")
            assert app.editing_group
            assert "missing" in text(app, "#group-error")
            assert members.selected == original_members
            assert app.store.text == original
            await toggle_member(pilot, members, "missing")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group
            assert app.store.groups["legacy"] == ("service2", "service1")
            assert not app.store.dirty
            assert path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != source
            assert not app.manager.applied
            assert not app.store.dirty
            assert not app.error
            assert app.store.groups["legacy"] == ("service2", "service1")
            assert not app.manager.applied
            assert not app.manager.servers

    asyncio.run(check())


def test_inline_group_submit_does_not_apply_and_cancel_preserves_prior_draft(config_dir):
    async def check():
        app = make_app(config_dir)
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test() as pilot:
            await pilot.press("g")
            await fill_listener_group_form(app, pilot, "empty", advance="enter")
            assert not app.editing_group
            assert app.store.groups["empty"] == ()
            assert cell(app, MainRow("group", "empty"), "state") == "未运行"
            assert app._groups["empty"].state == "停用"
            assert app.store.is_listener_group("empty")
            assert app.store.snapshot.listener_groups["empty"].listen_port == 18443
            assert not app.store.dirty
            assert not app.manager.applied
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != original
            saved = app.store.text
            await pilot.press("space", "g", *"unsaved")
            await cancel_form(app, pilot, key="ctrl+c")
            assert not app.editing_group
            assert len(app.screen_stack) == 1
            assert app.store.groups == {"empty": ()}
            assert app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == saved
            await pilot.press("q")
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("ctrl+c")
            assert len(app.screen_stack) == 1
            assert app.is_running
            assert app.store.groups == {"empty": ()}

    asyncio.run(check())


def test_empty_services_keyboard_navigation_and_enter_create_empty_group(config_dir):
    async def check():
        app = make_app(config_dir, names=())
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test(size=(80, 24)) as pilot:
            main_screen = app.screen
            assert not app.store.names
            assert table(app).row_count == 0
            await pilot.press("home", "end")
            assert app.focused is table(app)
            assert app.selected_row is None
            assert not app.store.dirty
            await pilot.press("g", *"empty", "tab")
            port = app.query_one("#group-listen_port", Input)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.editing_group
            assert app.focused is port
            assert port.value == ""
            await pilot.press(*"18443", "tab")
            learn = app.query_one("#group-learn", KeyboardChoice)
            assert app.focused is learn and learn.value == "y"
            await pilot.press("ctrl+a", "ctrl+d", "space", "home", "end")
            assert learn.value == "y"
            await pilot.press("tab")
            enabled = app.query_one("#group-enabled", KeyboardChoice)
            assert app.focused is enabled and enabled.value == "n"
            assert app.store.groups == {}
            assert not app.store.dirty
            assert not app.manager.applied
            await pilot.press("enter")
            assert app.editing_group
            assert app.focused is app.query_one("#group-name", Input)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert app.store.groups == {"empty": ()}
            assert app.store.is_listener_group("empty")
            assert app.store.snapshot.listener_groups["empty"].listen_port == 18443
            assert app.selected_row == MainRow("group", "empty")
            assert app.focused is table(app)
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.text != original
            assert not app.error
            assert not app.manager.applied
            assert not app.manager.config.services
            assert not app.manager.servers
            assert not app.manager.tasks

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_group_service_editor_rename_and_delete_updates_all_memberships(config_dir, size):
    async def check():
        groups = {"uu": ["service1", "service2"], "[shared], 蓝": ["service1"]}
        app = make_app(config_dir, groups=groups)
        async with app.run_test(size=size) as pilot:
            await choose(app, pilot, "service", "service1", "[shared], 蓝")
            await pilot.press("i", "escape")
            details = text(app, "#details-small")
            assert "所属分组" in details
            assert all(name in details for name in groups)
            await pilot.press("e")
            assert isinstance(app.screen, ServiceEditor)
            assert len(app.screen_stack) == 2
            await pilot.press("ctrl+shift+a", *"renamed", "ctrl+s")
            await settle(app, pilot)
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert app.selected_row == MainRow("service", "renamed", "[shared], 蓝")
            assert app.store.groups["uu"] == ("renamed", "service2")
            assert app.store.groups["[shared], 蓝"] == ("renamed",)
            assert all(name in text(app, "#details-small") for name in groups)
            assert not app.store.dirty
            saved = app.store.path.read_bytes()
            assert saved == app.store.text.encode("utf-8")
            await pilot.press("d")
            assert "renamed" not in app.store.names
            assert app.store.groups["uu"] == ("service2",)
            assert app.store.groups["[shared], 蓝"] == ()
            assert not any(row.kind == "service" and row.name == "renamed"
                           and row.group is not None for row in app._rows)
            deleted = MainRow("service", "renamed")
            assert deleted in app._rows
            assert cell(app, deleted, "state") == "未运行"
            assert app._views["renamed"].state == "待删除"
            assert app.store.dirty and app.store.path.read_bytes() == saved
            assert cell(app, MainRow("group", "[shared], 蓝"), "state") == "未运行"
            assert app._groups["[shared], 蓝"].state == "空分组"
            assert app.selected_row in app._rows
            assert len(set(app._row_keys.values())) == len(app._rows)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert app.store.path.read_bytes() == app.store.text.encode("utf-8")
            assert not any(row.kind == "service" and row.name == "renamed"
                           for row in app._rows)
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


def test_running_group_edits_apply_without_saving_and_stats_follow_actual_config(config_dir):
    async def check():
        app = make_app(config_dir, groups={
            "uu": ["service1", "service2"], "shared": ["service1"],
        }, enabled=("service1",))
        original = app.store.path.read_text(encoding="utf-8")
        async with app.run_test() as pilot:
            assert not app.manager.applied and not app.manager.running
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running and len(app.manager.applied) == 1
            app.manager.observed = {
                "service1": ServiceSnapshot("service1", True, 3, 4, 10, 20, ""),
                "service2": ServiceSnapshot("service2", False, 0, 5, 0, 0, ""),
            }
            app._tick()
            group = await choose(app, pilot, "group", "uu")
            assert cell(app, group, "state") == "部分启用"
            assert cell(app, group, "target").plain == "已选 1/2 · 运行 1/2"
            assert cell(app, group, "active") == "3"
            await pilot.press("minus")
            await settle(app, pilot)
            assert cell(app, group, "state") == "全部停用"
            assert cell(app, group, "target").plain == "已选 0/2 · 运行 0/2"
            assert cell(app, group, "active") == "0"
            assert not app.manager.config.services and app.manager.running
            assert app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == original
            await pilot.press("i", "escape")
            assert "草稿状态  全部停用" in text(app, "#details-small")
            assert "实际运行  0/2" in text(app, "#details-small")
            app.manager.observed["service1"] = ServiceSnapshot(
                "service1", True, 7, 8, 20, 40, "")
            await pilot.pause(0.6)
            assert cell(app, group, "active") == "0"
            assert cell(app, MainRow("group", "shared"), "active") == "0"
            assert app.selected_row == group
            await pilot.press("plus")
            await settle(app, pilot)
            assert {service.name for service in app.manager.config.services} == {
                "service1", "service2"}
            assert cell(app, group, "target").plain == "已选 2/2 · 运行 2/2"
            assert cell(app, group, "active") == "7"
            assert cell(app, MainRow("group", "shared"), "active") == "7"
            assert "运行 2 个入口" in text(app, "#summary")
            assert app.store.path.read_text(encoding="utf-8") == original
            applied = len(app.manager.applied)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert {service.name for service in app.manager.config.services} == {
                "service1", "service2"}
            assert cell(app, group, "target").plain == "已选 2/2 · 运行 2/2"
            assert len(app.manager.applied) == applied
            assert app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


def test_group_log_filter_handles_same_names_and_empty_groups(config_dir):
    async def check():
        app = make_app(config_dir, groups={
            "service1": ["service2"], "uu": ["service1", "service2"], "empty": [],
        })
        async with app.run_test() as pilot:
            for name, message in (
                ("service1", "first-only"), ("service2", "second-only"),
                ("service3", "third-only"), (None, "global-only"),
            ):
                app.manager.log("INFO", message, name)
            app._tick()
            await choose(app, pilot, "group", "service1")
            await pilot.press("f")
            logs = await log_text(app, pilot)
            assert "second-only" in logs
            assert "first-only" not in logs
            assert "third-only" not in logs
            assert "global-only" not in logs
            await choose(app, pilot, "service", "service1", "uu")
            logs = await log_text(app, pilot)
            assert "first-only" in logs
            assert "second-only" not in logs
            await choose(app, pilot, "group", "uu")
            logs = await log_text(app, pilot)
            assert "first-only" in logs and "second-only" in logs
            assert "third-only" not in logs and "global-only" not in logs
            await choose(app, pilot, "group", "empty")
            assert app.filter_selected
            assert not (await log_text(app, pilot)).strip()
            await choose(app, pilot, "service", "service2", "uu")
            logs = await log_text(app, pilot)
            assert "second-only" in logs and "first-only" not in logs
            await choose(app, pilot, "service", "service3")
            logs = await log_text(app, pilot)
            assert "third-only" in logs and "second-only" not in logs
            await pilot.press("f")
            logs = await log_text(app, pilot)
            assert all(message in logs for message in (
                "first-only", "second-only", "third-only", "global-only"))

    asyncio.run(check())


def test_group_log_filter_rebuilds_after_inline_membership_edit(config_dir):
    async def check():
        app = make_app(config_dir, groups={"service1": ["service2"]})
        async with app.run_test() as pilot:
            app.manager.log("INFO", "first-only", "service1")
            app.manager.log("INFO", "second-only", "service2")
            app._tick()
            group = await choose(app, pilot, "group", "service1")
            await pilot.press("f")
            logs = await log_text(app, pilot)
            assert "second-only" in logs and "first-only" not in logs
            await pilot.press("e")
            await fill_group_form(app, pilot, "service1", ["service1"])
            assert not app.editing_group
            assert app.selected_row == group
            assert app.filter_selected
            logs = await log_text(app, pilot)
            assert "first-only" in logs
            assert "second-only" not in logs
            assert not app.manager.applied

    asyncio.run(check())


def test_group_logs_received_during_inline_edit_appear_on_return(config_dir):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1"]})
        async with app.run_test() as pilot:
            group = await choose(app, pilot, "group", "uu")
            await pilot.press("f", "g", *"in-progress")
            assert app.editing_group
            app.manager.log("INFO", "arrived-during-edit", "service1")
            app.manager.log("INFO", "outside-group", "service3")
            app._tick()
            await pilot.pause(0.6)
            assert app.query_one("#group-name", Input).value == "in-progress"
            await cancel_form(app, pilot)
            assert app.selected_row == group
            assert not app.editing_group
            assert not app.store.dirty
            logs = await log_text(app, pilot)
            assert "arrived-during-edit" in logs
            assert "outside-group" not in logs

    asyncio.run(check())


def test_group_save_conflict_keeps_draft_and_row_then_reload_recovers(config_dir):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1", "service2"]})
        async with app.run_test() as pilot:
            group = await choose(app, pilot, "group", "uu")
            await pilot.press("plus")
            external = app.store.path.read_text(encoding="utf-8") + "\n# external\n"
            app.store.path.write_text(external, encoding="utf-8")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert "外部修改" in app.error
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert app.selected_row == group
            assert app.focused is table(app)
            assert app.store.dirty
            assert app.store.enabled == ["service1", "service2"]
            assert app.store.groups["uu"] == ("service1", "service2")
            assert app.store.path.read_text(encoding="utf-8") == external
            assert not app.manager.config.services
            assert not app.manager.applied
            assert cell(app, group, "state") == "未运行"
            assert app._groups["uu"].state == "全部启用"
            assert cell(app, group, "target").plain == "已选 2/2 · 运行 0/2"
            await pilot.press("r")
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("escape")
            assert app.store.dirty
            assert app.selected_row == group
            await pilot.press("r", "d")
            await settle(app, pilot)
            assert not app.error
            assert not app.store.dirty
            assert not app.store.enabled
            assert app.selected_row == group
            assert cell(app, group, "state") == "未运行"
            assert app._groups["uu"].state == "全部停用"

    asyncio.run(check())
