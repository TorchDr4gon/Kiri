"""自适应布局、内嵌表单及帮助面板的离线键盘回归。"""

import asyncio

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input, OptionList, RichLog

from kiri_widgets import KeyboardChoice

from .tui import cancel_form, choose, fill_input, log_text, make_app, settle, visible_text


def assert_keyboard_only(app):
    assert not list(app.query(
        "Button, Checkbox, Select, Footer, Header, TabbedContent"))


def assert_columns_fit(table):
    columns = tuple(table.columns.values())
    assert tuple(column.key.value for column in columns) == (
        "enabled", "name", "state", "port", "target", "active",
    )
    assert all(column.get_render_width(table) > 0 for column in columns)
    assert sum(column.get_render_width(table) for column in columns) <= (
        table.scrollable_content_region.width)
    assert table.max_scroll_x == 0


def assert_inline_group_layout(app, services, form, size):
    assert services.region.height >= 5
    assert form.region.width > 0 and form.region.height > 0
    assert form.region.bottom <= app.size.height
    if size[0] == 80:
        assert services.region.bottom <= form.region.y
        assert services.region.x <= form.region.x < services.region.right
    else:
        assert services.region.right <= form.region.x
        assert services.region.y == form.region.y
    assert_columns_fit(services)


@pytest.mark.parametrize(("size", "row_count"), [
    ((80, 24), 0), ((80, 24), 3), ((120, 36), 3), ((190, 60), 3),
])
def test_layout_few_rows_leave_remaining_height_to_logs(config_dir, size, row_count):
    async def check():
        app = make_app(
            config_dir, names=tuple(f"service{index}" for index in range(row_count)))
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            services = app.query_one("#services", DataTable)
            logs = app.query_one("#logs", RichLog)
            assert services.row_count == row_count
            if row_count:
                assert not services.border_subtitle
            else:
                assert services.border_subtitle == "暂无分组或服务"
                footer = visible_text(app, "#key-help")
                for hint in ("g 新建分组", "a 新增服务", "F5 启停", "Ctrl+S 保存", "? 更多"):
                    assert hint in footer
            assert 6 <= services.region.height <= max(6, row_count + 4)
            assert services.max_scroll_y == 0
            assert logs.region.height >= 5
            assert services.region.bottom <= logs.region.y
            assert logs.region.bottom <= app.size.height
            notice = app.query_one("#notice")
            assert not notice.display
            assert notice.region.height == 0
            assert app.query_one("#summary").region.height == 2
            assert app.query_one("#summary").region.bottom == (
                app.query_one("#workspace").region.y)
            masthead = app.query_one("#masthead")
            runtime = app.query_one("#runtime-switch", KeyboardChoice)
            save_state = app.query_one("#save-state")
            assert masthead.region.height == 1
            assert masthead.content_region.height == 1
            assert app.focused is services
            assert runtime.can_focus and runtime.value == "off"
            assert runtime.region.height == 1
            assert runtime.region.width > 0
            assert masthead.content_region.contains_region(runtime.region)
            assert runtime.region.right <= save_state.region.x
            assert runtime.render().plain == "[ ] Kiri"
            assert save_state.region.height > 0
            assert masthead.content_region.contains_region(save_state.region)
            navigation = app.query_one("#panel-nav")
            bottom = app.query_one("#bottom", ContentSwitcher)
            assert navigation.region.height == 1
            assert not navigation.can_focus
            assert services.region.bottom <= navigation.region.y
            assert not list(app.query("#bottom-label"))
            assert navigation.region.bottom <= bottom.region.y
            assert bottom.border_title == "日志"
            assert bottom.border_subtitle
            assert app.query_one("#key-help").region.height == 1
            assert services.region.x == bottom.region.x
            assert services.region.right == bottom.region.right
            if size[0] >= 120:
                assert logs.region.height > services.region.height
                assert logs.region.height >= size[1] // 2
            assert_columns_fit(services)
            assert_keyboard_only(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_layout_many_rows_scroll_by_keyboard_without_hiding_logs(config_dir, size):
    async def check():
        names = tuple(f"service{index:02d}" for index in range(40))
        app = make_app(config_dir, names=names)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            services = app.query_one("#services", DataTable)
            logs = app.query_one("#logs", RichLog)
            assert app.focused is services
            assert services.region.height >= 5
            assert services.max_scroll_y > 0
            assert logs.region.height >= 5
            assert logs.region.bottom <= app.size.height
            assert_columns_fit(services)

            await pilot.press("ctrl+end")
            await pilot.pause()
            assert app.selected == names[-1]
            assert services.scroll_y > 0
            selected = app.selected_row
            resized = (120, 36) if size[0] == 80 else (80, 24)
            await pilot.resize_terminal(*resized)
            await pilot.pause()
            assert app.selected_row == selected
            assert app.focused is services
            assert services.scroll_y > 0
            assert_columns_fit(services)
            app.manager.log("INFO", "last-row-log", names[-1])
            app._tick()
            await pilot.press("l")
            assert app.focused is logs
            assert "last-row-log" in await log_text(app, pilot)
            await pilot.press("escape", "ctrl+home")
            await pilot.pause()
            assert app.focused is services
            assert app.selected == names[0]
            assert services.scroll_y == 0
            assert logs.region.height >= 5
            assert_keyboard_only(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("advance", ["enter", "tab"])
def test_layout_new_listener_group_fields_remain_keyboard_reachable(
        config_dir, size, advance):
    async def check():
        names = tuple(f"service{index}" for index in range(1, 6))
        app = make_app(config_dir, names=names, groups={
            "first": ["service1"], "second": ["service1", "service2"],
        })
        async with app.run_test(size=size) as pilot:
            main_screen = app.screen
            services = app.query_one("#services", DataTable)
            selected = await choose(app, pilot, "service", "service1", "second")
            original = app.store.text
            original_file = app.store.path.read_bytes()
            await pilot.press("g")
            await pilot.pause()
            form = app.query_one("#group-form")
            fields = app.query_one("#group-fields")
            listener_fields = app.query_one("#group-listener-fields")
            legacy_fields = app.query_one("#group-legacy-fields")
            error = app.query_one("#group-error")
            name = app.query_one("#group-name", Input)
            port = app.query_one("#group-listen_port", Input)
            learn = app.query_one("#group-learn", KeyboardChoice)
            enabled = app.query_one("#group-enabled", KeyboardChoice)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.editing_group and form.listener_group
            assert app.selected_row == selected
            assert form.display and listener_fields.display
            assert not legacy_fields.display
            assert app.query_one("#group-members").region.height == 0
            assert not error.display and error.region.height == 0
            assert fields.region.bottom == form.content_region.bottom
            fields_height = fields.region.height
            assert_inline_group_layout(app, services, form, size)
            assert app.focused is name
            assert name.region.height == port.region.height == 1
            assert fields.scrollable_content_region.contains_region(name.region)
            assert name.value == port.value == ""
            assert learn.value == "y" and enabled.value == "n"

            await fill_input(pilot, name, "first")
            await pilot.press(advance)
            await pilot.pause()
            assert app.focused is port
            assert listener_fields.scrollable_content_region.contains_region(port.region)
            await fill_input(pilot, port, "18443")
            await pilot.press(advance)
            await pilot.pause()
            assert app.focused is learn
            assert learn.region.height >= 1
            assert listener_fields.scrollable_content_region.contains_region(learn.region)
            await pilot.press("n")
            assert learn.value == "n"
            await pilot.press("y", advance)
            await pilot.pause()
            assert learn.value == "y" and app.focused is enabled
            assert enabled.region.height >= 1
            assert listener_fields.scrollable_content_region.contains_region(enabled.region)
            assert enabled.region.bottom <= app.size.height
            await pilot.press("y")
            assert enabled.value == "y"
            assert_keyboard_only(app)

            # 最后一个键盘选项也必须支持逆向 Tab，不能吞掉 Shift+Tab。
            for field in (learn, port, name):
                await pilot.press("shift+tab")
                await pilot.pause()
                assert app.focused is field
                viewport = fields if field is name else listener_fields
                assert viewport.scrollable_content_region.contains_region(field.region)
            for field in (port, learn, enabled):
                await pilot.press("tab")
                assert app.focused is field
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.editing_group and app.focused is name
            assert error.display and error.region.height > 0
            assert error.region.bottom <= form.content_region.bottom
            assert fields.region.bottom <= error.region.y
            assert app.screen is main_screen and len(app.screen_stack) == 1
            assert app.store.text == original and not app.store.dirty
            assert app.store.path.read_bytes() == original_file
            assert len(app.manager.applied) == 0
            assert (port.value, learn.value, enabled.value) == ("18443", "y", "y")
            assert_inline_group_layout(app, services, form, size)

            for field in (enabled, learn, port, name):
                await pilot.press("shift+tab")
                await pilot.pause()
                assert app.focused is field
                viewport = fields if field is name else listener_fields
                assert viewport.scrollable_content_region.contains_region(field.region)
            await fill_input(pilot, name, "draft-listener")
            await pilot.pause()
            assert not error.display and error.region.height == 0
            assert not str(error.content).strip()
            assert fields.region.height == fields_height
            assert fields.region.bottom == form.content_region.bottom
            for field in (port, learn, enabled):
                await pilot.press("tab")
                await pilot.pause()
                assert app.focused is field
                assert listener_fields.scrollable_content_region.contains_region(field.region)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.editing_group and not form.display
            assert app.screen is main_screen and len(app.screen_stack) == 1
            assert app.focused is services
            assert app.selected_row.kind == "group"
            assert app.selected_row.name == "draft-listener"
            group = app.store.snapshot.listener_groups["draft-listener"]
            assert (group.listen_port, group.learn, group.services) == (18443, True, ())
            assert app.store.enabled == ["draft-listener"]
            assert not app.store.dirty
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.store.path.read_bytes() != original_file
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert app.manager.config.services == ()
            assert app.store.groups["first"] == ("service1",)
            assert app.store.groups["second"] == ("service1", "service2")
            assert_columns_fit(services)
            assert_keyboard_only(app)

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_layout_existing_legacy_group_form_reflows_and_fields_remain_keyboard_reachable(
        config_dir, size):
    async def check():
        names = tuple(f"service{index}" for index in range(1, 6))
        app = make_app(config_dir, names=names, groups={
            "first": ["service1"], "second": ["service1", "service2"],
        })
        async with app.run_test(size=size) as pilot:
            main_screen = app.screen
            services = app.query_one("#services", DataTable)
            selected = await choose(app, pilot, "group", "first")
            original = app.store.text
            await pilot.press("e")
            await pilot.pause()
            form = app.query_one("#group-form")
            fields = app.query_one("#group-fields")
            error = app.query_one("#group-error")
            name = app.query_one("#group-name", Input)
            members = app.query_one("#group-members", OptionList)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.editing_group
            assert not form.listener_group
            assert app.selected_row == selected
            assert form.display
            assert app.query_one("#group-legacy-fields").display
            assert not app.query_one("#group-listener-fields").display
            assert not error.display
            assert error.region.height == 0
            assert fields.region.bottom == form.content_region.bottom
            fields_height = fields.region.height
            assert_inline_group_layout(app, services, form, size)
            assert app.focused is name
            assert name.value == "first"
            assert name.region.height == 3
            assert fields.scrollable_content_region.contains_region(name.region)

            await fill_input(pilot, name, "draft?")
            await pilot.press("tab")
            await pilot.pause()
            assert name.value == "draft?"
            assert app.focused is members
            assert members.region.height > 0
            assert members.names == names
            assert members.selected == ("service1",)
            assert fields.scrollable_content_region.contains_region(members.region)
            assert members.region.bottom <= app.size.height
            if size[0] == 80:
                assert members.scrollable_content_region.height >= 4
            assert_keyboard_only(app)
            await pilot.press("down", "space")
            assert members.selected == ("service1", "service2")
            await pilot.press("shift+tab", "ctrl+shift+a", "backspace",
                              *"second", "tab", "ctrl+s")
            await pilot.pause()
            assert app.editing_group
            assert error.display
            assert error.region.height > 0
            assert error.region.bottom <= form.content_region.bottom
            assert not app.query_one("#group-available-services").display
            assert members.selected == ("service1", "service2")
            assert app.store.text == original
            assert app.focused is name
            await pilot.press("tab")
            assert app.focused is members
            await pilot.press("shift+tab")
            assert app.focused is name
            await cancel_form(app, pilot)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert not form.display
            assert app.focused is services
            assert app.selected_row == selected
            assert app.store.text == original
            assert not app.store.dirty
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            await pilot.press("e")
            await pilot.pause()
            assert not error.display
            assert error.region.height == 0
            assert not str(error.content).strip()
            assert fields.region.bottom == form.content_region.bottom
            assert fields.region.height == fields_height
            assert app.query_one("#group-available-services").display
            await pilot.press("tab")
            await pilot.pause()
            assert app.focused is members
            assert members.selected == ("service1",)
            assert fields.scrollable_content_region.contains_region(members.region)
            await pilot.press("escape")
            assert app.selected_row == selected
            assert app.focused is services
            assert app.store.text == original
            assert not app.store.dirty

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_layout_help_keyboard_round_trip_replays_logs_received_while_hidden(
        config_dir, size):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            main_screen = app.screen
            services = app.query_one("#services", DataTable)
            selected = app.selected_row
            logs = app.query_one("#logs", RichLog)
            bottom = app.query_one("#bottom", ContentSwitcher)
            assert bottom.current == "log-view"
            app.manager.log("INFO", "before-help", "service1")
            app._tick()
            before = await log_text(app, pilot)
            assert "before-help" in before

            await pilot.press("?")
            await pilot.pause()
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert bottom.current == "help-view"
            help_view = app.query_one("#help-view")
            actions = app.query_one("#more-actions", OptionList)
            details = app.query_one("#help-details")
            assert app.focused is actions
            assert help_view.region.height >= 5
            assert services.region.bottom <= help_view.region.y
            assert help_view.region.bottom <= app.size.height
            assert actions.option_count == 14
            assert actions.highlighted is not None
            assert help_view.content_region.contains_region(actions.region)
            assert help_view.content_region.contains_region(details.region)
            assert actions.region.bottom <= details.region.y
            assert str(app.query_one("#help-content").content).strip()
            assert "Enter" in visible_text(app, "#key-help")
            assert "Esc" in visible_text(app, "#key-help")
            runtime = app.query_one("#runtime-switch", KeyboardChoice)
            assert runtime.can_focus
            assert runtime.render().plain == "[ ] Kiri"
            assert_keyboard_only(app)
            app.manager.log("INFO", "arrived-during-help", "service1")
            app._tick()
            assert await log_text(app, pilot) == before

            await pilot.press("escape")
            assert app.focused is services
            assert app.selected_row == selected
            await pilot.press("l")
            assert bottom.current == "log-view"
            assert app.focused is logs
            contents = await log_text(app, pilot)
            assert contents.count("before-help") == 1
            assert contents.count("arrived-during-help") == 1
            await pilot.press("escape")
            assert app.focused is services
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert not app.store.dirty
            assert len(app.manager.applied) == 0
            assert not app.manager.running

    asyncio.run(check())
