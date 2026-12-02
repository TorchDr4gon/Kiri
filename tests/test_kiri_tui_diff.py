"""差异面板与隐藏详情的离线回归；只使用项目内临时配置。"""

import asyncio
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import ContentSwitcher, DataTable, Input, RichLog, Static

from kiri_core import ServiceSnapshot
from kiri_forms import ServiceEditor
from kiri_widgets import KeyboardChoice
from .tui import OfflineManager, cancel_form, make_app, settle


def content(app, selector="#draft-diff"):
    value = app.query_one(selector, Static).content
    return value.plain if isinstance(value, Text) else str(value)


def panel(app):
    return app.query_one("#bottom", ContentSwitcher).current


def edit_service(app, name, **changes):
    values = dict(app.store.data[name])
    values.update(changes)
    app.store.set_service(name, name, values, name in app.store.enabled)
    app.refresh_view()


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_diff_panel_keyboard_navigation_scrolls_without_saving(config_dir, size):
    async def check():
        names = tuple(f"service{index:02}" for index in range(24))
        app = make_app(config_dir, names=names)
        original_file = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            assert isinstance(app.manager, OfflineManager)
            main_screen = app.screen
            selected = app.selected_row
            for name in names:
                edit_service(app, name, target_host="127.0.0.2")
            draft_text = app.store.text
            expected_diff = app.store.diff()

            await pilot.press("p")
            view = app.query_one("#diff-view", VerticalScroll)
            assert panel(app) == "diff-view"
            assert app.focused is view
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert view.region.height > 0
            assert view.region.bottom <= size[1]
            assert app.query_one("#services", DataTable).region.height >= 5
            assert view.max_scroll_y > 0
            assert expected_diff in content(app)
            assert '-target_host = "127.0.0.1"' in content(app)
            assert '+target_host = "127.0.0.2"' in content(app)

            await pilot.press("pagedown")
            await pilot.wait_for_scheduled_animations()
            page_offset = view.scroll_y
            assert page_offset > 0
            await pilot.press("down")
            await pilot.wait_for_scheduled_animations()
            assert view.scroll_y > page_offset
            await pilot.press("up", "pageup")
            await pilot.wait_for_scheduled_animations()
            assert view.scroll_y < page_offset
            assert app.selected_row == selected

            await pilot.press("escape")
            assert app.focused is app.query_one("#services", DataTable)
            assert panel(app) == "diff-view"
            await pilot.press("l")
            assert panel(app) == "log-view"
            assert app.focused is app.query_one("#logs", RichLog)
            assert app.screen is main_screen
            assert len(app.screen_stack) == 1
            assert app.store.text == draft_text
            assert app.store.dirty
            assert app.store.path.read_bytes() == original_file
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("editor", ["service", "group"])
def test_p_remains_text_inside_service_and_group_name_inputs(config_dir, editor):
    async def check():
        app = make_app(config_dir, names=("one",))
        original_file = app.store.path.read_bytes()
        async with app.run_test(size=(80, 24)) as pilot:
            original_draft = app.store.text
            await pilot.press("a" if editor == "service" else "g")
            screen = app.screen
            depth = len(app.screen_stack)
            field = app.screen.query_one(
                "#field-name" if editor == "service" else "#group-name", Input)
            assert app.focused is field
            await pilot.press("p")
            assert field.value == "p"
            assert app.focused is field
            assert app.screen is screen
            assert len(app.screen_stack) == depth
            assert panel(app) == "log-view"
            assert app.store.text == original_draft
            assert app.store.path.read_bytes() == original_file
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            await cancel_form(app, pilot)
            assert len(app.screen_stack) == 1
            assert not app.editing_group
            assert not app.store.dirty

    asyncio.run(check())


@pytest.mark.parametrize("start", [False, True])
def test_ctrl_s_from_diff_only_saves_and_f6_requires_running(
        config_dir, monkeypatch, start):
    async def check():
        app = make_app(config_dir, names=("one", "two"), enabled=("one",))
        original_file = app.store.path.read_bytes()
        save = Mock(wraps=app.store.save)
        monkeypatch.setattr(app.store, "save", save)
        async with app.run_test() as pilot:
            assert not app.manager.running
            assert len(app.manager.applied) == 0
            if start:
                await pilot.press("f5")
                await settle(app, pilot)
            runtime = app.manager.config
            applied = list(app.manager.applied)
            assert app.manager.running is start
            runtime_switch = app.query_one("#runtime-switch", KeyboardChoice)
            assert runtime_switch.value == ("on" if start else "off")
            with patch.object(
                    app.manager, "apply",
                    side_effect=OSError("offline autoapply failure")) as apply:
                edit_service(app, "one", target_host="127.0.0.2")
                app.store.toggle_service("two")
                app.refresh_view()
                await settle(app, pilot)
                assert apply.call_count == int(start)
            desired = app.store.validate()
            await pilot.press("p")
            assert app.store.diff() in content(app)
            assert app.store.dirty
            assert app.manager.config is runtime
            assert app.store.path.read_bytes() == original_file
            assert len(app.manager.applied) == int(start)
            save.assert_not_called()

            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.screen_stack) == 1
            assert panel(app) == "diff-view"
            assert app.manager.config is runtime
            assert app.manager.applied == applied
            assert app.manager.running is start
            assert runtime_switch.value == ("on" if start else "off")
            save.assert_called_once_with()
            assert not app.store.dirty
            assert app.store.path.read_bytes() == app.store.text.encode("utf-8")
            assert app.store.diff() == ""
            assert "没有文本差异" in content(app)
            assert "已保存" in content(app, "#save-state")
            if start:
                assert "运行配置待更新" in content(app)
                assert "F6" in content(app)
                assert "offline autoapply failure" in content(app, "#notice")
            else:
                assert "F5" in content(app)

            await pilot.press("f6")
            await settle(app, pilot)
            assert app.manager.running is start
            assert runtime_switch.value == ("on" if start else "off")
            if start:
                assert app.manager.config == desired
                assert app.manager.applied == [*applied, desired]
                assert "已同步" in content(app)
                assert "待更新" not in content(app)
                assert "offline autoapply failure" not in content(app, "#notice")
            else:
                assert app.manager.config is runtime
                assert len(app.manager.applied) == 0
                assert "F5" in content(app)
            save.assert_called_once_with()
            assert app.store.diff() == ""
            assert not app.manager.servers

    asyncio.run(check())


@pytest.mark.parametrize("start", [False, True])
def test_reload_has_no_text_diff_and_autoapplies_only_when_running(config_dir, start):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        async with app.run_test() as pilot:
            if start:
                await pilot.press("f5")
                await settle(app, pilot)
            runtime = app.manager.config
            await pilot.press("p")
            assert ("已同步" if start else "F5") in content(app)
            source = app.store.path.read_text(encoding="utf-8")
            external = source.replace(
                'target_host = "127.0.0.1"', 'target_host = "127.0.0.2"')
            assert external != source
            app.store.path.write_text(external, encoding="utf-8")
            await pilot.press("r")
            await settle(app, pilot)
            assert len(app.screen_stack) == 1
            assert panel(app) == "diff-view"
            assert not app.store.dirty
            assert app.store.diff() == ""
            assert "没有文本差异" in content(app)
            assert app.store.validate() != runtime
            assert app.manager.running is start
            if start:
                assert app.manager.config == app.store.validate()
                assert len(app.manager.applied) == 2
                assert "已同步" in content(app)
                assert "待更新" not in content(app)
            else:
                assert app.manager.config is runtime
                assert len(app.manager.applied) == 0
                assert "F5" in content(app)

            applied = list(app.manager.applied)
            reloaded_runtime = app.manager.config
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.manager.config is reloaded_runtime
            assert app.manager.applied == applied
            assert app.manager.running is start
            assert app.store.path.read_text(encoding="utf-8") == external
            assert app.store.diff() == ""
            assert ("已同步" if start else "F5") in content(app)

    asyncio.run(check())


def test_group_only_edits_invalidate_diff_without_changing_runtime(config_dir):
    async def check():
        app = make_app(config_dir, names=("one", "two"), groups={"uu": ["one"]},
                       enabled=("one",))
        original_file = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            running = app.manager.config
            await pilot.press("p")
            assert "已同步" in content(app)
            app.store.set_group("uu", "renamed", ["one", "two"])
            app.refresh_view()
            assert app.store.validate() == running
            assert app.manager.config is running
            assert app.store.enabled == ["one"]
            assert app.store.path.read_bytes() == original_file
            lines = content(app).splitlines()
            assert any(line.startswith("-uu = ") for line in lines)
            assert any(line.startswith("+renamed = ")
                       and '"one"' in line and '"two"' in line for line in lines)
            assert app.store.diff() in content(app)
            assert app.store.dirty
            assert len(app.manager.applied) == 1

            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.manager.config is running
            assert len(app.manager.applied) == 1
            assert app.store.groups == {"renamed": ("one", "two")}
            assert app.store.enabled == ["one"]
            assert app.store.diff() == ""
            assert "已同步" in content(app)

    asyncio.run(check())


def test_invalid_draft_shows_diff_and_validation_error_without_saving(config_dir):
    async def check():
        app = make_app(config_dir, names=("one",))
        original_file = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app.store.set_service(None, "incomplete", {}, False)
            app.store.toggle_service("incomplete")
            app.refresh_view()
            assert app.store.snapshot.config is None
            await pilot.press("p")
            assert len(app.screen_stack) == 1
            assert "配置待修复" in content(app)
            assert "incomplete" in content(app)
            assert app.store.snapshot.error in content(app)
            assert app.store.diff() in content(app)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.screen_stack) == 1
            assert panel(app) == "diff-view"
            assert app.error
            assert app.error in content(app)
            assert app.store.dirty
            assert app.store.path.read_bytes() == original_file
            assert len(app.manager.applied) == 0
            assert not app.manager.running
            assert not app.manager.servers

    asyncio.run(check())


def test_unreadable_config_diff_panel_reports_error_without_calling_diff(
        config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one",))
        app.store.path.write_text("enable = [", encoding="utf-8")
        diff = Mock(side_effect=AssertionError("未加载的配置不能生成文本差异"))
        monkeypatch.setattr(app.store, "diff", diff)
        async with app.run_test() as pilot:
            assert not app.store.loaded
            assert app.error
            await pilot.press("p")
            assert len(app.screen_stack) == 1
            assert panel(app) == "diff-view"
            assert app.error in content(app)
            assert "修复配置文件后按 r 重载" in content(app)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            diff.assert_not_called()
            assert app.store.path.read_text(encoding="utf-8") == "enable = ["
            assert not app.manager.applied
            assert not app.manager.servers

    asyncio.run(check())


def test_diff_cache_tracks_draft_runtime_but_ignores_stats_logs_and_operation_errors(
        config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one", "two"), enabled=("one",))
        diff = Mock(wraps=app.store.diff)
        monkeypatch.setattr(app.store, "diff", diff)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app.store.toggle_service("two")
            app.refresh_view()
            app._tick()
            diff.assert_not_called()
            await settle(app, pilot)
            assert app.manager.config == app.store.validate()
            assert len(app.manager.applied) == 2
            await pilot.press("p")
            diff.assert_called_once_with()
            preview = content(app)

            app.manager.observed["one"] = ServiceSnapshot(
                "one", True, 2, 3, 512, 256, "stats-only error")
            app.manager.bytes_up, app.manager.bytes_down = 512, 256
            app.manager.log("INFO", "new log record", "one")
            for _ in range(3):
                app._tick()
            await pilot.press("escape", "down")
            app.refresh_view()
            assert diff.call_count == 1
            assert content(app) == preview

            app.store.set_verbose(True)
            app.refresh_view()
            assert diff.call_count == 2
            assert "+verbose = true" in content(app)
            await settle(app, pilot)
            assert app.manager.config == app.store.validate()
            assert diff.call_count == 3
            app.manager.config = replace(app.manager.config, verbose=False)
            app.refresh_view()
            assert diff.call_count == 4
            preview = content(app)
            app._show_error("operation failed for offline regression")
            app.refresh_view()
            assert diff.call_count == 4
            assert app.error in content(app, "#notice")
            assert content(app) == preview
            app.error = ""
            app.refresh_view()
            assert diff.call_count == 4
            assert content(app) == preview

            await pilot.press("l")
            app.store.set_verbose(False)
            app.manager.config = replace(app.manager.config, verbose=False)
            app.error = "hidden panel error"
            app.refresh_view()
            app._tick()
            assert diff.call_count == 4
            await pilot.press("p")
            assert diff.call_count == 5
            assert "hidden panel error" in content(app, "#notice")
            assert "hidden panel error" not in content(app)
            app.manager.log("INFO", "another record", "one")
            app._tick()
            assert diff.call_count == 5
            assert len(app.manager.applied) == 3
            assert not app.manager.servers

    asyncio.run(check())


def test_hidden_details_refresh_on_open_and_after_returning_from_service_form(
        config_dir, monkeypatch):
    async def check():
        app = make_app(config_dir, names=("one", "two"), enabled=("one", "two"))
        original_file = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            details = app.query_one("#details-small", Static)
            original_details = content(app, "#details-small")
            update = Mock(wraps=details.update)
            monkeypatch.setattr(details, "update", update)
            app.manager.observed["one"] = ServiceSnapshot(
                "one", True, 1, 2, 100, 200, "")
            app._tick()
            await pilot.press("down")
            assert app.selected == "two"
            edit_service(app, "two", gap_ms=7)
            await settle(app, pilot)
            assert app.manager.config == app.store.validate()
            assert len(app.manager.applied) == 2
            update.assert_not_called()
            assert content(app, "#details-small") == original_details

            await pilot.press("i", "escape")
            update.assert_called_once()
            assert app.focused is app.query_one("#services", DataTable)
            assert panel(app) == "detail-view"
            assert "服务  two" in content(app, "#details-small")
            assert "间隔  7 ms" in content(app, "#details-small")
            await pilot.press("e")
            assert isinstance(app.screen, ServiceEditor)
            app.screen.query_one("#field-gap_ms", Input).value = "9"
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert len(app.screen_stack) == 1
            assert panel(app) == "detail-view"
            assert "间隔  9 ms" in content(app, "#details-small")
            assert app.focused is app.query_one("#services", DataTable)
            assert app.store.path.read_bytes() != original_file
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert not app.store.dirty
            assert app.manager.config == app.store.validate()
            assert len(app.manager.applied) == 3
            saved = app.store.path.read_bytes()

            await pilot.press("l")
            previous_updates = update.call_count
            previous_details = content(app, "#details-small")
            edit_service(app, "two", gap_ms=11)
            app._tick()
            await settle(app, pilot)
            assert update.call_count == previous_updates
            assert content(app, "#details-small") == previous_details
            await pilot.press("i")
            assert update.call_count == previous_updates + 1
            assert "间隔  11 ms" in content(app, "#details-small")
            assert app.manager.config == app.store.validate()
            assert len(app.manager.applied) == 4
            assert app.store.path.read_bytes() == saved and app.store.dirty
            assert not app.manager.servers

    asyncio.run(check())
