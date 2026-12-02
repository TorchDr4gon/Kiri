"""SOCKS5 公共入口回归：协议、路由、计数及回环生命周期。

所有真实 socket 仅连接或监听 127.0.0.1。测试域名和文档用 IPv4/IPv6
地址由连接桩先记录、再映射到回环，未登记地址会在解析 DNS 前被拒绝。
不依赖 SOCKS 实现模块的私有接口；超时使用公开 StreamReader 故障注入。
"""

import asyncio
from dataclasses import replace

import pytest

import kiri_core
from kiri_config import Config, ServiceConfig
from .helpers import build_client_hello
from .network import echo_server, exchange, free_port, running
from .socks import (
    LOOPBACK, LocalConnector, MATCH_HOST, OTHER_HOST, WAIT, client, eventually,
    negotiate, read_exact, read_reply, request, socks_service, tunnel,
    upstream,
)


@pytest.mark.parametrize("framing", ["fragmented", "coalesced"])
def test_socks_handshake_framing_bound_address_payload_and_counters(
        run_loop, monkeypatch, framing):
    async def check():
        hello = build_client_hello(MATCH_HOST, extra_ext=True)
        async with echo_server() as port:
            service = socks_service(port, gap_ms=30)
            connector = LocalConnector({port}, blocked=True)
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service) as manager:
                    async with client(service.listen_port) as (reader, writer):
                        greeting = b"\x05\x02\x02\x00"  # 也提供用户名密码方法。
                        connect = request(MATCH_HOST, port)
                        if framing == "coalesced":
                            writer.write(greeting + connect + hello)
                            await writer.drain()
                            assert await read_exact(reader, 2) == b"\x05\x00"
                        else:
                            for part in (greeting[:1], greeting[1:2], greeting[2:]):
                                writer.write(part)
                                await writer.drain()
                                await asyncio.sleep(0)
                            assert await read_exact(reader, 2) == b"\x05\x00"
                            for part in (connect[:1], connect[1:3], connect[3:5],
                                         connect[5:-1], connect[-1:] + hello):
                                writer.write(part)
                                await writer.drain()
                                await asyncio.sleep(0)
                        await asyncio.wait_for(connector.entered.wait(), WAIT)
                        pending_reply = asyncio.create_task(read_reply(reader))
                        try:
                            await asyncio.sleep(0.02)
                            assert not pending_reply.done(), "上游建连前不能回复成功"
                            connector.release.set()
                            reply = await pending_reply
                        finally:
                            connector.release.set()
                            if not pending_reply.done():
                                pending_reply.cancel()
                            await asyncio.gather(pending_reply, return_exceptions=True)
                        assert reply.code == 0
                        record = connector.connections[0]
                        assert connector.calls == [(LOOPBACK, port)]
                        assert (reply.host, reply.port) == record.bound[:2]
                        assert reply.host == LOOPBACK and reply.port != 0
                        assert await read_exact(reader, len(hello)) == hello
                        assert b"".join(record.writes) == hello
                        assert len(record.writes) > 1
                        assert all(later - earlier >= 0.02 for earlier, later in
                                   zip(record.times, record.times[1:]))
                        later = b"application-after-client-hello"
                        await exchange(reader, writer, expected=later, payload=later)
                        assert b"".join(record.writes) == hello + later
                        snapshot = manager.snapshot()[service.name]
                        assert snapshot.bytes_up == len(hello) + len(later)
                        assert snapshot.bytes_down == len(hello) + len(later)
                        assert manager.bytes_up == snapshot.bytes_up
                        assert manager.bytes_down == snapshot.bytes_down
                    await eventually(lambda: manager.snapshot()[service.name].active == 0)
                    assert manager.snapshot()[service.name].accepted == 1

    run_loop(check())


@pytest.mark.parametrize("address", ["192.0.2.33", "2001:db8::33"])
def test_socks_ip_request_connects_requested_ip_and_splits_only_matching_sni_and_port(
        run_loop, monkeypatch, address):
    async def check():
        async with echo_server() as port, echo_server() as other_port:
            service = socks_service(port)
            connector = LocalConnector({port, other_port}, routes=(address,))
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service):
                    for payload, requested_port, split in (
                        (build_client_hello(MATCH_HOST), port, True),
                        (build_client_hello(OTHER_HOST), port, False),
                        (build_client_hello(), port, False),
                        (b"\x00plain-not-tls", port, False),
                        (build_client_hello(MATCH_HOST), other_port, False),
                    ):
                        async with tunnel(service, address, requested_port,
                                          initial=b"" if split else payload) as (
                                reader, writer, reply):
                            if split:
                                for part in (payload[:2], payload[2:13], payload[13:]):
                                    writer.write(part)
                                    await writer.drain()
                                    await asyncio.sleep(0)
                            assert await read_exact(reader, len(payload)) == payload
                            record = connector.connections[-1]
                            assert record.destination == (address, requested_port)
                            assert (reply.host, reply.port) == record.bound[:2]
                            assert b"".join(record.writes) == payload
                            if split:
                                assert len(record.writes) > 1
                            else:
                                assert record.writes == [payload]

    run_loop(check())


def test_socks_nonexact_domain_and_wrong_port_are_direct_and_unsplit(
        run_loop, monkeypatch):
    async def check():
        subdomain = "sub." + MATCH_HOST
        suffix = MATCH_HOST + ".different.test"
        async with echo_server() as port, echo_server() as other_port:
            service = socks_service(port, gap_ms=30)
            connector = LocalConnector(
                {port, other_port}, routes=(MATCH_HOST, subdomain, suffix))
            payload = build_client_hello(MATCH_HOST)
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service):
                    for host, requested_port in (
                        (subdomain, port), (suffix, port), (MATCH_HOST, other_port),
                    ):
                        async with tunnel(service, host, requested_port,
                                          initial=payload) as (reader, _, _reply):
                            assert await read_exact(reader, len(payload)) == payload
                            record = connector.connections[-1]
                            assert record.destination == (host, requested_port)
                            assert record.writes == [payload]
                    assert connector.calls == [
                        (subdomain, port), (suffix, port), (MATCH_HOST, other_port)]

    run_loop(check())


@pytest.mark.parametrize(("match_host", "requested_host"), [
    (MATCH_HOST, MATCH_HOST.upper() + "."),
    ("BÜCHER.Example.", "XN--BCHER-KVA.EXAMPLE."),
])
def test_socks_exact_domain_match_normalizes_case_trailing_dot_and_idna(
        run_loop, monkeypatch, match_host, requested_host):
    async def check():
        async with echo_server() as port:
            service = socks_service(port, match_host=match_host)
            connector = LocalConnector({port})
            payload = build_client_hello(requested_host)
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service):
                    async with tunnel(service, requested_host, port, initial=payload) as (
                            reader, _writer, _reply):
                        assert await read_exact(reader, len(payload)) == payload
                        assert connector.calls == [(LOOPBACK, port)]
                        record = connector.connections[0]
                        assert b"".join(record.writes) == payload
                        assert len(record.writes) > 1

    run_loop(check())


def test_socks_invalid_and_truncated_handshakes_close_without_upstream_or_business_bytes(
        run_loop, monkeypatch):
    async def check():
        port = free_port()
        service = socks_service(port)
        connector = LocalConnector({port})
        invalid = (
            ("greeting", "wrong version", b"\x04\x01\x00", None),
            ("greeting", "unsupported method", b"\x05\x01\x02", b"\x05\xff"),
            ("greeting", "zero methods", b"\x05\x00", None),
            ("greeting", "EOF in greeting", b"\x05", None),
            ("request", "wrong version", request(LOOPBACK, port, version=4), None),
            ("request", "nonzero RSV", request(LOOPBACK, port, reserved=1), None),
            ("request", "unsupported ATYP", b"\x05\x01\x00\x09", b"\x05\x08"),
            ("request", "zero port", request(MATCH_HOST, 0), None),
            ("request", "empty domain", b"\x05\x01\x00\x03\x00\x00\x50", None),
            ("request", "EOF in domain", b"\x05\x01\x00\x03\x10partial", None),
        )
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", connector)
            async with running(service) as manager:
                for stage, label, payload, prefix in invalid:
                    async with client(service.listen_port) as (reader, writer):
                        if stage == "request":
                            await negotiate(reader, writer)
                        writer.write(payload)
                        writer.write_eof()
                        await writer.drain()
                        response = await asyncio.wait_for(reader.read(), WAIT)
                        if prefix is not None:
                            assert response.startswith(prefix), (label, response)
                        elif response:
                            assert len(response) >= 2, (label, response)
                            assert response[:2] != b"\x05\x00", (label, response)
                    await eventually(lambda: manager.snapshot()[service.name].active == 0)
                    assert not connector.calls, label
                    snapshot = manager.snapshot()[service.name]
                    assert snapshot.bytes_up == snapshot.bytes_down == 0, label
                assert manager.bytes_up == manager.bytes_down == 0

    run_loop(check())


def test_socks_bind_and_udp_return_command_not_supported_and_clear_error_logs(
        run_loop, monkeypatch):
    async def check():
        port = free_port()
        service = socks_service(port)
        connector = LocalConnector({port})
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", connector)
            async with running(service) as manager:
                for command, marker in ((2, "BIND"), (3, "UDP")):
                    before = manager.logs[-1].sequence if manager.logs else 0
                    async with client(service.listen_port) as (reader, writer):
                        await negotiate(reader, writer)
                        writer.write(request(MATCH_HOST, port, command=command))
                        await writer.drain()
                        assert (await read_reply(reader)).code == 7
                        assert await asyncio.wait_for(reader.read(), WAIT) == b""
                    await eventually(lambda: manager.snapshot()[service.name].active == 0)
                    errors = [event for event in manager.logs
                              if event.sequence > before and event.level == "ERROR"
                              and event.service == service.name]
                    assert any(marker in event.message.upper() for event in errors)
                assert not connector.calls
                assert manager.bytes_up == manager.bytes_down == 0

    run_loop(check())


def test_socks_upstream_failure_sends_failure_reply_and_cleans_up(
        run_loop, monkeypatch):
    async def check():
        refused_port = free_port()
        service = socks_service(refused_port)
        connector = LocalConnector({refused_port})
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", connector)
            async with running(service) as manager:
                async with client(service.listen_port) as (reader, writer):
                    await negotiate(reader, writer)
                    writer.write(request(MATCH_HOST, refused_port))
                    await writer.drain()
                    reply = await read_reply(reader)
                    assert reply.code == 5  # Connection refused
                    assert await asyncio.wait_for(reader.read(), WAIT) == b""
                await eventually(lambda: manager.snapshot()[service.name].active == 0)
                assert connector.calls == [(LOOPBACK, refused_port)]
                assert not connector.connections
                snapshot = manager.snapshot()[service.name]
                assert snapshot.last_error
                assert snapshot.bytes_up == snapshot.bytes_down == 0

    run_loop(check())


@pytest.mark.parametrize("initiator", ["client", "upstream"])
def test_socks_upstream_greeting_and_bidirectional_half_close(
        run_loop, monkeypatch, initiator):
    async def check():
        greeting = b"ready\r\n"
        payload = b"\x00half-close-request"
        response = b"response" * 8192
        received = []
        finished = asyncio.Event()

        async def handler(reader, writer):
            writer.write(greeting)
            if initiator == "upstream":
                writer.write(response)
                writer.write_eof()
            await writer.drain()
            received.append(await reader.read())
            if initiator == "client":
                writer.write(response)
                await writer.drain()
            finished.set()

        async with upstream(handler) as port:
            service = socks_service(port, mode="raw")
            connector = LocalConnector({port})
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service) as manager:
                    async with tunnel(service, MATCH_HOST, port) as (reader, writer, _reply):
                        # 不先发送应用数据；SOCKS 成功回复之后立即收到上游欢迎消息。
                        assert await read_exact(reader, len(greeting)) == greeting
                        if initiator == "upstream":
                            assert await asyncio.wait_for(reader.read(), WAIT) == response
                        writer.write(payload)
                        writer.write_eof()
                        await writer.drain()
                        if initiator == "client":
                            assert await asyncio.wait_for(reader.read(), WAIT) == response
                        await asyncio.wait_for(finished.wait(), WAIT)
                        assert received == [payload]
                    await eventually(lambda: manager.snapshot()[service.name].active == 0)
                    snapshot = manager.snapshot()[service.name]
                    assert snapshot.bytes_up == len(payload)
                    assert snapshot.bytes_down == len(greeting) + len(response)
                    assert b"".join(connector.connections[0].writes) == payload

    run_loop(check())


def test_socks_apply_cancels_pending_and_active_connections_but_preserves_other_tcp(
        run_loop, monkeypatch):
    async def check():
        async with echo_server(b"A", frame_size=4) as a, echo_server(
                b"B", frame_size=4) as b:
            service = socks_service(a, mode="raw")
            tcp_port = free_port()
            while tcp_port == service.listen_port:
                tcp_port = free_port()
            tcp = ServiceConfig("tcp", tcp_port, LOOPBACK, a, mode="raw", gap_ms=0)
            connector = LocalConnector({a, b})
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service, tcp) as manager:
                    async with client(tcp.listen_port) as (tr, tw):
                        await exchange(tr, tw, expected=b"Aping")
                        async with tunnel(service, MATCH_HOST, a) as (old_r, old_w, _reply):
                            await exchange(old_r, old_w, expected=b"Aping")
                            async with client(service.listen_port) as (pending_r, pending_w):
                                await negotiate(pending_r, pending_w)
                                pending_w.write(b"\x05\x01\x00\x03\x10partial")
                                await pending_w.drain()
                                await eventually(
                                    lambda: manager.snapshot()[service.name].active == 2)
                                changed = replace(service, target_port=b)
                                await manager.apply(Config((changed, tcp)))
                                assert await asyncio.wait_for(old_r.read(), WAIT) == b""
                                assert await asyncio.wait_for(pending_r.read(), WAIT) == b""
                                await exchange(tr, tw, expected=b"Aping")
                        async with tunnel(changed, MATCH_HOST, b) as (reader, writer, _reply):
                            await exchange(reader, writer, expected=b"Bping")
                            renamed_match = replace(changed, match_host=OTHER_HOST)
                            await manager.apply(Config((renamed_match, tcp)))
                            assert await asyncio.wait_for(reader.read(), WAIT) == b""
                            await exchange(tr, tw, expected=b"Aping")
                        async with tunnel(renamed_match, OTHER_HOST, b) as (
                                reader, writer, _reply):
                            await exchange(reader, writer, expected=b"Bping")
                            await manager.apply(Config((tcp,)))
                            assert await asyncio.wait_for(reader.read(), WAIT) == b""
                            await exchange(tr, tw, expected=b"Aping")
                            assert manager.snapshot()[service.name].active == 0
                        await manager.shutdown()
                        assert await asyncio.wait_for(tr.read(), WAIT) == b""
                        assert not manager.tasks

    run_loop(check())


def test_socks_shutdown_cancels_pending_greeting(run_loop, monkeypatch):
    async def check():
        port = free_port()
        service = socks_service(port)
        connector = LocalConnector({port})
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", connector)
            async with running(service) as manager:
                async with client(service.listen_port) as (reader, writer):
                    writer.write(b"\x05")
                    await writer.drain()
                    await eventually(lambda: manager.snapshot()[service.name].active == 1)
                    await asyncio.wait_for(manager.shutdown(), WAIT)
                    try:
                        assert await asyncio.wait_for(reader.read(), WAIT) == b""
                    except ConnectionResetError:
                        # macOS 可在任务尚未读取 greeting 时以 RST 关闭连接。
                        pass
                    assert not manager.tasks
                    assert not connector.calls
                    assert manager.bytes_up == manager.bytes_down == 0

    run_loop(check())


@pytest.mark.parametrize("stage", ["greeting", "request"])
def test_socks_handshake_deadline_closes_stalled_client(
        run_loop, monkeypatch, stage):
    async def check():
        port = free_port()
        service = socks_service(port)
        connector = LocalConnector({port})
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", connector)
            patch.setattr(kiri_core, "SOCKS_HANDSHAKE_TIMEOUT", 0.2)
            async with running(service) as manager:
                async with client(service.listen_port) as (reader, writer):
                    if stage == "request":
                        await negotiate(reader, writer)
                        writer.write(b"\x05\x01\x00\x03\x10partial")
                        await writer.drain()
                        assert (await read_reply(reader)).code == 1
                    assert await asyncio.wait_for(reader.read(), WAIT) == b""
                await eventually(lambda: manager.snapshot()[service.name].active == 0)
                assert not connector.calls
                assert manager.bytes_up == manager.bytes_down == 0
                assert any(event.level == "ERROR" and "超时" in event.message
                           for event in manager.logs)

    run_loop(check())


def test_socks_handshake_read_timeout_closes_and_logs_without_forwarding(
        run_loop, monkeypatch):
    async def check():
        port = free_port()
        service = socks_service(port)
        connector = LocalConnector({port})
        original = asyncio.StreamReader.readexactly
        client_readers = set()

        async def timed_out_read(reader, count):
            if reader not in client_readers:
                raise asyncio.TimeoutError("injected SOCKS handshake timeout")
            return await original(reader, count)

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_connection", connector)
            patch.setattr(asyncio.StreamReader, "readexactly", timed_out_read)
            async with running(service) as manager:
                async with client(service.listen_port) as (reader, _writer):
                    client_readers.add(reader)
                    response = await asyncio.wait_for(reader.read(), WAIT)
                    assert not response or response[:2] != b"\x05\x00"
                await eventually(lambda: manager.snapshot()[service.name].active == 0)
                errors = [event.message.casefold() for event in manager.logs
                          if event.level == "ERROR" and event.service == service.name]
                assert any("timeout" in message or "超时" in message for message in errors)
                assert not connector.calls
                snapshot = manager.snapshot()[service.name]
                assert snapshot.bytes_up == snapshot.bytes_down == 0

    run_loop(check())
