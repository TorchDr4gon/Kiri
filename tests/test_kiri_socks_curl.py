"""使用独立 curl 客户端验证 SOCKS5；所有 TCP 流量仅访问 127.0.0.1。"""

import asyncio
import shutil

import pytest

from kiri_config import Config, ServiceConfig
from kiri_core import RelayManager, _close_writers
from .network import free_port
from .helpers import ROOT


def test_curl_socks5_hostname_reaches_pinned_loopback_origin(run_loop):
    curl = shutil.which("curl")
    if curl is None:
        pytest.skip("未安装可用于独立客户端验证的 curl")

    async def check():
        requests = []
        tasks = set()
        body = b"Kiri SOCKS5 loopback OK"

        async def respond(reader, writer):
            try:
                request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
                requests.append(request)
                writer.write(
                    b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
                await writer.drain()
            finally:
                await _close_writers(writer)

        def accepted(reader, writer):
            tasks.add(asyncio.create_task(respond(reader, writer)))

        origin = await asyncio.start_server(accepted, "127.0.0.1", 0)
        target_port = origin.sockets[0].getsockname()[1]
        proxy_port = free_port()
        manager = RelayManager()
        process = None
        try:
            await manager.apply(Config((ServiceConfig(
                "proxy", proxy_port, "127.0.0.1", target_port, "http", 0,
                protocol="socks5", match_host="api.example.test"),)))
            process = await asyncio.create_subprocess_exec(
                curl, "-q", "--noproxy", "",
                "--socks5-hostname", f"127.0.0.1:{proxy_port}",
                "--connect-timeout", "2", "--max-time", "5",
                "--fail", "--silent", "--show-error",
                f"http://api.example.test:{target_port}/proxy-check",
                cwd=ROOT,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await asyncio.wait_for(process.communicate(), 8)
            assert process.returncode == 0, stderr.decode(errors="replace")
            assert stdout == body
            assert len(requests) == 1
            assert requests[0].startswith(b"GET /proxy-check HTTP/1.1\r\n")
            assert (
                f"Host: api.example.test:{target_port}\r\n".encode("ascii")
                in requests[0])
            assert not any(event.level == "ERROR" for event in manager.logs)
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            await manager.shutdown()
            origin.close()
            await origin.wait_closed()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert not manager.tasks

    run_loop(check())
