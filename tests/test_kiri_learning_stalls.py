"""首个 TLS 停滞触发与 TCP 失败诊断；监听、连接和验证均使用内存替身。"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import ssl

import pytest

import kiri_core as core
import kiri_learning_probe as probe
from kiri_config import Config, RouteConfig, ServiceConfig
from kiri_learning import LearningEngine, LearningEvidence
from .helpers import build_client_hello
from .socks import request


HOST = "stall.test"
PEER = "127.0.0.1"
HELLO = build_client_hello(HOST)


class MemoryWriter:
    def __init__(self, *, gate=None):
        self.gate = gate
        self.closed = False
        self.eof = False
        self.writes = []
        self.written = asyncio.Event()
        self.transport = SimpleNamespace(abort=Mock())

    def write(self, data):
        self.writes.append(bytes(data))
        self.written.set()

    async def drain(self):
        if self.gate is not None:
            await self.gate.wait()

    def get_extra_info(self, key):
        return {
            "peername": (PEER, 443),
            "sockname": (PEER, 32100),
        }.get(key)

    def can_write_eof(self):
        return True

    def write_eof(self):
        self.eof = True

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class MemoryServer:
    async def start_serving(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


def stream(data=b""):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    return reader


def service(**values):
    return ServiceConfig(**{
        "name": "group", "listen_port": 18443, "protocol": "socks5",
        "learn": True, **values,
    })


def evidence(**values):
    return LearningEvidence(**{
        "service": "group", "host": HOST, "port": 443, "peer_host": PEER,
        "sni": HOST, "bytes_up": len(HELLO), "bytes_down": 0,
        "outcome": "tls-stall", "direction": "upstream-read", **values,
    })


async def eventually(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(asyncio, "start_server", AsyncMock(
        side_effect=lambda *args, **kwargs: MemoryServer()))
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
        side_effect=AssertionError("首响应测试禁止真实网络")))


@asynccontextmanager
async def connection(monkeypatch, *, verify=None, host=HOST, payload=HELLO,
                     routes=(), learned_routes=(), learning=True,
                     timeout=0.01, connect_error=None, gate=None):
    verify = verify or AsyncMock(return_value=SimpleNamespace(
        accepted=True, detail="two authenticated rounds"))
    logs, details, events, state = [], [], [], {}
    engine = LearningEngine(verify=verify, log=lambda *args: logs.append(args))
    engine.sync((service(routes=routes, learn=learning),))
    client = stream(b"\x05\x01\x00" + request(host, 443) + payload)
    remote, writer, upstream = stream(), MemoryWriter(), MemoryWriter(gate=gate)
    connector = AsyncMock(
        side_effect=connect_error, return_value=(remote, upstream))
    monkeypatch.setattr(asyncio, "open_connection", connector)
    monkeypatch.setattr(core, "LEARNING_RESPONSE_TIMEOUT", timeout)

    def observe(item):
        events.append(item)
        engine.observe(item)

    def log(level, message, **kwargs):
        logs.append((level, message, "group"))
        if kwargs.get("detail"):
            details.append(message)

    task = asyncio.create_task(core._handle_connection(
        client, writer, "", 443, "auto", 0, 1,
        protocol="socks5", routes=routes, learned_routes=learned_routes,
        learning=observe if learning else None, learning_service="group",
        observe=lambda **changes: state.update(changes), log=log))
    try:
        yield SimpleNamespace(
            task=task, client=client, remote=remote, writer=writer, upstream=upstream,
            engine=engine, verify=verify, connector=connector, logs=logs,
            details=details, events=events, state=state, observe=observe)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.shutdown()


def test_default_tls_observation_deadline_is_three_seconds():
    assert core.LEARNING_RESPONSE_TIMEOUT == 3.0


def test_single_tls_stall_verifies_before_connection_finishes_without_replay(
        run_loop, monkeypatch):
    async def check():
        async with connection(monkeypatch) as conn:
            await eventually(lambda: bool(conn.engine.routes("group")))
            assert not conn.task.done()
            event, = conn.events
            assert event == evidence()
            conn.verify.assert_awaited_once_with(HOST, 443, PEER)
            conn.connector.assert_awaited_once_with(HOST, 443)
            assert conn.upstream.writes == [HELLO]
            assert conn.state.get("bytes_down", 0) == 0
            assert conn.state.get("first_byte_ms") is None
            queued = next(message for _, message, _ in conn.logs
                          if "限流验证队列" in message)
            assert f"peer={PEER}" in queued and "完整 ClientHello" in queued
            assert any("两轮认证" in message for _, message, _ in conn.logs)
            identified, = [message for message in conn.details if "学习识别" in message]
            assert f"目标={HOST}:443" in identified and f"peer={PEER}" in identified
            assert f"SNI=已识别:{HOST}" in identified and f"首段={len(HELLO)}B" in identified
            assert "已启动首响应观察" in identified

    run_loop(check())


def test_stall_uses_original_two_round_authenticated_verifier(
        run_loop, monkeypatch):
    async def check():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        monkeypatch.setattr(probe.ssl, "create_default_context", lambda: context)
        attempt = AsyncMock(side_effect=[
            probe._Outcome("超时", "normal TLS timeout", "tls"),
            probe._Outcome("成功", "fragment certificate success", "tls"),
        ] * 2)
        monkeypatch.setattr(probe, "_probe", attempt)
        engine = LearningEngine()
        engine.sync((service(),))
        try:
            engine.observe(evidence())
            await eventually(lambda: bool(engine.routes("group")))
            assert attempt.await_count == 4
            assert [call.kwargs["fragmented"] for call in attempt.await_args_list] == [
                False, True, False, True]
            assert all(call.args[:4] == (HOST, PEER, 443, context)
                       for call in attempt.await_args_list)
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            route, = engine.routes("group")
            assert (route.mode, route.gap_ms, route.desync) == ("tls", 2, "none")
        finally:
            await engine.shutdown()

    run_loop(check())


@pytest.mark.parametrize("ending", ["reset", "eof", "cancel"])
def test_stall_does_not_count_final_failure_twice(
        run_loop, monkeypatch, ending):
    async def check():
        verify = AsyncMock(return_value=SimpleNamespace(
            accepted=False, detail="fragment TLS not authenticated"))
        async with connection(monkeypatch, verify=verify) as conn:
            await eventually(lambda: bool(conn.events))
            if ending == "reset":
                conn.remote.set_exception(ConnectionResetError("upstream reset"))
            elif ending == "eof":
                conn.remote.feed_eof()
                conn.client.feed_eof()
            else:
                conn.task.cancel()
            await asyncio.gather(conn.task, return_exceptions=True)
            assert [event.outcome for event in conn.events] == ["tls-stall"]
            await asyncio.sleep(0)
            assert verify.await_count == 1
            conn.connector.assert_awaited_once()
            assert conn.upstream.writes == [HELLO]

    run_loop(check())


def test_first_downstream_data_immediately_invalidates_late_verifier(
        run_loop, monkeypatch):
    async def check():
        cancelled, release = asyncio.Event(), asyncio.Event()

        async def resistant(*args):
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return SimpleNamespace(accepted=True, detail="late authenticated result")

        verify = AsyncMock(side_effect=resistant)
        async with connection(monkeypatch, verify=verify) as conn:
            try:
                await eventually(lambda: verify.await_count == 1)
                conn.remote.feed_data(b"first response")
                await asyncio.wait_for(cancelled.wait(), 1)
                assert not conn.task.done()
                assert [event.outcome for event in conn.events] == ["tls-stall", "success"]
                assert conn.events[-1].bytes_down == len(b"first response")
                assert conn.state["first_byte_ms"] is not None
                assert conn.engine.snapshot()[0].failures == 0
                conn.remote.feed_data(b"second response")
                await eventually(
                    lambda: conn.state["bytes_down"] == len(b"first responsesecond response"))
                assert len(conn.events) == 2
                release.set()
                await eventually(lambda: not conn.engine._tasks)
                assert conn.engine.routes("group") == ()
                conn.client.feed_eof()
                conn.remote.feed_eof()
                await asyncio.wait_for(conn.task, 1)
                assert len(conn.events) == 2
                assert conn.upstream.writes == [HELLO]
            finally:
                release.set()

    run_loop(check())


@pytest.mark.parametrize("ending", ["response", "eof", "cancel"])
def test_fast_connection_cancels_watchdog_and_never_emits_stall(
        run_loop, monkeypatch, ending):
    async def check():
        async with connection(monkeypatch, timeout=0.03) as conn:
            await asyncio.wait_for(conn.upstream.written.wait(), 1)
            if ending == "response":
                conn.remote.feed_data(b"response")
                await eventually(lambda: conn.state.get("bytes_down") == 8)
            if ending == "cancel":
                conn.task.cancel()
            else:
                conn.client.feed_eof()
                conn.remote.feed_eof()
            await asyncio.gather(conn.task, return_exceptions=True)
            events = tuple(conn.events)
            await asyncio.sleep(0.04)
            assert tuple(conn.events) == events
            assert all(event.outcome != "tls-stall" for event in events)
            assert conn.engine.snapshot() == ()
            conn.verify.assert_not_awaited()
            assert conn.writer.closed and conn.upstream.closed

    run_loop(check())


def test_watchdog_starts_only_after_entire_first_segment_is_drained(
        run_loop, monkeypatch):
    async def check():
        gate = asyncio.Event()
        try:
            async with connection(monkeypatch, gate=gate) as conn:
                await asyncio.wait_for(conn.upstream.written.wait(), 1)
                await asyncio.sleep(0.02)
                assert conn.events == []
                conn.verify.assert_not_awaited()
                gate.set()
                await eventually(lambda: bool(conn.engine.routes("group")))
                assert [event.outcome for event in conn.events] == ["tls-stall"]
        finally:
            gate.set()

    run_loop(check())


def test_upstream_eof_cancels_watchdog_while_client_direction_stays_open(
        run_loop, monkeypatch):
    async def check():
        async with connection(monkeypatch, timeout=0.02) as conn:
            await asyncio.wait_for(conn.upstream.written.wait(), 1)
            conn.remote.feed_eof()
            await eventually(lambda: conn.writer.eof)
            await asyncio.sleep(0.03)
            assert not conn.task.done() and conn.events == []
            conn.verify.assert_not_awaited()
            conn.client.feed_eof()
            await asyncio.wait_for(conn.task, 1)
            assert [event.outcome for event in conn.events] == ["eof"]
            assert conn.engine.snapshot()[0].failures == 1
            conn.verify.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize("kind", [
    "partial-tls", "different-sni", "non-tls", "manual", "disabled-manual",
    "learned", "ip", "disabled",
])
def test_watchdog_only_observes_unmatched_domain_with_complete_exact_tls(
        run_loop, monkeypatch, kind):
    async def check():
        rule = RouteConfig(HOST + ":443", HOST, PEER, 443, mode="tls")
        options = {
            "payload": (HELLO[:6] if kind == "partial-tls" else
                        build_client_hello("other.test") if kind == "different-sni" else
                        b"GET / HTTP/1.0\r\n\r\n" if kind == "non-tls" else HELLO),
            "host": PEER if kind == "ip" else HOST,
            "learning": kind != "disabled",
            "routes": (rule,) if kind == "manual" else (
                RouteConfig(HOST + ":443", HOST, PEER, 443, enabled=False),)
                if kind == "disabled-manual" else (),
            "learned_routes": (rule,) if kind == "learned" else (),
        }
        if kind == "partial-tls":
            monkeypatch.setattr(core, "FIRST_WAIT", 0.005)
        async with connection(monkeypatch, **options) as conn:
            await asyncio.wait_for(conn.upstream.written.wait(), 1)
            await asyncio.sleep(0.02)
            assert conn.events == []
            conn.verify.assert_not_awaited()
            assert conn.upstream.writes
            reasons = {
                "partial-tls": "ClientHello 不完整",
                "different-sni": "SNI 与请求域名不符",
                "non-tls": "非 TLS ClientHello",
                "disabled-manual": "手工规则保留目标",
            }
            if kind in reasons:
                identified, = [message for message in conn.details if "学习识别" in message]
                assert reasons[kind] in identified
                assert f"首段={len(options['payload'])}B" in identified
                assert "GET /" not in identified
            else:
                assert not any("学习识别" in message for message in conn.details)

    run_loop(check())


@pytest.mark.parametrize("host", [HOST, PEER, "::1"])
@pytest.mark.parametrize("error", [TimeoutError, ConnectionRefusedError])
def test_tcp_failure_is_visible_for_domains_and_ips_without_tls_verification(
        run_loop, monkeypatch, host, error):
    async def check():
        async with connection(
                monkeypatch, host=host, connect_error=error("synthetic TCP failure")) as conn:
            await asyncio.wait_for(conn.task, 1)
            event, = conn.events
            assert (event.host, event.outcome, event.direction) == (
                host, "connect-failed", "upstream-connect")
            assert event.peer_host == event.sni == ""
            assert event.bytes_up == event.bytes_down == 0
            candidate, = conn.engine.snapshot("group")
            assert candidate.status == "TCP失败" and candidate.failures == 0
            assert not candidate.enabled and candidate.rule is None
            assert "TCP 未建连" in candidate.detail and "TLS 分块" in candidate.detail
            assert any(candidate.detail in message for _, message, _ in conn.logs)
            assert any("SOCKS5 上游连接失败" in message for _, message, _ in conn.logs)
            conn.verify.assert_not_awaited()
            assert conn.upstream.writes == []

    run_loop(check())


def test_tcp_diagnostics_are_bounded_and_repeated_failures_do_not_spam(run_loop):
    async def check():
        verify, log = AsyncMock(), Mock()
        engine = LearningEngine(verify=verify, log=log, capacity=2)
        engine.sync((service(),))
        try:
            for host in ("one.test", "two.test", "three.test", "three.test"):
                engine.observe(evidence(
                    host=host, sni="", peer_host="", bytes_up=0,
                    outcome="connect-failed", direction="upstream-connect"))
            assert len(engine.snapshot()) == 2
            assert all(entry.status == "TCP失败" and entry.failures == 0
                       for entry in engine.snapshot())
            assert log.call_count == 3
            assert all(call.kwargs == {"detail": True, "summary": ""}
                       for call in log.call_args_list)
            assert engine.routes("group") == ()
            verify.assert_not_awaited()
        finally:
            await engine.shutdown()

    run_loop(check())


@pytest.mark.parametrize("peer", [PEER, "127.0.0.2"])
def test_unbound_tcp_diagnostic_clears_on_success_without_suppressing_new_tls_probe(
        run_loop, peer):
    async def check():
        verify = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
        log = Mock()
        engine = LearningEngine(verify=verify, log=log)
        engine.sync((service(),))
        try:
            engine.observe(evidence(
                peer_host="", sni="", bytes_up=0,
                outcome="connect-failed", direction="upstream-connect"))
            before, = engine.snapshot()
            assert before.peer_host == "" and before.status == "TCP失败"
            success = evidence(
                peer_host=peer, bytes_down=1, outcome="success", direction="upstream-read")
            engine.observe(success)
            assert engine.snapshot() == () and engine.routes("group") == ()
            verify.assert_not_awaited()
            assert log.call_count == 2
            assert log.call_args.kwargs == {"detail": True, "summary": ""}
            assert "TCP 失败诊断已清除" in log.call_args.args[1]
            assert f"peer={peer}" in log.call_args.args[1]
            engine.observe(success)
            assert log.call_count == 2
            engine.observe(evidence(peer_host=peer))
            await eventually(lambda: bool(engine.routes("group")))
            verify.assert_awaited_once_with(HOST, 443, peer)
        finally:
            await engine.shutdown()

    run_loop(check())


def test_next_successful_memory_connection_clears_tcp_failure_diagnostic(
        run_loop, monkeypatch):
    async def check():
        async with connection(
                monkeypatch, connect_error=TimeoutError("synthetic TCP failure")) as conn:
            await asyncio.wait_for(conn.task, 1)
            assert conn.engine.snapshot()[0].status == "TCP失败"
            conn.connector.side_effect = None
            client = stream(b"\x05\x01\x00" + request(HOST, 443) + HELLO)
            client.feed_eof()
            conn.remote.feed_data(b"server response")
            conn.remote.feed_eof()
            writer = MemoryWriter()
            await asyncio.wait_for(core._handle_connection(
                client, writer, "", 443, "auto", 0, 2,
                protocol="socks5", learning=conn.observe, learning_service="group"), 1)
            assert len(conn.events) == 2
            assert conn.events[0].outcome == "connect-failed"
            assert conn.events[1].bytes_down == len(b"server response")
            assert conn.engine.snapshot() == () and conn.engine.routes("group") == ()
            conn.verify.assert_not_awaited()
            assert conn.connector.await_count == 2 and conn.upstream.writes == [HELLO]
            assert writer.closed and conn.upstream.closed

    run_loop(check())


def test_ordinary_failures_still_require_three_and_log_first_candidate_peer(run_loop):
    async def check():
        verify = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
        log = Mock()
        engine = LearningEngine(verify=verify, log=log)
        engine.sync((service(),))
        try:
            engine.observe(evidence(outcome="reset"))
            assert engine.snapshot()[0].failures == 1
            assert log.call_count == 1 and f"peer={PEER}" in log.call_args.args[1]
            assert log.call_args.kwargs == {"detail": True, "summary": ""}
            engine.observe(evidence(outcome="reset"))
            assert engine.snapshot()[0].failures == 2 and log.call_count == 1
            verify.assert_not_awaited()
            engine.observe(evidence(outcome="reset"))
            await eventually(lambda: bool(engine.routes("group")))
            verify.assert_awaited_once_with(HOST, 443, PEER)
        finally:
            await engine.shutdown()

    run_loop(check())


@pytest.mark.parametrize("operation", ["stop", "shutdown"])
@pytest.mark.parametrize("stage", ["before-stall", "verifying"])
def test_manager_stop_cancels_watchdog_and_verifier_without_late_tasks(
        run_loop, monkeypatch, operation, stage):
    async def check():
        baseline = asyncio.all_tasks()

        async def pending(*args):
            await asyncio.Future()

        verify = AsyncMock(side_effect=pending)
        monkeypatch.setattr(
            core, "LearningEngine", lambda **kwargs: LearningEngine(verify=verify, **kwargs))
        monkeypatch.setattr(core, "LEARNING_RESPONSE_TIMEOUT", 0.02)
        remote, upstream = stream(), MemoryWriter()
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
            return_value=(remote, upstream)))
        manager = core.RelayManager()
        try:
            config = Config((service(),))
            await manager.apply(config)
            writer = MemoryWriter()
            manager._accept(18443, stream(b"\x05\x01\x00" + request(HOST, 443) + HELLO), writer)
            await asyncio.wait_for(upstream.written.wait(), 1)
            if stage == "verifying":
                await eventually(lambda: verify.await_count == 1)
            await getattr(manager, operation)()
            assert not manager.tasks and not manager._learning._tasks
            assert not manager.running and manager.learning_snapshot() == ()
            assert writer.closed and upstream.closed
            calls = verify.await_count
            await asyncio.sleep(0.03)
            assert verify.await_count == calls == (stage == "verifying")
            assert asyncio.all_tasks() == baseline
            if operation == "stop":
                await manager.apply(config)
                assert manager.running
        finally:
            await manager.shutdown()

    run_loop(check())
