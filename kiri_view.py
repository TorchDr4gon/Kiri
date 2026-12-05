"""界面所需的服务状态与速率计算，不依赖 Textual 控件。"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass, replace
from itertools import chain
from typing import TYPE_CHECKING, Any, Literal

from kiri_config import ROOT_FIELDS, Config, ConfigSnapshot, RouteConfig, group_service_key

if TYPE_CHECKING:
    from kiri_core import ServiceSnapshot
    from kiri_learning import LearningSnapshot


def format_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def format_learning_counts(counts: tuple[int, int, int, int]) -> str:
    return " · ".join(
        f"{label} {count}"
        for label, count in zip(("待验证", "观察", "未连通", "冷却"), counts) if count)


@dataclass(frozen=True)
class ServiceView:
    name: str
    enabled: bool
    running: bool
    state: str
    section: Mapping[str, Any]
    stats: ServiceSnapshot | None
    groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroupView:
    name: str
    members: tuple[str, ...]
    enabled: int
    total: int
    running: int
    active: int
    state: str
    listen_port: int | None = None
    selected: bool | None = None
    learn: bool = False
    listening: bool = False
    services: tuple[RouteConfig, ...] = ()
    learned: tuple[LearningSnapshot, ...] = ()


@dataclass(frozen=True)
class MainRow:
    """名字相同的组、服务及跨组出现的服务各自保留独立的行身份。"""

    kind: Literal["group", "service", "route", "learned"]
    name: str
    group: str | None = None


def main_rows(services: tuple[ServiceView, ...], groups: tuple[GroupView, ...],
              collapsed: Collection[str] = ()) -> tuple[MainRow, ...]:
    names = {view.name for view in services}
    grouped = set()
    rows = []
    for group in groups:
        rows.append(MainRow("group", group.name))
        expanded = group.name not in collapsed
        if group.selected is not None:
            if expanded:
                rows.extend(MainRow("route", route.name, group.name)
                            for route in group.services)
                rows.extend(MainRow("learned", record.rule.name, group.name)
                            for record in group.learned)
            continue
        for member in group.members:
            grouped.add(member)
            if expanded and member in names:
                rows.append(MainRow("service", member, group.name))
    rows.extend(MainRow("service", view.name)
                for view in services if view.name not in grouped)
    return tuple(rows)


def _draft_group_services(section: Mapping[str, Any]) -> tuple[RouteConfig, ...]:
    """无效组也保留各行身份；显示用字段不替代原始草稿或参与运行。"""
    rows = section.get("services", ())
    if not isinstance(rows, (list, tuple)):
        return ()
    services = []
    for index, row in enumerate(rows):
        values = row if isinstance(row, Mapping) else {}
        identity = group_service_key(values, index)
        fields = asdict(RouteConfig(identity, "", "", 443))
        for key, default in fields.items():
            if key != "name" and type(values.get(key)) is type(default):
                fields[key] = values[key]
        fields["enabled"] = isinstance(row, Mapping) and values.get("enabled", True) is True
        if not identity.startswith("@"):
            fields["match_host"] = identity.rsplit(":", 1)[0]
        fields["fallback_hosts"] = tuple(
            host for host in fields["fallback_hosts"] if isinstance(host, str))
        services.append(RouteConfig(**fields))
    return tuple(services)


def _group_learning(name, services, learning):
    reserved = {(route.match_host, route.target_port)
                for route in services if route.match_host}
    return tuple(record for record in learning
                 if record.service == name and record.rule is not None
                 and (record.host, record.port) not in reserved)


def group_views(draft: ConfigSnapshot | None, config: Config,
                stats: Mapping[str, ServiceSnapshot],
                learning: tuple[LearningSnapshot, ...] = ()) -> tuple[GroupView, ...]:
    """端口分组具有独立状态；成员分组从成员推导状态。"""
    running = {service.name: service for service in config.services}
    if draft is None:
        rows = []
        for group in config.groups:
            actual = running.get(group.name)
            learned = (_group_learning(group.name, actual.routes, learning)
                       if actual is not None and actual.learn else ())
            members = tuple(route.name for route in group.services) + tuple(
                record.rule.name for record in learned)
            enabled = sum(route.enabled for route in group.services) + sum(
                record.enabled for record in learned)
            running_count = (sum(route.enabled for route in actual.routes)
                             + sum(record.enabled for record in learned)
                             if actual is not None else 0)
            snapshot = stats.get(group.name)
            rows.append(GroupView(
                group.name, members, enabled, len(members),
                running_count,
                snapshot.active if actual is not None and snapshot else 0,
                "配置不可用", group.listen_port, actual is not None,
                group.learn, actual is not None, group.services, learned))
        return tuple(rows)
    selected = set(draft.enabled)
    rows = []
    actual_groups = {group.name: group for group in config.groups}
    group_names = dict.fromkeys((*draft.groups, *actual_groups))
    listener_groups = draft.listener_groups
    raw_groups = draft.data.get("groups", {})
    if not isinstance(raw_groups, Mapping):
        raw_groups = {}
    for name in group_names:
        values = draft.groups.get(name, ())
        raw = raw_groups.get(name)
        listener = listener_groups.get(name)
        in_draft = name in draft.groups
        if isinstance(raw, Mapping) or (not in_draft and name in actual_groups):
            actual = running.get(name)
            source = raw if isinstance(raw, Mapping) else {}
            services = (listener.services if listener is not None else
                        _draft_group_services(source))
            if not in_draft:
                services = actual_groups[name].services
            runtime_learned = (_group_learning(name, actual.routes, learning)
                               if actual is not None and actual.learn else ())
            learned = (_group_learning(name, services, runtime_learned)
                       if in_draft and name in selected
                       and listener is not None and listener.learn
                       and actual is not None
                       and listener.listen_port == actual.listen_port else ())
            members = tuple(route.name for route in services) + tuple(
                record.rule.name for record in learned)
            enabled = (sum(route.enabled for route in services)
                       + sum(record.enabled for record in learned) if in_draft else 0)
            running_count = (sum(route.enabled for route in actual.routes)
                             + sum(record.enabled for record in runtime_learned)
                             if actual is not None else 0)
            is_selected, is_listening = name in selected, actual is not None
            desired = draft.services.get(name)
            state = "运行" if is_listening else "停用"
            if is_selected != is_listening:
                state = "待启用" if is_selected else "待停用"
            elif is_selected and desired != actual:
                state = "待修改"
            elif not is_selected and not is_listening:
                baseline = draft.baseline_data.get("groups", {})
                saved = baseline.get(name) if isinstance(baseline, Mapping) else None
                if source != saved:
                    state = "新增" if saved is None else "待修改"
                elif name in actual_groups and listener != actual_groups[name]:
                    state = "待修改"
            if in_draft and listener is None:
                state = "配置错误"
            elif not in_draft:
                state = "待删除" if draft.dirty else "待应用"
            snapshot = stats.get(name)
            rows.append(GroupView(
                name, members, enabled, len(members),
                running_count,
                snapshot.active if snapshot is not None and is_listening else 0,
                state,
                listener.listen_port if listener is not None else
                source.get("listen_port", actual_groups[name].listen_port
                           if name in actual_groups else None),
                is_selected,
                listener.learn if listener is not None else
                bool(source.get("learn", actual_groups[name].learn
                                if name in actual_groups else False)),
                is_listening, services, learned))
            continue
        members = tuple(dict.fromkeys(values))
        total = len(members)
        enabled = running_count = active = 0
        for member in members:
            enabled += member in selected
            if member in running:
                running_count += 1
                snapshot = stats.get(member)
                if snapshot is not None:
                    active += snapshot.active
        state = ("空分组" if not total else
                 "全部停用" if not enabled else
                 "全部启用" if enabled == total else "部分启用")
        rows.append(GroupView(
            name, members, enabled, total, running_count, active, state))
    return tuple(rows)


def service_views(draft: ConfigSnapshot | None, config: Config,
                  stats: Mapping[str, ServiceSnapshot]) -> tuple[ServiceView, ...]:
    """合并草稿、保存基线和实际运行服务，保留尚未应用的删除及重载差异。"""
    data = draft.data if draft else {}
    baseline = draft.baseline_data if draft else {}
    enabled = set(draft.enabled) if draft else set()
    running = {service.name: service for service in config.services}
    listener_names = set(draft.listener_groups) if draft else set()
    listener_names.update(group.name for group in config.groups)
    baseline_groups = baseline.get("groups", {})
    if isinstance(baseline_groups, Mapping):
        listener_names.update(
            name for name, section in baseline_groups.items()
            if isinstance(section, Mapping))
    running = {name: service for name, service in running.items()
               if name not in listener_names}
    memberships: dict[str, list[str]] = defaultdict(list)
    raw_groups = data.get("groups", {})
    if not isinstance(raw_groups, Mapping):
        raw_groups = {}
    for group, members in (draft.groups.items() if draft else ()):
        if isinstance(raw_groups.get(group), Mapping):
            continue
        for member in dict.fromkeys(members):
            memberships[member].append(group)
    names = dict.fromkeys(chain(
        draft.names if draft else (),
        (name for name, value in baseline.items()
         if name not in ROOT_FIELDS and isinstance(value, Mapping)),
        running,
    ))
    rows = []
    for name in names:
        actual = running.get(name)
        is_enabled, is_running = name in enabled, actual is not None
        in_draft = name in data
        current, saved = data.get(name), baseline.get(name)
        section = current if in_draft else saved
        if not isinstance(section, Mapping):
            section = asdict(actual) if actual else {}
        state = "运行" if is_running else "停用"
        if current != saved:
            state = "待修改" if name in baseline else "新增"
        if is_enabled != is_running:
            state = "待启用" if is_enabled else "待停用"
        if draft and is_enabled:
            desired = draft.services.get(name)
            if desired is None:
                state = "配置错误"
            elif is_running and actual != desired:
                state = "待修改"
        if not in_draft:
            state = "待删除" if draft and draft.dirty else "待应用"
        rows.append(ServiceView(
            name, is_enabled, is_running, state, section, stats.get(name),
            tuple(memberships.get(name, ()))))
    return tuple(rows)


def update_stats(
    services: tuple[ServiceView, ...],
    groups: tuple[GroupView, ...],
    stats: Mapping[str, ServiceSnapshot],
) -> tuple[tuple[ServiceView, ...], tuple[GroupView, ...]]:
    """配置不变时复用服务状态与分组结构，仅替换变化的运行统计。"""
    updated = []
    active = {}
    for view in services:
        snapshot = stats.get(view.name)
        if snapshot != view.stats:
            view = replace(view, stats=snapshot)
        updated.append(view)
        if view.running and snapshot is not None:
            active[view.name] = snapshot.active
    updated_groups = []
    for group in groups:
        if group.selected is not None:
            snapshot = stats.get(group.name)
            connections = snapshot.active if group.listening and snapshot else 0
        else:
            connections = sum(active.get(member, 0) for member in group.members)
        updated_groups.append(
            replace(group, active=connections)
            if connections != group.active else group)
    return tuple(updated), tuple(updated_groups)


class RateSampler:
    """根据相邻采样计算服务和全局传输速率。"""

    def __init__(self, *, now: float | None = None):
        self.services: dict[str, tuple[float, float]] = {}
        self.total = (0.0, 0.0)
        self._time = time.monotonic() if now is None else now
        self._services: dict[str, tuple[int, int]] = {}
        self._total = (0, 0)

    def sample(self, snapshots: Mapping[str, ServiceSnapshot],
               totals: tuple[int, int], *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        interval = max(now - self._time, 0.001)
        current, rates = {}, {}
        for name, snapshot in snapshots.items():
            value = (snapshot.bytes_up, snapshot.bytes_down)
            current[name] = value
            rates[name] = self._delta(value, self._services.get(name, (0, 0)), interval)
        self.services = rates
        self.total = self._delta(totals, self._total, interval)
        self._services, self._total, self._time = current, totals, now

    @staticmethod
    def _delta(current: tuple[int, int], previous: tuple[int, int],
               interval: float) -> tuple[float, float]:
        if current == previous:
            return (0.0, 0.0)
        return (max(0, current[0] - previous[0]) / interval,
                max(0, current[1] - previous[1]) / interval)
