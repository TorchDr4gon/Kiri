"""TCP OOB 回归：真实 urgent/普通流分离、精确路由和辅助函数清理。

真实连接仅使用 TCP 回环；逻辑 SOCKS 目的地由 LocalConnector 拦截并映射，
不会执行 DNS 或连接公网。OOB 不可用或收不到 urgent 字节时直接失败。
"""

import asyncio
import errno
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

import kiri_core as core
from kiri_config import Config, ServiceConfig
from .helpers import build_client_hello
from .network import free_port, running
from .socks import (
    LOOPBACK, MATCH_HOST, OTHER_HOST, WAIT, LocalConnector, client, eventually,
    negotiate, read_exact, read_reply, request, upstream,
)


FIXED_IP = "192.0.2.10"
REQUEST_IP = "192.0.2.77"
TAIL = b"\x00later\xff\x00"


def payload(kind, host=MATCH_HOST):
    if kind == "tls":
        return build_client_hello(host, extra_ext=True)
    if kind == "http":
        return f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
    return {
        "raw": b"\x00\xffbinary\x00payload",
        "empty": b"",
        "single": b"\x00",
        "two": b"\x00\xff",
    }[kind]


def urgent_position(first, kind, host=MATCH_HOST):
    if len(first) < 2:
        return None
    if kind in ("tls", "http"):
        return first.index(host.encode("ascii")) + len(host) // 2
    return min(2, len(first) - 1)


async def receive_urgent(sock):
    async with asyncio.timeout(WAIT):
        while True:
            try:
                return sock.recv(1, socket.MSG_OOB)
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINVAL):
                    raise
                await asyncio.sleep(0.001)


@asynccontextmanager
async def observed_stream(first, later, *, expect_oob):
    """先取 urgent 再恢复普通读取，避免流读取越过 urgent mark 的竞争。"""
    ready = asyncio.Event()
    finished = asyncio.get_running_loop().create_future()

    async def observe(reader, writer):
        urgent = b""
        if expect_oob:
            writer.transport.pause_reading()
            try:
                with writer.get_extra_info("socket").dup() as sock:
                    sock.setblocking(False)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_OOBINLINE, 0)
                    ready.set()
                    urgent = await receive_urgent(sock)
            finally:
                writer.transport.resume_reading()
        else:
            ready.set()
        normal = await read_exact(reader, len(first))
        writer.write(normal)
        await writer.drain()
        rest = await read_exact(reader, len(later))
        writer.write(rest)
        await writer.drain()
        assert await asyncio.wait_for(reader.read(1), WAIT) == b""
        finished.set_result((normal + rest, urgent))

    async with upstream(observe) as port:
        yield port, ready, finished


def watch_oob(monkeypatch, ready):
    original = core._send_oob
    prefixes = []

    async def send(writer):
        prefixes.append(b"".join(writer.writes))
        await asyncio.wait_for(ready.wait(), WAIT)
        await original(writer)

    monkeypatch.setattr(core, "_send_oob", send)
    return prefixes


async def exchange_and_count(service, manager, first, later, *, host=None, port=None):
    async with client(service.listen_port) as (reader, writer):
        if service.protocol == "socks5":
            await negotiate(reader, writer)
            writer.write(request(host, port))
            await writer.drain()
            assert (await read_reply(reader)).code == 0
        writer.write(first)
        await writer.drain()
        if not later:
            writer.write_eof()
        assert await read_exact(reader, len(first)) == first
        if later:
            writer.write(later)
            await writer.drain()
            writer.write_eof()
        assert await asyncio.wait_for(reader.read(), WAIT) == later
    await eventually(lambda: manager.snapshot()[service.name].active == 0)
    stats = manager.snapshot()[service.name]
    total = len(first) + len(later)
    assert (stats.accepted, stats.bytes_up, stats.bytes_down) == (1, total, total)
    assert (manager.accepted, manager.bytes_up, manager.bytes_down) == (1, total, total)


@pytest.mark.parametrize("kind", ["tls", "http", "raw", "empty", "single", "two", "default"])
def test_real_tcp_oob_preserves_stream_bytes_position_and_counters(
        run_loop, monkeypatch, kind):
    async def check():
        mode = "tls" if kind == "default" else kind if kind in ("tls", "http") else "raw"
        first = payload("tls" if kind == "default" else kind)
        later = TAIL if len(first) >= 2 else b""
        expect_oob = kind != "default" and len(first) >= 2
        async with observed_stream(first, later, expect_oob=expect_oob) as (port, ready, done):
            options = {} if kind == "default" else {"desync": "oob"}
            service = ServiceConfig(
                "tcp", free_port(), LOOPBACK, port, mode=mode, gap_ms=0, **options)
            connector = LocalConnector({port})
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                prefixes = watch_oob(patch, ready)
                async with running(service) as manager:
                    await manager.apply(Config((service,), verbose=True))
                    await exchange_and_count(service, manager, first, later)
                    assert await asyncio.wait_for(done, WAIT) == (
                        first + later, b"\x00" if expect_oob else b"")
                    assert connector.calls == [(LOOPBACK, port)]
                    position = urgent_position(first, mode)
                    assert prefixes == ([first[:position]] if expect_oob else [])
                    messages = [event.message for event in manager.logs
                                if "TCP OOB 已发送" in event.message]
                    assert len(messages) == int(expect_oob)
                    if expect_oob:
                        assert f"位置={position}" in messages[0]
                        assert "urgent=1B" in messages[0]
                    if first:
                        plans = [event.message for event in manager.logs if "计划=[" in event.message]
                        assert len(plans) == 1
                        assert f"desync={'oob' if kind != 'default' else 'none'}" in plans[0]
    run_loop(check())


@pytest.mark.parametrize(("route", "host", "kind", "sni", "wrong_port", "expected"), [
    ("domain", MATCH_HOST.upper() + ".", "tls", OTHER_HOST, False, True),
    ("domain", "sub." + MATCH_HOST, "tls", MATCH_HOST, False, False),
    ("domain", MATCH_HOST, "tls", MATCH_HOST, True, False),
    ("ip", REQUEST_IP, "tls", MATCH_HOST.upper() + ".", False, True),
    ("ip", REQUEST_IP, "tls", OTHER_HOST, False, False),
    ("ip", REQUEST_IP, "tls", MATCH_HOST, True, False),
    ("ip", REQUEST_IP, "http", MATCH_HOST, False, False),
])
def test_socks_oob_uses_exact_domain_or_ip_sni_gate_and_requested_route(
        run_loop, monkeypatch, route, host, kind, sni, wrong_port, expected):
    async def check():
        first = payload(kind, sni)
        async with observed_stream(first, TAIL, expect_oob=expected) as (port, ready, done):
            configured_port = free_port() if wrong_port else port
            while wrong_port and configured_port == port:
                configured_port = free_port()
            service = ServiceConfig(
                "socks", free_port(), FIXED_IP, configured_port, mode="auto", gap_ms=0,
                protocol="socks5", match_host=MATCH_HOST, desync="oob")
            connector = LocalConnector({port}, routes=(FIXED_IP, host))
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                prefixes = watch_oob(patch, ready)
                async with running(service) as manager:
                    await exchange_and_count(
                        service, manager, first, TAIL, host=host, port=port)
                    expected_host = FIXED_IP if route == "domain" and expected else host
                    assert connector.calls == [(expected_host, port)]
                    assert await asyncio.wait_for(done, WAIT) == (
                        first + TAIL, b"\x00" if expected else b"")
                    position = urgent_position(first, kind, sni)
                    assert prefixes == ([first[:position]] if expected else [])
    run_loop(check())


def test_oob_failure_closes_connection_without_plain_byte_fallback(run_loop, monkeypatch):
    async def check():
        first = payload("tls")
        received = asyncio.get_running_loop().create_future()

        async def observe(reader, writer):
            received.set_result(await reader.read())

        async with upstream(observe) as port:
            service = ServiceConfig(
                "tcp", free_port(), LOOPBACK, port, mode="tls", gap_ms=0, desync="oob")
            connector = LocalConnector({port})
            failed = AsyncMock(side_effect=OSError("oob refused"))
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "open_connection", connector)
                patch.setattr(core, "_send_oob", failed)
                async with running(service) as manager:
                    async with client(service.listen_port) as (reader, writer):
                        writer.write(first)
                        await writer.drain()
                        writer.write_eof()
                        assert await asyncio.wait_for(reader.read(), WAIT) == b""
                    prefix = first[:urgent_position(first, "tls")]
                    assert await asyncio.wait_for(received, WAIT) == prefix
                    await eventually(lambda: manager.snapshot()["tcp"].active == 0)
                    failed.assert_awaited_once()
                    assert b"".join(connector.connections[0].writes) == prefix
                    stats = manager.snapshot()["tcp"]
                    assert (stats.bytes_up, stats.bytes_down) == (len(prefix), 0)
                    assert "oob refused" in stats.last_error
    run_loop(check())


def fake_writer(outcomes=(1,)):
    events = []
    duplicate = MagicMock(spec=socket.socket)
    duplicate.fileno.return_value = 54321
    duplicate.send.side_effect = outcomes
    duplicate.close.return_value = None
    duplicate.__enter__.return_value = duplicate
    duplicate.__exit__.side_effect = lambda *args: duplicate.close()
    original = Mock(spec=socket.socket)

    def dup():
        events.append("dup")
        return duplicate

    original.dup.side_effect = dup
    writer = SimpleNamespace(
        drain=AsyncMock(side_effect=lambda: events.append("drain")),
        get_extra_info=Mock(return_value=original),
        transport=SimpleNamespace(get_write_buffer_size=Mock(return_value=0)),
        write=Mock(),
    )
    return writer, original, duplicate, events


class WritableLoop:
    """仅模拟 duplicate fd 的可写通知，其余事件循环操作仍使用真实 loop。"""

    def __init__(self, loop, *, automatic):
        self.loop, self.automatic = loop, automatic
        self.registered = asyncio.Event()
        self.added, self.removed, self.callbacks = [], [], []

    def add_writer(self, fd, callback, *args):
        self.added.append(fd)
        self.callbacks.append((callback, args))
        self.registered.set()
        if self.automatic:
            self.loop.call_soon(callback, *args)

    def remove_writer(self, fd):
        self.removed.append(fd)
        return True

    def __getattr__(self, name):
        return getattr(self.loop, name)


def test_oob_helper_waits_for_drained_transport_and_closes_only_duplicate():
    async def check():
        writer, original, duplicate, events = fake_writer()
        sizes = iter((8, 2, 0))

        def buffered():
            size = next(sizes)
            events.append(("buffer", size))
            return size

        writer.transport.get_write_buffer_size.side_effect = buffered
        await core._send_oob(writer)
        assert events == ["drain", ("buffer", 8), ("buffer", 2), ("buffer", 0), "dup"]
        duplicate.setblocking.assert_called_once_with(False)
        duplicate.send.assert_called_once_with(b"\x00", socket.MSG_OOB)
        duplicate.close.assert_called_once()
        original.close.assert_not_called()
        writer.write.assert_not_called()
    asyncio.run(check())


@pytest.mark.parametrize("blocked", [BlockingIOError(), InterruptedError()])
def test_oob_helper_retries_flagged_send_only_after_writability(monkeypatch, blocked):
    async def check():
        writer, original, duplicate, _ = fake_writer((blocked, 1))
        loop = WritableLoop(asyncio.get_running_loop(), automatic=True)
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "get_running_loop", lambda: loop)
            await core._send_oob(writer)
        assert duplicate.send.call_args_list == [
            call(b"\x00", socket.MSG_OOB), call(b"\x00", socket.MSG_OOB)]
        assert loop.added == loop.removed == [duplicate.fileno()]
        duplicate.close.assert_called_once()
        original.close.assert_not_called()
        writer.write.assert_not_called()
    asyncio.run(check())


def test_oob_helper_cancelled_while_draining_never_duplicates_socket():
    async def check():
        writer, original, duplicate, _ = fake_writer()
        entered = asyncio.Event()

        async def drain():
            entered.set()
            await asyncio.Event().wait()

        writer.drain.side_effect = drain
        task = asyncio.create_task(core._send_oob(writer))
        try:
            await asyncio.wait_for(entered.wait(), WAIT)
            assert not task.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        original.dup.assert_not_called()
        original.close.assert_not_called()
        duplicate.send.assert_not_called()
        writer.write.assert_not_called()
    asyncio.run(check())


def test_oob_helper_cancelled_while_waiting_removes_writer_and_closes_duplicate(monkeypatch):
    async def check():
        writer, original, duplicate, _ = fake_writer((BlockingIOError(),))
        loop = WritableLoop(asyncio.get_running_loop(), automatic=False)
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "get_running_loop", lambda: loop)
            task = asyncio.create_task(core._send_oob(writer))
            try:
                await asyncio.wait_for(loop.registered.wait(), WAIT)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert loop.added == loop.removed == [duplicate.fileno()]
        duplicate.close.assert_called_once()
        original.close.assert_not_called()
        duplicate.send.assert_called_once_with(b"\x00", socket.MSG_OOB)
        callback, args = loop.callbacks[0]
        callback(*args)                 # 取消后的延迟通知不能再完成 cancelled future。
        writer.write.assert_not_called()
    asyncio.run(check())


@pytest.mark.parametrize("phase", ["buffer", "writable"])
def test_oob_helper_deadline_bounds_buffer_and_writable_wait(monkeypatch, phase):
    async def check():
        writer, original, duplicate, _ = fake_writer((BlockingIOError(),))
        if phase == "buffer":
            writer.transport.get_write_buffer_size.return_value = 1
        loop = WritableLoop(asyncio.get_running_loop(), automatic=False)
        started = loop.loop.time()
        with monkeypatch.context() as patch:
            patch.setattr(core, "CONNECT_TIMEOUT", 0.02)
            patch.setattr(asyncio, "get_running_loop", lambda: loop)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(core._send_oob(writer), WAIT)
        assert loop.loop.time() - started < WAIT / 2, "触发了测试兜底超时，而非 helper 的期限"
        if phase == "buffer":
            original.dup.assert_not_called()
            duplicate.close.assert_not_called()
            assert loop.added == loop.removed == []
        else:
            assert loop.added == loop.removed == [duplicate.fileno()]
            duplicate.close.assert_called_once()
        original.close.assert_not_called()
        writer.write.assert_not_called()
    asyncio.run(check())


@pytest.mark.parametrize(("outcome", "error"), [
    (OSError("urgent refused"), OSError),
    (0, ConnectionError),
])
def test_oob_helper_propagates_send_errors_without_plain_fallback(outcome, error):
    async def check():
        writer, original, duplicate, _ = fake_writer((outcome,))
        with pytest.raises(error):
            await core._send_oob(writer)
        duplicate.send.assert_called_once_with(b"\x00", socket.MSG_OOB)
        duplicate.close.assert_called_once()
        original.close.assert_not_called()
        writer.write.assert_not_called()
    asyncio.run(check())


def test_oob_helper_rejects_missing_transport_socket_without_writing():
    async def check():
        writer, original, duplicate, _ = fake_writer()
        writer.get_extra_info.return_value = None
        with pytest.raises(OSError, match="OOB"):
            await core._send_oob(writer)
        original.dup.assert_not_called()
        duplicate.send.assert_not_called()
        writer.write.assert_not_called()
    asyncio.run(check())
