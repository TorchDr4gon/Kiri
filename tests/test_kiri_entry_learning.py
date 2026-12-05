"""用途入口的学习保存、端口身份与空状态；使用离线管理器。"""

import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest

from kiri_config import RouteConfig
from kiri_core import ServiceSnapshot
from kiri_forms import ChoiceDialog
from kiri_learning import LearningSnapshot
from kiri_tui import KiriApp

from .helpers import make_store
from .tui import OfflineManager, choose, settle, text


SOURCE = '''enable = ["uu", "work"]
[groups.uu] # UU Remote
listen_port = 18443
learn = true
services = []

[groups.work] # Work
listen_port = 19443
learn = true
services = []
'''


def learned(owner, peer, *, host="shared.example.test", enabled=True):
    rule = RouteConfig(f"{host}:443", host, peer, 443, mode="tls")
    return LearningSnapshot(
        owner, host, 443, peer, "已启用" if enabled else "已停用",
        0, "认证 TLS 对照验证通过", enabled, rule, time.monotonic())


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("open_connection", "start_server", "create_subprocess_exec"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("入口学习测试不得监听、联网或运行外部命令")))


def test_multiple_entries_adopt_distinct_peers_as_one_undoable_change(config_dir):
    store = make_store(config_dir, source=SOURCE)
    original = store.text
    incoming = {
        "uu": (learned("uu", "192.0.2.10").rule,),
        "work": (learned("work", "192.0.2.20").rule,),
    }
    assert store.adopt_learning(incoming) == 2
    assert store.listener_groups["uu"].services[0].target_host == "192.0.2.10"
    assert store.listener_groups["work"].services[0].target_host == "192.0.2.20"
    assert "# UU Remote" in store.text and "# Work" in store.text
    current = store.snapshot
    assert store.adopt_learning(incoming) == 0 and store.snapshot is current
    assert store.undo() and store.text == original
    assert not store.undo()
    assert store.path.read_text() == original


def test_invalid_second_entry_keeps_entire_batch_and_undo_history_unchanged(config_dir):
    store = make_store(config_dir, source=SOURCE)
    original = store.snapshot
    with pytest.raises(ValueError):
        store.adopt_learning({
            "uu": (learned("uu", "192.0.2.10").rule,),
            "work": (replace(learned("work", "192.0.2.20").rule, target_port=0),),
        })
    assert store.snapshot is original
    assert not store.undo() and not store.dirty


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("fail_save", [False, True])
def test_ctrl_s_persists_verified_enabled_rules_in_their_own_entries(
        config_dir, monkeypatch, size, fail_save):
    async def check():
        store = make_store(config_dir, source=SOURCE)
        manager = OfflineManager()
        records = (
            learned("uu", "192.0.2.10"), learned("work", "192.0.2.20"),
            learned("uu", "192.0.2.30", host="disabled.example.test", enabled=False),
            LearningSnapshot("uu", "unverified.example.test", 443, "192.0.2.40",
                             "观察中", 1, "证据不足", False, None, time.monotonic()),
        )
        monkeypatch.setattr(manager, "learning_snapshot",
                            lambda owner=None: tuple(
                                row for row in records if owner is None or row.service == owner))
        app = KiriApp(store.path, manager)
        async with app.run_test(size=size) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            initial_disk = store.path.read_bytes()
            initial_draft = app.store.snapshot
            assert "临时规则 2" in text(app, "#save-state")
            await pilot.press("p")
            preview = text(app, "#draft-diff")
            for token in ("uu", "work", "192.0.2.10", "192.0.2.20"):
                assert token in preview
            assert "disabled.example.test" not in preview
            assert "unverified.example.test" not in preview
            assert app.store.snapshot is initial_draft
            if fail_save:
                with patch.object(app.store, "save", side_effect=PermissionError("不能写入")):
                    await pilot.press("ctrl+s")
                    await settle(app, pilot)
                assert app.store.dirty and store.path.read_bytes() == initial_disk
                assert "不能写入" in text(app, "#notice")
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            saved = make_store(config_dir, source=app.store.path.read_text(),
                               filename="saved-copy.toml")
            for owner, peer in (("uu", "192.0.2.10"), ("work", "192.0.2.20")):
                rule, = saved.listener_groups[owner].services
                assert rule.match_host == "shared.example.test" and rule.target_host == peer
                assert "name" not in saved.data["groups"][owner]["services"][0]
            assert not app.store.dirty and manager.running
            assert len(manager.applied) == 2 and not manager.servers
            assert "临时规则" not in text(app, "#save-state")
            before = app.store.snapshot
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert app.store.snapshot == before and len(manager.applied) == 2

    asyncio.run(check())


@pytest.mark.parametrize("change", ["port", "disabled", "learning-off", "renamed"])
def test_changed_entry_identity_never_adopts_old_learning(config_dir, monkeypatch, change):
    async def check():
        store = make_store(config_dir, source=SOURCE)
        manager = OfflineManager()
        record = learned("uu", "192.0.2.10")
        monkeypatch.setattr(manager, "learning_snapshot",
                            lambda owner=None: (record,) if owner in (None, "uu") else ())
        app = KiriApp(store.path, manager)
        async with app.run_test() as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            if change == "disabled":
                app.store.toggle_group("uu")
            else:
                app.store.set_listener_group(
                    "uu", "renamed" if change == "renamed" else "uu",
                    20443 if change == "port" else 18443,
                    learn=change != "learning-off", enabled=True)
            before = app.store.snapshot
            assert app._collect_learning() == 0
            assert app.store.snapshot is before
            if change == "port":
                app.refresh_view()
                assert not app._groups["uu"].learned
                assert "端口已修改" in app._learning_context("uu", require_running=True)[2]
            assert manager.running

    asyncio.run(check())


@pytest.mark.parametrize("accepted", [0, 7])
def test_learning_empty_state_explains_the_selected_proxy_port(
        config_dir, monkeypatch, accepted):
    async def check():
        store = make_store(config_dir, source=SOURCE)
        manager = OfflineManager()
        manager.observed["uu"] = ServiceSnapshot("uu", True, 0, accepted, 0, 0, "")
        app = KiriApp(store.path, manager)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("f5")
            await settle(app, pilot)
            await choose(app, pilot, "group", "uu")
            await pilot.press("2")
            detail = text(app, "#learning-detail")
            assert ("等待代理请求" if not accepted else "已接入 7 条代理连接") in detail
            assert "18443" in str(app.query_one("#learning-table").border_subtitle)
            await pilot.press("escape")
            await choose(app, pilot, "group", "work")
            await pilot.press("2")
            assert "19443" in text(app, "#learning-detail")
            assert "18443" not in text(app, "#learning-detail")

    asyncio.run(check())


def test_empty_console_adds_a_proxy_entry_and_exit_can_save_learning(config_dir, monkeypatch):
    async def check():
        store = make_store(config_dir, source="enable = []\n")
        manager = OfflineManager()
        record = learned("uu", "192.0.2.10")
        monkeypatch.setattr(manager, "learning_snapshot",
                            lambda owner=None: (record,) if owner in (None, "uu") else ())
        app = KiriApp(store.path, manager)
        async with app.run_test(size=(80, 24)) as pilot:
            app._refresh_timer.stop()
            await pilot.press("a")
            assert app.editing_group and len(app.screen_stack) == 1
            await pilot.press(*"uu", "tab", *"18443", "tab", "tab", "y", "enter")
            await settle(app, pilot)
            assert not app.editing_group and not app.store.dirty
            assert app.store.listener_groups["uu"].learn
            await pilot.press("f5")
            await settle(app, pilot)
            assert not app.store.dirty and app._learning_to_save()
            await pilot.press("q")
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("s")
            await pilot.pause()
            await app.workers.wait_for_complete()
        saved = make_store(config_dir, source=app.store.path.read_text(),
                           filename="exit-copy.toml")
        assert saved.listener_groups["uu"].services[0].target_host == "192.0.2.10"

    asyncio.run(check())
