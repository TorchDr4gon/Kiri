"""Kiri 的协议解析、分块与异步中继；不依赖终端界面。"""

from __future__ import annotations

import asyncio
import errno
import itertools
import signal
import socket
import sys
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace

from kiri_config import DESYNC_MODES, PROTOCOLS, Config, ConfigStore, ServiceConfig
from kiri_learning import LearningEngine, LearningEvidence
from kiri_socks import (
    SocksHandshakeError, connect_reply_code, normalize_host, read_request, send_reply,
)

try:
    import uvloop
except Exception:
    uvloop = None

LISTEN_HOST = "127.0.0.1"     # 监听一律绑定回环
LOG_BUFFER_LIMIT = 1000       # 内存和界面保留的日志条数
BACKLOG = 128                 # 监听队列长度
CONNECT_TIMEOUT = 10.0        # 连接真实目标的超时（秒）
SOCKS_HANDSHAKE_TIMEOUT = 10.0  # 方法协商及 CONNECT 请求共用的总期限（秒）
FIRST_WAIT = 5.0              # 首段数据总等待超时（秒）
LEARNING_RESPONSE_TIMEOUT = 3.0  # 完整 ClientHello 发出后的首响应观察期限
FIRST_RECV = 16384            # 首段单次 read 上限（16KB）
TLS_RECORD_MAX = 16384        # TLS record 载荷上限（16KB）
HTTP_HEAD_MAX = 16384         # HTTP 头部收集上限（16KB）
PUMP_RECV = 65535             # 泵阶段单次 read 大小
SHUTDOWN_DEADLINE = 5.0       # 退出时等待存量连接的总时限（秒）
TLS_CONTENT_HANDSHAKE = 0x16  # TLS record 类型: handshake
TLS_EXT_SERVER_NAME = 0x0000  # TLS 扩展类型: server_name（SNI）
CRLF_CRLF = b"\r\n\r\n"       # HTTP 头部结束标记


def parse_client_hello(data: bytes) -> dict | None:
    """解析 TLS record 开头的 ClientHello；不是 ClientHello / 越界 /
    长度不够时返回 None，绝不抛异常。record_end = 5 + record 载荷长度，
    host_start 是域名首字节在 data 中的绝对下标。
    """
    try:
        n = len(data)
        if n < 5 or data[0] != TLS_CONTENT_HANDSHAKE:   # record 头 5B
            return None
        rec_len = (data[3] << 8) | data[4]
        if rec_len < 4:
            return None                 # 连 handshake 头（4B）都放不下
        record_end = 5 + rec_len
        if record_end > n:
            return None                 # record 未收满
        if data[5] != 0x01:             # handshake type 必须 0x01
            return None
        hs_end = 9 + ((data[6] << 16) | (data[7] << 8) | data[8])
        if hs_end > record_end:
            return None                 # handshake 越出 record
        pos = 9

        def take(k: int) -> bytes:      # 顺序读 k 字节并前移 pos；越界即失败
            nonlocal pos
            if pos + k > hs_end:
                raise ValueError("truncated")
            v = data[pos:pos + k]
            pos += k
            return v

        take(2)                         # client_version
        take(32)                        # random
        # 先读取长度再移动；pos += take(...) 会覆盖 take 对 pos 的更新。
        sid_len = take(1)[0]            # session_id
        pos += sid_len
        cs_len = int.from_bytes(take(2), "big")  # cipher_suites
        pos += cs_len
        comp_len = take(1)[0]           # compression 长度字节
        pos += comp_len
        ext_total = int.from_bytes(take(2), "big")      # 扩展区总长
        ext_end = pos + ext_total
        if ext_end > hs_end:
            return None                 # 扩展区越界
        sni = host_start = host_len = None
        while pos + 4 <= ext_end:       # 逐个扩展: type 2B + len 2B + body
            etype = int.from_bytes(data[pos:pos + 2], "big")
            elen = int.from_bytes(data[pos + 2:pos + 4], "big")
            body = pos + 4
            if body + elen > ext_end:
                return None             # 扩展体越界
            if etype == TLS_EXT_SERVER_NAME and host_start is None:
                # SNI body: list_len 2B + name_type 1B(0x00) + host_len 2B + host
                b = body
                list_end = b + 2 + int.from_bytes(data[b:b + 2], "big")
                if (list_end > body + elen or b + 5 > list_end
                        or data[b + 2] != 0x00):
                    return None         # SNI 结构非法
                hlen = int.from_bytes(data[b + 3:b + 5], "big")
                if b + 5 + hlen > list_end:
                    return None         # 域名越出列表
                host_start, host_len = b + 5, hlen
                if hlen > 0:
                    try:
                        sni = data[b + 5:b + 5 + hlen].decode("ascii")
                    except UnicodeDecodeError:
                        sni = None
            pos = body + elen
        return {"record_end": record_end, "sni": sni,
                "host_start": host_start, "host_len": host_len}
    except Exception:
        return None                     # 任何意外都按解析失败处理


def find_http_host(data: bytes) -> tuple[int, int] | None:
    """在 HTTP 头里定位 Host 头的值，返回 (start, length)；找不到返回 None。"""
    try:
        header_end = data.find(CRLF_CRLF)
        n = len(data) if header_end < 0 else header_end
        low = data[:n].lower()          # 正文不参与匹配，也不复制为小写
        search = 0
        while True:
            i = low.find(b"host:", search)
            if i < 0:
                return None
            if i == 0 or low[i - 1] == 0x0A:    # 只认行首的 Host:
                s = e = i + 5
                while e < n and data[e] not in (0x0D, 0x0A):
                    e += 1              # 值到行尾为止
                while s < e and data[s] in (0x20, 0x09):
                    s += 1              # 去前导空白
                while e > s and data[e - 1] in (0x20, 0x09):
                    e -= 1              # 去尾部空白
                if e > s:
                    return s, e - s
            search = i + 1
    except Exception:
        return None


def split_points(data: bytes, plan_info: dict) -> list[int]:
    """首段内的切分下标（不含 0 与末尾），严格递增且全部 < len(data)。
    plan_info: {"kind": "tls"|"http"|"raw", "host_start": ..., "host_len": ...}；
    TLS/HTTP 且 host_len >= 2 时在域名中点多切一刀，否则退化为 [1, 2]。
    """
    n = len(data)
    points: list[int] = []

    def _add(p) -> None:                # 维持不变量: 在 (0, n) 内且严格递增
        if isinstance(p, int) and 0 < p < n and (not points or p > points[-1]):
            points.append(p)

    _add(1)                             # 第 0 字节单独一块
    _add(2)                             # 第 1 字节单独一块
    kind = plan_info.get("kind") if isinstance(plan_info, dict) else None
    if kind in ("tls", "http"):
        hs = plan_info.get("host_start")
        hl = plan_info.get("host_len")
        if isinstance(hs, int) and isinstance(hl, int) and hl >= 2:
            _add(hs + hl // 2)          # 域名值中点
    return points


def format_endpoint(host: str, port: int | str) -> str:
    """显示主机及端口，IPv6 地址使用方括号。"""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _connection_error_reason(error: OSError, stage: str) -> str:
    """用于简洁日志的稳定原因；异常原文仍由原始事件保存。"""
    if isinstance(error, socket.gaierror):
        return "DNS失败"
    if isinstance(error, TimeoutError) or error.errno == errno.ETIMEDOUT:
        return "TCP建连超时" if stage == "上游建连" else "超时"
    if isinstance(error, ConnectionRefusedError) or error.errno == errno.ECONNREFUSED:
        return "连接被拒绝"
    if isinstance(error, ConnectionResetError) or error.errno == errno.ECONNRESET:
        return "对端重置"
    if isinstance(error, ConnectionAbortedError) or error.errno == errno.ECONNABORTED:
        return "连接中止"
    if isinstance(error, BrokenPipeError) or error.errno == errno.EPIPE:
        return "连接已断开"
    if error.errno in (errno.ENETUNREACH, errno.ENETDOWN):
        return "网络不可达"
    if error.errno in (errno.EHOSTUNREACH, getattr(errno, "EHOSTDOWN", -1)):
        return "目标不可达"
    if error.errno in (errno.EACCES, errno.EPERM):
        return "连接被禁止"
    return "连接失败" if stage == "上游建连" else "数据转发失败"


def _service_log_fields(service: ServiceConfig) -> dict[str, str]:
    return {
        "入口": format_endpoint(LISTEN_HOST, service.listen_port),
        "协议": service.protocol,
        "目标": (format_endpoint(service.target_host, service.target_port)
               if service.target_host else "请求目标"),
        "mode": service.mode,
        "gap": f"{service.gap_ms}ms",
        "match_host": service.match_host or "无",
        "desync": service.desync,
        "routes": "; ".join(
            f"{'' if rule.name == format_endpoint(rule.match_host, rule.target_port) else rule.name}"
            f"[{'on' if rule.enabled else 'off'}] "
            f"{format_endpoint(rule.match_host, rule.target_port)}→"
            f"{format_endpoint(rule.target_host, rule.target_port)} "
            f"{rule.mode}/{rule.gap_ms}ms/{rule.desync}"
            + (f" fallback={','.join(rule.fallback_hosts)}" if rule.fallback_hosts else "")
            for rule in service.routes) or "无",
        "fallback_hosts": ", ".join(service.fallback_hosts) or "无",
        "learn": "on" if service.learn else "off",
    }


def _matching_route(routes, host, port):
    return next((rule for rule in routes
                 if rule.enabled and rule.target_port == port
                 and normalize_host(rule.match_host) == host), None)


def _detect_kind(first_byte: int, mode: str) -> str:
    """按模式判定首段类型；auto 看首字节（0x16=TLS，可打印 ASCII=HTTP）。"""
    if mode in ("tls", "http", "raw"):
        return mode                     # 强制模式跳过自动判断
    if first_byte == TLS_CONTENT_HANDSHAKE:
        return "tls"
    if 0x20 <= first_byte <= 0x7E:
        return "http"
    return "raw"


def _first_segment_plan(data: bytes, kind: str) -> dict:
    plan_info = {"kind": kind}
    if kind == "tls":
        info = parse_client_hello(data)
        if info:
            plan_info.update(info)
    elif kind == "http":
        host = find_http_host(data)
        if host:
            plan_info["host_start"], plan_info["host_len"] = host
    return plan_info


async def _recv_first_segment(reader: asyncio.StreamReader, mode: str, *,
                              tls_only=False, on_eof=None, timeout=None):
    """缓冲客户端首段并识别类型；首包读坏返回 (None, None)。
    TLS 等收满整个 record（16KB + 5B），HTTP 等 \\r\\n\\r\\n（上限 16KB）；
    总等待 5s；超时/关闭/超限/后续读坏都用已有数据兜底，一个字节不丢；
    raw 不等待，首包立即出段；tls_only 只为 IP 请求检查 TLS SNI，其他内容立即出段。
    """
    loop = asyncio.get_running_loop()
    first_wait = FIRST_WAIT if timeout is None else timeout
    deadline = loop.time() + first_wait
    try:
        chunk = await asyncio.wait_for(reader.read(FIRST_RECV), first_wait)
    except TimeoutError:
        return b"", {"kind": "raw"}     # 一直没数据: 交给泵兜底
    except OSError:
        return None, None               # 首包都没读到, 连接已坏
    if not chunk:
        if on_eof:
            on_eof()
        return b"", {"kind": "raw"}     # 对端未发数据就关闭
    buf = bytearray(chunk)
    kind = ("tls" if buf[0] == TLS_CONTENT_HANDSHAKE else "raw") if tls_only else (
        _detect_kind(buf[0], mode))
    http_search = 0
    while kind != "raw":                # raw 不等待: 首包立即出段
        if kind == "tls":
            if len(buf) >= 5:
                need = 5 + ((buf[3] << 8) | buf[4])
                if need > 5 + TLS_RECORD_MAX or len(buf) >= need:
                    break               # record 收满 / 声称超限不再等
                read_limit = need - len(buf)
            else:
                read_limit = 5 - len(buf)
        else:                           # http
            if (buf.find(CRLF_CRLF, http_search) >= 0
                    or len(buf) >= HTTP_HEAD_MAX):
                break
            http_search = max(0, len(buf) - 3)  # 仅重扫可能跨 read 的分隔符
            read_limit = HTTP_HEAD_MAX - len(buf)
        remain = deadline - loop.time()
        if remain <= 0:
            break                       # 总超时: 用已有数据兜底
        try:
            chunk = await asyncio.wait_for(
                reader.read(min(FIRST_RECV, read_limit)), remain)
        except TimeoutError:
            break
        except OSError:
            break                       # 已缓冲的字节不丢, 直接出段
        if not chunk:
            if on_eof:
                on_eof()
            break                       # 对端关闭
        buf += chunk
    data = bytes(buf)
    return data, _first_segment_plan(data, kind)


async def _pump_one(src: asyncio.StreamReader,
                    dst_w: asyncio.StreamWriter, on_bytes=None, *, on_eof=None,
                    on_error=None) -> None:
    """单向全速转发；EOF 只半关闭该方向，让反向响应继续传输。"""
    while True:
        try:
            data = await src.read(PUMP_RECV)
        except OSError:
            if on_error:
                on_error("read")
            raise
        if not data:
            break
        try:
            dst_w.write(data)
            if on_bytes:
                on_bytes(len(data))
            await dst_w.drain()
        except OSError:
            if on_error:
                on_error("write")
            raise
    if on_eof:
        on_eof()
    try:
        if dst_w.can_write_eof():
            dst_w.write_eof()
            await dst_w.drain()
        else:
            dst_w.close()
    except OSError:
        if on_error:
            on_error("write")
        raise


async def _close_writers(*writers: asyncio.StreamWriter | None) -> None:
    """等待已缓冲数据送完；超时或再次取消时强制释放 transport。"""
    active = [w for w in writers if w is not None]
    for w in active:
        with suppress(Exception):
            w.close()
    closed = False
    try:
        await asyncio.wait_for(asyncio.gather(
            *(w.wait_closed() for w in active), return_exceptions=True),
            SHUTDOWN_DEADLINE)
        closed = True
    except TimeoutError:
        pass
    finally:
        if not closed:
            for w in active:
                with suppress(Exception):
                    w.transport.abort()


def _stop_resources(servers, tasks):
    """同步关闭监听并取消任务，返回限时等待资源关闭的协程。"""
    for server in servers:
        server.close()
    tasks = tuple(tasks)
    for task in tasks:
        task.cancel()

    async def wait_closed():
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(
                *tasks, *(server.wait_closed() for server in servers),
                return_exceptions=True), SHUTDOWN_DEADLINE)

    return wait_closed()


async def _finish_transaction(operation):
    task = asyncio.create_task(operation)
    cancelled = False
    while True:
        try:
            await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _send_oob(writer: asyncio.StreamWriter) -> None:
    """在已排空的普通流后发送一个 urgent 字节；失败时不混入普通数据。"""
    transport_socket = writer.get_extra_info("socket")
    flag = getattr(socket, "MSG_OOB", None)
    if transport_socket is None or flag is None:
        raise OSError("当前连接不支持 TCP OOB")
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(CONNECT_TIMEOUT):
        await writer.drain()
        # drain 只保证低于高水位；uvloop 仍可能持有尚未提交的前缀。
        while writer.transport.get_write_buffer_size():
            await asyncio.sleep(0.001)
        # 独立描述符可等待可写，不占用 asyncio transport 已注册的描述符。
        with transport_socket.dup() as sock:
            sock.setblocking(False)
            while True:
                try:
                    if sock.send(b"\x00", flag) != 1:
                        raise ConnectionError("TCP OOB 字节未发送")
                    return
                except (BlockingIOError, InterruptedError):
                    ready = loop.create_future()

                    def writable():
                        if not ready.done():
                            ready.set_result(None)

                    loop.add_writer(sock.fileno(), writable)
                    try:
                        await ready
                    finally:
                        loop.remove_writer(sock.fileno())


async def _handle_connection(c_reader: asyncio.StreamReader,
                             c_writer: asyncio.StreamWriter,
                             host: str, port: int, mode: str, gap_ms: int,
                             conn_no: int, *, on_up=None, on_down=None,
                             log=None, protocol="tcp", match_host=None,
                             desync="none", routes=(), fallback_hosts=(),
                             observe=None, learning=None, learned_routes=(),
                             learning_service="") -> None:
    r_writer = None
    pumps = []
    socks = protocol == "socks5"
    split_payload = True
    sni_filter = None
    sni_routes = ()
    candidates = tuple(fallback_hosts) if not socks else ()
    started = time.monotonic()
    connection_started = started
    bytes_up = bytes_down = 0
    first_byte_ms = None
    eof_order = []
    phase, result = "入站协议检查", "中断"
    oob_error = None
    learn_collect = learned_selected = False
    learning_host = sni = peer_host = ""
    learning_port = 0
    failure_direction = failure_kind = ""
    response_watchdog = None
    stall_reported = False
    requested_target = format_endpoint(host, port) if host else "请求目标"

    def learning_event(outcome, direction=""):
        learning(LearningEvidence(
            learning_service, learning_host, learning_port, peer_host, sni,
            bytes_up, bytes_down, outcome, direction, learned_selected))

    def cancel_watchdog():
        nonlocal response_watchdog
        if response_watchdog is not None:
            response_watchdog.cancel()
            response_watchdog = None

    def response_stalled():
        nonlocal response_watchdog, stall_reported
        response_watchdog = None
        if bytes_up and not bytes_down:
            stall_reported = True
            learning_event("tls-stall", "upstream-read")

    def transfer_error(direction, operation):
        nonlocal failure_direction
        cancel_watchdog()
        if not failure_direction:
            failure_direction = (
                ("client-read" if operation == "read" else "upstream-write")
                if direction == "up" else
                ("upstream-read" if operation == "read" else "client-write"))

    def notify(**changes):
        if observe is not None:
            return observe(**changes)

    def set_phase(value):
        nonlocal phase
        phase = value
        notify(phase=phase, last_activity=time.monotonic())

    def report_error(message, *, stage=None, reason="连接失败", direction=""):
        if log:
            target = ("配置目标" if phase in ("入站协议检查", "SOCKS5协商")
                      else "目标")
            stage = stage or phase
            context = direction if stage == "转发" and direction else stage
            log("ERROR", f"[conn {conn_no}] {message} 阶段={stage} "
                f"{target}={format_endpoint(host, port) if host else '请求目标'}"
                + (f" 方向={direction}" if direction else ""),
                summary=f"{requested_target} · {context}：{reason}")

    def count_up(size):
        nonlocal bytes_up
        bytes_up += size
        if on_up:
            on_up(size)
        notify(bytes_up=bytes_up, last_activity=time.monotonic())

    def count_down(size):
        nonlocal bytes_down, first_byte_ms
        first_response = size > 0 and bytes_down == 0
        now = time.monotonic()
        bytes_down += size
        if first_byte_ms is None and size:
            first_byte_ms = (now - connection_started) * 1000
        if on_down:
            on_down(size)
        notify(bytes_down=bytes_down, first_byte_ms=first_byte_ms, last_activity=now)
        if first_response:
            cancel_watchdog()
            if stall_reported:
                learning_event("success", "upstream-read")

    def mark_eof(peer):
        if peer not in eof_order:
            eof_order.append(peer)

    def client_eof():
        mark_eof("客户端")

    def upstream_eof():
        mark_eof("上游")
        cancel_watchdog()

    try:
        state = notify(phase=phase, result="进行中",
                       requested="" if socks else format_endpoint(host, port),
                       target=format_endpoint(host, port) if host else "",
                       route="直通" if socks else "tcp", last_activity=started)
        if isinstance(state, ConnectionSnapshot):
            connection_started = state.started_at
        if protocol not in PROTOCOLS:
            result = "失败"
            report_error(f"不支持的入站协议: {protocol}", reason="不支持的入站协议")
            return
        if desync not in DESYNC_MODES:
            result = "失败"
            report_error(f"不支持的 DPI 去同步策略: {desync}", reason="不支持的去同步策略")
            return
        if socks:
            set_phase("SOCKS5协商")
            try:
                request = await read_request(
                    c_reader, c_writer, timeout=SOCKS_HANDSHAKE_TIMEOUT)
            except SocksHandshakeError as exc:
                result = "失败"
                report_error(f"SOCKS5 握手失败: {exc}",
                             reason="握手超时" if str(exc) == "握手超时" else "握手失败")
                return
            requested_target = format_endpoint(request.host, request.port)
            normalized_match = normalize_host(match_host)
            selected_rule = (_matching_route(routes, request.host, request.port)
                             if not request.is_ip else None)
            matched = (not request.is_ip and request.port == port
                       and normalized_match is not None
                       and request.host == normalized_match)
            if selected_rule is None and not matched and not request.is_ip:
                selected_rule = _matching_route(learned_routes, request.host, request.port)
                learned_selected = selected_rule is not None
            learn_collect = (learning is not None and not request.is_ip
                             and (learned_selected or (selected_rule is None and not matched)))
            if learning is not None:
                learning_host, learning_port = request.host, request.port
            route_name = "直通"
            if selected_rule is not None:
                host, port = selected_rule.target_host, selected_rule.target_port
                mode, gap_ms, desync = (
                    selected_rule.mode, selected_rule.gap_ms, selected_rule.desync)
                candidates = tuple(selected_rule.fallback_hosts)
                route_name = (f"自学习:{selected_rule.name}" if learned_selected
                              else selected_rule.name)
            elif matched:
                candidates = tuple(fallback_hosts)
                route_name = "match_host"
            else:
                same_port = request.port == port
                host, port = request.host, request.port
                split_payload = False
                if request.is_ip and same_port and normalized_match is not None:
                    sni_filter = normalized_match
                if request.is_ip:
                    sni_routes = tuple(rule for rule in routes
                                       if rule.enabled and rule.target_port == port)
            notify(requested=format_endpoint(request.host, request.port),
                   target=format_endpoint(host, port), route=route_name,
                   last_activity=time.monotonic())
            if log:
                destination = format_endpoint(host, port)
                requested = format_endpoint(request.host, request.port)
                route = (f"命中{'临时' if learned_selected else ''}规则 "
                         f"{selected_rule.name}，按配置分块" if selected_rule else
                         "命中 match_host，按配置分块" if matched else
                         "IP 直通，等待精确 TLS SNI 匹配" if sni_filter or sni_routes else
                         "直通，不分块")
                log("INFO", f"[conn {conn_no}] SOCKS5 CONNECT 请求 "
                    f"{requested} -> {destination}；{route}", detail=True)
        set_phase("上游建连")
        connect_started = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(CONNECT_TIMEOUT) as budget:
                for index, candidate in enumerate((host, *candidates)):
                    if loop.time() >= budget.when():
                        raise TimeoutError("上游建连总期限已到")
                    host = candidate
                    notify(target=format_endpoint(host, port), last_activity=time.monotonic())
                    try:
                        remaining_candidates = len(candidates) + 1 - index
                        if remaining_candidates > 1:
                            # 给后续候选保留建连时间，黑洞主目标不会耗尽整轮期限。
                            r_reader, r_writer = await asyncio.wait_for(
                                asyncio.open_connection(host, port),
                                (budget.when() - loop.time()) / remaining_candidates)
                        else:
                            r_reader, r_writer = await asyncio.open_connection(host, port)
                    except OSError as exc:
                        if index == len(candidates):
                            raise
                        if log:
                            log("INFO", f"[conn {conn_no}] 上游候选失败 "
                                f"{format_endpoint(host, port)}: {exc!r}；"
                                f"尝试备用 {format_endpoint(candidates[index], port)}")
                    else:
                        if index and log:
                            log("INFO", f"[conn {conn_no}] 备用上游已连接 "
                                f"{format_endpoint(host, port)}")
                        break
        except OSError as exc:
            result = "失败"
            if socks and learning is not None:
                learning_event("connect-failed", "upstream-connect")
                learn_collect = False
            if socks:
                with suppress(OSError):
                    await asyncio.wait_for(
                        send_reply(c_writer, connect_reply_code(exc)),
                        min(CONNECT_TIMEOUT, 1.0))
            prefix = "SOCKS5 上游连接失败" if socks else "连接失败"
            report_error(f"{prefix}: {exc!r}",
                         reason=_connection_error_reason(exc, phase))
            return
        finally:
            notify(connect_ms=(time.monotonic() - connect_started) * 1000)
        if learn_collect:
            peer = r_writer.get_extra_info("peername")
            if isinstance(peer, tuple) and peer:
                peer_host = str(peer[0])
        for w in (c_writer, r_writer):  # NODELAY: 小块 write 直发不聚合
            sock = w.get_extra_info("socket")
            if sock is not None:
                with suppress(OSError):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if socks:
            set_phase("SOCKS5回复")
            # 成功答必须晚于实际建连，并早于反向泵，避免欢迎消息抢在 REP 前面。
            await asyncio.wait_for(
                send_reply(c_writer, 0, r_writer.get_extra_info("sockname")),
                CONNECT_TIMEOUT)
            if log:
                log("INFO", f"[conn {conn_no}] SOCKS5 TCP CONNECT 已建立 "
                    f"{format_endpoint(host, port)}", detail=True)
        set_phase("转发")

        async def outbound() -> None:
            nonlocal oob_error, sni, response_watchdog
            if socks and not split_payload and sni_filter is None:
                if not sni_routes and not learn_collect:
                    await _pump_one(c_reader, r_writer, count_up,
                                    on_eof=client_eof,
                                    on_error=lambda operation: transfer_error("up", operation))
                    return
            if sni_filter is not None or sni_routes or learn_collect:
                first, plan_info = await _recv_first_segment(
                    c_reader, "auto", tls_only=True, on_eof=client_eof,
                    timeout=min(FIRST_WAIT, 0.25)
                    if learn_collect and not learned_selected else None)
            else:
                first, plan_info = await _recv_first_segment(
                    c_reader, mode, on_eof=client_eof)
            if first is None:
                transfer_error("up", "read")
                raise ConnectionError("客户端首段读取失败")
            if learn_collect and plan_info.get("kind") == "tls":
                sni = normalize_host(plan_info.get("sni")) or ""
            should_split = split_payload
            if learned_selected:
                should_split = (plan_info.get("kind") == "tls"
                                and normalize_host(plan_info.get("sni")) == request.host)
            send_mode, send_gap, send_desync = mode, gap_ms, desync
            if sni_filter is not None or sni_routes:
                sni = (normalize_host(plan_info.get("sni"))
                       if plan_info.get("kind") == "tls" else None)
                selected_rule = _matching_route(sni_routes, sni, port) if sni else None
                should_split = selected_rule is not None or (
                    sni is not None and sni == sni_filter)
                if selected_rule is not None:
                    send_mode, send_gap, send_desync = (
                        selected_rule.mode, selected_rule.gap_ms, selected_rule.desync)
                    notify(route=selected_rule.name)
                elif should_split:
                    notify(route="match_host")
                if log:
                    route = (f"TLS SNI 命中规则 {selected_rule.name}，按配置分块"
                             if selected_rule else
                             "TLS SNI 精确命中 match_host，按配置分块" if should_split else
                             "TLS SNI 未命中规则，直通，不分块" if sni_routes and not sni_filter else
                             "TLS SNI 未命中 match_host，直通，不分块")
                    log("INFO", f"[conn {conn_no}] SOCKS5 "
                        f"{format_endpoint(host, port)}；{route}；SNI={sni or '未识别'}",
                        detail=True)
                if should_split and first and send_mode not in ("auto", "tls"):
                    plan_info = _first_segment_plan(first, _detect_kind(first[0], send_mode))
            internal_cuts = split_points(first, plan_info) if should_split else []
            oob_at = (internal_cuts[-1]
                      if send_desync == "oob" and internal_cuts else None)
            cuts = internal_cuts + [len(first)]
            sizes, pos = [], 0
            for i, cut in enumerate(cuts):
                if cut <= pos:
                    continue
                try:
                    r_writer.write(first[pos:cut])
                    count_up(cut - pos)
                    await r_writer.drain()
                except OSError:
                    transfer_error("up", "write")
                    raise
                sizes.append(cut - pos)
                pos = cut
                if cut == oob_at:
                    try:
                        await _send_oob(r_writer)
                    except OSError as exc:
                        oob_error = exc
                        raise
                    if log:
                        log("INFO", f"[conn {conn_no}] TCP OOB 已发送 "
                            f"位置={cut} urgent=1B", detail=True)
                if should_split and i < len(cuts) - 1 and send_gap > 0:
                    await asyncio.sleep(send_gap / 1000.0)
            if should_split and log:
                log("INFO", f"[conn {conn_no}] {format_endpoint(host, port)} 计划={sizes} "
                    f"({plan_info.get('sni') or plan_info.get('kind')}) "
                    f"desync={send_desync}", detail=True)
            if learn_collect and not learned_selected:
                if plan_info.get("kind") != "tls":
                    reason = "未启动首响应观察：非 TLS ClientHello"
                elif len(first) < 5 or len(first) < 5 + int.from_bytes(first[3:5], "big"):
                    reason = "未启动首响应观察：ClientHello 不完整"
                elif not sni:
                    reason = "未启动首响应观察：未识别有效 SNI"
                elif sni != learning_host:
                    reason = "未启动首响应观察：SNI 与请求域名不符"
                elif any(normalize_host(rule.match_host) == learning_host
                         and rule.target_port == learning_port for rule in routes):
                    reason = "未启动首响应观察：手工规则保留目标"
                elif "上游" in eof_order:
                    reason = "未启动首响应观察：上游已结束"
                elif bytes_down:
                    reason = "未启动首响应观察：已收到上游数据"
                elif not peer_host:
                    reason = "未启动首响应观察：实际 peer 未知"
                else:
                    response_watchdog = asyncio.get_running_loop().call_later(
                        LEARNING_RESPONSE_TIMEOUT, response_stalled)
                    reason = f"已启动首响应观察，期限={LEARNING_RESPONSE_TIMEOUT:g}s"
                if log:
                    log("INFO", f"[conn {conn_no}] 学习识别 "
                        f"目标={format_endpoint(learning_host, learning_port)} "
                        f"peer={peer_host or '未知'} "
                        f"SNI={'已识别:' + sni if sni else '未识别'} "
                        f"首段={len(first)}B；{reason}", detail=True)
            await _pump_one(c_reader, r_writer, count_up,
                            on_eof=client_eof,
                            on_error=lambda operation: transfer_error("up", operation))

        pumps = [
            asyncio.create_task(outbound()),
            asyncio.create_task(_pump_one(
                r_reader, c_writer, count_down,
                on_eof=upstream_eof,
                on_error=lambda operation: transfer_error("down", operation))),
        ]                               # 上游欢迎消息自建连起立即回传
        await asyncio.gather(*pumps)
        result = "双向结束"
    except asyncio.CancelledError:
        result = "取消"
        raise
    except OSError as exc:
        result = "异常"
        failure_kind = (
            "timeout" if isinstance(exc, TimeoutError) or exc.errno == errno.ETIMEDOUT else
            "reset" if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                                        BrokenPipeError))
            or exc.errno in (errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE) else "error")
        prefix = "SOCKS5 转发失败" if socks else "转发失败"
        report_error(f"{prefix}: {exc!r}",
                     stage="转发/OOB" if exc is oob_error else phase,
                     reason=_connection_error_reason(exc, phase),
                     direction={
                         "client-read": "读取客户端",
                         "client-write": "回传客户端",
                         "upstream-read": "读取上游",
                         "upstream-write": "发送上游",
                     }.get(failure_direction, ""))
    finally:
        cancel_watchdog()
        try:
            for task in pumps:
                if not task.done():
                    task.cancel()
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
            await _close_writers(c_writer, r_writer)
        finally:
            finished = time.monotonic()
            notify(phase=phase, result=result, bytes_up=bytes_up, bytes_down=bytes_down,
                   first_byte_ms=first_byte_ms, finished_at=finished)
            if learn_collect and not stall_reported:
                outcome = ("cancelled"
                           if result == "取消" or asyncio.current_task().cancelling()
                           else failure_kind or (
                               "eof" if eof_order and eof_order[0] == "上游" else "closed"))
                direction = failure_direction or (
                    "upstream-read" if outcome == "eof" else "")
                learning_event(outcome, direction)
            if log:
                elapsed_ms = (finished - started) * 1000
                eof = "→".join(eof_order) or "无"
                log("INFO", f"[conn {conn_no}] 已关闭 阶段={phase} 结果={result} "
                    f"耗时={elapsed_ms:.0f}ms ↑={bytes_up}B ↓={bytes_down}B "
                    f"EOF顺序={eof}", detail=True)


@dataclass
class ServiceStats:
    accepted: int = 0
    bytes_up: int = 0
    bytes_down: int = 0
    last_error: str = ""


@dataclass
class ServiceRuntime:
    config: ServiceConfig
    stats: ServiceStats
    tasks: set = field(default_factory=set)


@dataclass(frozen=True)
class ServiceSnapshot:
    name: str
    running: bool
    active: int
    accepted: int
    bytes_up: int
    bytes_down: int
    last_error: str


@dataclass(frozen=True)
class ConnectionSnapshot:
    number: int
    service: str
    requested: str
    target: str
    route: str
    phase: str
    result: str
    started_at: float
    connect_ms: float | None
    first_byte_ms: float | None
    bytes_up: int
    bytes_down: int
    last_activity: float
    finished_at: float | None


@dataclass(frozen=True)
class LogEvent:
    sequence: int
    timestamp: str
    level: str
    service: str | None
    message: str
    detail: bool = False
    summary: str = ""

    def __str__(self) -> str:
        return f"{self.timestamp} {self.level} [{self.service or 'kiri'}] {self.message}"


class RelayManager:
    """同一事件循环内控制所有服务；运行配置与文档草稿彼此独立。"""

    def __init__(self, log_sink=None):
        self.config = Config(())
        self.capture_details = False
        self.servers = {}
        self.runtimes = {}
        self.stats = {}
        self.routes = {}
        self.tasks = set()
        self.logs = deque(maxlen=LOG_BUFFER_LIMIT)
        self.started_at = time.monotonic()
        self.bytes_up = 0
        self.bytes_down = 0
        self.accepted = 0
        self._counter = itertools.count(1)
        self._connections: dict[int, ConnectionSnapshot] = {}
        self._finished_connections: deque[ConnectionSnapshot] = deque(maxlen=200)
        self._events = itertools.count(1)
        self._lock = asyncio.Lock()
        self.running = False
        self._closed = False
        self._log_sink = log_sink
        self._learning = LearningEngine(log=self.log)

    def log(self, level: str, message: str, service=None, *, detail=False, summary=""):
        if detail and not self.config.verbose and not self.capture_details:
            return
        now_ms = time.time_ns() // 1_000_000
        timestamp = (time.strftime("%H:%M:%S", time.localtime(now_ms // 1000))
                     + f".{now_ms % 1000:03d}")
        event = LogEvent(next(self._events), timestamp,
                         level, service, message, detail, summary)
        self.logs.append(event)
        if level == "ERROR" and service:
            self.stats.setdefault(service, ServiceStats()).last_error = message
        if self._log_sink and (not detail or self.config.verbose):
            self._log_sink(event)

    def snapshot(self) -> dict[str, ServiceSnapshot]:
        return {
            name: ServiceSnapshot(
                name, name in self.runtimes,
                len(self.runtimes[name].tasks) if name in self.runtimes else 0,
                stats.accepted, stats.bytes_up, stats.bytes_down, stats.last_error)
            for name, stats in self.stats.items()
        }

    def connections_snapshot(self) -> tuple[ConnectionSnapshot, ...]:
        return tuple(sorted(
            (*self._connections.values(), *self._finished_connections),
            key=lambda connection: connection.number, reverse=True))

    def learning_snapshot(self, service=None):
        return self._learning.snapshot(service)

    def learned_routes(self, service, *, enabled_only=True):
        return self._learning.routes(service, enabled_only=enabled_only)

    def toggle_learned_route(self, service, host, port):
        return self._learning.toggle(service, host, port)

    def _observe_connection(self, number, **changes):
        current = self._connections.get(number)
        if current is None:
            return
        updated = replace(current, **changes)
        if updated.finished_at is not None:
            del self._connections[number]
            self._finished_connections.append(updated)
        else:
            self._connections[number] = updated
        return updated

    def _accept(self, port, reader, writer):
        runtime = self.routes.get(port)
        if runtime is None:             # 预备或已停用的监听不转发连接
            with suppress(Exception):
                writer.close()
            with suppress(Exception):
                writer.transport.abort()
            return
        number = next(self._counter)
        service = runtime.config
        now = time.monotonic()
        endpoint = (format_endpoint(service.target_host, service.target_port)
                    if service.target_host else "")
        self._connections[number] = ConnectionSnapshot(
            number, service.name, endpoint if service.protocol == "tcp" else "",
            endpoint, "tcp" if service.protocol == "tcp" else "直通",
            "入站协议检查", "进行中", now, None, None, 0, 0, now, None)
        runtime.stats.accepted += 1
        self.accepted += 1
        task = asyncio.create_task(self._serve(runtime, reader, writer, number))
        runtime.tasks.add(task)
        self.tasks.add(task)

        def done(finished):
            writer.close()              # 覆盖任务尚未开始执行就被取消的情形
            runtime.tasks.discard(finished)
            self.tasks.discard(finished)
            error = None if finished.cancelled() else finished.exception()
            if number in self._connections:
                self._observe_connection(
                    number, result=("取消" if finished.cancelled() else
                                    "异常" if error is not None else "双向结束"),
                    finished_at=time.monotonic())
            if error is not None:
                connection = next(
                    (item for item in self.connections_snapshot()
                     if item.number == number), None)
                requested = (connection.requested if connection is not None else "")
                requested = requested or endpoint or "请求目标"
                self.log("ERROR", f"[conn {number}] 连接处理异常: "
                         f"{error!r} 配置目标="
                         f"{format_endpoint(service.target_host, service.target_port)}",
                         service.name, summary=f"{requested} · 连接处理异常")

        task.add_done_callback(done)

    def _serve(self, runtime, reader, writer, number):
        # 在 _accept 调用时固定快照，不等处理任务获得执行机会。
        service = runtime.config
        learning_session = self._learning.session(service.name)
        learned_routes = self.learned_routes(service.name)

        async def serve():
            def count_up(size):
                runtime.stats.bytes_up += size
                self.bytes_up += size

            def count_down(size):
                runtime.stats.bytes_down += size
                self.bytes_down += size

            def report(level, message, **kwargs):
                self.log(level, message, service.name, **kwargs)

            def learn(evidence):
                if (learning_session is not None
                        and self._learning.session(service.name) is learning_session):
                    self._learning.observe(evidence)

            report("INFO", f"[conn {number}] 已接入", detail=True)
            await _handle_connection(
                reader, writer, service.target_host, service.target_port,
                service.mode, service.gap_ms, number,
                on_up=count_up, on_down=count_down, log=report,
                protocol=service.protocol, match_host=service.match_host,
                desync=service.desync, routes=service.routes,
                fallback_hosts=service.fallback_hosts,
                learned_routes=learned_routes,
                learning=learn if service.learn else None,
                learning_service=service.name,
                observe=lambda **changes: self._observe_connection(number, **changes))

        return serve()

    async def apply(self, config: Config, store: ConfigStore | None = None):
        # 一旦开始原子保存，即使调用者取消也先完成本次事务，再允许统一退出。
        await _finish_transaction(self._apply(config, store))

    async def _apply(self, config, store):
        async with self._lock:
            if self._closed:
                raise ValueError("中继已退出")
            if store is not None and store.validate() != config:
                raise ValueError("配置草稿已变化，请重新应用")
            prepared = {}
            current = None
            try:
                for current in config.services:
                    if current.listen_port not in self.servers:
                        port = current.listen_port
                        server = await asyncio.start_server(
                            lambda r, w, p=port: self._accept(p, r, w),
                            LISTEN_HOST, port, backlog=BACKLOG,
                            reuse_address=True, start_serving=False)
                        prepared[port] = server
                        # 提前验证 listen，回调在提交前不会转发，避免落盘后绑定失败。
                        await server.start_serving()
                if store is not None:
                    await asyncio.to_thread(store.save)
            except BaseException as exc:
                for server in prepared.values():
                    server.close()
                await asyncio.gather(*(s.wait_closed() for s in prepared.values()),
                                     return_exceptions=True)
                if isinstance(exc, (OSError, ValueError)):
                    name = current.name if current is not None else None
                    self.log("ERROR", f"应用配置失败: {exc}", name)
                raise

            previous = self.config
            desired = {s.name: s for s in config.services}
            groups = ({group.name for group in previous.groups}
                      & {group.name for group in config.groups})

            def reuse_runtime(old, new):
                return (new is not None
                        and replace(
                            old, learn=new.learn,
                            routes=(new.routes if old.name in groups
                                    and old.protocol == new.protocol == "socks5"
                                    else old.routes)) == new)

            changed = [runtime for name, runtime in self.runtimes.items()
                       if not reuse_runtime(runtime.config, desired.get(name))]
            runtimes = {}
            for service in config.services:
                old = self.runtimes.get(service.name)
                if old is not None and reuse_runtime(old.config, service):
                    old.config = service
                    runtimes[service.name] = old
                else:
                    stats = self.stats.setdefault(service.name, ServiceStats())
                    stats.last_error = ""
                    runtimes[service.name] = ServiceRuntime(service, stats)
            servers = {**self.servers, **prepared}
            ports = {s.listen_port for s in config.services}
            removed = [s for port, s in servers.items() if port not in ports]
            self.runtimes = runtimes
            self.routes = {r.config.listen_port: r for r in runtimes.values()}
            self.servers = {port: s for port, s in servers.items() if port in ports}
            self.config = config
            if not self.running:
                self.started_at = time.monotonic()
            self.running = True
            self._learning.sync(config.services)
            await _stop_resources(
                removed, (task for runtime in changed for task in tuple(runtime.tasks)))
            self._log_service_changes(previous)
            if config.groups:
                group_names = {group.name for group in config.groups}
                group_count = sum(name in group_names for name in runtimes)
                summary = (f"运行 {len(runtimes)} 个入口"
                           f"（分组 {group_count}，独立服务 {len(runtimes) - group_count}）")
            else:
                summary = f"运行 {len(runtimes)} 个服务"
            self.log("INFO", f"配置已应用，{summary}",
                     summary=f"配置已应用，{len(runtimes)} 个入口")

    def _log_service_changes(self, previous):
        before = {service.name: service for service in previous.services}
        after = {service.name: service for service in self.config.services}
        groups = {group.name for group in (*previous.groups, *self.config.groups)}
        for name in before | after:
            old, new = before.get(name), after.get(name)
            if old == new:
                continue
            if old is None or new is None:
                action = "新增" if old is None else "停用"
                fields = _service_log_fields(new if new is not None else old)
                keys = ("入口", "协议", "目标")
                if old is None:
                    keys += ("mode", "gap", "desync")
                    if new.protocol == "socks5" and (new.match_host or not new.routes):
                        keys += ("match_host",)
                    if new.routes:
                        keys += ("routes",)
                    if new.fallback_hosts:
                        keys += ("fallback_hosts",)
                    if new.learn:
                        keys += ("learn",)
                changes = " ".join(f"{key}={fields[key]}"
                                   for key in keys)
            else:
                action = "修改"
                old_fields = _service_log_fields(old)
                new_fields = _service_log_fields(new)
                changes = " ".join(
                    f"{key}={old_fields[key]}→{value}"
                    for key, value in new_fields.items() if old_fields[key] != value)
            label = "分组入口" if name in groups else "服务"
            service = new if new is not None else old
            port = str(service.listen_port)
            if old is not None and new is not None and old.listen_port != new.listen_port:
                port = f"{old.listen_port}→{new.listen_port}"
            concise = [f"入口已{action}", f"端口 {port}"]
            if new is not None:
                if (old is None and new.learn) or (old is not None and old.learn != new.learn):
                    concise.append(f"自学习{'开' if new.learn else '关'}")
                if ((old is None and new.routes)
                        or (old is not None and old.routes != new.routes)):
                    concise.append(f"规则 {len(new.routes)}")
            self.log("INFO", f"{label}已{action} {changes}", name,
                     summary=" · ".join(concise))

    async def stop(self):
        await _finish_transaction(self._stop())

    async def shutdown(self):
        await _finish_transaction(self._stop(final=True))

    async def _stop(self, *, final=False):
        async with self._lock:
            if self._closed:
                return
            was_running = self.running
            if final:
                self._closed = True
            servers = list(self.servers.values())
            self.servers.clear()
            self.routes.clear()
            self.runtimes.clear()
            self.config = Config((), verbose=self.config.verbose)
            self.running = False
            closing = _stop_resources(servers, self.tasks)
            try:
                learning = self._learning.shutdown if final else self._learning.stop
                await asyncio.gather(closing, learning())
            finally:
                self.config = Config(())
            if was_running and not final:
                self.log("INFO", "已停止监听和自学习")


async def _amain(config: Config, log_sink=None) -> int:
    if not config.services:
        print("kiri: 没有启用服务")
        return 0
    def report(event):
        print(event, flush=True)
        if log_sink is not None:
            log_sink(event)

    manager = RelayManager(report)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        try:
            await manager.apply(config)
        except OSError as exc:
            print(f"kiri: 端口绑定失败: {exc}", file=sys.stderr)
            return 1
        engine = "uvloop" if uvloop is not None else "asyncio"
        print(f"kiri: 已开启（{engine}, 无 root, Ctrl-C 退出）", flush=True)
        await stop.wait()
    finally:
        await manager.shutdown()
        for sig in installed:
            loop.remove_signal_handler(sig)
    print("kiri: 已退出", flush=True)
    return 0


def _run(amain) -> int:                 # 优先使用 uvloop，按 Python 版本选择初始化方式。
    if uvloop is None:
        return asyncio.run(amain)
    if sys.version_info >= (3, 12):
        return asyncio.run(amain, loop_factory=uvloop.new_event_loop)
    uvloop.install()                    # Python < 3.12 无 loop_factory
    return asyncio.run(amain)
