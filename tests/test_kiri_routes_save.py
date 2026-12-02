"""内嵌规则列表向主 App 保存；使用离线 manager，不创建监听。"""

import asyncio
from unittest.mock import patch

import pytest
from textual.widgets import Input, OptionList

from kiri_forms import RoutesEditor
from kiri_tui import KiriApp
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .tui import OfflineManager, fill_input, settle


GROUP = '''enable = ["proxy"]
[groups.proxy]
listen_port = 18443
learn = false
[[groups.proxy.services]]
match_host = "api.example"
target_host = "192.0.2.1" # upstream
enabled = false
'''
ROOT = '''enable = ["proxy"]
[proxy]
listen_port = 18443
protocol = "socks5"
[[proxy.routes]]
name = "api"
match_host = "api.example"
target_host = "192.0.2.1" # upstream
target_port = 443
enabled = false
'''


async def open_routes(app, pilot, running):
    assert not app.manager.running and not app.manager.applied
    if running:
        await pilot.press("f5")
        await settle(app, pilot)
        assert app.manager.running and len(app.manager.applied) == 1
    await pilot.press("o")
    editor = app.query_one(RoutesEditor)
    assert app.editing_routes and not editor.editing_route
    assert app.focused is editor.query_one("#routes-list", OptionList)
    return editor


@pytest.mark.parametrize("running", [False, True], ids=["stopped", "running"])
@pytest.mark.parametrize("source", [GROUP, ROOT], ids=["group", "root"])
def test_list_ctrl_s_saves_file_and_preserves_editor_and_runtime(config_dir, source, running):
    async def check():
        store = make_store(config_dir, source=source)
        app = KiriApp(store.path, OfflineManager())
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            editor = await open_routes(app, pilot, running)
            options = editor.query_one("#routes-list", OptionList)
            screen = app.screen
            await pilot.press("space")
            await settle(app, pilot)
            assert app.store.dirty and store.path.read_text(encoding="utf-8") == source
            expected = app.store.text
            applied = tuple(app.manager.applied)
            actual = app.manager.config
            stopped = app.manager.stopped
            selected = options.highlighted
            with patch.object(app.store, "save", wraps=app.store.save) as save:
                await pilot.press("ctrl+s")
                await settle(app, pilot)
                save.assert_called_once()
            assert not app.store.dirty
            assert store.path.read_text(encoding="utf-8") == expected
            assert "# upstream" in expected
            assert app.editing_routes and not editor.editing_route
            assert app.query_one(RoutesEditor) is editor
            assert app.focused is options and options.highlighted == selected
            assert app.screen is screen and len(app.screen_stack) == 1 and app.is_running
            assert app.manager.running is running and app._runtime_target is running
            assert app.query_one("#runtime-switch", KeyboardChoice).value == (
                "on" if running else "off")
            assert app.manager.config is actual and tuple(app.manager.applied) == applied
            assert app.manager.stopped == stopped
            assert not app.error and not app.busy
            assert not app.manager.servers and not app.manager.tasks

    asyncio.run(check())


@pytest.mark.parametrize("running", [False, True], ids=["stopped", "running"])
@pytest.mark.parametrize("advance", ["enter", "tab"])
def test_form_ctrl_s_updates_and_saves_without_changing_running_switch(
        config_dir, running, advance):
    async def check():
        store = make_store(config_dir, source=GROUP)
        app = KiriApp(store.path, OfflineManager())
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            editor = await open_routes(app, pilot, running)
            await pilot.press("enter", advance)
            host = editor.query_one("#route-target_host", Input)
            assert editor.editing_route and app.focused is host
            await fill_input(pilot, host, "192.0.2.99")
            with patch.object(app.store, "save", wraps=app.store.save) as save:
                await pilot.press("ctrl+s")
                await settle(app, pilot)
                save.assert_called_once()
            assert app.editing_routes and not editor.editing_route
            assert app.focused is editor.query_one("#routes-list", OptionList)
            assert not app.store.dirty
            assert store.path.read_text(encoding="utf-8") == app.store.text
            assert "# upstream" in app.store.text
            assert app.store.text != GROUP
            route, = app.store.listener_groups["proxy"].services
            assert route.target_host == "192.0.2.99" and not route.enabled
            assert app.manager.running is running and app._runtime_target is running
            if running:
                assert app.manager.config.services[0].routes[0].target_host == "192.0.2.99"
            else:
                assert not app.manager.applied and not app.manager.config.services
            assert app.manager.stopped == 0
            assert not app.manager.servers and not app.manager.tasks

    asyncio.run(check())


@pytest.mark.parametrize("running", [False, True], ids=["stopped", "running"])
def test_list_save_conflict_keeps_draft_focus_and_running_switch(config_dir, running):
    async def check():
        store = make_store(config_dir, source=GROUP)
        app = KiriApp(store.path, OfflineManager())
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            editor = await open_routes(app, pilot, running)
            await pilot.press("space")
            await settle(app, pilot)
            expected = app.store.text
            applied = tuple(app.manager.applied)
            external = GROUP + "# external edit\n"
            store.path.write_text(external, encoding="utf-8")
            with patch.object(app.store, "save", wraps=app.store.save) as save:
                await pilot.press("ctrl+s")
                await settle(app, pilot)
                save.assert_called_once()
            assert "外部修改" in app.error
            assert app.store.dirty and app.store.text == expected
            assert store.path.read_text(encoding="utf-8") == external
            assert app.editing_routes and not editor.editing_route and not app.busy
            assert app.focused is editor.query_one("#routes-list", OptionList)
            assert app.manager.running is running and app._runtime_target is running
            assert tuple(app.manager.applied) == applied and app.manager.stopped == 0
            assert app.is_running and len(app.screen_stack) == 1
            assert not app.manager.servers and not app.manager.tasks

    asyncio.run(check())
