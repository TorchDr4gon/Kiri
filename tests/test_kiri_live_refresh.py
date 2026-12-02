"""统计变化的离线界面回归；静态视图、重复行和草稿语义保持稳定。"""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from itertools import count
from unittest.mock import patch

import pytest
from textual.widgets import Input

import kiri_tui
from kiri_core import ServiceSnapshot
from kiri_learning import LearningSnapshot
from kiri_tui import KiriApp
from kiri_view import MainRow, RateSampler
from .helpers import make_store
from .tui import OfflineManager, cell, choose, fill_input, make_app, settle, table, text


@contextmanager
def no_static_rebuild():
    def unexpected(*args, **kwargs):
        pytest.fail("纯统计变化不应重建服务/分组模型、行或静态文本")

    with patch.multiple(
            kiri_tui, state_text=unexpected, selection_text=unexpected,
            main_rows=unexpected, service_views=unexpected, group_views=unexpected):
        yield


@contextmanager
def one_second_samples(app):
    """只注入采样时刻，仍使用实际 RateSampler 计算速率。"""
    app.rates = RateSampler(now=0)
    sample = app.rates.sample
    seconds = count(1)

    def sample_next(snapshots, totals):
        sample(snapshots, totals, now=next(seconds))

    with patch.object(app.rates, "sample", side_effect=sample_next):
        yield


def assert_active_updates(update, app, rows):
    def identity(key):
        value = getattr(key, "value", key)
        return key if value is None else value

    actual = []
    for call in update.call_args_list:
        row = call.args[0] if call.args else call.kwargs["row_key"]
        column = call.args[1] if len(call.args) > 1 else call.kwargs["column_key"]
        actual.append((identity(row), identity(column)))
    expected = {
        (identity(app._row_keys[row]), "active")
        for row in rows
    }
    assert set(actual) == expected
    assert len(actual) == len(expected)


def test_live_bytes_accepted_and_errors_refresh_details_and_rates_without_static_work(
        config_dir):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        source = app.store.path.read_bytes()
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            with one_second_samples(app):
                base = ServiceSnapshot("one", True, 2, 2, 0, 0, "initial-error")
                app.manager.observed["one"] = base
                app._tick()
                await pilot.press("i")
                await pilot.pause()
                assert "累计接入  2" in text(app, "#details-small")
                assert "initial-error" in text(app, "#details-small")
                original_rows = tuple(app._rows)
                row_keys = dict(app._row_keys)
                first = replace(base, bytes_up=1024, bytes_down=2048)
                accepted = replace(first, accepted=7)
                error = replace(accepted, last_error="second-error")
                more = replace(error, accepted=9, bytes_up=3072,
                               bytes_down=5120, last_error="third-error")
                frames = (
                    (first, "1.0 KiB", "2.0 KiB", "1.0 KiB", "2.0 KiB"),
                    (accepted, "1.0 KiB", "2.0 KiB", "0 B", "0 B"),
                    (error, "1.0 KiB", "2.0 KiB", "0 B", "0 B"),
                    (more, "3.0 KiB", "5.0 KiB", "2.0 KiB", "3.0 KiB"),
                    (replace(more, last_error=""),
                     "3.0 KiB", "5.0 KiB", "0 B", "0 B"),
                )
                with no_static_rebuild(), patch.object(
                        table(app), "update_cell", wraps=table(app).update_cell) as update:
                    for snapshot, sent, received, up, down in frames:
                        app.manager.observed["one"] = snapshot
                        app.manager.bytes_up = snapshot.bytes_up
                        app.manager.bytes_down = snapshot.bytes_down
                        app._tick()
                        await pilot.pause()
                        details = text(app, "#details-small")
                        assert f"累计接入  {snapshot.accepted}\n" in details
                        assert f"已转发 ↑ {sent}\n" in details
                        assert f"已转发 ↓ {received}\n" in details
                        assert f"速率 ↑ {up}/s\n" in details
                        assert f"速率 ↓ {down}/s\n" in details
                        assert details.endswith("最近错误\n" + (snapshot.last_error or "无"))
                        assert "连接  2\n" in details
                        summary = text(app, "#summary")
                        summary_lines = summary.splitlines()
                        assert len(summary_lines) == 2
                        assert "运行 1 个入口" in summary_lines[0]
                        assert summary_lines[1].startswith("连接 2 · ")
                        assert f"↑ {up}/s  ↓ {down}/s" in summary
                        assert tuple(app._rows) == original_rows
                        assert app._row_keys == row_keys
                        assert app.selected_row == MainRow("service", "one")
                        assert update.call_count == 0
            assert not app.store.dirty
            assert app.store.path.read_bytes() == source
            assert len(app.manager.applied) == 1
            assert not app.manager.servers

    asyncio.run(check())


def test_active_changes_touch_only_affected_rows_and_running_group_members(config_dir):
    async def check():
        app = make_app(
            config_dir, names=("one", "two", "idle", "solo"),
            groups={"uu": ["one", "idle"], "overlap": ["one", "two", "idle"],
                    "other": ["solo"]},
            enabled=("one", "two"))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app.manager.observed = {
                "one": ServiceSnapshot("one", True, 1, 2, 0, 0, ""),
                "two": ServiceSnapshot("two", True, 2, 2, 0, 0, ""),
                # 残留统计的 running 标记不能把停用成员计入运行分组。
                "idle": ServiceSnapshot("idle", True, 7, 8, 0, 0, ""),
                "solo": ServiceSnapshot("solo", True, 3, 3, 0, 0, ""),
            }
            app._tick()
            await choose(app, pilot, "service", "one", "overlap")
            await pilot.pause()
            uu, overlap = MainRow("group", "uu"), MainRow("group", "overlap")
            assert cell(app, uu, "active") == "1"
            assert cell(app, overlap, "active") == "3"
            assert cell(app, MainRow("group", "other"), "active") == "0"
            assert "运行 1/2" in cell(app, uu, "target").plain
            assert "运行 2/3" in cell(app, overlap, "target").plain
            with no_static_rebuild(), patch.object(
                    table(app), "update_cell", wraps=table(app).update_cell) as update:
                app.manager.observed["one"] = replace(
                    app.manager.observed["one"], active=4)
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (
                    uu, overlap, MainRow("service", "one", "uu"),
                    MainRow("service", "one", "overlap")))
                assert cell(app, uu, "active") == "4"
                assert cell(app, overlap, "active") == "6"
                assert "连接 16 · " in text(app, "#summary")
                update.reset_mock()
                app.manager.observed["idle"] = replace(
                    app.manager.observed["idle"], active=19)
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (
                    MainRow("service", "idle", "uu"),
                    MainRow("service", "idle", "overlap")))
                assert cell(app, uu, "active") == "4"
                assert cell(app, overlap, "active") == "6"
                assert cell(app, MainRow("group", "other"), "active") == "0"
                assert "连接 28 · " in text(app, "#summary")
                assert app.selected_row == MainRow("service", "one", "overlap")
            assert not app.store.dirty
            assert len(app.manager.applied) == 1

    asyncio.run(check())


def test_same_named_group_duplicate_services_and_collapsed_totals_stay_live(config_dir):
    async def check():
        app = make_app(
            config_dir, names=("same", "peer", "unrelated"),
            groups={"same": ["same", "peer"], "other": ["same"],
                    "quiet": ["unrelated"]},
            enabled=("same", "peer"))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app.manager.observed = {
                "same": ServiceSnapshot("same", True, 1, 1, 0, 0, ""),
                "peer": ServiceSnapshot("peer", True, 2, 2, 0, 0, ""),
            }
            app._tick()
            target = await choose(app, pilot, "service", "same", "other")
            await pilot.press("i")
            await pilot.pause()
            groups = (MainRow("group", "same"), MainRow("group", "other"))
            duplicates = (MainRow("service", "same", "same"), target)
            with no_static_rebuild(), patch.object(
                    table(app), "update_cell", wraps=table(app).update_cell) as update:
                app.manager.observed["same"] = replace(
                    app.manager.observed["same"], active=3)
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (*groups, *duplicates))
                assert all(cell(app, row, "active") == "3" for row in duplicates)
                assert cell(app, groups[0], "active") == "5"
                assert cell(app, groups[1], "active") == "3"
                assert "连接 5 · " in text(app, "#summary")
                assert app.selected_row == target
            await choose(app, pilot, "group", "same")
            await pilot.press("left")
            assert duplicates[0] not in app._rows
            await choose(app, pilot, "service", "same", "other")
            await pilot.press("i")
            await pilot.pause()
            collapsed_rows = tuple(app._rows)
            with no_static_rebuild(), patch.object(
                    table(app), "update_cell", wraps=table(app).update_cell) as update:
                app.manager.observed["same"] = replace(
                    app.manager.observed["same"], active=5, accepted=7,
                    last_error="same-service-error")
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (*groups, target))
                assert cell(app, groups[0], "active") == "7"
                assert cell(app, groups[1], "active") == "5"
                assert cell(app, target, "active") == "5"
                assert "连接 7 · " in text(app, "#summary")
                details = text(app, "#details-small")
                assert details.startswith("服务  same\n")
                assert "累计接入  7\n" in details
                assert "same-service-error" in details
                assert tuple(app._rows) == collapsed_rows
                assert app.selected_row == target
            await choose(app, pilot, "group", "same")
            await pilot.press("right")
            await pilot.pause()
            assert all(cell(app, row, "active") == "5" for row in duplicates)
            assert cell(app, groups[0], "active") == "7"
            assert not app.store.dirty
            assert len(app.manager.applied) == 1

    asyncio.run(check())


def test_stats_add_remove_reset_details_and_keep_history_out_of_rows(config_dir):
    async def check():
        app = make_app(config_dir, names=("one", "two"),
                       groups={"uu": ["one", "two"]}, enabled=("one",))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app._tick()
            one = await choose(app, pilot, "service", "one", "uu")
            two, group = MainRow("service", "two", "uu"), MainRow("group", "uu")
            await pilot.press("i")
            await pilot.pause()
            original_rows, row_keys = tuple(app._rows), dict(app._row_keys)
            with no_static_rebuild(), patch.object(
                    table(app), "update_cell", wraps=table(app).update_cell) as update:
                app.manager.observed = {
                    "one": ServiceSnapshot("one", True, 2, 3, 1024, 2048, "new-error"),
                    "two": ServiceSnapshot("two", False, 11, 12, 0, 0, ""),
                    "history": ServiceSnapshot("history", False, 5, 9, 0, 0, ""),
                }
                app.manager.bytes_up, app.manager.bytes_down = 1024, 2048
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (one, two, group))
                assert "连接 18 · " in text(app, "#summary")
                assert cell(app, group, "active") == "2"
                assert "累计接入  3\n" in text(app, "#details-small")
                assert "已转发 ↑ 1.0 KiB\n" in text(app, "#details-small")
                assert "new-error" in text(app, "#details-small")
                update.reset_mock()
                del app.manager.observed["one"]
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (one, group))
                assert cell(app, one, "active") == "0"
                assert cell(app, group, "active") == "0"
                assert "连接 16 · " in text(app, "#summary")
                details = text(app, "#details-small")
                assert "累计接入  0\n" in details
                assert "已转发 ↑ 0 B\n" in details
                assert "已转发 ↓ 0 B\n" in details
                assert "速率 ↑ 0 B/s\n" in details
                assert details.endswith("最近错误\n无")
                update.reset_mock()
                app.manager.observed["history"] = replace(
                    app.manager.observed["history"], active=8)
                app._tick()
                await pilot.pause()
                assert update.call_count == 0
                assert "连接 19 · " in text(app, "#summary")
                app.manager.observed.clear()
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (two,))
                assert cell(app, two, "active") == "0"
                assert "连接 0 · " in text(app, "#summary")
                assert tuple(app._rows) == original_rows
                assert app._row_keys == row_keys
                assert all(row.name != "history" for row in app._rows)
                assert app.selected_row == one
            assert not app.store.dirty
            assert len(app.manager.applied) == 1

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_live_cache_still_refreshes_edits_reload_and_resize_with_full_selection(
        config_dir, size):
    async def check():
        app = make_app(
            config_dir, names=("same", "peer"),
            groups={"same": ["same", "peer"], "other": ["same"]},
            enabled=("same", "peer"))
        source = app.store.path.read_bytes()
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            app.manager.observed = {
                "same": ServiceSnapshot("same", True, 4, 5, 2048, 4096, ""),
                "peer": ServiceSnapshot("peer", True, 2, 2, 0, 0, ""),
            }
            app._tick()
            target = await choose(app, pilot, "service", "same", "other")
            await pilot.pause()
            await pilot.press("e", "tab", "tab")
            await fill_input(
                pilot, app.screen.query_one("#field-target_host", Input),
                "127.0.0.2")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert app.store.path.read_bytes() != source
            assert app.store.path.read_text(encoding="utf-8") == app.store.text
            assert app.manager.config == app.store.validate()
            assert len(app.manager.applied) == 2
            assert app.selected_row == target
            duplicates = (MainRow("service", "same", "same"), target)
            for row in duplicates:
                assert cell(app, row, "target").plain == "127.0.0.2:443"
                assert cell(app, row, "state") == "运行"
                assert cell(app, row, "active") == "4"
            running = app.manager.config
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert not app.store.dirty
            assert app.selected_row == target
            assert app.manager.config is running
            assert len(app.manager.applied) == 2
            assert all(cell(app, row, "state") == "运行" for row in duplicates)
            external = app.store.path.read_text(encoding="utf-8").replace(
                "target_port = 443", "target_port = 9443", 1)
            app.store.path.write_text(external, encoding="utf-8")
            await pilot.press("r")
            await settle(app, pilot)
            assert app.store.data["same"]["target_port"] == 9443
            assert not app.store.dirty
            assert app.selected_row == target
            assert app.manager.config == app.store.validate()
            assert len(app.manager.applied) == 3
            assert "待更新" not in text(app, "#summary")
            for row in duplicates:
                assert cell(app, row, "target").plain == "127.0.0.2:9443"
                assert cell(app, row, "state") == "运行"
            resized = (120, 36) if size == (80, 24) else (80, 24)
            await pilot.resize_terminal(*resized)
            await pilot.pause()
            assert app.selected_row == target
            assert table(app).row_count == len(app._rows)
            assert table(app).max_scroll_x == 0
            for row in app._rows:
                for _, key in app.COLUMNS:
                    value = cell(app, row, key)
                    assert getattr(value, "plain", str(value))
            assert all(cell(app, row, "active") == "4" for row in duplicates)
            assert cell(app, MainRow("group", "same"), "active") == "6"
            assert cell(app, MainRow("group", "other"), "active") == "4"
            before = app.manager.observed["same"]
            app.manager.observed = {
                name: replace(snapshot) for name, snapshot in app.manager.observed.items()
            }
            assert app.manager.observed["same"] is not before
            with no_static_rebuild(), patch.object(
                    table(app), "update_cell", wraps=table(app).update_cell) as update:
                app._tick()
                await pilot.pause()
                assert update.call_count == 0
                assert app.selected_row == target
            assert app.store.path.read_text(encoding="utf-8") == external
            assert len(app.manager.applied) == 3
            assert not app.manager.servers

    asyncio.run(check())


def test_equal_new_snapshot_objects_hit_cache_and_live_rates_drop_to_zero(config_dir):
    async def check():
        app = make_app(config_dir, names=("one",), enabled=("one",))
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert app.manager.running
            with one_second_samples(app):
                before = ServiceSnapshot("one", True, 2, 5, 2048, 4096, "same-error")
                app.manager.observed["one"] = before
                app.manager.bytes_up, app.manager.bytes_down = 2048, 4096
                app._tick()
                await pilot.press("i")
                await pilot.pause()
                assert "速率 ↑ 2.0 KiB/s\n" in text(app, "#details-small")
                clone = replace(before)
                assert clone is not before
                assert clone == before
                app.manager.observed = {"one": clone}
                with no_static_rebuild(), patch.object(
                        table(app), "update_cell", wraps=table(app).update_cell) as update:
                    app._tick()
                    await pilot.pause()
                    details = text(app, "#details-small")
                    assert "累计接入  5\n" in details
                    assert "same-error" in details
                    assert "速率 ↑ 0 B/s\n" in details
                    assert "速率 ↓ 0 B/s\n" in details
                    assert "↑ 0 B/s  ↓ 0 B/s" in text(app, "#summary")
                    app.refresh_view(snapshots={"one": replace(clone)})
                    await pilot.pause()
                    assert update.call_count == 0
                    assert app.selected_row == MainRow("service", "one")
            assert not app.store.dirty
            assert len(app.manager.applied) == 1

    asyncio.run(check())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_learning_candidate_changes_refresh_group_counts_without_creating_routes(
        config_dir, monkeypatch, size):
    async def check():
        store = make_store(config_dir, filename="learning-counts.toml", source=(
            'enable = ["first", "second"]\n'
            '[groups.first]\nlisten_port = 18443\nlearn = true\n'
            '[groups.second]\nlisten_port = 19443\nlearn = true\n'))
        source = store.path.read_bytes()
        manager = OfflineManager()
        records = []
        monkeypatch.setattr(
            manager, "learning_snapshot",
            lambda service=None: tuple(
                record for record in records
                if service is None or record.service == service))
        app = KiriApp(store.path, manager)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            assert manager.running
            first, second = MainRow("group", "first"), MainRow("group", "second")
            original_rows = tuple(app._rows)
            row_keys = dict(app._row_keys)
            assert original_rows == (first, second)
            base = LearningSnapshot(
                "first", "candidate.example", 443, "192.0.2.1",
                "等待验证", 1, "首响应停滞，等待严格验证", False, None, 0)
            for status, expected, label in (
                    ("等待验证", (1, 0, 0), "待验证 1"),
                    ("验证中", (1, 0, 0), "待验证 1"),
                    ("TCP失败", (0, 0, 1), "失败 1"),
                    ("冷却中", (0, 0, 1), "失败 1"),
                    ("观察中", (0, 1, 0), "观察 1")):
                records[:] = [replace(base, status=status)]
                app._tick()
                await pilot.pause()
                pending, observing, failed = expected
                assert cell(app, first, "target").plain == f"学习 开 · {label}"
                assert "待" not in cell(app, second, "target").plain
                summary = text(app, "#summary")
                for label, count in (
                        ("待验证", pending), ("观察", observing), ("失败", failed)):
                    if count:
                        assert f"{label} {count}" in summary
                    else:
                        assert label not in summary
                assert "临时服务" not in summary
                assert tuple(app._rows) == original_rows
                assert app._row_keys == row_keys
                assert app.selected_row == first
                assert app._groups["first"].learned == ()
                assert app._groups["first"].running == 0

            records.append(replace(
                base, service="second", host="unreachable.example", status="TCP失败"))
            app._tick()
            await pilot.pause()
            assert cell(app, first, "target").plain == "学习 开 · 观察 1"
            assert cell(app, second, "target").plain == "学习 开 · 失败 1"
            assert "观察 1 · 失败 1" in text(app, "#summary")
            assert "待验证" not in text(app, "#summary")
            with no_static_rebuild(), patch.object(
                    table(app), "update_cell", wraps=table(app).update_cell) as update:
                manager.observed["first"] = ServiceSnapshot(
                    "first", True, 3, 4, 100, 200, "")
                app._tick()
                await pilot.pause()
                assert_active_updates(update, app, (first,))
                assert cell(app, first, "active") == "3"
                assert cell(app, first, "target").plain == "学习 开 · 观察 1"
                assert cell(app, second, "target").plain == "学习 开 · 失败 1"
                assert "观察 1 · 失败 1" in text(app, "#summary")
                assert "待验证" not in text(app, "#summary")
            records.clear()
            app._tick()
            await pilot.pause()
            assert all("待" not in cell(app, row, "target").plain for row in original_rows)
            assert "待验证" not in text(app, "#summary")
            assert tuple(app._rows) == original_rows
            assert not app.store.dirty
            assert app.store.path.read_bytes() == source
            assert len(manager.applied) == 1
            assert not manager.servers

    asyncio.run(check())
