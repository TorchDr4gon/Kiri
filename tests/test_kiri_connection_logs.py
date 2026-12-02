"""连接诊断日志回归；只经过公共 RelayManager，所有 socket 均为 IPv4 回环。"""

import asyncio
import re

import pytest

from kiri_config import Config, ServiceConfig
from .helpers import build_client_hello
from .network import echo_server, exchange, free_port, running
from .socks import (
    LOOPBACK, MATCH_HOST, WAIT, LocalConnector, client, eventually, negotiate,
    read_exact, read_reply, request, socks_service, upstream,
)


SUMMARY = re.compile(
    r"\[conn (?P<connection>\d+)\]\s+已关闭\s+"
    r"阶段=(?P<phase>\S+)\s+结果=(?P<result>\S+)\s+"
    r"耗时=(?P<elapsed>\d+(?:\.\d+)?)ms\s+"
    r"↑=(?P<up>\d+)B\s+↓=(?P<down>\d+)B\s+EOF顺序=(?P<eof>\S+)"
)


def tcp_service(target, *, name="tcp", mode="raw", gap_ms=0):
    port = free_port()
    while port == target:
        port = free_port()
    return ServiceConfig(name, port, LOOPBACK, target, mode=mode, gap_ms=gap_ms)


def closed_events(events, service):
    return [event for event in events
            if event.service == service and event.message.startswith("[conn ")
            and "已关闭" in event.message]


def assert_summary(event, *, phase, result, up, down, eof=None):
    match = SUMMARY.search(event.message)
    assert match is not None, event.message
    fields = match.groupdict()
    assert fields["phase"] == phase, event.message
    assert fields["result"] == result, event.message
    assert float(fields["elapsed"]) >= 0
    assert int(fields["up"]) == up, event.message
    assert int(fields["down"]) == down, event.message
    if eof is not None:
        assert fields["eof"] == eof, event.message
    return int(fields["connection"])


async def connection_finished(manager, service):
    await eventually(lambda: manager.snapshot()[service].active == 0)


async def failure_events(kind, verbose, monkeypatch):
    """三种失败均真实经过管理器和 SOCKS 协议，不调用内部连接处理函数。"""
    refused = free_port()
    service = (tcp_service(refused, name=kind) if kind == "tcp-connect" else
               socks_service(refused, name=kind))
    connector = LocalConnector({refused})
    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "open_connection", connector)
        async with running(service, verbose=verbose) as manager:
            async with client(service.listen_port) as (reader, writer):
                if kind == "socks-handshake":
                    writer.write(b"\x05\x01\x02")  # 只提供不支持的认证方法。
                    await writer.drain()
                    assert await read_exact(reader, 2) == b"\x05\xff"
                elif kind == "socks-connect":
                    await negotiate(reader, writer)
                    writer.write(request(MATCH_HOST, refused))
                    await writer.drain()
                    assert (await read_reply(reader)).code != 0
                assert await asyncio.wait_for(reader.read(), WAIT) == b""
            await connection_finished(manager, service.name)
            snapshot = manager.snapshot()[service.name]
            assert snapshot.bytes_up == snapshot.bytes_down == 0
            events = list(manager.logs)
            assert any(event.level == "ERROR" and event.service == service.name
                       for event in events)
            if kind == "socks-handshake":
                assert not connector.calls
            else:
                assert connector.calls == [(LOOPBACK, refused)]
            assert not any("SOCKS5 TCP CONNECT 已建立" in event.message
                           for event in events)
            return service.name, events


@pytest.mark.parametrize("initiator", ["client", "upstream"])
def test_connection_summary_records_real_eof_order_and_per_connection_bytes(
        run_loop, monkeypatch, initiator):
    async def check():
        response = b"response:" + b"r" * 8192
        received = []

        async def handler(reader, writer):
            if initiator == "upstream":
                writer.write(response)
                writer.write_eof()
                await writer.drain()
            received.append(await reader.read())
            if initiator == "client":
                writer.write(response)
                await writer.drain()

        async with upstream(handler) as port:
            service = tcp_service(port)
            connector = LocalConnector({port})
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service, verbose=True) as manager:
                    identifiers = []
                    payloads = [b"\x00short", b"\x00longer-" + b"x" * 4096]
                    for index, payload in enumerate(payloads):
                        async with client(service.listen_port) as (reader, writer):
                            if initiator == "upstream":
                                assert await asyncio.wait_for(reader.read(), WAIT) == response
                            writer.write(payload)
                            writer.write_eof()
                            await writer.drain()
                            if initiator == "client":
                                assert await asyncio.wait_for(reader.read(), WAIT) == response
                            await connection_finished(manager, service.name)
                            await eventually(lambda: len(received) == index + 1)
                        summaries = closed_events(manager.logs, service.name)
                        assert len(summaries) == index + 1
                        identifiers.append(assert_summary(
                            summaries[-1], phase="转发", result="双向结束",
                            up=len(payload), down=len(response),
                            eof=("客户端→上游" if initiator == "client"
                                 else "上游→客户端")))
                    assert len(set(identifiers)) == len(payloads)
                    assert received == payloads
                    snapshot = manager.snapshot()[service.name]
                    assert snapshot.bytes_up == sum(map(len, payloads))
                    assert snapshot.bytes_down == len(response) * len(payloads)

    run_loop(check())


def test_connection_failure_summaries_name_the_failed_phase(run_loop, monkeypatch):
    async def check():
        for kind in ("tcp-connect", "socks-connect", "socks-handshake"):
            name, events = await failure_events(kind, True, monkeypatch)
            summaries = closed_events(events, name)
            assert len(summaries) == 1, (kind, events)
            assert_summary(
                summaries[0], phase=("SOCKS5协商" if kind == "socks-handshake"
                                     else "上游建连"),
                result="失败", up=0, down=0)

    run_loop(check())


@pytest.mark.parametrize("operation", ["disable", "shutdown"])
def test_connection_cancellation_has_a_final_summary(run_loop, monkeypatch, operation):
    async def check():
        async with echo_server() as port:
            service = tcp_service(port, name="cancelled-tcp")
            connector = LocalConnector({port})
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service, verbose=True) as manager:
                    async with client(service.listen_port) as (reader, writer):
                        payload = b"\x00active-before-cancel"
                        await exchange(reader, writer, expected=payload, payload=payload)
                        if operation == "disable":
                            await manager.apply(Config((), verbose=True))
                        else:
                            await manager.shutdown()
                        assert await asyncio.wait_for(reader.read(), WAIT) == b""
                        await connection_finished(manager, service.name)
                        summaries = closed_events(manager.logs, service.name)
                        assert len(summaries) == 1
                        assert_summary(
                            summaries[0], phase="转发", result="取消",
                            up=len(payload), down=len(payload))
                    assert not manager.tasks

    run_loop(check())


def test_socks_request_and_established_logs_follow_upstream_and_reply_completion(
        run_loop, monkeypatch):
    async def check():
        async with echo_server() as port:
            service = socks_service(port, mode="raw")
            timeline = []
            pending_replies = set()
            original_write = asyncio.StreamWriter.write
            original_drain = asyncio.StreamWriter.drain

            class Connector(LocalConnector):
                async def __call__(self, *args, **kwargs):
                    result = await super().__call__(*args, **kwargs)
                    timeline.append("upstream-connected")
                    return result

            connector = Connector({port}, blocked=True)

            def observe_write(writer, data):
                local = writer.get_extra_info("sockname")
                if (local and local[0] == LOOPBACK
                        and local[1] == service.listen_port
                        and len(data) >= 4 and bytes(data[:3]) == b"\x05\x00\x00"):
                    timeline.append("reply-written")
                    pending_replies.add(writer)
                return original_write(writer, data)

            async def observe_drain(writer):
                await original_drain(writer)
                if writer in pending_replies:
                    pending_replies.remove(writer)
                    timeline.append("reply-drained")

            def observe_log(event):
                if event.service == service.name:
                    if "SOCKS5 CONNECT 请求" in event.message:
                        timeline.append("request")
                    if "SOCKS5 TCP CONNECT 已建立" in event.message:
                        timeline.append("established")

            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                patch.setattr(asyncio.StreamWriter, "write", observe_write)
                patch.setattr(asyncio.StreamWriter, "drain", observe_drain)
                async with running(service, verbose=True, log_sink=observe_log) as manager:
                    async with client(service.listen_port) as (reader, writer):
                        await negotiate(reader, writer)
                        writer.write(request(MATCH_HOST, port))
                        await writer.drain()
                        try:
                            await asyncio.wait_for(connector.entered.wait(), WAIT)
                            assert timeline == ["request"]
                            connector.release.set()
                            assert (await read_reply(reader)).code == 0
                        finally:
                            connector.release.set()
                        snapshot = manager.snapshot()[service.name]
                        assert snapshot.bytes_up == snapshot.bytes_down == 0
                        payload = b"\x00business-only"
                        writer.write(payload)
                        writer.write_eof()
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(), WAIT) == payload
                        await connection_finished(manager, service.name)
                    assert timeline == [
                        "request", "upstream-connected", "reply-written",
                        "reply-drained", "established",
                    ]
                    routine = [event for event in manager.logs
                               if "SOCKS5 CONNECT 请求" in event.message
                               or "SOCKS5 TCP CONNECT 已建立" in event.message]
                    assert len(routine) == 2
                    assert all(event.detail for event in routine)
                    summaries = closed_events(manager.logs, service.name)
                    assert len(summaries) == 1
                    assert_summary(
                        summaries[0], phase="转发", result="双向结束",
                        up=len(payload), down=len(payload), eof="客户端→上游")

    run_loop(check())


def test_verbose_false_hides_normal_failure_and_cancelled_end_summaries(
        run_loop, monkeypatch):
    async def check():
        for kind in ("tcp-connect", "socks-connect", "socks-handshake"):
            name, events = await failure_events(kind, False, monkeypatch)
            assert not closed_events(events, name), (kind, events)
            assert not any("SOCKS5 CONNECT 请求" in event.message for event in events)
            assert all(event.summary and not event.detail
                       for event in events if event.level == "ERROR")
        async with echo_server() as port:
            service = socks_service(port, mode="raw")
            connector = LocalConnector({port})
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                async with running(service, verbose=False) as manager:
                    async with client(service.listen_port) as (reader, writer):
                        await negotiate(reader, writer)
                        writer.write(request(MATCH_HOST, port) + b"\x00echo")
                        await writer.drain()
                        assert (await read_reply(reader)).code == 0
                        writer.write_eof()
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(), WAIT) == b"\x00echo"
                        await connection_finished(manager, service.name)
                    assert not closed_events(manager.logs, service.name)
                    async with client(service.listen_port) as (reader, writer):
                        writer.write(b"\x05")  # 仍在等待协商余下字段时取消。
                        await writer.drain()
                        await eventually(lambda: manager.snapshot()[service.name].active == 1)
                        await manager.apply(Config((), verbose=False))
                        assert await asyncio.wait_for(reader.read(), WAIT) == b""
                        await connection_finished(manager, service.name)
                    assert not closed_events(manager.logs, service.name)

    run_loop(check())


def test_first_segment_eof_is_recorded_before_upstream_even_if_its_pump_finishes_later(
        run_loop, monkeypatch):
    async def check():
        partials = (
            ("http", b"GET / HTTP/1.1\r\nHost: uu.socks.test\r\nX-Unfinished: value"),
            ("tls", build_client_hello(MATCH_HOST)[:-7]),
        )
        for mode, payload in partials:
            received = []
            response = b"early-response"

            async def handler(reader, writer):
                first = await read_exact(reader, 1)
                # 收到首个分块就结束上游输出；继续接收以免中断客户端剩余数据。
                writer.write(response)
                writer.write_eof()
                await writer.drain()
                received.append(first + await reader.read())

            async with upstream(handler) as port:
                service = tcp_service(port, mode=mode, gap_ms=30)
                connector = LocalConnector({port})
                with monkeypatch.context() as patch:
                    patch.setattr(asyncio, "open_connection", connector)
                    async with running(service, verbose=True) as manager:
                        async with client(service.listen_port) as (reader, writer):
                            writer.write(payload)
                            writer.write_eof()
                            await writer.drain()
                            assert await asyncio.wait_for(reader.read(), WAIT) == response
                            await connection_finished(manager, service.name)
                        await eventually(lambda: bool(received))
                        assert received == [payload], mode
                        summaries = closed_events(manager.logs, service.name)
                        assert len(summaries) == 1
                        assert_summary(
                            summaries[0], phase="转发", result="双向结束",
                            up=len(payload), down=len(response), eof="客户端→上游")

    run_loop(check())
