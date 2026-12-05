"""基于连接事实的精确路由学习；运行时规则与配置草稿彼此独立。"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from inspect import signature

from kiri_config import DEFAULT_GAP_MS, RouteConfig, ServiceConfig
from kiri_socks import normalize_host

FAILURE_THRESHOLD = 3
FAILURE_WINDOW = 300.0
PROBE_COOLDOWN = 900.0
RULE_LIFETIME = 3600.0
MAX_CANDIDATES = 128
MAX_PROBES = 2
ROLLBACK_THRESHOLD = 2


@dataclass(frozen=True)
class LearningEvidence:
    service: str
    host: str
    port: int
    peer_host: str
    sni: str
    bytes_up: int
    bytes_down: int
    outcome: str
    direction: str = ""
    learned: bool = False


@dataclass(frozen=True)
class LearningSnapshot:
    service: str
    host: str
    port: int
    peer_host: str
    status: str
    failures: int
    detail: str
    enabled: bool
    rule: RouteConfig | None
    updated_at: float


@dataclass
class _Candidate:
    service: str
    host: str
    port: int
    peer_host: str
    updated_at: float
    failures: deque = field(default_factory=deque)
    status: str = "观察中"
    detail: str = ""
    enabled: bool = False
    rule: RouteConfig | None = None
    next_probe: float = 0.0
    expires_at: float = 0.0
    route_failures: int = 0
    task: asyncio.Task | None = None
    generation: int = 0


def _domain(value):
    host = normalize_host(value)
    if not host or any(label.startswith("-") or label.endswith("-")
                       or not label.replace("-", "").isalnum()
                       for label in host.split(".")):
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    return None


def _reserved(service: ServiceConfig, host: str, port: int) -> bool:
    if (normalize_host(service.match_host) == host
            and service.target_port == port):
        return True
    # 显式停用的手工规则同样保留控制权。
    return any(normalize_host(route.match_host) == host and route.target_port == port
               for route in service.routes)


class LearningEngine:
    def __init__(self, *, verify=None, log=None, clock=time.monotonic,
                 threshold=FAILURE_THRESHOLD, window=FAILURE_WINDOW,
                 cooldown=PROBE_COOLDOWN, lifetime=RULE_LIFETIME,
                 capacity=MAX_CANDIDATES, concurrency=MAX_PROBES):
        if (threshold < 1 or window <= 0 or cooldown <= 0 or lifetime <= 0
                or capacity < 1 or concurrency < 1):
            raise ValueError("学习阈值、时间、容量与并发必须为正数")
        self._verify = verify
        self._log = log
        self._log_metadata = False
        if log is not None:
            try:
                signature(log).bind("INFO", "", "", detail=True, summary="")
            except (TypeError, ValueError):
                pass
            else:
                self._log_metadata = True
        self._clock = clock
        self._threshold = threshold
        self._window = window
        self._cooldown = cooldown
        self._lifetime = lifetime
        self._capacity = capacity
        self._semaphore = asyncio.Semaphore(concurrency)
        self._services = {}
        self._sessions = {}
        self._entries = {}
        self._tasks = set()
        self._closed = False

    def _report(self, entry, message, *, detail=True, summary=""):
        if self._log is not None:
            peer = f" · peer={entry.peer_host}" if entry.peer_host else ""
            endpoint = (f"[{entry.host}]:{entry.port}" if ":" in entry.host
                        else f"{entry.host}:{entry.port}")
            metadata = ({"detail": detail,
                         "summary": f"{endpoint} · 自学习{summary}" if summary else ""}
                        if self._log_metadata else {})
            self._log("INFO", f"自学习 {entry.host}:{entry.port}{peer} · {message}",
                      entry.service, **metadata)

    def sync(self, services: Iterable[ServiceConfig]) -> None:
        """配置变化取消过期验证；不会应用配置或触碰业务连接。"""
        if self._closed:
            return
        desired = {service.name: service for service in services
                   if service.protocol == "socks5" and service.learn}
        compatible = {
            name for name, service in desired.items()
            if (old := self._services.get(name)) is not None
            and replace(old, routes=service.routes) == service
        }
        for key, entry in tuple(self._entries.items()):
            if (entry.service not in compatible
                    or _reserved(desired[entry.service], entry.host, entry.port)):
                if entry.task is not None:
                    entry.task.cancel()
                del self._entries[key]
        self._sessions = {
            name: self._sessions[name] if name in compatible else object()
            for name in desired}
        self._services = desired

    def session(self, service):
        return self._sessions.get(service)

    def _sweep(self):
        now = self._clock()
        for entry in self._entries.values():
            while entry.failures and now - entry.failures[0] > self._window:
                entry.failures.popleft()
            if entry.rule is not None and now >= entry.expires_at:
                entry.rule = None
                entry.enabled = False
                entry.failures.clear()
                entry.status = "已过期"
                entry.detail = "临时规则已过期；重新出现符合条件的失败后再验证"
                entry.updated_at = now
                self._report(entry, entry.detail, detail=False, summary="临时规则已过期")

    def _candidate(self, key, peer, now):
        entry = self._entries.get(key)
        if entry is not None:
            return entry
        if len(self._entries) >= self._capacity:
            disposable = next(
                (old_key for old_key, old in self._entries.items()
                 if old.rule is None and (old.task is None or old.task.done())), None)
            if disposable is None:
                return None
            del self._entries[disposable]
        entry = _Candidate(*key, peer, now, failures=deque(maxlen=self._threshold))
        self._entries[key] = entry
        return entry

    def observe(self, evidence: LearningEvidence):
        if self._closed:
            return
        service = self._services.get(evidence.service)
        if (service is None or type(evidence.port) is not int
                or not 1 <= evidence.port <= 65535):
            return
        if evidence.outcome == "connect-failed":
            if evidence.bytes_up or evidence.bytes_down:
                return
            host = _domain(evidence.host)
            if host is None:
                try:
                    host = str(ipaddress.ip_address(evidence.host))
                except (ValueError, TypeError):
                    return
            self._sweep()
            entry = self._candidate(
                (evidence.service, host, evidence.port), "", self._clock())
            if (entry is None or entry.rule is not None
                    or (entry.task is not None and not entry.task.done())):
                return
            report = entry.status != "TCP失败"
            entry.status = "TCP失败"
            entry.peer_host = ""
            entry.failures.clear()
            entry.detail = "TCP 未建连，尚未进入 TLS，不能用 TLS 分块补救；未启动验证"
            entry.updated_at = self._clock()
            if report:
                self._report(entry, entry.detail)
            return
        host = _domain(evidence.host)
        if (host is None or _domain(evidence.sni) != host
                or _reserved(service, host, evidence.port)):
            return
        try:
            peer = str(ipaddress.ip_address(evidence.peer_host))
        except ValueError:
            return
        self._sweep()
        key = (evidence.service, host, evidence.port)
        entry = self._entries.get(key)
        now = self._clock()
        strong = (evidence.outcome == "tls-stall" and not evidence.learned
                  and evidence.direction == "upstream-read")
        failure = (evidence.bytes_up > 0 and evidence.bytes_down == 0
                   and (strong or (
                       evidence.outcome in {"timeout", "reset", "eof"}
                       and evidence.direction in {"upstream-read", "upstream-write"})))
        if evidence.learned:
            if (entry is None or entry.rule is None or not entry.enabled
                    or entry.peer_host != peer):
                return
            if evidence.bytes_down > 0:
                entry.route_failures = 0
            elif failure:
                entry.route_failures += 1
                if entry.route_failures >= ROLLBACK_THRESHOLD:
                    entry.enabled = False
                    entry.rule = None
                    entry.status = "冷却中"
                    entry.detail = "临时规则连续失败，已撤回；冷却后重新观察"
                    entry.next_probe = now + self._cooldown
                    entry.failures.clear()
                    entry.updated_at = now
                    self._report(entry, entry.detail, detail=False,
                                 summary="临时规则已撤回，进入冷却")
            return
        if entry is not None and evidence.bytes_down > 0:
            if (entry.status == "TCP失败" and not entry.peer_host
                    and entry.rule is None
                    and (entry.task is None or entry.task.done())):
                del self._entries[key]
                entry.peer_host = peer
                self._report(entry, "直通已收到业务数据；TCP 失败诊断已清除")
                return
            if entry.peer_host != peer:
                return
            if entry.rule is None:
                report = bool(entry.failures) or (
                    entry.task is not None and not entry.task.done())
                if entry.task is not None:
                    entry.generation += 1
                    entry.task.cancel()
                entry.failures.clear()
                entry.status = "观察中"
                entry.detail = "直通已收到业务数据；清除连续失败计数"
                entry.next_probe = now + self._cooldown
                entry.updated_at = now
                if report:
                    self._report(entry, entry.detail)
            return
        if not failure:
            return
        created = entry is None
        if entry is None:
            entry = self._candidate(key, peer, now)
            if entry is None:
                return
        if entry.rule is not None or now < entry.next_probe:
            return
        if entry.peer_host != peer:
            # 不将不同实际上游的失败拼成同一份验证证据。
            if entry.task is not None and not entry.task.done():
                return
            entry.peer_host = peer
            entry.failures.clear()
        previous_status = entry.status
        entry.failures.append(now)
        entry.updated_at = now
        if entry.task is not None and not entry.task.done():
            return
        entry.detail = (f"候选：上游异常且未收到业务数据；"
                        f"{len(entry.failures)}/{self._threshold} 次")
        if not strong and len(entry.failures) < self._threshold:
            entry.status = "观察中"
            if created or previous_status == "TCP失败":
                self._report(entry, entry.detail)
            return
        entry.status = "等待验证"
        reason = ("TLS 首响应停滞，完整 ClientHello 已发送"
                  if strong else f"上游失败达到 {self._threshold} 次")
        entry.detail = (f"{reason}；↑={evidence.bytes_up}B ↓=0B；"
                        "已进入限流验证队列；业务连接继续直通")
        entry.task = asyncio.create_task(self._run_probe(
            key, entry, entry.generation, self.session(entry.service)))
        self._tasks.add(entry.task)
        entry.task.add_done_callback(self._tasks.discard)
        self._report(entry, entry.detail)

    async def _run_probe(self, key, entry, generation, session):
        def current():
            return (not self._closed and self._entries.get(key) is entry
                    and entry.generation == generation
                    and self.session(entry.service) is session
                    and (service := self._services.get(entry.service)) is not None
                    and not _reserved(service, entry.host, entry.port))

        try:
            async with self._semaphore:
                if not current():
                    return
                now = self._clock()
                if not entry.failures or now - entry.failures[-1] > self._window:
                    entry.status = "观察中"
                    entry.detail = "排队期间失败证据已过期"
                    return
                entry.status = "验证中"
                entry.detail = "正在对同一 IP 做两轮认证 TLS / 分块 TLS 对照"
                entry.updated_at = now
                self._report(entry, entry.detail)
                verifier = self._verify
                if verifier is None:
                    from kiri_learning_probe import verify_fragmentation

                    verifier = verify_fragmentation
                result = await verifier(entry.host, entry.port, entry.peer_host)
                if not current():
                    return
                now = self._clock()
                entry.updated_at = now
                entry.detail = result.detail
                entry.failures.clear()
                if result.accepted:
                    entry.rule = RouteConfig(
                        f"{entry.host}:{entry.port}", entry.host, entry.peer_host, entry.port,
                        mode="tls", gap_ms=DEFAULT_GAP_MS, desync="none")
                    entry.enabled = True
                    entry.expires_at = now + self._lifetime
                    entry.route_failures = 0
                    entry.status = "已启用"
                    self._report(entry, f"验证通过，临时规则已启用 · {entry.detail}",
                                 detail=False, summary="临时规则已启用")
                else:
                    entry.status = "冷却中"
                    entry.next_probe = now + self._cooldown
                    self._report(entry, f"未启用规则 · {entry.detail}",
                                 detail=False, summary="验证未通过，进入冷却")
        except asyncio.CancelledError:
            if current():
                entry.status = "观察中"
            raise
        except Exception as exc:
            if current():
                entry.status = "冷却中"
                entry.detail = f"验证未完成（{type(exc).__name__}）；未启用规则"
                entry.next_probe = self._clock() + self._cooldown
                entry.updated_at = self._clock()
                self._report(entry, entry.detail, detail=False,
                             summary="验证未完成，进入冷却")

    def snapshot(self, service=None):
        self._sweep()
        return tuple(
            LearningSnapshot(
                entry.service, entry.host, entry.port, entry.peer_host,
                entry.status, len(entry.failures), entry.detail,
                entry.enabled, entry.rule, entry.updated_at)
            for entry in sorted(self._entries.values(),
                                key=lambda item: item.updated_at, reverse=True)
            if service is None or entry.service == service)

    def routes(self, service, *, enabled_only=True):
        self._sweep()
        config = self._services.get(service)
        if config is None:
            return ()
        return tuple(replace(entry.rule, enabled=entry.enabled)
                     for entry in self._entries.values()
                     if entry.service == service and entry.rule is not None
                     and (entry.enabled or not enabled_only)
                     and not _reserved(config, entry.host, entry.port))

    def toggle(self, service, host, port):
        self._sweep()
        entry = self._entries.get((service, normalize_host(host), port))
        if entry is None or entry.rule is None:
            raise ValueError("该目标尚无有效的已验证临时规则")
        entry.enabled = not entry.enabled
        entry.status = "已启用" if entry.enabled else "已停用"
        entry.updated_at = self._clock()
        result = "临时规则已启用" if entry.enabled else "临时规则已停用"
        self._report(entry, result, detail=False, summary=result)
        return entry.enabled

    async def stop(self):
        tasks = tuple(self._tasks)
        self._entries.clear()
        self._services.clear()
        self._sessions.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self):
        self._closed = True
        await self.stop()
