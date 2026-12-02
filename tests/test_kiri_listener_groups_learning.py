"""分组独立入口的学习闭环；真实回环 SOCKS/TLS 首段，验证器固定返回。

合成 ClientHello 仅用来验证转发证据与分块，并不代表 TLS 认证成功；
主动 TLS 对照本身由独立验证器测试覆盖。本模块不解析真实用户配置。
"""

import asyncio
import tomllib
from contextlib import AsyncExitStack, asynccontextmanager
from unittest.mock import AsyncMock

import pytest

import kiri_core as core
from kiri_config import ConfigStore, GroupConfig, RouteConfig
from kiri_learning import LearningEngine
from kiri_learning_probe import VerificationResult

from .helpers import build_client_hello, make_store
from .network import free_port
from .socks import LOOPBACK, WAIT, LocalConnector, eventually, tunnel, upstream


HOST = "listener-learning.kiri.test"
HELLO = build_client_hello(HOST)


def empty_groups(ports, *, enabled=None):
    selected = ports if enabled is None else enabled
    names = ", ".join(f'"{name}"' for name in selected)
    sections = [f"enable = [{names}]\n"]
    sections.extend(
        f"\n[groups.{name}]\nlisten_port = {port}\nlearn = true\nservices = []\n"
        for name, port in ports.items())
    return "".join(sections)


def listener_port(*reserved):
    port = free_port()
    while port in reserved:
        port = free_port()
    return port


class ControlledOrigin:
    """收齐首段后无响应关闭，或切换为 echo；可暂缓旧连接的 EOF。"""

    def __init__(self):
        self.echo = False
        self.uploads = []
        self.release = asyncio.Event()
        self.release.set()

    async def __call__(self, reader, writer):
        first = await asyncio.wait_for(reader.readexactly(len(HELLO)), WAIT)
        upload = bytearray(first)
        self.uploads.append(upload)
        await self.release.wait()
        if not self.echo:
            return
        writer.write(first)
        await writer.drain()
        while data := await reader.read(65536):
            upload.extend(data)
            writer.write(data)
            await writer.drain()


@asynccontextmanager
async def running_group_manager(monkeypatch, store, origin_port, *, verify=None):
    if verify is None:
        verify = AsyncMock(return_value=VerificationResult(
            True, "受控验证通过；未执行主动探测"))
    connector = LocalConnector({origin_port}, routes=(HOST,))
    monkeypatch.setattr(asyncio, "open_connection", connector)
    monkeypatch.setattr(
        core, "LearningEngine",
        lambda **kwargs: LearningEngine(verify=verify, **kwargs))
    manager = core.RelayManager()
    try:
        await manager.apply(store.validate(), store)
        yield manager, connector, verify
    finally:
        await manager.shutdown()
    assert not manager.tasks
    assert all(connection.writer.is_closing()
               for connection in connector.connections)


def service(manager, name="uu"):
    return next(item for item in manager.config.services if item.name == name)


async def fail_connections(manager, port, *, group="uu", count=3):
    for _ in range(count):
        active = manager.snapshot()[group].active
        async with tunnel(
                service(manager, group), HOST, port, initial=HELLO) as (reader, _, _):
            # 必须先看到上游 EOF 再关闭客户端，不能把客户端先关闭计为学习失败。
            assert await asyncio.wait_for(reader.read(), WAIT) == b""
        await eventually(lambda: manager.snapshot()[group].active == active)
        finished = next(item for item in manager.connections_snapshot()
                        if item.service == group)
        assert finished.finished_at is not None
        assert (finished.bytes_up, finished.bytes_down) == (len(HELLO), 0)
        assert finished.route == "直通"


async def exchange(reader, writer, payload):
    writer.write(payload)
    await writer.drain()
    assert await asyncio.wait_for(reader.readexactly(len(payload)), WAIT) == payload


def test_empty_group_learns_routes_real_traffic_and_adopts_without_rebinding(
        config_dir, run_loop, monkeypatch):
    async def check():
        origin = ControlledOrigin()
        async with upstream(origin) as target_port:
            port = listener_port(target_port)
            store = make_store(
                config_dir, source=empty_groups({"uu": port}, enabled=()))
            group = GroupConfig("uu", port, (), True)
            assert store.snapshot.listener_groups == {"uu": group}
            assert store.snapshot.groups == {"uu": ()}
            assert store.validate().groups == (group,)
            assert store.validate().services == ()
            async with running_group_manager(
                    monkeypatch, store, target_port) as (manager, connector, verify):
                assert not manager.servers and not manager.runtimes
                disabled_file = store.path.read_bytes()
                store.set_group_enabled("uu", True)
                assert store.enabled == ["uu"] and store.dirty
                assert not manager.servers and store.path.read_bytes() == disabled_file
                await manager.apply(store.validate(), store)
                compiled, = manager.config.services
                assert (compiled.name, compiled.listen_port, compiled.protocol,
                        compiled.routes, compiled.learn) == (
                            "uu", port, "socks5", (), True)
                assert set(manager.runtimes) == {"uu"}
                assert set(manager.servers) == {port}
                runtime, listener = manager.runtimes["uu"], manager.servers[port]
                baseline = store.path.read_bytes()
                active_config = manager.config

                await fail_connections(manager, target_port)
                await eventually(lambda: bool(manager.learned_routes("uu")))
                verify.assert_awaited_once_with(HOST, target_port, LOOPBACK)
                rule, = manager.learned_routes("uu")
                learned, = manager.learning_snapshot("uu")
                assert learned.service == "uu" and learned.enabled
                assert learned.rule == rule
                assert rule.name == f"{HOST}:{target_port}"
                assert (rule.match_host, rule.target_host, rule.target_port,
                        rule.mode, rule.desync) == (
                            HOST, LOOPBACK, target_port, "tls", "none")
                assert connector.calls == [(HOST, target_port)] * 3
                assert [item.writes for item in connector.connections] == [[HELLO]] * 3
                assert [bytes(data) for data in origin.uploads] == [HELLO] * 3
                assert store.path.read_bytes() == baseline and not store.dirty
                assert store.snapshot.groups["uu"] == ()
                assert manager.config == active_config
                assert manager.servers[port] is listener

                origin.echo = True
                async with tunnel(
                        compiled, HOST, target_port, initial=HELLO) as (reader, writer, _):
                    assert await asyncio.wait_for(
                        reader.readexactly(len(HELLO)), WAIT) == HELLO
                    forwarded = connector.connections[-1]
                    assert forwarded.destination == (LOOPBACK, target_port)
                    assert b"".join(forwarded.writes) == HELLO
                    assert len(forwarded.writes) > 1
                    connection = manager.connections_snapshot()[0]
                    assert connection.service == "uu"
                    assert connection.route == f"自学习:{rule.name}"
                    assert manager.snapshot()["uu"].active == 1

                    assert store.adopt_routes("uu", manager.learned_routes("uu")) == 1
                    assert store.snapshot.groups["uu"] == (rule.name,)
                    assert store.snapshot.listener_groups["uu"].services == (rule,)
                    assert store.dirty and store.path.read_bytes() == baseline
                    assert manager.config == active_config
                    await exchange(reader, writer, b"before-explicit-apply")
                    await manager.apply(store.validate(), store)
                    assert manager.servers[port] is listener
                    assert manager.runtimes["uu"] is runtime
                    assert manager.snapshot()["uu"].active == 1
                    await exchange(reader, writer, b"after-explicit-apply")
                    assert manager.learned_routes("uu", enabled_only=False) == ()

                    saved = tomllib.loads(store.path.read_text(encoding="utf-8"))
                    assert set(saved) == {"enable", "groups"}
                    assert saved["enable"] == ["uu"]
                    child, = saved["groups"]["uu"]["services"]
                    assert "name" not in child
                    assert child["match_host"] == HOST
                    assert child["enabled"] is True
                    reloaded = ConfigStore(store.path)
                    reloaded.load()
                    assert reloaded.validate() == store.validate() == manager.config
                    assert reloaded.snapshot.listener_groups["uu"].services == (rule,)
                    assert reloaded.snapshot.groups["uu"] == (rule.name,)
                    assert all("name" not in child
                               for child in reloaded.snapshot.data["groups"]["uu"]["services"])
                    assert not reloaded.dirty and not store.dirty

                async with tunnel(
                        service(manager), HOST, target_port, initial=HELLO) as (reader, _, _):
                    assert await asyncio.wait_for(
                        reader.readexactly(len(HELLO)), WAIT) == HELLO
                    assert manager.connections_snapshot()[0].route == rule.name
                    assert connector.connections[-1].destination == (LOOPBACK, target_port)
                    assert b"".join(connector.connections[-1].writes) == HELLO
                verify.assert_awaited_once()

    run_loop(check())


def test_same_target_failures_and_temporary_routes_are_isolated_by_group(
        config_dir, run_loop, monkeypatch):
    async def check():
        origin = ControlledOrigin()
        async with upstream(origin) as target_port:
            uu_port = listener_port(target_port)
            vv_port = listener_port(target_port, uu_port)
            store = make_store(config_dir, source=empty_groups({"uu": uu_port}))
            store.set_listener_group(None, "vv", vv_port, learn=True, enabled=True)
            async with running_group_manager(
                    monkeypatch, store, target_port) as (manager, connector, verify):
                assert set(manager.servers) == {uu_port, vv_port}
                assert set(manager.runtimes) == {"uu", "vv"}
                baseline = store.path.read_bytes()
                await fail_connections(manager, target_port, group="uu", count=2)
                await fail_connections(manager, target_port, group="vv", count=1)
                verify.assert_not_awaited()
                uu, = manager.learning_snapshot("uu")
                vv, = manager.learning_snapshot("vv")
                assert (uu.service, uu.failures, vv.service, vv.failures) == (
                    "uu", 2, "vv", 1)
                assert manager.learned_routes("uu") == manager.learned_routes("vv") == ()

                await fail_connections(manager, target_port, group="uu", count=1)
                await eventually(lambda: bool(manager.learned_routes("uu")))
                assert manager.learned_routes("vv") == ()
                assert manager.learning_snapshot("vv")[0].failures == 1
                verify.assert_awaited_once_with(HOST, target_port, LOOPBACK)
                origin.echo = True
                for name in ("uu", "vv"):
                    async with tunnel(
                            service(manager, name), HOST, target_port,
                            initial=HELLO) as (reader, _, _):
                        assert await asyncio.wait_for(
                            reader.readexactly(len(HELLO)), WAIT) == HELLO
                        forwarded = connector.connections[-1]
                        assert b"".join(forwarded.writes) == HELLO
                        current = manager.connections_snapshot()[0]
                        assert current.service == name
                        if name == "uu":
                            assert forwarded.destination == (LOOPBACK, target_port)
                            assert len(forwarded.writes) > 1
                            rule, = manager.learned_routes("uu")
                            assert rule.name == f"{HOST}:{target_port}"
                            assert current.route == f"自学习:{rule.name}"
                        else:
                            assert forwarded.destination == (HOST, target_port)
                            assert forwarded.writes == [HELLO]
                            assert current.route == "直通"
                assert store.snapshot.groups == {"uu": (), "vv": ()}
                assert store.path.read_bytes() == baseline and not store.dirty
                verify.assert_awaited_once()

    run_loop(check())


def test_disabled_manual_child_reserves_learning_and_adoption_without_disabling_group(
        config_dir, run_loop, monkeypatch):
    async def check():
        origin = ControlledOrigin()
        async with upstream(origin) as target_port:
            port = listener_port(target_port)
            store = make_store(config_dir, source=empty_groups({"uu": port}))
            key = store.set_group_service("uu", None, {
                "match_host": HOST, "target_host": LOOPBACK,
                "target_port": target_port, "mode": "tls", "gap_ms": 0,
            }, False)
            assert key == f"{HOST}:{target_port}"
            async with running_group_manager(
                    monkeypatch, store, target_port) as (manager, connector, verify):
                assert store.enabled == ["uu"] and set(manager.servers) == {port}
                disabled, = service(manager).routes
                assert not disabled.enabled and disabled.name == key
                await fail_connections(manager, target_port)
                verify.assert_not_awaited()
                assert manager.learning_snapshot("uu") == ()
                assert manager.learned_routes("uu", enabled_only=False) == ()
                assert connector.calls == [(HOST, target_port)] * 3
                before = store.snapshot
                baseline = store.path.read_bytes()
                candidate = RouteConfig(
                    key, HOST, LOOPBACK, target_port, mode="tls")
                assert store.adopt_routes("uu", (candidate,)) == 0
                assert store.snapshot is before
                assert store.path.read_bytes() == baseline and not store.dirty
                assert store.snapshot.listener_groups["uu"].services == (disabled,)
                saved = tomllib.loads(store.path.read_text(encoding="utf-8"))
                child, = saved["groups"]["uu"]["services"]
                assert "name" not in child and child["match_host"] == HOST
                reloaded = ConfigStore(store.path)
                reloaded.load()
                assert reloaded.snapshot.listener_groups["uu"].services == (disabled,)
                assert reloaded.enabled == ["uu"]

                origin.echo = True
                async with tunnel(
                        service(manager), HOST, target_port, initial=HELLO) as (reader, writer, _):
                    assert await asyncio.wait_for(
                        reader.readexactly(len(HELLO)), WAIT) == HELLO
                    assert connector.connections[-1].destination == (HOST, target_port)
                    assert connector.connections[-1].writes == [HELLO]
                    assert manager.connections_snapshot()[0].route == "直通"
                    await exchange(reader, writer, b"disabled-rule-stays-passthrough")
                verify.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize("change", ["restart-learning", "child-added"])
def test_reused_group_listener_keeps_unrelated_evidence_but_rejects_restarted_session(
        config_dir, run_loop, monkeypatch, change):
    async def check():
        origin = ControlledOrigin()
        origin.release.clear()
        async with upstream(origin) as target_port:
            port = listener_port(target_port)
            store = make_store(config_dir, source=empty_groups({"uu": port}))
            async with running_group_manager(
                    monkeypatch, store, target_port) as (manager, _, verify):
                try:
                    async with AsyncExitStack() as clients:
                        connections = [await clients.enter_async_context(tunnel(
                            service(manager), HOST, target_port, initial=HELLO))
                            for _ in range(3)]
                        await eventually(lambda: len(origin.uploads) == 3)
                        runtime, listener = manager.runtimes["uu"], manager.servers[port]
                        active_config = manager.config
                        if change == "restart-learning":
                            store.set_group_learning("uu", False)
                        else:
                            key = store.set_group_service("uu", None, {
                                "match_host": "unrelated.kiri.test", "target_host": LOOPBACK,
                                "target_port": target_port, "mode": "tls", "gap_ms": 0,
                            })
                            assert key == f"unrelated.kiri.test:{target_port}"
                        assert manager.config == active_config
                        assert manager.snapshot()["uu"].active == 3
                        await manager.apply(store.validate(), store)
                        saved = tomllib.loads(store.path.read_text(encoding="utf-8"))
                        assert all("name" not in child
                                   for child in saved["groups"]["uu"]["services"])
                        if change == "restart-learning":
                            store.set_group_learning("uu", True)
                            await manager.apply(store.validate(), store)
                        assert manager.runtimes["uu"] is runtime
                        assert manager.servers[port] is listener
                        assert manager.snapshot()["uu"].active == 3
                        assert all(not reader.at_eof() and not writer.is_closing()
                                   for reader, writer, _ in connections)
                        origin.release.set()
                        for reader, _, _ in connections:
                            assert await asyncio.wait_for(reader.read(), WAIT) == b""
                    await eventually(lambda: manager.snapshot()["uu"].active == 0)
                    if change == "restart-learning":
                        verify.assert_not_awaited()
                        assert manager.learning_snapshot("uu") == ()
                        assert manager.learned_routes("uu", enabled_only=False) == ()
                        await fail_connections(manager, target_port)
                    await eventually(lambda: bool(manager.learned_routes("uu")))
                    verify.assert_awaited_once_with(HOST, target_port, LOOPBACK)
                    count = 6 if change == "restart-learning" else 3
                    assert [bytes(data) for data in origin.uploads] == [HELLO] * count
                    assert manager.servers[port] is listener
                finally:
                    origin.release.set()

    run_loop(check())


@pytest.mark.parametrize("change", ["restart-learning", "delete-recreate"])
def test_late_verifier_result_cannot_publish_into_a_new_group_session(
        config_dir, run_loop, monkeypatch, change):
    async def check():
        started, cancelled = asyncio.Event(), asyncio.Event()
        release, completed = asyncio.Event(), asyncio.Event()

        async def delayed_verification(host, port, peer_host):
            if not started.is_set():
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
                completed.set()
            return VerificationResult(True, "受控迟到验证结果")

        verify = AsyncMock(side_effect=delayed_verification)
        origin = ControlledOrigin()
        async with upstream(origin) as target_port:
            port = listener_port(target_port)
            store = make_store(config_dir, source=empty_groups({"uu": port}))
            async with running_group_manager(
                    monkeypatch, store, target_port, verify=verify) as (manager, _, _):
                try:
                    await fail_connections(manager, target_port)
                    await asyncio.wait_for(started.wait(), WAIT)
                    assert manager.learned_routes("uu") == ()
                    if change == "restart-learning":
                        store.set_group_learning("uu", False)
                    else:
                        store.delete_group("uu")
                    await manager.apply(store.validate(), store)
                    await asyncio.wait_for(cancelled.wait(), WAIT)
                    if change == "restart-learning":
                        store.set_group_learning("uu", True)
                    else:
                        assert not manager.servers and not manager.runtimes
                        store.set_listener_group(
                            None, "uu", port, learn=True, enabled=True)
                    await manager.apply(store.validate(), store)
                    assert set(manager.servers) == {port}
                    assert service(manager).learn
                    release.set()
                    await asyncio.wait_for(completed.wait(), WAIT)
                    assert manager.learning_snapshot("uu") == ()
                    assert manager.learned_routes("uu", enabled_only=False) == ()
                    assert store.snapshot.groups["uu"] == ()

                    await fail_connections(manager, target_port)
                    await eventually(lambda: bool(manager.learned_routes("uu")))
                    assert verify.await_count == 2
                    assert all(call.args == (HOST, target_port, LOOPBACK)
                               for call in verify.await_args_list)
                    assert store.snapshot.groups["uu"] == () and not store.dirty
                finally:
                    release.set()

    run_loop(check())
