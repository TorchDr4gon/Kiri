"""配置模型、校验和保留注释的 TOML 草稿；普通模式只依赖标准库。"""

from __future__ import annotations

import copy
import ipaddress
import os
import stat
import tempfile
import tomllib
import time
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from difflib import SequenceMatcher, unified_diff
from pathlib import Path
from types import MappingProxyType
from typing import Any

DEFAULT_GAP_MS = 2
MODES = ("auto", "tls", "http", "raw")
PROTOCOLS = ("tcp", "socks5")
DESYNC_MODES = ("none", "oob")
SERVICE_FIELDS = (
    "listen_port", "target_host", "target_port", "mode", "gap_ms",
    "protocol", "match_host", "desync", "fallback_hosts", "routes", "learn",
)
REQUIRED_FIELDS = frozenset(("listen_port", "target_host", "target_port"))
ROOT_FIELDS = frozenset(("enable", "verbose", "groups"))
ROUTE_FIELDS = frozenset((
    "name", "match_host", "target_host", "target_port", "mode", "gap_ms",
    "desync", "enabled", "fallback_hosts",
))
GROUP_FIELDS = frozenset(("listen_port", "services", "learn"))
EDIT_HISTORY_LIMIT = 100
DISK_HISTORY_LIMIT = 10


@dataclass(frozen=True)
class RouteConfig:
    name: str
    match_host: str
    target_host: str
    target_port: int
    mode: str = "auto"
    gap_ms: int = DEFAULT_GAP_MS
    desync: str = "none"
    enabled: bool = True
    fallback_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceConfig:
    name: str
    listen_port: int
    target_host: str = ""
    target_port: int = 443
    mode: str = "auto"
    gap_ms: int = DEFAULT_GAP_MS
    protocol: str = "tcp"
    match_host: str | None = None
    desync: str = "none"
    fallback_hosts: tuple[str, ...] = ()
    routes: tuple[RouteConfig, ...] = ()
    learn: bool = False


@dataclass(frozen=True)
class GroupConfig:
    name: str
    listen_port: int
    services: tuple[RouteConfig, ...] = ()
    learn: bool = False


@dataclass(frozen=True)
class Config:
    services: tuple[ServiceConfig, ...]
    verbose: bool = False
    groups: tuple[GroupConfig, ...] = ()


def _normalize_match_host(name: str, value: Any) -> str:
    error = (f"[{name}].match_host 应为非空精确域名，"
             "不能包含通配符、空白、NUL、端口或 URL")
    if (not isinstance(value, str) or not value
            or any(c.isspace() or c in "\x00*:/\\@?#[]" for c in value)):
        raise ValueError(error)
    try:
        host = value.encode("idna").decode("ascii").lower().removesuffix(".")
    except UnicodeError as exc:
        raise ValueError(error) from exc
    if (not host or len(host) > 253
            or any(not label or len(label) > 63
                   or label.startswith("-") or label.endswith("-")
                   or not label.replace("-", "").isalnum()
                   for label in host.split("."))):
        raise ValueError(error)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise ValueError(f"[{name}].match_host 应为精确域名，不能使用 IP 地址")


def group_service_key(section: Mapping, index: int = 0) -> str:
    """匿名子服务的精确匹配身份；坏草稿和未填域名的行保留位置身份。"""
    if isinstance(section, Mapping):
        port = section.get("target_port", 443)
        if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
            try:
                host = _normalize_match_host("group service", section.get("match_host"))
            except ValueError:
                pass
            else:
                return f"{host}:{port}"
    return f"@{index}"


def _validate_field_values(name: str, section: Mapping[str, Any], *,
                           allow_empty_target=False) -> str | None:
    """服务和路由共有的字段值；完整性和协议约束由各自入口检查。"""
    match_host = None
    for key, value in section.items():
        if key in ("listen_port", "target_port"):
            if type(value) is not int or not 1 <= value <= 65535:
                raise ValueError(f"[{name}].{key} 应为 1–65535 的整数")
        elif key == "target_host":
            if value == "" and allow_empty_target:
                continue
            if (not isinstance(value, str) or not value
                    or any(c.isspace() or c == "\x00" for c in value)):
                raise ValueError(f"[{name}].target_host 应为不含空白的非空主机名或 IP")
        elif key == "mode" and value not in MODES:
            raise ValueError(f"[{name}].mode 应为 auto、tls、http 或 raw")
        elif key == "gap_ms" and (type(value) is not int or value < 0):
            raise ValueError(f"[{name}].gap_ms 应为非负整数（毫秒）")
        elif key == "protocol" and value not in PROTOCOLS:
            raise ValueError(f"[{name}].protocol 应为 tcp 或 socks5")
        elif key == "desync" and (
                not isinstance(value, str) or value not in DESYNC_MODES):
            raise ValueError(f'[{name}].desync 应为字符串 "none" 或 "oob"')
        elif key == "learn" and not isinstance(value, bool):
            raise ValueError(f"[{name}].learn 应为 true 或 false")
        elif key == "match_host":
            match_host = _normalize_match_host(name, value)
    return match_host


def _normalize_upstream(name: str, value: Any) -> str:
    if (not isinstance(value, str) or not value
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"{name} 应为非空合法主机名或 IP")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        try:
            return _normalize_match_host(name, value)
        except ValueError as exc:
            raise ValueError(f"{name} 应为非空合法主机名或 IP") from exc


def _fallback_hosts(name: str, values: Any, target_host: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"[{name}].fallback_hosts 应为主机名或 IP 列表")
    if not values:
        return ()
    primary = _normalize_upstream(f"[{name}].target_host", target_host)
    hosts = []
    for value in values:
        host = _normalize_upstream(f"[{name}].fallback_hosts", value)
        if host == primary:
            raise ValueError(f"[{name}].fallback_hosts 不能重复主目标")
        if host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _validate_route_fields(label: str, values: Mapping[str, Any],
                           required: set[str], *, complete: bool) -> str:
    """规则共享字段校验；调用方声明各自的必填字段。"""
    enabled = values.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"[{label}].enabled 应为 true 或 false")
    unknown = values.keys() - ROUTE_FIELDS
    if unknown:
        raise ValueError(f"[{label}] 未知字段: {', '.join(sorted(unknown))}")
    if complete and enabled:
        missing = required - values.keys()
        if missing:
            raise ValueError(f"[{label}] 缺少字段: {', '.join(sorted(missing))}")
    return _validate_field_values(label, values) or ""


def _parse_routes(name: str, values: Any, *, complete=True) -> tuple[RouteConfig, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"[{name}].routes 应为路由配置表数组")
    routes, names, matches = [], set(), set()
    for index, section in enumerate(values):
        label = f"{name}.routes[{index}]"
        if not isinstance(section, Mapping):
            raise ValueError(f"[{label}] 应为路由配置表")
        route_name = section.get("name")
        if not isinstance(route_name, str) or not route_name.strip():
            raise ValueError(f"[{label}].name 应为非空名称")
        if route_name in names:
            raise ValueError(f"[{name}].routes 名称 {route_name!r} 重复")
        names.add(route_name)
        label = f"{name}.routes.{route_name}"
        match_host = _validate_route_fields(
            label, section, {"match_host", "target_host", "target_port"}, complete=complete)
        route = RouteConfig(**dict(
            section, match_host=match_host, target_host=section.get("target_host", ""),
            target_port=section.get("target_port", 443),
            fallback_hosts=_fallback_hosts(
                label, section.get("fallback_hosts", ()), section.get("target_host", ""))))
        match = (route.match_host, route.target_port)
        if route.enabled and route.match_host:
            if match in matches:
                raise ValueError(f"[{name}].routes 启用规则精确匹配冲突: {match[0]}:{match[1]}")
            matches.add(match)
        routes.append(route)
    return tuple(routes)


def _parse_group_services(name: str, values: Any, *, complete=True) -> tuple[RouteConfig, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"[groups.{name}].services 应为子服务配置表数组")
    services, matches = [], set()
    for index, section in enumerate(values):
        label = f"groups.{name}.services[{index}]"
        if not isinstance(section, Mapping):
            raise ValueError(f"[{label}] 应为子服务配置表")
        # 子服务的身份和去重由精确域名、端口决定，忽略 name 字段。
        route_values = {key: value for key, value in section.items() if key != "name"}
        match_host = _validate_route_fields(
            label, route_values, {"match_host", "target_host"}, complete=complete)
        identity = group_service_key(route_values, index)
        if match_host:
            if identity in matches:
                raise ValueError(f"[groups.{name}].services 精确匹配冲突: {identity}")
            matches.add(identity)
        services.append(RouteConfig(name=identity, **dict(
            route_values, match_host=match_host, target_host=route_values.get("target_host", ""),
            target_port=route_values.get("target_port", 443),
            fallback_hosts=_fallback_hosts(
                label, route_values.get("fallback_hosts", ()),
                route_values.get("target_host", "")))))
    return tuple(services)


def _validate_fields(name: str, section: Mapping[str, Any], *, complete=True) -> str | None:
    protocol = section.get("protocol", "tcp")
    has_routes = "routes" in section
    routed = protocol == "socks5" and has_routes
    if complete:
        required = {"listen_port"} if routed else REQUIRED_FIELDS
        missing = required - section.keys()
        if missing:
            raise ValueError(f"[{name}] 缺少字段: {', '.join(sorted(missing))}")
    unknown = section.keys() - SERVICE_FIELDS
    if unknown:
        raise ValueError(f"[{name}] 未知字段: {', '.join(sorted(unknown))}")
    match_host = _validate_field_values(name, section, allow_empty_target=routed)
    if (section.get("learn", False) and protocol != "socks5"
            and (complete or "protocol" in section)):
        raise ValueError(f'[{name}].learn = true 仅适用于 protocol = "socks5"')
    if has_routes:
        if "match_host" in section:
            raise ValueError(f"[{name}].routes 不能与服务级 match_host 混用")
        if protocol == "tcp" and (complete or "protocol" in section):
            raise ValueError(f"[{name}].routes 仅适用于 protocol = \"socks5\"")
        _parse_routes(name, section["routes"], complete=complete)
    if complete and protocol == "socks5" and not has_routes and match_host is None:
        raise ValueError(f"[{name}].match_host 是 socks5 服务必填的精确域名")
    if (protocol == "tcp" and match_host is not None
            and (complete or "protocol" in section)):
        raise ValueError(f"[{name}].match_host 仅适用于 protocol = \"socks5\"")
    if "fallback_hosts" in section:
        _fallback_hosts(name, section["fallback_hosts"], section.get("target_host", ""))
    return match_host


def parse_service(name: str, section: Mapping[str, Any]) -> ServiceConfig:
    if not isinstance(section, Mapping):
        raise ValueError(f"enable 指定的服务 [{name}] 不存在或不是服务配置表")
    match_host = _validate_fields(name, section)
    return ServiceConfig(name=name, **dict(
        section, match_host=match_host,
        fallback_hosts=_fallback_hosts(
            name, section.get("fallback_hosts", ()), section.get("target_host", "")),
        routes=_parse_routes(name, section.get("routes", ()))))


def _validate_group(name: str, members: Any, data: Mapping[str, Any]) -> tuple[str, ...]:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("[groups] 中的分组名称不能为空")
    if (not isinstance(members, (list, tuple))
            or any(not isinstance(member, str) or not member.strip()
                   for member in members)):
        raise ValueError(f"[groups].{name} 应为服务名称列表")
    if len(members) != len(set(members)):
        raise ValueError(f"[groups].{name} 中的服务名称不能重复")
    for member in members:
        if member in ROOT_FIELDS or not isinstance(data.get(member), Mapping):
            raise ValueError(f"[groups].{name} 指定的服务 [{member}] 不存在或不是服务配置表")
    return tuple(members)


def parse_listener_group(name: str, section: Mapping[str, Any], *, complete=True) -> GroupConfig:
    if not isinstance(name, str) or not name.strip() or name in ROOT_FIELDS:
        raise ValueError("监听分组名称不能为空，也不能为 enable、verbose 或 groups")
    if not isinstance(section, Mapping):
        raise ValueError(f"[groups.{name}] 应为监听分组配置表")
    unknown = section.keys() - GROUP_FIELDS
    if unknown:
        raise ValueError(f"[groups.{name}] 未知字段: {', '.join(sorted(unknown))}")
    port = section.get("listen_port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(f"[groups.{name}].listen_port 应为 1–65535 的整数")
    learn = section.get("learn", False)
    if not isinstance(learn, bool):
        raise ValueError(f"[groups.{name}].learn 应为 true 或 false")
    services = _parse_group_services(name, section.get("services", ()), complete=complete)
    return GroupConfig(name, port, services, learn)


def _compile_listener_group(group: GroupConfig) -> ServiceConfig:
    return ServiceConfig(group.name, group.listen_port, protocol="socks5",
                         routes=group.services, learn=group.learn)


def _read_groups(data: Mapping[str, Any]) -> Mapping[str, tuple[str, ...]]:
    """容错展示两种分组，语义错误仍交给 parse_config 阻止保存和应用。"""
    groups = data.get("groups", {})
    if not isinstance(groups, Mapping):
        return MappingProxyType({})
    result = {}
    for name, members in groups.items():
        if not isinstance(name, str):
            continue
        if isinstance(members, Mapping):
            rows = members.get("services", ())
            result[name] = tuple(group_service_key(row, index) for index, row in enumerate(rows)
                                 if isinstance(row, Mapping)) \
                if isinstance(rows, (list, tuple)) else ()
        else:
            result[name] = tuple(member for member in members if isinstance(member, str)) \
                if isinstance(members, (list, tuple)) else ()
    return MappingProxyType(result)


def parse_config(data: Mapping[str, Any]) -> Config:
    """根 enable 选择独立服务和监听分组；成员分组仅用于组织服务。"""
    enabled = data.get("enable")
    if (not isinstance(enabled, (list, tuple))
            or any(not isinstance(name, str) or not name.strip() for name in enabled)):
        raise ValueError('enable 应为服务名称列表，例如 ["service1", "service2"] 或 []')
    selected = set(enabled)
    if len(enabled) != len(selected):
        raise ValueError("enable 中的服务名称不能重复")
    verbose = data.get("verbose", False)
    if not isinstance(verbose, bool):
        raise ValueError("verbose 应为 true 或 false")
    for name, value in data.items():
        if name in ROOT_FIELDS:
            continue
        if not isinstance(value, Mapping):
            raise ValueError(f"{name!r} 应为服务配置表 [{name}]")
        if name not in selected:
            # 禁用服务可保留缺失字段和未知字段；已填写的已知字段仍校验。
            _validate_fields(name, {key: item for key, item in value.items()
                                    if key in SERVICE_FIELDS}, complete=False)
    raw_groups = data.get("groups", {})
    if not isinstance(raw_groups, Mapping):
        raise ValueError("groups 应为分组配置表 [groups]")
    groups, reserved_ports = {}, {}
    for name, members in raw_groups.items():
        if not isinstance(members, Mapping):
            _validate_group(name, members, data)
            continue
        if name in data and name not in ROOT_FIELDS:
            raise ValueError(f"监听分组 {name!r} 不能与根服务同名")
        group = parse_listener_group(name, members, complete=name in selected)
        if group.listen_port in reserved_ports:
            raise ValueError(f"[groups.{name}].listen_port 与监听分组 "
                             f"[{reserved_ports[group.listen_port]}] 冲突: {group.listen_port}")
        reserved_ports[group.listen_port] = name
        groups[name] = group
    services, ports = [], {}
    for name in enabled:
        if name in ROOT_FIELDS:
            raise ValueError(f"enable 指定的服务 [{name}] 是保留字段，不能作为服务")
        if name in groups:
            service = _compile_listener_group(groups[name])
        else:
            service = parse_service(name, data.get(name))
            if service.listen_port in reserved_ports:
                raise ValueError(f"[{name}].listen_port 与监听分组 "
                                 f"[{reserved_ports[service.listen_port]}] 冲突: {service.listen_port}")
        if service.listen_port in ports:
            raise ValueError(
                f"[{name}].listen_port 与 [{ports[service.listen_port]}] 冲突: "
                f"{service.listen_port}")
        ports[service.listen_port] = name
        services.append(service)
    return Config(tuple(services), verbose, tuple(groups.values()))


def load_config(path: str | Path) -> Config:
    """普通模式的 UTF-8 TOML 读取入口，不加载 tomlkit。"""
    try:
        with Path(path).open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"无法读取配置 {str(path)!r}: {exc}") from exc
    try:
        return parse_config(data)
    except ValueError as exc:
        raise ValueError(f"配置 {str(path)!r}: {exc}") from exc


def _freeze(value: Any) -> Any:
    """递归冻结 TOML 数据，避免读者绕过草稿编辑接口修改缓存。"""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class ConfigSnapshot:
    text: str
    data: Mapping[str, Any]
    baseline_data: Mapping[str, Any]
    names: tuple[str, ...]
    enabled: tuple[str, ...]
    dirty: bool
    config: Config | None
    error: str
    services: Mapping[str, ServiceConfig]
    groups: Mapping[str, tuple[str, ...]]
    listener_groups: Mapping[str, GroupConfig] = field(
        default_factory=lambda: MappingProxyType({}))


class ConfigConflictError(ValueError):
    """配置已被外部修改，不能覆盖。"""


class ConfigStore:
    """显式编辑和保存文档；每次修改后只生成一次只读快照。"""

    def __init__(self, path: str | Path, history_limit: int = 0):
        import tomlkit

        if type(history_limit) is not int or history_limit < 0:
            raise ValueError("history_limit 应为非负整数")
        self.history_limit = min(history_limit, DISK_HISTORY_LIMIT)
        self.history_error = ""
        self._undo: deque[str] = deque(maxlen=EDIT_HISTORY_LIMIT)
        self._redo: deque[str] = deque(maxlen=EDIT_HISTORY_LIMIT)
        self._toml = tomlkit
        self.path = Path(path).resolve()
        self._document = None
        self._snapshot: ConfigSnapshot | None = None
        self.error = ""
        self._source = None
        self._baseline_text = ""
        self._baseline_data: Mapping[str, Any] = MappingProxyType({})

    @property
    def loaded(self) -> bool:
        return self._document is not None

    def load(self) -> None:
        self._undo.clear()
        self._redo.clear()
        self.history_error = ""
        self._document = None
        self._snapshot = None
        self.error = ""
        try:
            source = self._read_source()
            text = source.decode("utf-8") if source is not None else "enable = []\nverbose = false\n"
            document = self._toml.parse(text)
            baseline = self._toml.dumps(document)
            data = document.unwrap()
            self._source = source
            self._baseline_text = baseline
            self._baseline_data = _freeze(data)
            self._document = document
            self._snapshot = self._make_snapshot(baseline, data)
        except (OSError, ValueError) as exc:
            self.error = f"无法读取配置 {self.path}: {exc}"
            raise ValueError(self.error) from exc

    def _make_snapshot(self, text: str, data: dict) -> ConfigSnapshot:
        names = tuple(name for name, value in data.items()
                      if name not in ROOT_FIELDS and isinstance(value, dict))
        selected = data.get("enable", [])
        enabled = (tuple(n for n in selected if isinstance(n, str))
                   if isinstance(selected, list) else ())
        raw_groups = data.get("groups", {})
        listener_groups = {}
        if isinstance(raw_groups, Mapping):
            for name, section in raw_groups.items():
                if isinstance(section, Mapping):
                    try:
                        listener_groups[name] = parse_listener_group(
                            name, section, complete=name in enabled)
                    except ValueError:
                        pass
        try:
            config, error = parse_config(data), ""
            services = {service.name: service for service in config.services}
        except ValueError as exc:
            config, error = None, str(exc)
            services = {}
            # 整体无效时仍区分各启用服务的状态；禁用服务不要求完整。
            for name in enabled:
                if name in ROOT_FIELDS:
                    continue
                try:
                    services[name] = (_compile_listener_group(listener_groups[name])
                                      if name in listener_groups else parse_service(name, data.get(name)))
                except ValueError:
                    pass
        dirty = text != self._baseline_text
        if not dirty and self._source is not None:
            # 无效 UTF-8 的替换字符基线可能与草稿同文，原始字节仍需显式修复。
            try:
                self._source.decode("utf-8")
            except UnicodeDecodeError:
                dirty = True
        frozen = _freeze(data) if dirty else self._baseline_data
        return ConfigSnapshot(
            text, frozen, self._baseline_data, names, enabled,
            dirty, config, error,
            MappingProxyType(services), _read_groups(data), MappingProxyType(listener_groups))

    @property
    def snapshot(self) -> ConfigSnapshot | None:
        if self.loaded and self._snapshot is None:
            text = self._toml.dumps(self._document)
            self._snapshot = self._make_snapshot(text, self._document.unwrap())
        return self._snapshot

    def _require_snapshot(self) -> ConfigSnapshot:
        snapshot = self.snapshot
        if snapshot is None:
            raise ValueError(self.error or "配置尚未加载")
        return snapshot

    @property
    def text(self) -> str:
        return self._require_snapshot().text

    def diff(self) -> str:
        """比较最近载入或保存的原文与草稿，不校验、保存或重载文件。"""
        snapshot = self._require_snapshot()
        lines = unified_diff(
            self._baseline_text.splitlines(keepends=True),
            snapshot.text.splitlines(keepends=True),
            fromfile=str(self.path), tofile=f"{self.path} (draft)")
        return "".join(
            line if line.endswith("\n")
            else f"{line}\n\\ No newline at end of file\n"
            for line in lines)

    @property
    def data(self) -> Mapping[str, Any]:
        return self._require_snapshot().data

    @property
    def dirty(self) -> bool:
        snapshot = self.snapshot
        return snapshot is not None and snapshot.dirty

    @property
    def names(self) -> list[str]:
        return list(self._require_snapshot().names)

    @property
    def enabled(self) -> list[str]:
        return list(self._require_snapshot().enabled)

    @property
    def groups(self) -> Mapping[str, tuple[str, ...]]:
        return self._require_snapshot().groups

    @property
    def listener_groups(self) -> Mapping[str, GroupConfig]:
        return self._require_snapshot().listener_groups

    def is_listener_group(self, name: str) -> bool:
        groups = self._require_snapshot().data.get("groups", {})
        return isinstance(groups, Mapping) and isinstance(groups.get(name), Mapping)

    def validate(self) -> Config:
        snapshot = self._require_snapshot()
        if snapshot.config is None:
            raise ValueError(snapshot.error)
        return snapshot.config

    def _edit(self):
        self._require_snapshot()
        return copy.deepcopy(self._document)

    def _update(self, document, *, record=True) -> None:
        previous = self._require_snapshot()
        text = self._toml.dumps(document)
        if text == previous.text:
            return
        snapshot = self._make_snapshot(text, document.unwrap())
        if record:
            self._undo.append(previous.text)
            self._redo.clear()
        self._document = document
        self._snapshot = snapshot

    def restore_text(self, text: str) -> None:
        """仅替换草稿；保留磁盘源和保存基线，语义错误留给快照展示。"""
        self._require_snapshot()
        if not isinstance(text, str):
            raise ValueError("草稿文本应为字符串")
        self._update(self._toml.parse(text))

    def undo(self) -> bool:
        if not self._undo:
            return False
        document = self._toml.parse(self._undo[-1])
        previous = self.text
        self._update(document, record=False)
        self._undo.pop()
        self._redo.append(previous)
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        document = self._toml.parse(self._redo[-1])
        previous = self.text
        self._update(document, record=False)
        self._redo.pop()
        self._undo.append(previous)
        return True

    def _restore_array_members(self, array, styles):
        """重排后恢复成员的字面量和注释，沿用数组编辑后的分隔符。"""
        from tomlkit.items import Comment, Whitespace

        items = []
        after_comment = False

        def append(item):
            nonlocal after_comment
            spelling = item.as_string()
            if spelling:
                if after_comment and (
                        not isinstance(item, Whitespace) or "\n" not in spelling):
                    items.append(self._toml.ws("\n"))
                after_comment = isinstance(item, Comment)
            items.append(item)

        # tomlkit 没有公开成员注释的读取接口；只读元素记录，再通过构造器重建。
        for group in array._value:
            if not isinstance(group.value, str):
                for item in group:
                    append(item)
                continue
            value, comment = styles.get(str(group.value), (group.value, None))
            for item in group:
                if isinstance(item, str):
                    append(value)
                elif not isinstance(item, Comment):
                    append(item)
            if comment is not None:
                append(comment)
        return type(array)(items, copy.copy(array.trivia))

    def _set_array(self, table, name: str, values: tuple[str, ...] | list[str]) -> None:
        """只修改变化的成员，保留数组缩进及未删除成员的注释。"""
        current = table.get(name)
        if (not isinstance(current, list)
                or any(not isinstance(member, str) for member in current)):
            table[name] = list(values)
            return
        original, selected = set(current), set(values)
        reordered = ([member for member in current if member in selected]
                     != [member for member in values if member in original])
        styles = {}
        if reordered:
            for group in current._value:
                if isinstance(group.value, str):
                    styles.setdefault(str(group.value), (group.value, group.comment))
        edits = SequenceMatcher(a=current, b=values, autojunk=False)
        for operation, start, stop, new_start, new_stop in reversed(edits.get_opcodes()):
            if operation == "equal":
                continue
            # 同位置的替换保留该成员的格式；增删不重写其他成员。
            replacement = values[new_start:new_stop]
            shared = min(stop - start, len(replacement))
            for offset in range(shared):
                current[start + offset] = replacement[offset]
            for index in range(stop - 1, start + shared - 1, -1):
                del current[index]
            for offset in range(shared, len(replacement)):
                current.insert(start + offset, replacement[offset])
        if reordered:
            table[name] = self._restore_array_members(current, styles)

    def _set_routes(self, table, values, *, renamed=None, key="routes") -> None:
        """按路由名或匿名子服务 key 复用表，保留字段及备用目标数组注释。"""
        entries = _thaw(values)
        current = table.get(key)
        grouped = key == "services"
        serialized = ([{field_name: value for field_name, value in row.items()
                        if field_name != "name"} for row in entries] if grouped else entries)
        if current is not None and current.unwrap() == serialized:
            return
        if not entries:
            table[key] = []
            return
        original = {(group_service_key(item, index) if grouped else item.get("name")): item
                    for index, item in enumerate(current)
                    if isinstance(item, Mapping)} if isinstance(current, list) else {}
        if renamed is not None and renamed[0] in original:
            original[renamed[1]] = original.pop(renamed[0])
        routes = self._toml.aot()
        for entry, fields in zip(entries, serialized):
            route = original.get(entry["name"])
            if route is None or not isinstance(route, self._toml.items.Table):
                route = self._toml.table()
            for field_name in list(route):
                if field_name not in fields:
                    del route[field_name]
            for field_name, value in fields.items():
                if field_name == "fallback_hosts":
                    self._set_array(route, field_name, value)
                elif field_name not in route or route[field_name] != value:
                    route[field_name] = value
            routes.append(route)
        table[key] = routes

    def _rename_group(self, document, old_name: str, name: str) -> None:
        """重建原表的条目顺序，同时保留成员数组和独立注释。"""
        groups = document["groups"]
        body = getattr(getattr(groups, "value", None), "body", None)
        if body is None:
            body = [(self._toml.key(key), value) for key, value in groups.items()]
        renamed = (self._toml.inline_table()
                   if getattr(groups, "is_inline_table", lambda: False)()
                   else self._toml.table())
        for key, value in body:
            if key is not None and key.key == old_name:
                renamed_key = self._toml.key(name)
                spelling = key.as_string()
                renamed_key.sep = spelling[len(spelling.rstrip()):] + key.sep
                key = renamed_key
            renamed.append(key, value)
        document["groups"] = renamed

    def _sync_service_groups(self, document, old_name: str, name: str | None) -> None:
        groups = document.get("groups")
        if not isinstance(groups, Mapping):
            return
        for members in groups.values():
            if not isinstance(members, list):
                continue
            for index in range(len(members) - 1, -1, -1):
                if members[index] == old_name:
                    if name is None:
                        del members[index]
                    else:
                        members[index] = name

    def set_service(self, old_name: str | None, name: str,
                    values: dict, enabled: bool, *, drop_unknown=False) -> None:
        snapshot = self._require_snapshot()
        if not name.strip() or name in ROOT_FIELDS:
            raise ValueError("服务名称不能为空，也不能为 enable、verbose 或 groups")
        if self.is_listener_group(name):
            raise ValueError(f"服务名称 {name!r} 与监听分组同名")
        if name != old_name and name in snapshot.data:
            raise ValueError(f"服务名称 {name!r} 已存在")
        if old_name is not None and old_name not in snapshot.names:
            raise ValueError(f"服务 [{old_name}] 不存在")
        existing = snapshot.data.get(old_name, {}) if old_name else {}
        values = dict(values)
        clear_match = values.get("protocol") == "tcp" and "match_host" not in values
        clear_routes = (values.get("protocol") == "tcp" and "routes" in values
                        and isinstance(values["routes"], (list, tuple)) and not values["routes"])
        if clear_routes:
            del values["routes"]
        for key in ("protocol", "match_host", "desync", "fallback_hosts", "routes", "learn"):
            if (key == "match_host" and clear_match) or (key == "routes" and clear_routes):
                continue
            if key in existing:
                values.setdefault(key, existing[key])
        validation = values
        if enabled and not drop_unknown:
            validation = {key: value for key, value in existing.items()
                          if key not in SERVICE_FIELDS}
            validation.update(values)
        _validate_fields(name, validation, complete=enabled)
        document = self._edit()
        if not old_name:
            table = self._toml.table()
        elif old_name != name:
            table = document.pop(old_name)
        else:
            table = document[name]
        if drop_unknown:
            for key in list(table):
                if key not in SERVICE_FIELDS:
                    del table[key]
        for key in SERVICE_FIELDS:
            if key in values:
                if key == "routes":
                    self._set_routes(table, values[key])
                elif key == "fallback_hosts":
                    self._set_array(table, key, values[key])
                else:
                    table[key] = values[key]
            elif key in table:
                del table[key]
        document[name] = table
        selected = [name if n == old_name else n for n in snapshot.enabled]
        if enabled and name not in selected:
            selected.append(name)
        self._set_array(
            document, "enable", selected if enabled else [n for n in selected if n != name])
        if old_name is not None and old_name != name:
            self._sync_service_groups(document, old_name, name)
        self._update(document)

    def _route_data(self, service: str):
        snapshot = self._require_snapshot()
        if self.is_listener_group(service):
            section = snapshot.data["groups"][service]
            values = section.get("services", ())
            if (not isinstance(values, (list, tuple))
                    or any(not isinstance(value, Mapping) for value in values)):
                raise ValueError(f"[groups.{service}].services 应为子服务配置表数组")
            return snapshot, section, [
                dict(value, name=group_service_key(value, index))
                for index, value in enumerate(values)]
        if service not in snapshot.names:
            raise ValueError(f"服务 [{service}] 不存在")
        section = snapshot.data[service]
        if section.get("protocol", "tcp") != "socks5":
            raise ValueError(f"服务 [{service}] 的 routes 仅适用于 socks5")
        values = section.get("routes", ())
        if (not isinstance(values, (list, tuple))
                or any(not isinstance(value, Mapping) for value in values)):
            raise ValueError(f"[{service}].routes 应为路由配置表数组")
        routes = [dict(value) for value in values]
        if "routes" not in section and "match_host" in section:
            # 读取服务级 match_host 时构造虚拟 default 规则，不修改草稿。
            default_route = {key: value for key, value in section.items()
                             if key in ROUTE_FIELDS and key not in {"name", "enabled"}}
            routes.append(dict(default_route, name="default"))
        return snapshot, section, routes

    def _update_routes(self, service, snapshot, section, routes, *, renamed=None):
        document = self._edit()
        self._write_routes(document, service, snapshot, section, routes, renamed=renamed)
        self._update(document)

    def _write_routes(self, document, service, snapshot, section, routes, *, renamed=None):
        if self.is_listener_group(service):
            parse_listener_group(service, dict(section, services=routes),
                                 complete=service in snapshot.enabled)
            self._set_routes(document["groups"][service], routes,
                             renamed=renamed, key="services")
            return
        migrating = "routes" not in section and "match_host" in section
        candidate = dict(section, routes=routes)
        if migrating:
            del candidate["match_host"]
        _validate_fields(service, candidate, complete=service in snapshot.enabled)
        table = document[service]
        if migrating:
            default_route = self._toml.table()
            default_route["name"] = "default"
            for key in table:
                if key in ROUTE_FIELDS and key not in {"name", "enabled"}:
                    default_route[key] = copy.deepcopy(table[key])
            collection = self._toml.aot()
            collection.append(default_route)
            table["routes"] = collection
            del table["match_host"]
        self._set_routes(table, routes, renamed=renamed)

    def set_route(self, service: str, old_name: str | None, name: str,
                  values: dict, enabled: bool = True) -> None:
        if self.is_listener_group(service):
            self.set_group_service(service, old_name, values, enabled)
            return
        snapshot, section, routes = self._route_data(service)
        renamed = (old_name, name)
        if (old_name is None and name == "default"
                and "routes" not in section and "match_host" in section):
            # 仅新增同名规则时避让；编辑已有虚拟 default 保持正常身份。
            routes[0]["name"] = "legacy"
            renamed = ("default", "legacy")
        names = [route.get("name") for route in routes]
        if old_name is not None and old_name not in names:
            raise ValueError(f"服务 [{service}] 的路由 {old_name!r} 不存在")
        if name != old_name and name in names:
            raise ValueError(f"服务 [{service}] 的路由 {name!r} 已存在")
        index = names.index(old_name) if old_name is not None else len(routes)
        route = dict(routes[index]) if index < len(routes) else {}
        route.update(values)
        route.update(name=name, enabled=enabled)
        if index < len(routes):
            routes[index] = route
        else:
            routes.append(route)
        self._update_routes(service, snapshot, section, routes, renamed=renamed)

    def set_group_service(self, group: str, old_key: str | None, values: dict,
                          enabled: bool = True) -> str:
        if not self.is_listener_group(group):
            raise ValueError(f"监听分组 {group!r} 不存在")
        snapshot, section, routes = self._route_data(group)
        keys = [route["name"] for route in routes]
        if old_key is not None and old_key not in keys:
            raise ValueError(f"监听分组 {group!r} 的子服务 {old_key!r} 不存在")
        index = keys.index(old_key) if old_key is not None else len(routes)
        route = dict(routes[index]) if index < len(routes) else {}
        route.update(values)
        route["enabled"] = enabled
        identity = group_service_key(route, index)
        route["name"] = identity
        if index < len(routes):
            routes[index] = route
        else:
            routes.append(route)
        self._update_routes(group, snapshot, section, routes, renamed=(old_key, identity))
        return identity

    def delete_route(self, service: str, name: str) -> None:
        snapshot, section, routes = self._route_data(service)
        names = [route.get("name") for route in routes]
        if name not in names:
            raise ValueError(f"服务 [{service}] 的路由 {name!r} 不存在")
        del routes[names.index(name)]
        self._update_routes(service, snapshot, section, routes)

    def toggle_route(self, service: str, name: str) -> None:
        _, _, routes = self._route_data(service)
        route = next((route for route in routes if route.get("name") == name), None)
        if route is None:
            raise ValueError(f"服务 [{service}] 的路由 {name!r} 不存在")
        enabled = route.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"[{service}.routes.{name}].enabled 应为 true 或 false")
        self.set_route(service, name, name, {}, not enabled)

    def set_learning(self, service: str, enabled: bool) -> None:
        if self.is_listener_group(service):
            self.set_group_learning(service, enabled)
            return
        if not isinstance(enabled, bool):
            raise ValueError("learn 应为 true 或 false")
        snapshot = self._require_snapshot()
        if service not in snapshot.names:
            raise ValueError(f"服务 [{service}] 不存在")
        section = snapshot.data[service]
        if section.get("protocol", "tcp") != "socks5":
            raise ValueError(f'[{service}].learn 仅适用于 protocol = "socks5"')
        if section.get("learn", False) is enabled:
            return
        document = self._edit()
        document[service]["learn"] = enabled
        self._update(document)

    def adopt_routes(self, service: str, routes: tuple[RouteConfig, ...]) -> int:
        """预验证后一次接纳学习规则；手工规则（含停用规则）始终优先。"""
        return self.adopt_learning({service: routes})

    def adopt_learning(self, routes_by_entry: Mapping[str, tuple[RouteConfig, ...]]) -> int:
        """按入口合并已验证规则；全部校验后作为一次草稿修改提交。"""
        document = self._edit()
        adopted = 0
        for service, routes in routes_by_entry.items():
            snapshot, section, current = self._route_data(service)
            if (not isinstance(routes, tuple)
                    or any(not isinstance(route, RouteConfig) for route in routes)):
                raise ValueError("学习规则应为 RouteConfig 元组")
            grouped = self.is_listener_group(service)
            parse = _parse_group_services if grouped else _parse_routes
            learned = tuple(parse(service, (asdict(route),))[0] for route in routes)
            existing = parse(service, current, complete=service in snapshot.enabled)
            matches = {(route.match_host, route.target_port)
                       for route in existing if route.match_host}
            names = {route.name for route in existing}
            previous_count = len(current)
            for route in learned:
                match = (route.match_host, route.target_port)
                if match in matches:
                    continue
                name = route.name
                if not grouped and name in names:
                    prefix = f"learn-{name}"
                    name = prefix
                    suffix = 2
                    while name in names:
                        name = f"{prefix}-{suffix}"
                        suffix += 1
                current.append(asdict(replace(route, name=name)))
                matches.add(match)
                names.add(name)
                adopted += 1
            if len(current) != previous_count:
                self._write_routes(document, service, snapshot, section, current)
        if adopted:
            self._update(document)
        return adopted

    def delete_service(self, name: str) -> None:
        snapshot = self._require_snapshot()
        if name not in snapshot.names:
            raise ValueError(f"服务 [{name}] 不存在")
        document = self._edit()
        del document[name]
        self._set_array(document, "enable", [n for n in snapshot.enabled if n != name])
        self._sync_service_groups(document, name, None)
        self._update(document)

    def _set_enabled(self, values: list[str]) -> None:
        """启用列表未变时复用快照，否则保留数组格式提交草稿。"""
        if tuple(values) == self._require_snapshot().enabled:
            return
        document = self._edit()
        self._set_array(document, "enable", values)
        self._update(document)

    def toggle_service(self, name: str) -> None:
        snapshot = self._require_snapshot()
        if name not in snapshot.names:
            raise ValueError(f"服务 [{name}] 不存在")
        selected = list(snapshot.enabled)
        self._set_enabled(
            [n for n in selected if n != name] if name in selected else selected + [name])

    def set_all_enabled(self, enabled: bool) -> None:
        snapshot = self._require_snapshot()
        if not isinstance(enabled, bool):
            raise ValueError("服务启用状态应为 true 或 false")
        all_names = snapshot.names + tuple(name for name in snapshot.groups
                                           if self.is_listener_group(name))
        names, selected = set(all_names), set(snapshot.enabled)
        values = (
            [name for name in snapshot.enabled if name in names]
            + [name for name in all_names if name not in selected]
            if enabled else [])
        self._set_enabled(values)

    def _check_listener_port(self, name: str, port: int, old_name: str | None = None) -> None:
        snapshot = self._require_snapshot()
        groups = snapshot.data.get("groups", {})
        if isinstance(groups, Mapping):
            for other_name, section in groups.items():
                if (other_name != old_name and isinstance(section, Mapping)
                        and type(section.get("listen_port")) is int
                        and section["listen_port"] == port):
                    raise ValueError(f"监听分组 {name!r} 的 listen_port 与 {other_name!r} 冲突: {port}")
        for service in snapshot.names:
            if (service in snapshot.enabled
                    and type(snapshot.data[service].get("listen_port")) is int
                    and snapshot.data[service]["listen_port"] == port):
                raise ValueError(f"监听分组 {name!r} 的 listen_port 与服务 {service!r} 冲突: {port}")

    def set_listener_group(self, old_name: str | None, name: str, listen_port: int,
                           learn: bool = True, enabled: bool = False) -> None:
        snapshot = self._require_snapshot()
        if not isinstance(enabled, bool):
            raise ValueError("分组启用状态应为 true 或 false")
        groups = snapshot.data.get("groups", {})
        if not isinstance(groups, Mapping):
            groups = {}
        if old_name is not None and old_name not in groups:
            raise ValueError(f"分组 {old_name!r} 不存在")
        if name != old_name and name in groups:
            raise ValueError(f"分组 {name!r} 已存在")
        if name in snapshot.data:
            raise ValueError(f"监听分组 {name!r} 不能与根服务或保留字段同名")
        existing = groups.get(old_name) if old_name is not None else None
        if existing is not None and not isinstance(existing, Mapping) and existing:
            raise ValueError("非空成员分组不能覆盖为监听分组；请先移除或重新分配成员")
        candidate = dict(existing) if isinstance(existing, Mapping) else {"services": []}
        candidate.update(listen_port=listen_port, learn=learn)
        parse_listener_group(name, candidate, complete=enabled)
        self._check_listener_port(name, listen_port, old_name)
        document = self._edit()
        if not isinstance(document.get("groups"), Mapping):
            document["groups"] = self._toml.table()
        if old_name is not None and old_name != name:
            self._rename_group(document, old_name, name)
        current = document["groups"].get(name)
        if not isinstance(current, Mapping):
            table = self._toml.table()
            if current is not None:
                table.trivia.comment = current.trivia.comment
            table["listen_port"] = listen_port
            table["learn"] = learn
            table["services"] = []
            document["groups"][name] = table
        else:
            current["listen_port"] = listen_port
            current["learn"] = learn
        selected = [name if n == old_name and isinstance(existing, Mapping) else n
                    for n in snapshot.enabled]
        if enabled and name not in selected:
            selected.append(name)
        self._set_array(document, "enable", selected if enabled else [n for n in selected if n != name])
        self._update(document)

    def set_group_learning(self, name: str, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("learn 应为 true 或 false")
        snapshot = self._require_snapshot()
        if not self.is_listener_group(name):
            raise ValueError(f"监听分组 {name!r} 不存在")
        if snapshot.data["groups"][name].get("learn", False) is enabled:
            return
        document = self._edit()
        document["groups"][name]["learn"] = enabled
        self._update(document)

    def set_group(self, old_name: str | None, name: str,
                  members: list[str] | tuple[str, ...]) -> None:
        snapshot = self._require_snapshot()
        if self.is_listener_group(name) or (old_name is not None and self.is_listener_group(old_name)):
            raise ValueError("监听分组请使用 set_listener_group 编辑")
        members = _validate_group(name, members, snapshot.data)
        if name != old_name and name in snapshot.groups:
            raise ValueError(f"分组 {name!r} 已存在")
        if old_name is not None and old_name not in snapshot.groups:
            raise ValueError(f"分组 {old_name!r} 不存在")
        raw_groups = snapshot.data.get("groups", {})
        if (old_name == name and isinstance(raw_groups, Mapping)
                and raw_groups.get(name) == members):
            return
        document = self._edit()
        if not isinstance(document.get("groups"), Mapping):
            document["groups"] = self._toml.table()
        if old_name is not None and old_name != name:
            self._rename_group(document, old_name, name)
        self._set_array(document["groups"], name, members)
        self._update(document)

    def delete_group(self, name: str) -> None:
        snapshot = self._require_snapshot()
        if name not in snapshot.groups:
            raise ValueError(f"分组 {name!r} 不存在")
        document = self._edit()
        if self.is_listener_group(name):
            self._set_array(document, "enable", [n for n in snapshot.enabled if n != name])
        del document["groups"][name]
        self._update(document)

    def set_group_enabled(self, name: str, enabled: bool) -> None:
        snapshot = self._require_snapshot()
        if not isinstance(enabled, bool):
            raise ValueError("分组启用状态应为 true 或 false")
        if name not in snapshot.groups:
            raise ValueError(f"分组 {name!r} 不存在")
        if self.is_listener_group(name):
            selected = list(snapshot.enabled)
            if enabled and name not in selected:
                selected.append(name)
            self._set_enabled(selected if enabled else [n for n in selected if n != name])
            return
        members = _validate_group(name, snapshot.data["groups"][name], snapshot.data)
        selected = list(snapshot.enabled)
        if enabled:
            selected_set = set(selected)
            selected.extend(member for member in members if member not in selected_set)
        else:
            excluded = set(members)
            selected = [member for member in selected if member not in excluded]
        self._set_enabled(selected)

    def toggle_group(self, name: str) -> None:
        snapshot = self._require_snapshot()
        if name not in snapshot.groups:
            raise ValueError(f"分组 {name!r} 不存在")
        enabled = set(snapshot.enabled)
        self.set_group_enabled(name, name not in enabled if self.is_listener_group(name)
                               else not enabled.issuperset(snapshot.groups[name]))

    def set_verbose(self, value: bool) -> None:
        if not isinstance(value, bool):
            raise ValueError("verbose 应为 true 或 false")
        # 缺失键和 0/1 不等同于已显式设置的布尔值。
        if self._require_snapshot().data.get("verbose") is value:
            return
        document = self._edit()
        document["verbose"] = value
        self._update(document)

    @property
    def _history_directory(self) -> Path:
        return self.path.parent / ".kiri-history" / self.path.name

    def history(self) -> tuple[Path, ...]:
        directory = self._history_directory
        if directory.resolve() != directory:
            raise ValueError("历史目录不能通过符号链接跳转")
        if not directory.exists():
            return ()
        return tuple(sorted(
            (path for path in directory.iterdir()
             if path.suffix == ".toml" and not path.is_symlink() and path.is_file()),
            key=lambda path: path.name, reverse=True))

    def restore_history(self, path: str | Path) -> None:
        candidate = Path(path).absolute()
        directory = self._history_directory
        if (directory.resolve() != directory or candidate.is_symlink()
                or candidate.parent.resolve() != directory or not candidate.is_file()
                or candidate.suffix != ".toml"):
            raise ValueError("只能恢复当前配置历史目录内的备份文件")
        text = candidate.read_text(encoding="utf-8")
        if self.loaded:
            self.restore_text(text)
            return

        # 坏配置没有可编辑快照；先准备完整恢复状态，任何失败均不改变 store。
        source = self._read_source()
        baseline_text = source.decode("utf-8", errors="replace") if source is not None else ""
        try:
            baseline_data = _freeze(tomllib.loads(baseline_text))
        except tomllib.TOMLDecodeError:
            baseline_data = MappingProxyType({})
        document = self._toml.parse(text)
        data = document.unwrap()
        snapshot = self._make_snapshot(self._toml.dumps(document), data)
        if snapshot.config is None:
            raise ValueError(snapshot.error)
        snapshot = replace(snapshot, data=_freeze(data), baseline_data=baseline_data, dirty=True)

        self._source = source
        self._baseline_text = baseline_text
        self._baseline_data = baseline_data
        self._document = document
        self._snapshot = snapshot
        self.error = ""
        self._undo.clear()
        self._redo.clear()

    def _backup_source(self, source: bytes) -> None:
        directory = self._history_directory
        if directory.resolve() != directory:
            raise ValueError("历史目录不能通过符号链接跳转")
        directory.parent.mkdir(mode=0o700, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        previous = self.history()
        newest = int(previous[0].name.split("-", 1)[0]) if previous else 0
        timestamp = max(time.time_ns(), newest + 1)
        fd, temporary = tempfile.mkstemp(
            prefix=f"{timestamp:020d}-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(source)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, Path(temporary).with_suffix(".toml"))
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)
        for path in self.history()[self.history_limit:]:
            path.unlink()

    def _read_source(self) -> bytes | None:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def _check_source(self) -> None:
        if self._read_source() != self._source:
            raise ConfigConflictError("配置文件已被外部修改，请重新载入后再保存")

    def save(self) -> None:
        snapshot = self._require_snapshot()
        if snapshot.config is None:
            raise ValueError(snapshot.error)
        content = snapshot.text.encode("utf-8")
        previous_source = self._source
        self._check_source()
        mode = stat.S_IMODE(self.path.stat().st_mode) if self._source is not None else 0o600
        fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.",
                                         suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_source()
            os.replace(temporary, self.path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)
        self._source = content
        self._baseline_text = snapshot.text
        self._baseline_data = snapshot.data
        self._snapshot = replace(snapshot, baseline_data=snapshot.data, dirty=False)
        self.history_error = ""
        if self.history_limit and previous_source is not None:
            try:
                self._backup_source(previous_source)
            except Exception as exc:
                # 主配置已经提交；备份失败只作为独立诊断，不伪装成保存失败。
                self.history_error = f"配置已保存，历史备份失败: {exc}"
