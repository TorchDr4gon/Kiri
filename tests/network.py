"""回环 socket、假上游和连接生命周期辅助代码。"""

import asyncio
import socket
import threading
from contextlib import asynccontextmanager, suppress

import pytest

import kiri_core as core
from kiri_config import Config


@asynccontextmanager
async def socket_listener(accepted):
    """接收原始回环 socket，交由用例安装流或 TLS 协议。"""
    loop = asyncio.get_running_loop()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)

        async def accept():
            while True:
                client, _ = await loop.sock_accept(listener)
                try:
                    accepted(client)
                except BaseException:
                    client.close()
                    raise

        task = asyncio.create_task(accept())
        try:
            yield listener.getsockname()[1]
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def accepted_streams(sock, **options):
    """直接在已接受的 socket 上安装原生流协议；TLS 数据不经过普通读取器。"""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.connect_accepted_socket(lambda: protocol, sock, **options)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            pytest.fail(f"对端提前关闭, 还差 {n - len(buf)} 字节")
        buf += chunk
    return bytes(buf)


class Upstream:
    """假上游：首段阶段紧循环 recv、按块记录收到的字节（依赖 kiri
    块间 gap 区分段落），收满 first_len 字节后进入 echo 模式直到对端关闭。"""

    def __init__(self, first_len: int):
        self.first_len = first_len
        self.chunks = []            # [(块大小, 累积截止偏移)]
        self.first_buf = bytearray()
        self.total = 0
        self.lock = threading.Lock()
        self.lsock = None
        self.port = None

    def start(self):
        self.lsock = socket.socket()
        self.lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(16)
        self.port = self.lsock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def stop(self):
        if self.lsock:
            self.lsock.close()

    def first_done(self) -> bool:
        with self.lock:
            return self.total >= self.first_len

    def snapshot(self):
        with self.lock:
            return list(self.chunks), bytes(self.first_buf)

    def _serve(self):
        while True:
            try:
                conn, _ = self.lsock.accept()
            except OSError:
                return
            threading.Thread(target=self._conn, args=(conn,),
                             daemon=True).start()

    def _conn(self, conn):
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            done_first = False
            while True:
                data = conn.recv(65535)
                if not data:
                    return
                pos = 0
                while pos < len(data):
                    if done_first:
                        conn.sendall(data[pos:])       # echo 阶段
                        pos = len(data)
                        continue
                    take = min(len(data) - pos, self.first_len - self.total)
                    if take <= 0:
                        done_first = True
                        continue
                    with self.lock:
                        self.chunks.append((take, self.total + take))
                        self.first_buf += data[pos:pos + take]
                        self.total += take
                    pos += take
                    if self.total >= self.first_len:
                        done_first = True
                    # 紧循环不 sleep: 靠 kiri 块间 gap 保证每段独立到达,
                    # 上游若 sleep, 相邻段会在内核缓冲里合并成一次 recv
        except OSError:
            pass
        finally:
            conn.close()


async def relay_exchange(upstream_handler, client_handler):
    """用真实回环连接验证单条中继，统一回收处理任务和 socket。"""
    tasks = []

    async def serve_upstream(reader, writer):
        try:
            await upstream_handler(reader, writer)
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def on_upstream(reader, writer):
        tasks.append(asyncio.create_task(serve_upstream(reader, writer)))

    async with await asyncio.start_server(on_upstream, "127.0.0.1", 0) as up:
        up_port = up.sockets[0].getsockname()[1]

        def on_client(reader, writer):
            tasks.append(asyncio.create_task(core._handle_connection(
                reader, writer, "127.0.0.1", up_port, "auto", 0, 1)))

        async with await asyncio.start_server(on_client, "127.0.0.1", 0) as relay:
            port = relay.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                await asyncio.wait_for(client_handler(reader, writer), 3)
                writer.close()
                await writer.wait_closed()
                await asyncio.wait_for(asyncio.gather(*tasks), 1)
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@asynccontextmanager
async def running(*services, verbose=False, log_sink=None):
    """经公共管理器启动测试服务，并限时关闭及检查连接任务。"""
    manager = core.RelayManager(log_sink=log_sink)
    try:
        await manager.apply(Config(tuple(services), verbose=verbose))
        yield manager
    finally:
        await asyncio.wait_for(manager.shutdown(), 3)
    assert not manager.tasks


@asynccontextmanager
async def echo_server(prefix=b"", *, frame_size=None):
    """默认按字节流回显；带前缀时必须显式指定固定帧长度。

    固定帧模式收满 frame_size 字节才回复 prefix + frame，每帧只加一次
    前缀，与 TCP 拆分或合并无关；EOF 时不足一帧的数据不产生回复。
    """
    if frame_size is not None and (type(frame_size) is not int or frame_size <= 0):
        raise ValueError("frame_size 应为正整数")
    if prefix and frame_size is None:
        raise ValueError("带前缀回显必须指定 frame_size，不能依赖 TCP read 边界")
    tasks = set()

    async def echo(reader, writer):
        try:
            while True:
                if frame_size is None:
                    data = await reader.read(65535)
                    if not data:
                        return
                else:
                    try:
                        data = await reader.readexactly(frame_size)
                    except asyncio.IncompleteReadError:
                        return
                writer.write(prefix + data)
                await writer.drain()
        finally:
            await core._close_writers(writer)

    def accepted(reader, writer):
        task = asyncio.create_task(echo(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tuple(tasks), return_exceptions=True)
        await server.wait_closed()


async def exchange(reader, writer, expected=b"ping", payload=b"ping"):
    writer.write(payload)
    await writer.drain()
    received = await asyncio.wait_for(reader.readexactly(len(expected)), 1)
    assert received == expected, (
        f"发送={payload!r} 收到={received!r} 预期={expected!r}")
