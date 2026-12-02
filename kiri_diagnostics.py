"""显式调用的 TCP/TLS 诊断；只报告连接事实，不发送应用请求。"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import ssl
from contextlib import suppress
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Literal

from kiri_config import RouteConfig, ServiceConfig

_LOCAL_TLS_LABEL = "经 Kiri 本地入口 / TLS 带 SNI"


@dataclass(frozen=True)
class ProbeResult:
    label: str
    status: Literal["成功", "超时", "证书错误", "失败", "跳过"]
    elapsed_ms: float
    detail: str


@dataclass(frozen=True)
class DiagnosticReport:
    service: str
    host: str
    port: int
    target: str
    results: tuple[ProbeResult, ...]
    route: str = ""

    @property
    def ok(self) -> bool:
        """仅本地 Kiri 入口完成带 SNI 的 TLS 认证才算诊断通过。"""
        return bool(self.results and self.results[-1].label == _LOCAL_TLS_LABEL
                    and self.results[-1].status == "成功")

    def __str__(self) -> str:
        lines = [f"诊断报告：服务 [{self.service}]"]
        if self.route:
            lines.append(f"路由：{self.route}")
        lines.extend((
            f"请求目标：{_endpoint(self.host, self.port)}",
            f"配置主上游：{self.target}",
        ))
        for result in self.results:
            lines.append(f"{result.label}：{result.status}（{result.elapsed_ms:.1f} ms）")
            lines.append(f"  {result.detail}")
        lines.append("结果仅反映本次连接与握手，不代表应用请求成功或说明网络故障原因。")
        return "\n".join(lines)


def report_to_dict(report: DiagnosticReport) -> dict:
    """返回仅含 JSON 基本类型的报告；不包含配置对象或证书内容。"""
    data = asdict(report)
    data["results"] = list(data["results"])
    data["ok"] = report.ok
    return data


def _endpoint(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class _SocksError(ValueError):
    pass


async def _socks_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                         host: str, port: int) -> None:
    """域名交给 Kiri 路由；精确读取协议字段，把 TLS 留给 start_tls。"""
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    if await reader.readexactly(2) != b"\x05\x00":
        raise _SocksError("SOCKS5 入口未接受无认证方法")
    encoded = host.encode("idna")
    writer.write(b"\x05\x01\x00\x03" + bytes((len(encoded),))
                 + encoded + port.to_bytes(2, "big"))
    await writer.drain()
    version, reply, reserved, atyp = await reader.readexactly(4)
    if version != 5 or reserved != 0:
        raise _SocksError("SOCKS5 CONNECT 回复版本或保留字段无效")
    if reply:
        reason = {
            1: "一般故障", 2: "规则拒绝", 3: "网络不可达", 4: "主机不可达",
            5: "连接被拒绝", 6: "TTL 到期", 7: "不支持的命令", 8: "不支持的地址类型",
        }.get(reply, "未知错误")
        raise _SocksError(f"SOCKS5 CONNECT 失败（REP={reply}，{reason}）")
    if atyp in (1, 4):
        await reader.readexactly((4 if atyp == 1 else 16) + 2)
    elif atyp == 3:
        length = (await reader.readexactly(1))[0]
        if not length:
            raise _SocksError("SOCKS5 CONNECT 回复地址为空")
        await reader.readexactly(length + 2)
    else:
        raise _SocksError("SOCKS5 CONNECT 回复地址类型无效")


async def _close(writer: asyncio.StreamWriter | None, deadline: float) -> None:
    if writer is None:
        return
    # 不等待对端的 TLS close_notify；探测无应用数据需要继续排空。
    with suppress(OSError):
        writer.close()
    writer.transport.abort()
    # 取走流的关闭异常；取消和超时后 transport 也已立即停止。
    with suppress(OSError):
        async with asyncio.timeout_at(min(deadline, asyncio.get_running_loop().time() + 0.1)):
            await writer.wait_closed()


async def _probe(label: str, target: str, port: int, *, timeout: float,
                 context: ssl.SSLContext | None = None, sni: str = "",
                 socks_host: str = "", socks_port: int = 0) -> ProbeResult:
    started = perf_counter()
    deadline = asyncio.get_running_loop().time() + timeout
    writer = None
    phase = "TCP 建连"
    endpoint = _endpoint(target, port)
    status = "成功"
    if context is None:
        detail = "TCP 建连成功"
    elif sni:
        detail = f"TLS 握手和证书主机名认证成功；SNI={sni}"
    else:
        detail = "TLS 握手成功；未发送 SNI，仅握手，不做证书或主机名认证"
    try:
        async with asyncio.timeout_at(deadline):
            reader, writer = await asyncio.open_connection(target, port)
            if socks_host:
                phase = "SOCKS5 CONNECT"
                await _socks_connect(reader, writer, socks_host, socks_port)
            if context is not None:
                phase = "TLS 握手"
                await writer.start_tls(
                    context, server_hostname=sni, ssl_handshake_timeout=timeout)
    except TimeoutError:
        status, detail = "超时", f"{phase} 超时（本项总期限 {timeout:g} 秒）"
    except ssl.SSLCertVerificationError:
        status, detail = "证书错误", "TLS 证书信任或主机名校验失败"
    except ssl.SSLError:
        status, detail = "失败", "TLS 握手失败"
    except _SocksError as exc:
        status, detail = "失败", str(exc)
    except EOFError:
        status, detail = "失败", f"{phase} 完成前连接关闭"
    except OSError as exc:
        status = "失败"
        detail = f"{phase} 失败（{type(exc).__name__}，errno={exc.errno}）"
    finally:
        await _close(writer, deadline)
    return ProbeResult(
        label, status, (perf_counter() - started) * 1000, f"{detail}；连接端点={endpoint}")


def _select_route(service: ServiceConfig, route: RouteConfig | str | None) -> RouteConfig | None:
    available = tuple(item for item in service.routes if item.enabled)
    if route is None:
        if service.routes and not available:
            raise ValueError("服务没有启用的诊断路由")
        return available[0] if available else None
    if not isinstance(route, (str, RouteConfig)):
        raise ValueError("诊断 route 应为启用规则的标识或 RouteConfig")
    name = route if isinstance(route, str) else route.name
    for item in available:
        if item.name == name:
            return item
    raise ValueError(f"诊断路由 {name!r} 不存在或未启用")


def _sni_host(value: str) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        value = value.encode("idna").decode("ascii").lower().removesuffix(".")
        ipaddress.ip_address(value)
    except UnicodeError:
        return ""
    except ValueError:
        if (len(value) <= 253
                and all(label and len(label) <= 63
                        and not label.startswith("-") and not label.endswith("-")
                        and all(char in "abcdefghijklmnopqrstuvwxyz0123456789-" for char in label)
                        for label in value.split("."))):
            return value
    return ""


async def diagnose(service: ServiceConfig, route: RouteConfig | str | None = None, *,
                   timeout: float = 5.0) -> DiagnosticReport:
    """按候选顺序诊断；auto/tls 且有精确域名时才发送 TLS。

    各探测从 TCP 建连到 SOCKS/TLS 握手共享一个独立的 timeout，取消向上传播。
    route 为启用路由的名称或对象；未指定时选择第一条启用路由。
    """
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("诊断 timeout 应为有限的正数秒数")
    selected = _select_route(service, route)
    source = selected or service
    requested_host = source.match_host or source.target_host
    sni = _sni_host(requested_host)
    host = sni or requested_host
    port = source.target_port
    target = source.target_host
    target_port = source.target_port
    route_name = selected.name if selected is not None else ""
    mode = source.mode
    unsupported = ""
    if mode not in ("auto", "tls"):
        unsupported = f"模式 {mode!r} 不支持 TLS 诊断；只检查候选上游 TCP"
    elif service.protocol not in ("tcp", "socks5"):
        unsupported = f"协议 {service.protocol!r} 不支持 TLS 诊断；只检查候选上游 TCP"
    elif not sni:
        unsupported = "缺少可用于精确 SNI 和主机名认证的域名；只检查候选上游 TCP"
    if not target:
        raise ValueError("诊断路由缺少主上游目标")
    if not unsupported:
        verified = ssl.create_default_context()
        no_sni = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        no_sni.check_hostname = False
        no_sni.verify_mode = ssl.CERT_NONE
    results = []
    candidates = (target, *source.fallback_hosts)
    for index, candidate in enumerate(candidates):
        name = "主上游" if index == 0 else f"备用上游 {index}"
        prefix = f"直连{name} {_endpoint(candidate, target_port)}"
        results.append(await _probe(
            f"{prefix} / TCP", candidate, target_port, timeout=timeout))
        if unsupported:
            results.extend((
                ProbeResult(f"{prefix} / TLS 带 SNI", "跳过", 0.0, unsupported),
                ProbeResult(f"{prefix} / TLS 无 SNI（仅握手，不做认证）",
                            "跳过", 0.0, unsupported),
            ))
        else:
            results.append(await _probe(
                f"{prefix} / TLS 带 SNI", candidate, target_port, timeout=timeout,
                context=verified, sni=host))
            results.append(await _probe(
                f"{prefix} / TLS 无 SNI（仅握手，不做认证）",
                candidate, target_port, timeout=timeout, context=no_sni))
    if unsupported:
        results.append(ProbeResult(_LOCAL_TLS_LABEL, "跳过", 0.0, unsupported))
    else:
        results.append(await _probe(
            _LOCAL_TLS_LABEL, "127.0.0.1", service.listen_port, timeout=timeout,
            context=verified, sni=host,
            socks_host=host if service.protocol == "socks5" else "", socks_port=port))
    return DiagnosticReport(
        service.name, host, port, _endpoint(target, target_port), tuple(results), route_name)
