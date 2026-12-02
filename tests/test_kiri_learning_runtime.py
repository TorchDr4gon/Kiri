"""学习证据和临时路由的中继回归；SOCKS/TLS 真实解析，socket 使用内存桩。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import kiri_core as core
from kiri_config import Config, GroupConfig, RouteConfig, ServiceConfig
from kiri_learning import LearningEngine, LearningEvidence
from .helpers import build_client_hello, make_store
from .socks import read_reply, request


HOST = "learn.test"
HELLO = build_client_hello(HOST)


class MemoryWriter:
    def __init__(self, *, peer=("127.0.0.1", 44321), fail_write=None, fail_drain=None):
        self.peer = peer
        self.writes = []
        self.drains = 0
        self.closed = False
        self.fail_write = fail_write
        self.fail_drain = fail_drain
        self.written = asyncio.Event()
        self.transport = SimpleNamespace(abort=Mock())

    def write(self, data):
        if len(self.writes) + 1 == self.fail_write:
            raise ConnectionResetError("write reset")
        self.writes.append(bytes(data))
        self.written.set()

    async def drain(self):
        self.drains += 1
        if self.drains == self.fail_drain:
            raise ConnectionResetError("drain reset")

    def get_extra_info(self, name):
        if name == "peername":
            return self.peer
        if name == "sockname":
            return ("127.0.0.1", 32101)
        return None

    def can_write_eof(self):
        return True

    def write_eof(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class MemoryServer:
    def __init__(self):
        self.closed = False

    async def start_serving(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def stream(data=b"", *, eof=False):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


async def eventually(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


def manual_route(**values):
    return RouteConfig(**{
        "name": "manual", "match_host": HOST, "target_host": "manual.test",
        "target_port": 443, "mode": "raw", "gap_ms": 0, **values,
    })


def learned_route(**values):
    return manual_route(
        name="learn-test", target_host="127.0.0.1", mode="tls", **values)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
        side_effect=AssertionError("学习运行时测试禁止真实连接")))
    monkeypatch.setattr(asyncio, "start_server", AsyncMock(
        side_effect=lambda *args, **kwargs: MemoryServer()))


@asynccontextmanager
async def connection(monkeypatch, *, host=HOST, payload=HELLO, protocol="socks5",
                     remote_writer=None, learning=True, **options):
    remote_writer = remote_writer or MemoryWriter()
    client_reader = stream(
        b"\x05\x01\x00" + request(host, 443) + payload
        if protocol == "socks5" else payload)
    client_writer, remote_reader = MemoryWriter(), stream()
    connector = AsyncMock(return_value=(remote_reader, remote_writer))
    monkeypatch.setattr(asyncio, "open_connection", connector)
    events, state = [], {}

    def report(item):
        events.append(item)
        if callable(learning):
            learning(item)

    task = asyncio.create_task(core._handle_connection(
        client_reader, client_writer, "configured.test", 443, "raw", 0, 7,
        protocol=protocol, learning=report if learning else None,
        learning_service="socks", observe=lambda **changes: state.update(changes),
        **options))
    item = SimpleNamespace(
        client=client_reader, client_writer=client_writer, remote=remote_reader,
        remote_writer=remote_writer, connector=connector, task=task, events=events,
        state=state)
    try:
        yield item
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(("error", "outcome"), [
    (TimeoutError("upstream timeout"), "timeout"),
    (ConnectionResetError("upstream reset"), "reset"),
])
def test_upstream_read_failure_reports_exact_sni_actual_peer_and_no_replay(
        run_loop, monkeypatch, error, outcome):
    async def check():
        async with connection(monkeypatch, host="LEARN.TEST.") as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            assert conn.events == []
            conn.remote.set_exception(error)
            await asyncio.wait_for(conn.task, 1)
            event, = conn.events
            assert isinstance(event, LearningEvidence)
            assert (event.service, event.host, event.port, event.sni) == (
                "socks", HOST, 443, HOST)
            assert event.peer_host == "127.0.0.1"
            assert (event.outcome, event.direction, event.learned) == (
                outcome, "upstream-read", False)
            assert event.bytes_up == len(HELLO) and event.bytes_down == 0
            conn.connector.assert_awaited_once_with(HOST, 443)
            assert conn.remote_writer.writes == [HELLO]
            assert conn.remote_writer.closed and conn.client_writer.closed
            assert (await read_reply(stream(
                b"".join(conn.client_writer.writes)[2:], eof=True))).code == 0

    run_loop(check())


def test_upstream_write_failure_counts_only_written_data_and_never_replays(run_loop, monkeypatch):
    async def check():
        remote = MemoryWriter(fail_drain=1)
        async with connection(
                monkeypatch, remote_writer=remote,
                fallback_hosts=("unused.test",)) as conn:
            await asyncio.wait_for(conn.task, 1)
            event, = conn.events
            assert (event.outcome, event.direction) == ("reset", "upstream-write")
            assert event.bytes_up == len(HELLO) and event.bytes_down == 0
            assert event.sni == HOST and event.peer_host == "127.0.0.1"
            assert remote.writes == [HELLO]
            conn.connector.assert_awaited_once_with(HOST, 443)

    run_loop(check())


@pytest.mark.parametrize("first", ["upstream", "client"])
def test_eof_evidence_identifies_which_peer_closed_first(run_loop, monkeypatch, first):
    async def check():
        async with connection(monkeypatch) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            if first == "upstream":
                conn.remote.feed_eof()
                await eventually(lambda: conn.client_writer.drains >= 3)
                conn.client.feed_eof()
            else:
                conn.client.feed_eof()
                await eventually(lambda: conn.remote_writer.drains >= 2)
                conn.remote.feed_eof()
            await asyncio.wait_for(conn.task, 1)
            event, = conn.events
            assert event.outcome == ("eof" if first == "upstream" else "closed")
            assert event.direction == ("upstream-read" if first == "upstream" else "")
            assert event.bytes_up == len(HELLO) and event.bytes_down == 0
            assert conn.remote_writer.writes == [HELLO]

    run_loop(check())


def test_client_eof_does_not_hide_a_later_upstream_timeout(run_loop, monkeypatch):
    async def check():
        async with connection(monkeypatch) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            conn.client.feed_eof()
            await eventually(lambda: conn.remote_writer.drains >= 2)
            conn.remote.set_exception(TimeoutError("response timeout after upload"))
            await asyncio.wait_for(conn.task, 1)
            event, = conn.events
            assert (event.outcome, event.direction) == ("timeout", "upstream-read")
            assert event.bytes_up == len(HELLO)

    run_loop(check())


@pytest.mark.parametrize("direction", ["client-read", "client-write"])
def test_client_side_errors_are_not_mislabeled_as_upstream_failures(
        run_loop, monkeypatch, direction):
    async def check():
        async with connection(monkeypatch) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            if direction == "client-read":
                conn.client.set_exception(ConnectionResetError("client read reset"))
            else:
                conn.client_writer.fail_write = len(conn.client_writer.writes) + 1
                conn.remote.feed_data(b"business response")
            await asyncio.wait_for(conn.task, 1)
            event, = conn.events
            assert (event.outcome, event.direction) == ("reset", direction)
            assert event.bytes_up == len(HELLO) and event.bytes_down == 0
            assert conn.remote_writer.writes == [HELLO]

    run_loop(check())


def test_cancellation_reports_ineligible_facts_without_replaying_upload(run_loop, monkeypatch):
    async def check():
        async with connection(monkeypatch) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            conn.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await conn.task
            event, = conn.events
            assert event.outcome == "cancelled" and event.direction == ""
            assert event.bytes_up == len(HELLO) and event.bytes_down == 0
            assert conn.remote_writer.writes == [HELLO]
            conn.connector.assert_awaited_once()

    run_loop(check())


@pytest.mark.parametrize("kind", ["disabled", "tcp", "ip"])
def test_disabled_tcp_and_ip_requests_do_not_emit_learning_or_use_learned_routes(
        run_loop, monkeypatch, kind):
    async def check():
        options = {
            "learning": kind != "disabled",
            "protocol": "tcp" if kind == "tcp" else "socks5",
            "host": "127.0.0.1" if kind == "ip" else HOST,
            "learned_routes": (learned_route(),) if kind == "ip" else (),
        }
        async with connection(monkeypatch, **options) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            conn.remote.set_exception(ConnectionResetError("upstream reset"))
            await asyncio.wait_for(conn.task, 1)
            assert conn.events == []
            target = "configured.test" if kind == "tcp" else options["host"]
            conn.connector.assert_awaited_once_with(target, 443)
            if kind != "tcp":
                assert conn.remote_writer.writes == [HELLO]

    run_loop(check())


@pytest.mark.parametrize("kind", [
    "missing-sni", "different-sni", "non-tls", "empty-upload",
    "first-write-failed", "has-downstream", "disabled-manual",
])
def test_ineligible_runtime_sessions_do_not_train_engine(run_loop, monkeypatch, kind):
    async def check():
        verifier = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
        engine = LearningEngine(verify=verifier)
        manual = (manual_route(enabled=False),) if kind == "disabled-manual" else ()
        engine.sync((ServiceConfig(
            "socks", 8443, protocol="socks5", learn=True, routes=manual),))
        payload = {
            "missing-sni": build_client_hello(),
            "different-sni": build_client_hello("other.test"),
            "non-tls": b"GET / HTTP/1.0\r\nHost: learn.test\r\n\r\n",
            "empty-upload": b"",
        }.get(kind, HELLO)
        try:
            for _ in range(3):
                remote = MemoryWriter(fail_write=1 if kind == "first-write-failed" else None)
                async with connection(
                        monkeypatch, payload=payload, remote_writer=remote,
                        learning=engine.observe, routes=manual) as conn:
                    if kind == "empty-upload":
                        conn.client.feed_eof()
                        await eventually(lambda: conn.state.get("phase") == "转发")
                        conn.remote.feed_eof()
                    elif kind != "first-write-failed":
                        await asyncio.wait_for(remote.written.wait(), 1)
                        if kind == "has-downstream":
                            conn.remote.feed_data(b"response")
                            await eventually(lambda: conn.state.get("bytes_down") == 8)
                        conn.remote.set_exception(ConnectionResetError("upstream reset"))
                    await asyncio.wait_for(conn.task, 1)
                    assert b"".join(remote.writes) == (
                        b"" if kind == "first-write-failed" else payload)
            assert engine.snapshot() == engine.routes("socks") == ()
            verifier.assert_not_awaited()
        finally:
            await engine.shutdown()

    run_loop(check())


@pytest.mark.parametrize("reservation", ["manual", "legacy"])
def test_enabled_manual_and_legacy_routes_take_precedence_over_learned(
        run_loop, monkeypatch, reservation):
    async def check():
        options = ({"routes": (manual_route(),)} if reservation == "manual"
                   else {"match_host": HOST})
        async with connection(
                monkeypatch, learned_routes=(learned_route(),), **options) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            conn.remote.set_exception(ConnectionResetError("upstream reset"))
            await asyncio.wait_for(conn.task, 1)
            conn.connector.assert_awaited_once_with(
                "manual.test" if reservation == "manual" else "configured.test", 443)
            assert conn.events == []
            assert conn.state["route"] == ("manual" if reservation == "manual" else "match_host")
            assert len(conn.remote_writer.writes) == 3

    run_loop(check())


@pytest.mark.parametrize(("payload", "chunks"), [
    (HELLO, 4),
    (build_client_hello("other.test"), 1),
    (b"GET / HTTP/1.0\r\nHost: learn.test\r\n\r\n", 1),
])
def test_learned_routes_split_only_exact_tls_sni_and_mark_evidence(
        run_loop, monkeypatch, payload, chunks):
    async def check():
        async with connection(
                monkeypatch, payload=payload, learned_routes=(learned_route(),)) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            await eventually(lambda: sum(map(len, conn.remote_writer.writes)) == len(payload))
            conn.remote.set_exception(ConnectionResetError("upstream reset"))
            await asyncio.wait_for(conn.task, 1)
            conn.connector.assert_awaited_once_with("127.0.0.1", 443)
            assert b"".join(conn.remote_writer.writes) == payload
            assert len(conn.remote_writer.writes) == chunks
            event, = conn.events
            assert event.learned and event.peer_host == "127.0.0.1"
            assert conn.state["route"].startswith("自学习:")

    run_loop(check())


@pytest.mark.parametrize("kind", ["unmatched", "learned", "manual"])
def test_learning_sniff_timeout_forwards_partial_bytes_and_other_tls_waits(
        run_loop, monkeypatch, kind):
    async def check():
        options = ({"learned_routes": (learned_route(),)} if kind == "learned" else
                   {"routes": (manual_route(mode="tls"),)} if kind == "manual" else {})
        prefix = HELLO[:6]
        async with connection(monkeypatch, payload=prefix, **options) as conn:
            await eventually(lambda: conn.state.get("phase") == "转发")
            if kind == "unmatched":
                await asyncio.wait_for(conn.remote_writer.written.wait(), 0.5)
                assert conn.remote_writer.writes == [prefix]
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(conn.remote_writer.written.wait(), 0.3)
                assert conn.remote_writer.writes == []
            conn.client.feed_data(HELLO[len(prefix):])
            if kind != "unmatched":
                await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            await eventually(lambda: b"".join(conn.remote_writer.writes) == HELLO)
            conn.remote.set_exception(ConnectionResetError("upstream reset"))
            await asyncio.wait_for(conn.task, 1)
            assert b"".join(conn.remote_writer.writes) == HELLO
            conn.connector.assert_awaited_once()

    run_loop(check())


class MemoryConnector:
    def __init__(self):
        self.calls = []
        self.connections = []

    async def __call__(self, host, port):
        self.calls.append((host, port))
        remote = SimpleNamespace(reader=stream(), writer=MemoryWriter())
        self.connections.append(remote)
        return remote.reader, remote.writer


@asynccontextmanager
async def running_manager(monkeypatch, *, learn=True, group=False, verifier=None):
    if verifier is None:
        verifier = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
    monkeypatch.setattr(
        core, "LearningEngine", lambda **kwargs: LearningEngine(verify=verifier, **kwargs))
    connector = MemoryConnector()
    monkeypatch.setattr(asyncio, "open_connection", connector)
    manager = core.RelayManager()
    service = ServiceConfig("socks", 8443, protocol="socks5", learn=learn)
    try:
        groups = (GroupConfig(service.name, service.listen_port, (), learn),) if group else ()
        await manager.apply(Config((service,), groups=groups))
        yield manager, service, connector, verifier
    finally:
        await manager.shutdown()
    assert not manager.tasks


async def accept(manager, connector, *, host=HOST, port=443, name="socks"):
    before = set(manager.tasks)
    client = stream(
        b"\x05\x01\x00" + request(host, port) + build_client_hello(host))
    writer = MemoryWriter()
    manager._accept(manager.runtimes[name].config.listen_port, client, writer)
    task, = manager.tasks - before
    count = len(connector.connections)
    await eventually(lambda: len(connector.connections) > count)
    remote = connector.connections[-1]
    await asyncio.wait_for(remote.writer.written.wait(), 1)
    return SimpleNamespace(
        client=client, writer=writer, task=task, remote=remote.reader,
        remote_writer=remote.writer)


async def train(manager, connector, *, host=HOST, port=443, name="socks"):
    uploads = []
    for _ in range(3):
        conn = await accept(manager, connector, host=host, port=port, name=name)
        conn.remote.set_exception(ConnectionResetError("upstream reset"))
        await asyncio.wait_for(conn.task, 1)
        uploads.append(conn.remote_writer.writes)
    await eventually(lambda: any(
        route.match_host == host and route.target_port == port
        for route in manager.learned_routes(name)))
    return uploads


def test_manager_publishes_learning_for_new_connections_without_apply_or_replay(
        run_loop, monkeypatch):
    async def check():
        async with running_manager(monkeypatch) as (manager, service, connector, verify):
            active = await accept(manager, connector)
            runtime, server = manager.runtimes["socks"], manager.servers[8443]
            apply = AsyncMock(wraps=manager.apply)
            monkeypatch.setattr(manager, "apply", apply)
            uploads = await train(manager, connector)
            assert uploads == [[HELLO]] * 3
            verify.assert_awaited_once_with(HOST, 443, "127.0.0.1")
            apply.assert_not_awaited()
            assert manager.runtimes["socks"] is runtime
            assert manager.servers[8443] is server and not server.closed
            assert not active.task.done()
            assert connector.calls == [(HOST, 443)] * 4
            assert manager.config == Config((service,)) and service.routes == ()
            learned = await accept(manager, connector)
            await eventually(lambda: sum(map(len, learned.remote_writer.writes)) == len(HELLO))
            assert connector.calls[-1] == ("127.0.0.1", 443)
            assert len(learned.remote_writer.writes) == 4
            assert b"".join(learned.remote_writer.writes) == HELLO
            assert asyncio.start_server.await_count == 1
            assert manager.learning_snapshot("missing") == ()

    run_loop(check())


def test_manager_learning_toggle_reuses_listener_runtime_and_business_task(run_loop, monkeypatch):
    async def check():
        async with running_manager(monkeypatch, learn=False) as (
                manager, service, connector, verify):
            active = await accept(manager, connector)
            runtime, server = manager.runtimes["socks"], manager.servers[8443]
            for enabled in (True, False, True):
                await manager.apply(Config((replace(service, learn=enabled),)))
                assert manager.runtimes["socks"] is runtime
                assert manager.servers[8443] is server and not server.closed
                assert not active.task.done() and not active.remote_writer.closed
            assert manager.snapshot()["socks"].active == 1
            assert asyncio.start_server.await_count == 1
            assert manager.learning_snapshot() == ()
            verify.assert_not_awaited()

    run_loop(check())


def test_manager_disabled_manual_rule_removes_learning_and_never_relearns(
        run_loop, monkeypatch):
    async def check():
        async with running_manager(monkeypatch) as (manager, service, connector, verify):
            await train(manager, connector)
            assert manager.learned_routes("socks")
            await manager.apply(Config((replace(
                service, routes=(manual_route(enabled=False),)),)))
            assert manager.learned_routes("socks", enabled_only=False) == ()
            assert manager.learning_snapshot() == ()
            for _ in range(3):
                conn = await accept(manager, connector)
                conn.remote.set_exception(ConnectionResetError("upstream reset"))
                await asyncio.wait_for(conn.task, 1)
            assert connector.calls == [(HOST, 443)] * 6
            verify.assert_awaited_once()
            assert manager.learning_snapshot() == ()

    run_loop(check())


def test_manager_toggle_learned_route_only_changes_future_connections(run_loop, monkeypatch):
    async def check():
        async with running_manager(monkeypatch) as (manager, service, connector, verify):
            await train(manager, connector)
            active = await accept(manager, connector)
            before, = manager.learning_snapshot("socks")
            assert manager.toggle_learned_route("socks", HOST, 443) is False
            assert manager.learned_routes("socks") == ()
            disabled, = manager.learned_routes("socks", enabled_only=False)
            assert not disabled.enabled and before.enabled
            direct = await accept(manager, connector)
            assert connector.calls[-1] == (HOST, 443)
            assert direct.remote_writer.writes == [HELLO]
            assert manager.toggle_learned_route("socks", HOST, 443) is True
            assert not active.task.done() and not direct.task.done()
            assert manager.config == Config((service,))
            verify.assert_awaited_once()
            assert asyncio.start_server.await_count == 1

    run_loop(check())


def test_adopting_one_domain_keeps_other_learned_domain_and_its_active_connection(
        config_dir, run_loop, monkeypatch):
    async def check():
        store = make_store(config_dir, source='''enable = ["socks"]
[groups.socks]
listen_port = 8443
learn = true
services = []
''')
        async with running_manager(monkeypatch, group=True) as (
                manager, _, connector, verify):
            assert manager.config == store.validate()
            second_host = "second.learn.test"
            await train(manager, connector)
            await train(manager, connector, host=second_host)
            rules = {route.match_host: route for route in manager.learned_routes("socks")}
            assert set(rules) == {HOST, second_host}
            before = next(item for item in manager.learning_snapshot("socks")
                          if item.host == second_host)
            active = await accept(manager, connector, host=second_host)
            await eventually(lambda: b"".join(active.remote_writer.writes)
                             == build_client_hello(second_host))
            runtime, server = manager.runtimes["socks"], manager.servers[8443]
            assert store.adopt_routes("socks", (rules[HOST],)) == 1
            assert manager.config.services[0].routes == ()
            assert set(route.match_host for route in manager.learned_routes("socks")) == {
                HOST, second_host}
            await manager.apply(store.validate(), store)
            assert manager.servers[8443] is server
            assert manager.runtimes["socks"] is runtime
            assert not active.task.done() and not active.remote_writer.closed
            assert manager.learned_routes("socks") == (rules[second_host],)
            assert manager.learning_snapshot("socks") == (before,)
            assert manager.config.services[0].routes == (rules[HOST],)
            assert not store.dirty
            assert all("name" not in child
                       for child in store.data["groups"]["socks"]["services"])
            next_second = await accept(manager, connector, host=second_host)
            await eventually(lambda: b"".join(next_second.remote_writer.writes)
                             == build_client_hello(second_host))
            assert manager.connections_snapshot()[0].route == f"自学习:{rules[second_host].name}"
            assert len(next_second.remote_writer.writes) > 1
            next_first = await accept(manager, connector)
            await eventually(lambda: b"".join(next_first.remote_writer.writes) == HELLO)
            assert manager.connections_snapshot()[0].route == rules[HOST].name
            assert verify.await_count == 2
            assert [call.args for call in verify.await_args_list] == [
                (HOST, 443, "127.0.0.1"), (second_host, 443, "127.0.0.1")]
            assert asyncio.start_server.await_count == 1

    run_loop(check())
