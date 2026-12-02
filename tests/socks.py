"""SOCKS5 客户端、协议断言和阻止外部连接的测试桩。"""

import asyncio
import ipaddress
import socket
from contextlib import asynccontextmanager, suppress
from typing import NamedTuple

import pytest

from kiri_config import ServiceConfig
from .network import free_port


MATCH_HOST = "uu.socks.test"
OTHER_HOST = "other.socks.test"
LOOPBACK = "127.0.0.1"
WAIT = 2
REAL_OPEN_CONNECTION = asyncio.open_connection


def socks_service(target_port, *, listen_port=None, name="socks",
                  mode="tls", gap_ms=0, match_host=MATCH_HOST):
    if listen_port is None:
        listen_port = free_port()
        while listen_port == target_port:
            listen_port = free_port()
    return ServiceConfig(
        name, listen_port, LOOPBACK, target_port, mode=mode, gap_ms=gap_ms,
        protocol="socks5", match_host=match_host)


def request(host, port, *, command=1, version=5, reserved=0):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        encoded = host.encode("ascii")
        assert 0 < len(encoded) <= 255
        destination = b"\x03" + bytes([len(encoded)]) + encoded
    else:
        destination = bytes([1 if address.version == 4 else 4]) + address.packed
    return bytes([version, command, reserved]) + destination + port.to_bytes(2, "big")


async def read_exact(reader, size):
    return await asyncio.wait_for(reader.readexactly(size), WAIT)


class Reply(NamedTuple):
    code: int
    host: str
    port: int


async def read_reply(reader):
    version, code, reserved, atyp = await read_exact(reader, 4)
    assert version == 5
    assert reserved == 0
    if atyp == 1:
        host = str(ipaddress.IPv4Address(await read_exact(reader, 4)))
    elif atyp == 4:
        host = str(ipaddress.IPv6Address(await read_exact(reader, 16)))
    elif atyp == 3:
        length = (await read_exact(reader, 1))[0]
        host = (await read_exact(reader, length)).decode("ascii")
    else:
        pytest.fail(f"SOCKS 回复包含非法 ATYP: {atyp}")
    port = int.from_bytes(await read_exact(reader, 2), "big")
    return Reply(code, host, port)


async def negotiate(reader, writer):
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    assert await read_exact(reader, 2) == b"\x05\x00"


async def close_writer(writer):
    writer.close()
    with suppress(OSError):
        await asyncio.wait_for(writer.wait_closed(), WAIT)


async def eventually(predicate):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT
    while not predicate():
        assert loop.time() < deadline, "连接任务没有在期限内清理"
        await asyncio.sleep(0.005)


@asynccontextmanager
async def client(port):
    reader, writer = await REAL_OPEN_CONNECTION(LOOPBACK, port)
    sock = writer.get_extra_info("socket")
    if sock is not None:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        yield reader, writer
    finally:
        await close_writer(writer)


@asynccontextmanager
async def tunnel(service, host, port, *, initial=b""):
    async with client(service.listen_port) as (reader, writer):
        await negotiate(reader, writer)
        writer.write(request(host, port) + initial)
        await writer.drain()
        reply = await read_reply(reader)
        assert reply.code == 0
        yield reader, writer, reply


class RecordedWriter:
    """包装公开 StreamWriter；记录的是 write 调用，不推断 TCP 报文边界。"""

    def __init__(self, host, port, writer):
        self.destination = (host, port)
        self.bound = writer.get_extra_info("sockname")
        self.writer = writer
        self.writes = []
        self.times = []

    def write(self, data):
        self.writes.append(bytes(data))
        self.times.append(asyncio.get_running_loop().time())
        return self.writer.write(data)

    def __getattr__(self, name):
        return getattr(self.writer, name)


class LocalConnector:
    """阻止 DNS 和外部 socket；记录逻辑目的地及真实 BND 地址。"""

    def __init__(self, ports, *, routes=(), blocked=False):
        self.ports = set(ports)
        self.routes = {host: LOOPBACK for host in routes}
        self.calls = []
        self.connections = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not blocked:
            self.release.set()

    async def __call__(self, host, port, *args, **kwargs):
        assert host == LOOPBACK or host in self.routes, (
            f"测试拒绝解析或连接未登记地址: {host!r}:{port}")
        assert port in self.ports, f"测试拒绝连接未登记端口: {port}"
        self.calls.append((host, port))
        self.entered.set()
        await self.release.wait()
        kwargs["family"] = socket.AF_INET  # 模拟 IPv6 请求也只建立 IPv4 回环连接。
        reader, writer = await REAL_OPEN_CONNECTION(
            self.routes.get(host, LOOPBACK), port, *args, **kwargs)
        record = RecordedWriter(host, port, writer)
        self.connections.append(record)
        return reader, record


@asynccontextmanager
async def upstream(handler):
    """有欢迎消息和半关闭语义的回环目标，回收全部任务并报告处理异常。"""
    tasks, writers, errors = set(), set(), []

    async def serve(reader, writer):
        writers.add(writer)
        try:
            await handler(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors.append(exc)
        finally:
            writers.discard(writer)
            await close_writer(writer)

    def accept(reader, writer):
        task = asyncio.create_task(serve(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    server = await asyncio.start_server(accept, LOOPBACK, 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tuple(tasks), return_exceptions=True)
    assert not errors, errors
