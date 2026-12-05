"""日志阅读、筛选、导出及草稿/运行状态的离线键盘回归。"""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
import stat
import tempfile
from unittest.mock import patch

import pytest
from textual.widgets import RichLog

from kiri_config import Config
from kiri_forms import ServiceEditor
from kiri_widgets import KeyboardChoice
from .tui import (
    cancel_form, log_text, make_app, panel_metadata, settle, table, text,
    visible_text,
)


def test_error_filter_combines_with_group_scope_without_editing_config(config_dir):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1", "service2"]})
        source = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "normal-member", "service1")
            app.manager.log("ERROR", "first-error", "service1")
            app.manager.log("ERROR", "second-error", "service2")
            app.manager.log("ERROR", "outside-error", "service3")
            app._refresh_logs()
            await pilot.press("w", "f")
            lines = await log_text(app, pilot)
            assert "first-error" in lines and "second-error" in lines
            assert "outside-error" not in lines and "normal-member" not in lines
            assert "仅错误" in panel_metadata(app)
            await pilot.press("w")
            assert "normal-member" in await log_text(app, pilot)
            assert app.filter_selected and not app.errors_only
            assert not app.store.dirty
            assert app.store.path.read_bytes() == source
            assert len(app.manager.applied) == 0
            assert not app.manager.running

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_compact_logs_keep_failures_and_reveal_routing_details_on_v(config_dir, size):
    async def check():
        app = make_app(config_dir, names=("one",))
        disk = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            route = "[conn 17] TLS SNI 未命中规则；SNI=other.example.test"
            raw = "[conn 17] TimeoutError(60) 阶段=转发 方向=读取上游"
            app.manager.log("INFO", route, "one", detail=True)
            app.manager.log("ERROR", raw, "one",
                            summary="other.example.test:443 · 读取上游：超时")
            await pilot.press("1")
            compact = await log_text(app, pilot)
            assert "读取上游：超时" in compact
            assert "TimeoutError" not in compact and "SNI=" not in compact
            assert "f 全部服务" in panel_metadata(app)
            assert "w 全部级别" in panel_metadata(app)
            for hint in ("End 最新", "Space 暂停", "Ctrl+E 导出", "Esc 回主列表"):
                assert hint in visible_text(app, "#key-help")
            await pilot.press("v")
            original = await log_text(app, pilot)
            assert route in original.replace("\n", "")
            assert raw in original.replace("\n", "")
            await pilot.press("v")
            assert await log_text(app, pilot) == compact
            assert app.store.path.read_bytes() == disk and not app.store.dirty
            assert not app.manager.running and not app.manager.applied

    asyncio.run(check())


def test_pause_retains_a_filterable_snapshot_across_buffer_rollover(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "paused-info", "service1")
            app.manager.log("ERROR", "paused-error", "service1")
            await pilot.press("l", "z")
            assert "已暂停" in panel_metadata(app)
            before = await log_text(app, pilot)
            for number in range(1002):
                app.manager.log("ERROR", f"live-{number:04}", "service1")
            app._tick()
            assert await log_text(app, pilot) == before
            await pilot.press("w")
            lines = await log_text(app, pilot)
            assert "paused-error" in lines and "paused-info" not in lines
            assert "live-" not in lines
            await pilot.press("z")
            lines = await log_text(app, pilot)
            assert "paused-" not in lines
            assert "live-0002" in lines and "live-1001" in lines
            assert len(app.query_one("#logs", RichLog).lines) == 1000
            assert "实时" in panel_metadata(app)
            assert app._paused_logs is None

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_new_logs_preserve_history_scroll_until_end_is_pressed(config_dir, size):
    async def check():
        app = make_app(config_dir)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            for number in range(60):
                app.manager.log("INFO", f"history-{number:03}", "service1")
            app._refresh_logs()
            await pilot.press("l", "home")
            await pilot.wait_for_scheduled_animations()
            log = app.query_one("#logs", RichLog)
            assert log.scroll_y == 0
            assert log.max_scroll_y > 0
            assert "历史 · End 最新" in panel_metadata(app)
            for number in range(3):
                app.manager.log("INFO", f"new-{number}", "service1")
                app._refresh_logs()
                await pilot.pause()
                assert log.scroll_y == 0
            await pilot.press("end")
            await pilot.wait_for_scheduled_animations()
            assert log.is_vertical_scroll_end
            assert "实时" in panel_metadata(app)
            app.manager.log("INFO", "follow-again", "service1")
            app._refresh_logs()
            await pilot.pause()
            assert log.is_vertical_scroll_end
            assert "滚动" in text(app, "#key-help")
            assert "Ctrl+E 导出" in text(app, "#key-help")
            await pilot.press("escape")
            assert app.focused is table(app)
            assert "Space 启停" in text(app, "#key-help")

    asyncio.run(check())


def test_export_uses_paused_scope_and_level_without_saving_or_applying(config_dir):
    async def check():
        app = make_app(config_dir, groups={"uu": ["service1", "service2"]})
        source = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("INFO", "omit-info", "service1")
            app.manager.log("ERROR", "导出一", "service1")
            app.manager.log("ERROR", "export-two", "service2")
            app.manager.log("ERROR", "omit-outside", "service3")
            await pilot.press("f", "w", "z")
            app.manager.log("ERROR", "omit-after-pause", "service1")
            await pilot.press("ctrl+e")
            await settle(app, pilot)
            exports = tuple((config_dir / "logs").glob("*.log"))
            assert len(exports) == 1
            content = exports[0].read_text(encoding="utf-8")
            assert len(content.splitlines()) == 2
            assert "[service1] 导出一" in content
            assert "[service2] export-two" in content
            assert "omit-" not in content and "LogEvent(" not in content
            assert stat.S_IMODE(exports[0].stat().st_mode) == 0o600
            assert "已导出 2 条日志" in text(app, "#notice")
            assert not app.error and not app._exporting
            await pilot.press("ctrl+e")
            await settle(app, pilot)
            assert len(tuple((config_dir / "logs").glob("*.log"))) == 2
            assert exports[0].read_text(encoding="utf-8") == content
            assert app.store.path.read_bytes() == source
            assert not app.store.dirty and len(app.manager.applied) == 0
            assert not app.manager.running

    asyncio.run(check())


def test_empty_export_and_write_failure_leave_config_status_intact(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            initial_status = text(app, "#save-state")
            await pilot.press("ctrl+e")
            await settle(app, pilot)
            assert "没有可导出" in text(app, "#notice")
            assert not (config_dir / "logs").exists()
            app.manager.log("ERROR", "export-me", "service1")
            with patch.object(app, "_write_log_export",
                              side_effect=PermissionError("read-only destination")):
                await pilot.press("ctrl+e")
                await settle(app, pilot)
            assert "日志导出失败" in text(app, "#notice")
            assert "read-only destination" in text(app, "#notice")
            assert text(app, "#save-state") == initial_status
            assert not app.error and not app._exporting
            assert not app.store.dirty
            assert not app.manager.running
            assert len(app.manager.applied) == 0
            await pilot.press("ctrl+e")
            await settle(app, pilot)
            assert "已导出" in text(app, "#notice")
            assert len(tuple((config_dir / "logs").glob("*.log"))) == 1

    asyncio.run(check())


def test_log_shortcuts_do_not_change_fields_or_export_from_forms(config_dir):
    async def check():
        app = make_app(config_dir)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("ERROR", "retained-error", "service1")
            await pilot.press("a", "w", "z", "ctrl+e")
            assert isinstance(app.screen, ServiceEditor)
            assert app.screen.query_one("#field-name").value == "wz"
            assert not app.errors_only and app._paused_logs is None
            assert not (config_dir / "logs").exists()
            await cancel_form(app, pilot)
            await pilot.press("g", "w", "z", "ctrl+e")
            assert app.query_one("#group-name").value == "wz"
            assert app.editing_group and len(app.screen_stack) == 1
            assert not app.errors_only and app._paused_logs is None
            assert not (config_dir / "logs").exists()
            await cancel_form(app, pilot)
            assert not app.store.dirty

    asyncio.run(check())


def test_failed_export_removes_its_partial_file_and_preserves_older_logs(config_dir):
    async def check():
        app = make_app(config_dir)
        directory = config_dir / "logs"
        directory.mkdir()
        existing = directory / "previous.log"
        existing.write_text("preserve previous export\n", encoding="utf-8")
        factory = tempfile.NamedTemporaryFile

        @contextmanager
        def failing_file(**kwargs):
            with factory(**kwargs) as stream:
                write = stream.write

                def partial_write(content):
                    write(content[:5])
                    raise OSError("disk full")

                with patch.object(stream, "write", side_effect=partial_write):
                    yield stream

        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            app.manager.log("ERROR", "export-content", "service1")
            with patch("kiri_tui.tempfile.NamedTemporaryFile", failing_file):
                await pilot.press("ctrl+e")
                await settle(app, pilot)
            assert "日志导出失败" in text(app, "#notice")
            assert "disk full" in text(app, "#notice")
            assert tuple(directory.iterdir()) == (existing,)
            assert existing.read_text(encoding="utf-8") == "preserve previous export\n"
            assert not app.error and not app._exporting

    asyncio.run(check())


def test_details_distinguish_draft_and_running_endpoints_and_invalidate_cache(config_dir):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        source = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            actual = app.manager.config.services[0]
            desired = dict(app.store.data["one"])
            desired.update(listen_port=9443, target_host="draft.example")
            with patch.object(
                    app.manager, "apply",
                    side_effect=OSError("offline autoapply failure")):
                app.store.set_service("one", "one", desired, True)
                app.refresh_view()
                await settle(app, pilot)
            assert app.error
            assert app.manager.config.services == (actual,)
            await pilot.press("i")
            details = text(app, "#details-small")
            assert f"实际入口  127.0.0.1:{actual.listen_port}" in details
            assert "草稿入口  127.0.0.1:9443" in details
            assert "草稿上游  draft.example:443" in details
            changed = replace(actual, listen_port=8543, target_host="::1")
            app.manager.config = Config((changed,))
            app.refresh_view()
            details = text(app, "#details-small")
            assert "实际入口  127.0.0.1:8543" in details
            assert "实际上游  [::1]:443" in details
            assert "草稿上游  draft.example:443" in details
            assert app.store.dirty
            assert app.store.path.read_bytes() == source

    asyncio.run(check())


@pytest.mark.parametrize("start", [False, True])
def test_disabled_services_show_that_no_listener_is_running(config_dir, start):
    async def check():
        app = make_app(config_dir, names=("one",))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            assert not app.manager.running
            assert len(app.manager.applied) == 0
            if start:
                await pilot.press("f5")
                await settle(app, pilot)
            assert app.manager.running is start
            assert app.query_one("#runtime-switch", KeyboardChoice).value == (
                "on" if start else "off")
            assert len(app.manager.applied) == int(start)
            assert app.manager.config.services == ()
            assert not app.manager.servers
            await pilot.press("i")
            assert "实际入口  未监听" in text(app, "#details-small")
            assert "实际上游  —" in text(app, "#details-small")

    asyncio.run(check())
