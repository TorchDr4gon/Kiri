"""可重复启停与按目标同步学习；仅使用内存监听、流和验证器。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import kiri_core as core
from kiri_config import Config, GroupConfig, RouteConfig, ServiceConfig
from kiri_learning import LearningEngine, LearningEvidence
from .helpers import build_client_hello
from .socks import request


HOST = "connection.test"
HELLO = build_client_hello(HOST)


class MemoryServer:
    def __init__(self):
        self.closed = False
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def start_serving(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        self.waiting.set()
        await self.release.wait()


class MemoryWriter:
    def __init__(self):
        self.closed = False
        self.written = asyncio.Event()
        self.writes = []
        self.transport = SimpleNamespace(abort=Mock())

    def write(self, data):
        self.writes.append(bytes(data))
        self.written.set()

    async def drain(self):
        pass

    def get_extra_info(self, key):
        return {
            "sockname": ("127.0.0.1", 32100),
            "peername": ("127.0.0.1", 443),
        }.get(key)

    def can_write_eof(self):
        return True

    def write_eof(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def stream(data=b""):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    return reader


class MemoryConnector:
    def __init__(self):
        self.connections = []

    async def __call__(self, host, port):
        remote = SimpleNamespace(reader=stream(), writer=MemoryWriter())
        self.connections.append(remote)
        return remote.reader, remote.writer


def service(name="group", **values):
    return ServiceConfig(**{
        "name": name, "listen_port": 18443, "protocol": "socks5",
        "learn": True, **values,
    })


def configuration(*services, grouped=True):
    groups = tuple(GroupConfig(
        item.name, item.listen_port, item.routes, item.learn) for item in services)
    return Config(tuple(services), groups=groups if grouped else ())


def evidence(host="a.test", *, service_name="group", peer="127.0.0.1", learned=False):
    return LearningEvidence(
        service_name, host, 443, peer, host, 64, 0, "reset", "upstream-read", learned)


def submit(engine, host="a.test", *, count=3, **values):
    for _ in range(count):
        engine.observe(evidence(host, **values))


async def eventually(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.fixture
def offline(monkeypatch):
    start = AsyncMock(side_effect=lambda *args, **kwargs: MemoryServer())
    monkeypatch.setattr(asyncio, "start_server", start)
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
        side_effect=AssertionError("生命周期测试禁止真实网络")))
    verify = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
    monkeypatch.setattr(
        core, "LearningEngine", lambda **kwargs: LearningEngine(verify=verify, **kwargs))
    return SimpleNamespace(start=start, verify=verify)


@asynccontextmanager
async def manager_for(offline):
    manager = core.RelayManager()
    try:
        yield manager
    finally:
        await manager.shutdown()


async def connect(manager, connector, *, port=18443):
    before = set(manager.tasks)
    client = stream(b"\x05\x01\x00" + request(HOST, 443) + HELLO)
    writer = MemoryWriter()
    count = len(connector.connections)
    manager._accept(port, client, writer)
    task, = manager.tasks - before
    await eventually(lambda: len(connector.connections) > count)
    remote = connector.connections[-1]
    await asyncio.wait_for(remote.writer.written.wait(), 1)
    return SimpleNamespace(
        task=task, client=client, writer=writer,
        remote=remote.reader, remote_writer=remote.writer)


def test_default_stopped_and_empty_start_counts_as_running(run_loop, offline):
    async def check():
        async with manager_for(offline) as manager:
            assert not manager.running
            assert manager.config == Config(()) and not manager.servers
            manager.started_at = 1.0
            empty = Config((), groups=(GroupConfig("disabled", 18443),))
            await manager.apply(empty)
            assert manager.running and manager.config is empty
            assert manager.started_at > 1
            started = manager.started_at
            await manager.apply(empty)
            assert manager.started_at == started
            logs = tuple(manager.logs)
            await manager.stop()
            assert not manager.running and manager.config == Config(())
            assert manager.config.groups == () and not manager.tasks
            stopped, = tuple(manager.logs)[len(logs):]
            assert (stopped.level, stopped.service, stopped.message) == (
                "INFO", None, "已停止监听和自学习")
            logs = tuple(manager.logs)
            await manager.stop()
            assert tuple(manager.logs) == logs
            manager.started_at = 1.0
            empty = Config(())
            await manager.apply(empty)
            assert manager.running and manager.started_at > 1
            assert manager.config is empty
            logs = tuple(manager.logs)
            await manager.stop()
            stopped, = tuple(manager.logs)[len(logs):]
            assert stopped.message == "已停止监听和自学习"
            logs = tuple(manager.logs)
            await manager.stop()
            assert tuple(manager.logs) == logs
            offline.start.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("failure", ["bind", "save"])
def test_failed_apply_preserves_running_config_and_start_clock(
        run_loop, monkeypatch, offline, running, failure):
    async def check():
        async with manager_for(offline) as manager:
            if running:
                await manager.apply(configuration(service()))
            before, started = manager.config, manager.started_at
            listeners = dict(manager.servers)
            desired = configuration(service(listen_port=18444))
            store = None
            if failure == "bind":
                offline.start.side_effect = OSError("synthetic bind failure")
            else:
                store = SimpleNamespace(
                    validate=lambda: desired,
                    save=Mock(side_effect=OSError("synthetic save failure")))
                monkeypatch.setattr(
                    asyncio, "to_thread", AsyncMock(side_effect=lambda fn: fn()))
            with pytest.raises(OSError):
                await manager.apply(desired, store)
            assert manager.running is running
            assert manager.config is before and manager.started_at == started
            assert manager.servers == listeners
            assert all(not server.closed for server in listeners.values())

    run_loop(check())


def test_repeated_stop_start_retains_stats_logs_history_and_restarts_learning(
        run_loop, monkeypatch, offline):
    async def check():
        connector = MemoryConnector()
        monkeypatch.setattr(asyncio, "open_connection", connector)
        config = configuration(service())
        async with manager_for(offline) as manager:
            await manager.apply(config)
            engine, server = manager._learning, manager.servers[18443]
            conn = await connect(manager, connector)
            conn.remote.feed_data(b"response")
            await eventually(lambda: manager.bytes_down == len(b"response"))
            submit(engine)
            await eventually(lambda: bool(manager.learned_routes("group")))
            stats = manager.stats["group"]
            manager.log("INFO", "keep this log")
            logs = tuple(manager.logs)
            await manager.stop()
            assert not manager.running and server.closed
            assert not manager.servers and not manager.runtimes and not manager.routes
            assert not manager.tasks and conn.task.done()
            assert conn.writer.closed and conn.remote_writer.closed
            assert manager.learning_snapshot() == () and not engine._tasks
            assert manager.stats["group"] is stats and manager.accepted == 1
            assert (manager.bytes_up, manager.bytes_down) == (len(HELLO), len(b"response"))
            assert tuple(manager.logs)[:len(logs)] == logs
            ended, = manager.connections_snapshot()
            assert ended.result == "取消" and ended.finished_at is not None
            assert not manager.snapshot()["group"].running
            manager.started_at = 1.0
            await manager.apply(config)
            assert manager.running and manager.started_at > 1
            assert manager._learning is engine
            assert manager.servers[18443] is not server
            assert manager.stats["group"] is stats
            await connect(manager, connector)
            submit(engine)
            await eventually(lambda: bool(manager.learned_routes("group")))
            assert manager.accepted == stats.accepted == 2
            await manager.stop()
            await manager.stop()
            assert manager.config == Config(()) and not manager.tasks
            assert len(manager.connections_snapshot()) == 2

    run_loop(check())


def test_stop_releases_late_accept_without_leaving_close_tasks(
        run_loop, monkeypatch, offline):
    async def check():
        connector = MemoryConnector()
        monkeypatch.setattr(asyncio, "open_connection", connector)
        async with manager_for(offline) as manager:
            config = configuration(service())
            await manager.apply(config)
            server = manager.servers[18443]
            server.release.clear()
            writer = MemoryWriter()
            released = asyncio.Event()
            writer.transport.abort.side_effect = released.set
            writer.wait_closed = AsyncMock(side_effect=released.wait)
            stopping = asyncio.create_task(manager.stop())
            try:
                await asyncio.wait_for(server.waiting.wait(), 1)
                assert server.closed and not manager.routes
                manager._accept(18443, stream(), writer)
                server.release.set()
                await asyncio.wait_for(stopping, 1)
                assert not manager.tasks
                assert writer.closed and released.is_set()
                writer.transport.abort.assert_called_once_with()
                writer.wait_closed.assert_not_awaited()
                assert manager.accepted == 0 and manager.connections_snapshot() == ()
                await manager.apply(config)
                assert manager.running and manager.servers[18443] is not server
                conn = await connect(manager, connector)
                assert manager.accepted == 1
                await manager.stop()
                assert not manager.tasks and conn.task.done()
                assert conn.writer.closed and conn.remote_writer.closed
            finally:
                server.release.set()
                released.set()
                await asyncio.wait_for(stopping, 1)

    run_loop(check())


def test_prepared_listener_rejects_accept_without_close_tasks(run_loop, offline):
    async def check():
        async with manager_for(offline) as manager:
            writer = MemoryWriter()

            def start(callback, *args, **kwargs):
                server = MemoryServer()

                def accept_before_commit():
                    assert not manager.routes
                    callback(stream(), writer)
                    assert writer.closed and not manager.tasks
                    writer.transport.abort.assert_called_once_with()

                server.start_serving = AsyncMock(side_effect=accept_before_commit)
                return server

            offline.start.side_effect = start
            await manager.apply(configuration(service()))
            assert manager.running and not manager.tasks
            assert manager.accepted == 0 and manager.connections_snapshot() == ()

    run_loop(check())


def test_stop_is_serialized_and_repeated_cancellation_waits_for_completion(
        run_loop, offline):
    async def check():
        async with manager_for(offline) as manager:
            config = configuration(service())
            await manager.apply(config)
            server = manager.servers[18443]
            server.release.clear()
            stopping = asyncio.create_task(manager.stop())
            starting = None
            try:
                await asyncio.wait_for(server.waiting.wait(), 1)
                assert server.closed and not manager.running
                stopping.cancel()
                await asyncio.sleep(0)
                stopping.cancel()
                starting = asyncio.create_task(manager.apply(config))
                await asyncio.sleep(0)
                assert not stopping.done() and not starting.done()
                assert manager._learning.session("group") is None
            finally:
                server.release.set()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            await asyncio.wait_for(starting, 1)
            assert manager.running
            assert manager.servers[18443] is not server
            assert manager._learning.session("group") is not None

    run_loop(check())


def test_stop_closes_business_before_waiting_for_late_probe_and_remains_restartable(
        run_loop, monkeypatch, offline):
    async def check():
        started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def resistant(*args):
            if not started.is_set():
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
            return SimpleNamespace(accepted=True, detail="late result")

        offline.verify.side_effect = resistant
        connector = MemoryConnector()
        monkeypatch.setattr(asyncio, "open_connection", connector)
        async with manager_for(offline) as manager:
            config = configuration(service())
            await manager.apply(config)
            conn = await connect(manager, connector)
            server, engine = manager.servers[18443], manager._learning
            submit(engine)
            await asyncio.wait_for(started.wait(), 1)
            stopping = asyncio.create_task(manager.stop())
            try:
                await asyncio.wait_for(cancelled.wait(), 1)
                await eventually(lambda: conn.task.done() and not manager.tasks)
                assert server.closed and conn.writer.closed
                assert not manager.running and not manager.tasks
                assert engine.session("group") is None and engine.snapshot() == ()
                assert not stopping.done()
                stopping.cancel()
                await asyncio.sleep(0)
                assert not stopping.done()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            assert not engine._tasks and manager.learning_snapshot() == ()
            await manager.apply(config)
            submit(engine)
            await eventually(lambda: bool(manager.learned_routes("group")))
            assert manager._learning is engine

    run_loop(check())


def test_shutdown_is_terminal_and_idempotent(run_loop, offline):
    async def check():
        manager = core.RelayManager()
        await manager.apply(configuration(service()))
        logs = tuple(manager.logs)
        await manager.shutdown()
        await manager.shutdown()
        await manager.stop()
        assert tuple(manager.logs) == logs
        assert not manager.running and manager.config == Config(())
        for config in (Config(()), configuration(service())):
            with pytest.raises(ValueError, match="已退出"):
                await manager.apply(config)
        manager._learning.sync((service(),))
        submit(manager._learning)
        assert manager.learning_snapshot() == ()
        offline.verify.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize("grouped", [False, True])
def test_route_adoption_preserves_other_rule_candidate_probe_and_session(
        run_loop, offline, grouped):
    async def check():
        started, release = asyncio.Event(), asyncio.Event()

        async def verify(host, port, peer):
            if host == "b.test":
                started.set()
                await release.wait()
            return SimpleNamespace(accepted=True, detail="verified")

        offline.verify.side_effect = verify
        async with manager_for(offline) as manager:
            current, other = service(), service("other", listen_port=18444)
            await manager.apply(configuration(current, other, grouped=grouped))
            engine = manager._learning
            submit(engine)
            await eventually(lambda: bool(engine.routes("group")))
            adopted, = engine.routes("group")
            submit(engine, "b.test")
            try:
                await asyncio.wait_for(started.wait(), 1)
                submit(engine, "c.test", count=1)
                submit(engine, service_name="other", count=1)
                token, other_token = engine.session("group"), engine.session("other")
                other_before = engine.snapshot("other")
                changed = replace(current, routes=(adopted,))
                await manager.apply(configuration(changed, other, grouped=grouped))
                assert engine.session("group") is token
                assert engine.session("other") is other_token
                assert engine.snapshot("other") == other_before
                snapshots = {item.host: item for item in engine.snapshot("group")}
                assert set(snapshots) == {"b.test", "c.test"}
                assert snapshots["c.test"].failures == 1
                assert snapshots["b.test"].status == "验证中"
                release.set()
                await eventually(lambda: bool(engine.routes("group")))
                assert {item.match_host for item in engine.routes("group")} == {"b.test"}
                submit(engine, "c.test", count=2)
                await eventually(lambda: len(engine.routes("group")) == 2)
                submit(engine)
                assert {item.match_host for item in engine.routes("group")} == {
                    "b.test", "c.test"}
                assert [item.args[0] for item in offline.verify.await_args_list].count("b.test") == 1
            finally:
                release.set()

    run_loop(check())


@pytest.mark.parametrize("enabled", [False, True])
def test_manual_reservation_cancels_only_matching_probe_and_blocks_late_publication(
        run_loop, offline, enabled):
    async def check():
        started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def verify(*args):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return SimpleNamespace(accepted=True, detail="late result")

        offline.verify.side_effect = verify
        async with manager_for(offline) as manager:
            current = service()
            await manager.apply(configuration(current))
            engine = manager._learning
            submit(engine)
            try:
                await asyncio.wait_for(started.wait(), 1)
                submit(engine, "b.test", count=1)
                token = engine.session("group")
                manual = RouteConfig(
                    "a.test:443", "a.test", "127.0.0.1", 443, enabled=enabled)
                await manager.apply(configuration(replace(current, routes=(manual,))))
                await asyncio.wait_for(cancelled.wait(), 1)
                assert engine.session("group") is token
                assert [item.host for item in engine.snapshot("group")] == ["b.test"]
                release.set()
                await eventually(lambda: not engine._tasks)
                submit(engine)
                assert engine.routes("group") == ()
                assert [item.host for item in engine.snapshot("group")] == ["b.test"]
            finally:
                release.set()

    run_loop(check())


@pytest.mark.parametrize("change", [
    {"listen_port": 18445}, {"mode": "tls"}, {"gap_ms": 7},
    {"target_host": "127.0.0.1"}, {"learn": False},
    {"protocol": "tcp", "learn": False},
])
def test_entry_semantics_change_rotates_only_its_own_session(run_loop, offline, change):
    async def check():
        async with manager_for(offline) as manager:
            current, other = service(), service("other", listen_port=18444)
            await manager.apply(configuration(current, other))
            engine = manager._learning
            submit(engine)
            submit(engine, service_name="other", count=1)
            await eventually(lambda: bool(engine.routes("group")))
            token, other_token = engine.session("group"), engine.session("other")
            before = engine.snapshot("other")
            await manager.apply(configuration(replace(current, **change), other))
            assert engine.session("group") is not token
            assert engine.snapshot("group") == ()
            assert engine.session("other") is other_token
            assert engine.snapshot("other") == before

    run_loop(check())


def test_learning_off_on_preserves_connection_but_rejects_old_session_evidence(
        run_loop, monkeypatch, offline):
    async def check():
        connector = MemoryConnector()
        monkeypatch.setattr(asyncio, "open_connection", connector)
        async with manager_for(offline) as manager:
            current = service()
            config = configuration(current)
            await manager.apply(config)
            old = await connect(manager, connector)
            runtime, token = manager.runtimes["group"], manager._learning.session("group")
            await manager.apply(configuration(replace(current, learn=False)))
            assert manager._learning.session("group") is None
            await manager.apply(config)
            assert manager.runtimes["group"] is runtime and not old.task.done()
            assert manager._learning.session("group") is not token
            old.remote.set_exception(ConnectionResetError("old session"))
            await asyncio.wait_for(old.task, 1)
            assert manager.learning_snapshot() == ()
            fresh = await connect(manager, connector)
            fresh.remote.set_exception(ConnectionResetError("new session"))
            await asyncio.wait_for(fresh.task, 1)
            candidate, = manager.learning_snapshot()
            assert candidate.host == HOST and candidate.failures == 1
            offline.verify.assert_not_awaited()

    run_loop(check())


def test_expired_old_peer_connections_cannot_withdraw_new_peer_rule(run_loop, offline):
    async def check():
        clock = [1000.0]
        engine = LearningEngine(
            verify=offline.verify, clock=lambda: clock[0], threshold=1, lifetime=1)
        engine.sync((service(),))
        try:
            submit(engine, count=1)
            await eventually(lambda: bool(engine.routes("group")))
            clock[0] += 1
            assert engine.routes("group") == ()
            submit(engine, count=1, peer="127.0.0.2")
            await eventually(lambda: bool(engine.routes("group")))
            submit(engine, count=2, learned=True)
            rule, = engine.routes("group")
            assert rule.target_host == "127.0.0.2"
            submit(engine, count=2, peer="127.0.0.2", learned=True)
            assert engine.routes("group") == ()
        finally:
            await engine.shutdown()

    run_loop(check())
