"""独立的 TLS 分块对照验证；只做握手，不发送或重放应用数据。"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import socket
import ssl
from contextlib import suppress
from dataclasses import dataclass

from kiri_config import DEFAULT_GAP_MS


@dataclass(frozen=True)
class VerificationResult:
    accepted: bool
    detail: str


@dataclass(frozen=True)
class _Outcome:
    status: str
    detail: str
    phase: str


def _normalize(host, port, peer_host, timeout, rounds, gap_ms):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port 应为 1–65535 的整数")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("timeout 应为有限的正数秒数")
    if type(rounds) is not int or rounds < 2:
        raise ValueError("rounds 应为至少 2 轮的整数")
    if type(gap_ms) is not int or gap_ms < 0:
        raise ValueError("gap_ms 应为非负整数")
    if not isinstance(peer_host, str) or "%" in peer_host:
        raise ValueError("peer_host 应为不含作用域的 IP 地址")
    try:
        peer = str(ipaddress.ip_address(peer_host))
    except ValueError as exc:
        raise ValueError("peer_host 应为规范 IP 地址，不能使用域名") from exc
    if not isinstance(host, str) or not host:
        raise ValueError("host 应为用于 SNI 和主机名认证的精确域名")
    try:
        name = host.encode("idna").decode("ascii").lower().removesuffix(".")
    except UnicodeError as exc:
        raise ValueError("host 应为合法的精确域名") from exc
    if (not name or len(name) > 253
            or any(not label or len(label) > 63
                   or label.startswith("-") or label.endswith("-")
                   or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-"
                          for char in label)
                   for label in name.split("."))):
        raise ValueError("host 应为合法的精确域名，不能包含通配符或 URL")
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return name, peer
    raise ValueError("host 应为精确域名，不能使用 IP 代替 SNI")


def _abort(writer):
    with suppress(OSError):
        writer.close()
    writer.transport.abort()


async def _close_stream(writer, deadline):
    if writer is None:
        return
    _abort(writer)
    with suppress(OSError):
        async with asyncio.timeout_at(min(
                deadline, asyncio.get_running_loop().time() + 0.1)):
            await writer.wait_closed()


class _Relay:
    def __init__(self, peer, port, gap_ms):
        self.peer, self.port, self.gap_ms = peer, port, gap_ms
        self.server = None
        self.tasks = set()
        self.writers = set()
        self.errors = []
        self.closing = False

    async def start(self):
        self.server = await asyncio.start_server(
            self.accepted, "127.0.0.1", 0,
            family=socket.AF_INET, start_serving=False)
        await self.server.start_serving()
        return self.server.sockets[0].getsockname()[1]

    def accepted(self, reader, writer):
        if self.closing:
            _abort(writer)
            return
        self.writers.add(writer)
        task = asyncio.create_task(
            self.serve(reader, writer), name="kiri-learning-probe-relay")
        self.tasks.add(task)

        def finished(done):
            self.tasks.discard(done)
            if not done.cancelled():
                error = done.exception()
                if error is not None:
                    self.errors.append(type(error).__name__)

        task.add_done_callback(finished)

    async def serve(self, reader, writer):
        try:
            # core 的学习引擎会调用此模块；实际接受探测连接后才导入。
            from kiri_core import _handle_connection

            await _handle_connection(
                reader, writer, self.peer, self.port, "tls", self.gap_ms, 0,
                protocol="tcp", desync="none", routes=(), fallback_hosts=())
        finally:
            _abort(writer)
            self.writers.discard(writer)

    async def close(self):
        self.closing = True
        if self.server is not None:
            self.server.close()
        for writer in tuple(self.writers):
            _abort(writer)
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        try:
            async with asyncio.timeout(0.5):
                waits = list(tasks)
                if self.server is not None:
                    waits.append(self.server.wait_closed())
                if waits:
                    await asyncio.gather(*waits, return_exceptions=True)
        except TimeoutError:
            return False
        return not self.errors


async def _probe(host, peer, port, context, *, fragmented, timeout, gap_ms):
    deadline = asyncio.get_running_loop().time() + timeout
    writer = None
    relay = _Relay(peer, port, gap_ms) if fragmented else None
    phase = "tcp"
    labels = {"tcp": "TCP 建连", "tls": "TLS 握手", "relay": "内部探测中继启动"}
    outcome = _Outcome("成功", "TLS 握手和证书主机名认证完成", "tls")
    try:
        async with asyncio.timeout_at(deadline):
            destination, destination_port = peer, port
            if relay is not None:
                phase = "relay"
                destination_port = await relay.start()
                destination = "127.0.0.1"
                phase = "tcp"
            _, writer = await asyncio.open_connection(destination, destination_port)
            phase = "tls"
            await writer.start_tls(
                context, server_hostname=host, ssl_handshake_timeout=timeout)
    except TimeoutError:
        outcome = _Outcome("超时", f"{labels[phase]}超过本项总期限", phase)
    except ssl.SSLCertVerificationError:
        outcome = _Outcome("证书错误", "证书信任或精确主机名认证失败", phase)
    except (ssl.SSLEOFError, ssl.SSLZeroReturnError, EOFError):
        outcome = _Outcome("传输失败", f"{labels[phase]}认证完成前连接关闭", phase)
    except ssl.SSLError:
        outcome = _Outcome("TLS失败", "TLS 协议握手失败，不能作为传输失败对照", phase)
    except OSError as exc:
        outcome = _Outcome(
            "传输失败", f"{labels[phase]}发生传输错误（{type(exc).__name__}）", phase)
    finally:
        try:
            await _close_stream(writer, deadline)
        finally:
            if relay is not None and not await relay.close():
                outcome = _Outcome("本地失败", "内部探测中继清理失败或超过清理期限", "relay")
    return outcome


async def verify_fragmentation(host: str, port: int, peer_host: str, *,
                               timeout=5.0, rounds=2,
                               gap_ms=DEFAULT_GAP_MS) -> VerificationResult:
    """固定 IP/端口逐轮比较直连和分块 TLS；至少两轮全部符合才接受。

    仅 TCP 建连成功之后的 TLS 超时或传输失败可作为直连对照。
    每项包含中继准备、TCP 建连和认证握手的单独总期限，流关闭最多另等
    0.1 秒，中继退出最多另等 0.5 秒。取消向上传播。无效参数不发起连接。
    """
    try:
        host, peer = _normalize(host, port, peer_host, timeout, rounds, gap_ms)
    except (ValueError, OverflowError) as exc:
        return VerificationResult(False, f"验证参数无效：{exc}")
    try:
        context = ssl.create_default_context()
    except (OSError, ValueError) as exc:
        return VerificationResult(False, f"无法初始化 TLS 认证（{type(exc).__name__}）")
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        return VerificationResult(False, "TLS 上下文未启用证书及主机名认证，未进行验证")
    notes = []
    for number in range(1, rounds + 1):
        direct = await _probe(
            host, peer, port, context, fragmented=False,
            timeout=timeout, gap_ms=gap_ms)
        if direct.status == "成功":
            return VerificationResult(
                False, f"第 {number} 轮直连 TLS 已认证成功，不满足学习条件")
        if direct.phase != "tls":
            return VerificationResult(
                False, f"第 {number} 轮直连未完成 TCP 建连，不能作为 TLS 分块对照："
                + direct.detail)
        if direct.status not in ("超时", "传输失败"):
            return VerificationResult(
                False, f"第 {number} 轮直连未满足对照条件：{direct.detail}")
        fragmented = await _probe(
            host, peer, port, context, fragmented=True,
            timeout=timeout, gap_ms=gap_ms)
        if fragmented.status != "成功":
            return VerificationResult(
                False, f"第 {number} 轮分块 TLS 未完成认证：{fragmented.detail}")
        notes.append(f"第 {number} 轮直连{direct.status}、分块认证成功")
    endpoint = f"[{peer}]:{port}" if ":" in peer else f"{peer}:{port}"
    return VerificationResult(
        True, f"同一目标 {endpoint} 连续 {rounds} 轮满足对照条件："
        + "；".join(notes) + f"；精确 SNI 和认证主机名为 {host}，未发送应用数据")
