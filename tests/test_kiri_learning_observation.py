"""业务观察与学习资格分离的回归；连接、监听和验证器均使用内存桩。"""

import asyncio
import errno
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

import kiri_core as core
from kiri_config import RouteConfig
from kiri_learning_probe import VerificationResult

from .helpers import build_client_hello
from .socks import read_reply, request
from .test_kiri_learning import (
    Clock, engine_for, evidence, service, settle, submit,
)
from .test_kiri_learning_runtime import (
    MemoryWriter, connection, eventually, stream,
)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("观察回归禁止真实连接或监听")))


def padded_hello(host, size=517):
    """给合成 ClientHello 添加合法 padding 扩展，补足指定长度。"""
    hello = bytearray(build_client_hello(host))
    padding_size = size - len(hello)
    assert padding_size >= 4
    position = 9 + 2 + 32
    position += 1 + hello[position]
    position += 2 + int.from_bytes(hello[position:position + 2], "big")
    position += 1 + hello[position]
    extensions_size = int.from_bytes(hello[position:position + 2], "big")
    hello[position:position + 2] = (
        extensions_size + padding_size).to_bytes(2, "big")
    hello[3:5] = (len(hello) - 5 + padding_size).to_bytes(2, "big")
    hello[6:9] = (len(hello) - 9 + padding_size).to_bytes(3, "big")
    hello.extend(b"\x00\x15" + (padding_size - 4).to_bytes(2, "big"))
    hello.extend(bytes(padding_size - 4))
    assert len(hello) == size
    return bytes(hello)


@pytest.mark.parametrize("stalled", [False, True], ids=["before-watchdog", "after-watchdog"])
def test_padded_client_hello_eof_then_timeout_observes_stall_without_replay(
        run_loop, monkeypatch, stalled):
    """客户端半关闭后注入上游超时，检查学习证据和业务字节。"""
    async def check():
        host = "relay.example.test"
        payload = padded_hello(host)
        assert core.parse_client_hello(payload)["sni"] == host
        log = Mock()
        remote = MemoryWriter(peer=("192.0.2.10", 443))
        if stalled:
            monkeypatch.setattr(core, "LEARNING_RESPONSE_TIMEOUT", 0.01)
        async with engine_for() as (engine, verify):
            async with connection(
                    monkeypatch, host=host, payload=payload, remote_writer=remote,
                    learning=engine.observe, log=log) as conn:
                conn.client.feed_eof()
                await eventually(lambda: b"".join(remote.writes) == payload)
                await eventually(lambda: remote.drains >= 2)
                if stalled:
                    await eventually(lambda: bool(engine.routes("socks")))
                    assert not conn.task.done()
                conn.remote.set_exception(
                    TimeoutError(errno.ETIMEDOUT, "Operation timed out"))
                await asyncio.wait_for(conn.task, 1)
                item, = conn.events
                assert item.outcome == ("tls-stall" if stalled else "timeout")
                assert (item.host, item.sni, item.peer_host) == (
                    host, host, "192.0.2.10")
                assert (item.bytes_up, item.bytes_down, item.direction) == (
                    517, 0, "upstream-read")
                assert b"".join(remote.writes) == payload
                conn.connector.assert_awaited_once_with(host, 443)
                assert any("EOF顺序=客户端" in call.args[1]
                           for call in log.call_args_list)
            await settle()
            candidate, = engine.snapshot("socks")
            assert candidate.host == host
            if stalled:
                assert candidate.failures == 0 and candidate.enabled
                rule, = engine.routes("socks")
                assert (rule.match_host, rule.target_host, rule.target_port) == (
                    host, "192.0.2.10", 443)
                verify.assert_awaited_once_with(host, 443, "192.0.2.10")
            else:
                assert candidate.failures == 1
                assert candidate.rule is None and not candidate.enabled
                assert engine.routes("socks") == ()
                verify.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize(("config", "changes"), [
    pytest.param(service(learn=False), {}, id="learning-off"),
    pytest.param(service(protocol="tcp"), {}, id="tcp-listener"),
    pytest.param(service(), {"service": "missing"}, id="unknown-service"),
    pytest.param(service(), {"sni": ""}, id="missing-sni"),
    pytest.param(service(), {"sni": "other.test"}, id="different-sni"),
    pytest.param(service(), {"sni": "learn.test.evil"}, id="sni-suffix"),
    pytest.param(service(), {"sni": "sub.learn.test"}, id="sni-subdomain"),
    pytest.param(service(), {"host": "127.0.0.1"}, id="ip-request"),
    pytest.param(service(), {"host": "::1"}, id="ipv6-request"),
    pytest.param(service(), {"peer_host": ""}, id="no-actual-peer"),
    pytest.param(service(), {"peer_host": "unresolved.test"}, id="domain-peer"),
    pytest.param(service(), {"bytes_up": 0}, id="no-upload"),
    pytest.param(service(), {"bytes_up": -1}, id="negative-upload"),
    pytest.param(service(), {"bytes_down": 1}, id="already-received"),
    pytest.param(service(), {"direction": "client-read"}, id="client-read"),
    pytest.param(service(), {"direction": "client-write"}, id="client-write"),
    pytest.param(service(), {"direction": "upstream-write"}, id="not-a-response-stall"),
    pytest.param(service(), {"direction": ""}, id="missing-direction"),
    pytest.param(service(), {"learned": True}, id="not-an-unlearned-flow"),
    pytest.param(service(), {"port": 0}, id="zero-port"),
    pytest.param(service(), {"port": 65536}, id="large-port"),
    pytest.param(service(), {"port": True}, id="boolean-port"),
    pytest.param(service(match_host="learn.test"), {}, id="legacy-reservation"),
    *[
        pytest.param(service(routes=(RouteConfig(
            "manual", "learn.test", "127.0.0.1", 443, enabled=enabled),)),
            {}, id=f"manual-{'enabled' if enabled else 'disabled'}")
        for enabled in (False, True)
    ],
])
def test_tls_stall_never_bypasses_source_or_exact_match_guards(
        run_loop, config, changes):
    async def check():
        async with engine_for(config) as (engine, verify):
            submit(engine, 5, outcome="tls-stall", **changes)
            await settle()
            verify.assert_not_awaited()
            assert engine.routes("socks", enabled_only=False) == ()
            assert all(item.rule is None and not item.enabled and item.failures == 0
                       for item in engine.snapshot())

    run_loop(check())


def test_invalid_stall_does_not_accelerate_existing_normal_failure_count(run_loop):
    async def check():
        async with engine_for() as (engine, verify):
            submit(engine, 2)
            engine.observe(evidence(outcome="tls-stall", sni="other.test"))
            await settle()
            verify.assert_not_awaited()
            candidate, = engine.snapshot("socks")
            assert candidate.failures == 2 and candidate.rule is None
            submit(engine, 1)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once_with("learn.test", 443, "127.0.0.1")

    run_loop(check())


@pytest.mark.parametrize("host", ["learn.test", "127.0.0.1", "::1"])
@pytest.mark.parametrize("failure", ["timeout", "refused"])
def test_failed_socks_tcp_connection_is_visible_without_training_or_payload(
        run_loop, monkeypatch, host, failure):
    async def check():
        error = (TimeoutError(errno.ETIMEDOUT, "connect timeout")
                 if failure == "timeout" else
                 ConnectionRefusedError(errno.ECONNREFUSED, "connect refused"))
        connector = AsyncMock(side_effect=error)
        monkeypatch.setattr(asyncio, "open_connection", connector)
        events = []
        async with engine_for() as (engine, verify):
            def report(item):
                events.append(item)
                engine.observe(item)

            for number in range(3):
                reader = stream(
                    b"\x05\x01\x00" + request(host, 443) + build_client_hello("learn.test"))
                writer = MemoryWriter()
                await asyncio.wait_for(core._handle_connection(
                    reader, writer, "", 443, "auto", 0, number,
                    protocol="socks5", learning=report, learning_service="socks"), 1)
                assert writer.closed
                reply = await read_reply(stream(
                    b"".join(writer.writes)[2:], eof=True))
                assert reply.code != 0
                assert await reader.readexactly(
                    len(build_client_hello("learn.test"))) == build_client_hello("learn.test")
            await settle()
            assert len(events) == 3
            assert all(item.outcome == "connect-failed" for item in events)
            assert all((item.host, item.port, item.bytes_up, item.bytes_down) ==
                       (host, 443, 0, 0) for item in events)
            entry, = engine.snapshot("socks")
            assert entry.host == host and entry.status == "TCP失败"
            assert entry.failures == 0 and entry.rule is None and not entry.enabled
            assert engine.routes("socks", enabled_only=False) == ()
            verify.assert_not_awaited()
            assert connector.await_count == 3
            assert all(call.args == (host, 443) for call in connector.await_args_list)

    run_loop(check())


def test_connect_failure_does_not_emit_learning_when_opted_out(run_loop, monkeypatch):
    async def check():
        connector = AsyncMock(side_effect=TimeoutError("connect timeout"))
        monkeypatch.setattr(asyncio, "open_connection", connector)
        async with engine_for(service(learn=False)) as (engine, verify):
            writer = MemoryWriter()
            await asyncio.wait_for(core._handle_connection(
                stream(b"\x05\x01\x00" + request("learn.test", 443)),
                writer, "", 443, "auto", 0, 1, protocol="socks5",
                learning=None, learning_service="socks"), 1)
            assert writer.closed
            assert engine.snapshot() == engine.routes("socks") == ()
            verify.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize("outcome", ["reset", "tls-stall"])
def test_other_peer_response_preserves_pending_probe_for_original_peer(run_loop, outcome):
    async def check():
        release, cancelled = asyncio.Event(), asyncio.Event()

        async def verify(*args):
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return VerificationResult(True, "同一 peer 的受控验证通过")

        verifier = AsyncMock(side_effect=verify)
        async with engine_for(verify=verifier) as (engine, _):
            try:
                count = 3 if outcome == "reset" else 1
                submit(engine, count, outcome=outcome)
                await eventually(lambda: verifier.await_count == 1)
                engine.observe(evidence(
                    peer_host="127.0.0.2", bytes_down=1,
                    outcome="success", direction=""))
                await settle()
                assert not cancelled.is_set()
                pending, = engine.snapshot("socks")
                assert pending.peer_host == "127.0.0.1"
                assert pending.failures == count and pending.rule is None
                release.set()
                await eventually(lambda: bool(engine.routes("socks")))
                rule, = engine.routes("socks")
                assert rule.target_host == "127.0.0.1"
                verifier.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
            finally:
                release.set()

    run_loop(check())


def test_tcp_diagnostic_does_not_replace_pending_or_verified_tls_state(run_loop):
    async def check():
        release = asyncio.Event()

        async def verify(*args):
            await release.wait()
            return VerificationResult(True, "受控认证对照通过")

        verifier = AsyncMock(side_effect=verify)
        async with engine_for(verify=verifier) as (engine, _):
            try:
                submit(engine, 1, outcome="tls-stall")
                await eventually(lambda: verifier.await_count == 1)
                before = engine.snapshot()
                failed = evidence(
                    peer_host="", sni="", bytes_up=0,
                    outcome="connect-failed", direction="upstream-connect")
                engine.observe(failed)
                await settle()
                assert engine.snapshot() == before
                release.set()
                await eventually(lambda: bool(engine.routes("socks")))
                before = engine.snapshot()
                engine.observe(failed)
                await settle()
                assert engine.snapshot() == before
                assert engine.routes("socks") == (before[0].rule,)
                verifier.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
            finally:
                release.set()

    run_loop(check())


def test_tcp_diagnostics_follow_group_session_and_preserve_other_groups(run_loop):
    async def check():
        first, other = service(), service("other", listen_port=8444)
        async with engine_for(first, other, clock=Clock()) as (engine, verify):
            failed = evidence(
                peer_host="", sni="", bytes_up=0,
                outcome="connect-failed", direction="upstream-connect")
            engine.observe(failed)
            engine.observe(replace(failed, service="other", host="127.0.0.2"))
            before = engine.snapshot()
            assert len(before) == 2 and all(item.status == "TCP失败" for item in before)
            session = engine.session("socks")
            other_before = engine.snapshot("other")
            unrelated = RouteConfig("manual", "unrelated.test", "127.0.0.1", 443)
            engine.sync((replace(first, routes=(unrelated,)), other))
            assert engine.session("socks") is session
            assert engine.snapshot() == before
            engine.sync((replace(first, listen_port=9443), other))
            assert engine.session("socks") is not session
            assert engine.snapshot("socks") == ()
            assert engine.snapshot("other") == other_before
            await engine.stop()
            assert engine.snapshot() == ()
            engine.sync((first, other))
            engine.observe(failed)
            await settle()
            restarted, = engine.snapshot()
            assert restarted.service == "socks" and restarted.status == "TCP失败"
            assert restarted.rule is None and restarted.failures == 0
            assert engine.snapshot("other") == ()
            verify.assert_not_awaited()

    run_loop(check())
