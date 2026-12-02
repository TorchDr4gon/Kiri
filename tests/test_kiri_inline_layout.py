"""规则分栏收窄及纵向滚动时，主表所有列仍保持可见。"""

import asyncio

import pytest
from textual.widgets import Input

from kiri_tui import KiriApp

from .helpers import make_store
from .test_kiri_layout import assert_columns_fit
from .tui import OfflineManager, table, visible_text


@pytest.mark.parametrize("service_count", [1, 40])
def test_routes_inline_layout_keeps_main_columns_visible(config_dir, service_count):
    source = (
        'enable = ["uu"]\n[groups.uu]\nlisten_port = 18443\nlearn = true\n'
        + "".join(
            '[[groups.uu.services]]\n'
            f'match_host = "service{index}.example.test"\n'
            'target_host = "192.0.2.1"\ntarget_port = 443\n'
            for index in range(service_count))
    )
    store = make_store(config_dir, source=source)
    app = KiriApp(store.path, OfflineManager())

    async def check():
        async with app.run_test(size=(120, 36)) as pilot:
            app._refresh_timer.stop()
            snapshot = app.store.snapshot
            disk = app.store.path.read_bytes()
            await pilot.press("o")
            for size in ((120, 36), (80, 24), (112, 30), (160, 40), (120, 36)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                assert app.editing_routes and len(app.screen_stack) == 1
                services = table(app)
                form = app.query_one("#routes-form")
                assert_columns_fit(services)
                assert "连接" in visible_text(app, services)
                if size[0] < 112:
                    assert services.region.bottom <= form.region.y
                else:
                    assert services.region.right <= form.region.x
            await pilot.press("a")
            await pilot.pause()
            assert app.focused is app.query_one("#route-match_host", Input)
            assert_columns_fit(table(app))
            assert "连接" in visible_text(app, table(app))
            await pilot.press("escape", "escape")
            assert not app.editing_routes and app.focused is table(app)
            assert_columns_fit(table(app))
            assert app.store.snapshot is snapshot
            assert app.store.path.read_bytes() == disk
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())
