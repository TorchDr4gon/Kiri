"""无认证 SOCKS5 TCP CONNECT 握手；不读取或转发应用数据。"""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import socket
from contextlib import suppress
from dataclasses import dataclass


@dataclass(frozen=True)
class SocksRequest:
    host: str
    port: int
    is_ip: bool


class SocksHandshakeError(ValueError):
    def __init__(self, message: str, response: bytes | None = None):
        super().__init__(message)
        self.response = response


def normalize_host(host: str | None) -> str | None:
    """统一大小写、DNS 尾点和 IDNA；拒绝空名称、控制字符及通配符。"""
    if (not isinstance(host, str) or not host
            or any(ord(char) <= 0x20 or ord(char) == 0x7f or char.isspace()
                   for char in host)):
        return None
    try:
        normalized = host.encode("idna").decode("ascii").lower().removesuffix(".")
    except UnicodeError:
        return None
    labels = normalized.split(".")
    if (not normalized or len(normalized) > 253
            or any(not label or len(label) > 63 for label in labels)
            or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-_."
                   for char in normalized)):
        return None
    return normalized


def reply_bytes(code: int, bound=None) -> bytes:
    """BND 使用真实上游连接的本地端点；失败时为 0.0.0.0:0。"""
    try:
        address = ipaddress.ip_address(bound[0])
        port = bound[1]
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("invalid bound port")
    except (TypeError, ValueError, IndexError):
        address, port = ipaddress.IPv4Address("0.0.0.0"), 0
    atyp = 1 if address.version == 4 else 4
    return bytes((5, code, 0, atyp)) + address.packed + port.to_bytes(2, "big")


async def send_reply(writer: asyncio.StreamWriter, code: int, bound=None) -> None:
    writer.write(reply_bytes(code, bound))
    await writer.drain()


def connect_reply_code(error: OSError) -> int:
    if isinstance(error, (socket.gaierror, TimeoutError)):
        return 4
    if error.errno == errno.ECONNREFUSED:
        return 5
    if error.errno in (errno.ENETUNREACH, errno.ENETDOWN):
        return 3
    if error.errno in (errno.EHOSTUNREACH, getattr(errno, "EHOSTDOWN", -1),
                       errno.EADDRNOTAVAIL, errno.ETIMEDOUT):
        return 4
    if error.errno in (errno.EACCES, errno.EPERM):
        return 2
    return 1


async def read_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       *, timeout: float) -> SocksRequest:
    """在一个总期限内协商方法并读取请求，应用 payload 留在 reader 中。"""
    method_accepted = False
    try:
        async with asyncio.timeout(timeout):
            version, count = await reader.readexactly(2)
            if version != 5:
                raise SocksHandshakeError("方法协商版本错误", b"\x05\xff")
            methods = await reader.readexactly(count)
            if 0 not in methods:
                raise SocksHandshakeError(
                    "没有可接受的认证方法，当前仅支持无认证 0x00", b"\x05\xff")
            writer.write(b"\x05\x00")
            method_accepted = True
            await writer.drain()

            version, command, reserved, atyp = await reader.readexactly(4)
            if version != 5 or reserved != 0:
                raise SocksHandshakeError("请求版本或保留字段错误", reply_bytes(1))
            if command != 1:
                name = {2: "BIND", 3: "UDP ASSOCIATE"}.get(command, "未知命令")
                raise SocksHandshakeError(
                    f"不支持 {name}，暂只支持 TCP CONNECT，不支持 UDP 转发",
                    reply_bytes(7))
            if atyp in (1, 4):
                size = 4 if atyp == 1 else 16
                host = str(ipaddress.ip_address(await reader.readexactly(size)))
                is_ip = True
            elif atyp == 3:
                length = (await reader.readexactly(1))[0]
                if length == 0:
                    raise SocksHandshakeError("请求域名不能为空", reply_bytes(4))
                encoded = await reader.readexactly(length)
                try:
                    host = normalize_host(encoded.decode("utf-8"))
                except UnicodeDecodeError:
                    host = None
                if host is None:
                    raise SocksHandshakeError("请求域名无效", reply_bytes(4))
                try:
                    host = str(ipaddress.ip_address(host))
                    is_ip = True
                except ValueError:
                    is_ip = False
            else:
                raise SocksHandshakeError("不支持的地址类型 ATYP", reply_bytes(8))
            port = int.from_bytes(await reader.readexactly(2), "big")
            if port == 0:
                raise SocksHandshakeError("请求端口不能为 0", reply_bytes(1))
            return SocksRequest(host, port, is_ip)
    except SocksHandshakeError as exc:
        error = exc
    except asyncio.IncompleteReadError:
        error = SocksHandshakeError(
            "客户端在握手完成前关闭连接",
            reply_bytes(1) if method_accepted else None)
    except TimeoutError:
        error = SocksHandshakeError(
            "握手超时", reply_bytes(1) if method_accepted else None)
    except OSError as exc:
        error = SocksHandshakeError(f"握手连接中断（{type(exc).__name__}）")
    if error.response is not None:
        # 拒绝包不能无限阻塞清理；取消仍传播给中继任务的 finally。
        with suppress(OSError):
            writer.write(error.response)
            await asyncio.wait_for(writer.drain(), min(max(timeout, 0.01), 1.0))
    raise error
