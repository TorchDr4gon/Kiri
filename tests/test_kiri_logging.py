"""日志格式、失败上下文及应用差异的离线单元回归；不创建 socket。"""

import asyncio
from dataclasses import fields, replace
import errno
from functools import partial
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import kiri_core as core
from kiri_config import Config, ConfigStore, ServiceConfig


TARGET = "2001:db8::10"
PAYLOAD = b"\x00private-application-payload"
CREDENTIAL = b"synthetic-private-password"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(
            asyncio, name, AsyncMock(side_effect=AssertionError("仅允许内存桩")))


class MemoryWriter:
    def __init__(self, *, write_error=None, fail_drain_at=None):
        self.writes = []
        self.closed = False
        self.drains = 0
        self.write_error = write_error
        self.fail_drain_at = fail_drain_at
        self.transport = SimpleNamespace(abort=Mock())

    def write(self, data):
        if self.write_error:
            raise self.write_error
        self.writes.append(bytes(data))

    async def drain(self):
        self.drains += 1
        if self.drains == self.fail_drain_at:
            raise ConnectionResetError("reply drain reset")

    def get_extra_info(self, key):
        return ("127.0.0.1", 32000) if key == "sockname" else None

    def can_write_eof(self):
        return True

    def write_eof(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class MemoryServer:
    def __init__(self):
        self.closed = False

    async def start_serving(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


@pytest.fixture
def offline_listeners(monkeypatch):
    start = AsyncMock(side_effect=lambda *args, **kwargs: MemoryServer())
    monkeypatch.setattr(asyncio, "start_server", start)
    return start


def stream(data=b""):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


def socks_request(host="match.example", port=443):
    encoded = host.encode("ascii")
    return (b"\x05\x01\x00" + b"\x05\x01\x00\x03"
            + bytes((len(encoded),)) + encoded + port.to_bytes(2, "big") + PAYLOAD)


async def handle(reader, writer, *, verbose=False, **kwargs):
    manager = core.RelayManager()
    manager.config = Config((), verbose=verbose)
    await asyncio.wait_for(core._handle_connection(
        reader, writer, TARGET, 443, "raw", 0, 17,
        log=partial(manager.log, service="relay"), **kwargs), 1)
    return manager


def assert_diagnostic(manager, keyword, phase, endpoint, *, configured=False):
    errors = [event for event in manager.logs if event.level == "ERROR"]
    assert len(errors) == 1
    event = errors[0]
    assert event.service == "relay"
    assert event.message.startswith("[conn 17] ")
    assert keyword in event.message
    assert f"阶段={phase} " in event.message
    assert f"{'配置目标' if configured else '目标'}={endpoint}" in event.message
    assert manager.stats["relay"].last_error == event.message
    messages = "\n".join(item.message for item in manager.logs)
    assert PAYLOAD[1:].decode() not in messages
    assert CREDENTIAL.decode() not in messages
    assert "被封" not in messages and "封禁" not in messages
    summaries = [item.message for item in manager.logs if "已关闭" in item.message]
    if manager.config.verbose:
        assert len(summaries) == 1
        assert re.fullmatch(
            r"\[conn 17\] 已关闭 阶段=\S+ 结果=\S+ 耗时=\d+ms "
            r"↑=\d+B ↓=\d+B EOF顺序=\S+", summaries[0])
        assert f"阶段={phase.split('/')[0]} " in summaries[0]
    else:
        assert not summaries


def test_log_timestamp_has_milliseconds_from_one_instant_and_keeps_api(monkeypatch):
    sink = Mock()
    manager = core.RelayManager(log_sink=sink)
    instants = (59_999_999_999, 60_000_000_000, 60_001_000_000)
    expected = [
        time.strftime("%H:%M:%S", time.localtime(value // 1_000_000_000))
        + f".{value // 1_000_000 % 1000:03d}"
        for value in instants
    ]
    clock = Mock(side_effect=instants)
    monkeypatch.setattr(core.time, "time_ns", clock)
    manager.log("INFO", "隐藏详情", detail=True)
    for message in ("first", "second", "third"):
        manager.log("ERROR", message, "relay")
    assert [event.timestamp for event in manager.logs] == expected
    assert [event.sequence for event in manager.logs] == [1, 2, 3]
    assert clock.call_count == 3
    assert [call.args[0] for call in sink.call_args_list] == list(manager.logs)
    assert manager.stats["relay"].last_error == "third"
    assert tuple(field.name for field in fields(core.LogEvent)) == (
        "sequence", "timestamp", "level", "service", "message", "detail", "summary")
    assert all(not event.detail and event.summary == "" for event in manager.logs)


@pytest.mark.parametrize("service", [None, "", "中继"])
def test_log_event_string_is_shared_standard_line(service):
    event = core.LogEvent(7, "12:34:56.007", "ERROR", service, "连接失败")
    assert str(event) == f"12:34:56.007 ERROR [{service or 'kiri'}] 连接失败"
    assert event.message == "连接失败"


def test_plain_mode_sink_uses_log_event_string(run_loop, monkeypatch, capsys):
    async def check():
        event = core.LogEvent(1, "12:34:56.007", "INFO", "relay", "ready")

        class Manager:
            def __init__(self, sink):
                self.sink = sink

            async def apply(self, config):
                self.sink(event)

            async def shutdown(self):
                pass

        monkeypatch.setattr(core, "RelayManager", Manager)
        monkeypatch.setattr(core.LogEvent, "__str__", lambda self: "shared-log-line")
        loop = SimpleNamespace(
            add_signal_handler=lambda sig, callback: callback(),
            remove_signal_handler=lambda sig: True)
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
        service = ServiceConfig("relay", 8443, TARGET, 443)
        assert await core._amain(Config((service,))) == 0
        engine = "uvloop" if core.uvloop is not None else "asyncio"
        assert capsys.readouterr().out.splitlines() == [
            "shared-log-line",
            f"kiri: 已开启（{engine}, 无 root, Ctrl-C 退出）",
            "kiri: 已退出",
        ]

    run_loop(check())


def test_plain_startup_logs_service_once_with_complete_settings(
        run_loop, monkeypatch, capsys, offline_listeners):
    async def check():
        loop = SimpleNamespace(
            add_signal_handler=lambda sig, callback: callback(),
            remove_signal_handler=lambda sig: True)
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
        service = ServiceConfig(
            "relay", 8443, TARGET, 443, mode="tls", gap_ms=7,
            protocol="socks5", match_host="match.example", desync="oob")
        assert await core._amain(Config((service,))) == 0
        output = capsys.readouterr().out
        records = [line for line in output.splitlines() if "[relay]" in line]
        assert len(records) == 1
        assert records[0].endswith(
            f"服务已新增 入口=127.0.0.1:8443 协议=socks5 目标=[{TARGET}]:443 "
            "mode=tls gap=7ms desync=oob match_host=match.example")
        assert output.count("127.0.0.1:8443") == 1
        assert output.count(f"[{TARGET}]:443") == 1
        assert "已开启" in output
        assert output.splitlines()[-1] == "kiri: 已退出"

    run_loop(check())


@pytest.mark.parametrize(("options", "data", "keyword", "phase"), [
    ({"protocol": "invalid"}, PAYLOAD, "不支持的入站协议", "入站协议检查"),
    ({"desync": "invalid"}, PAYLOAD, "不支持的 DPI 去同步策略", "入站协议检查"),
    ({"protocol": "socks5"}, b"\x05\x01\x02" + CREDENTIAL + PAYLOAD,
     "SOCKS5 握手失败", "SOCKS5协商"),
])
def test_preconnect_errors_name_phase_and_only_configured_target(
        run_loop, options, data, keyword, phase):
    async def check():
        writer = MemoryWriter()
        manager = await handle(stream(data), writer, **options)
        assert_diagnostic(manager, keyword, phase, f"[{TARGET}]:443", configured=True)
        asyncio.open_connection.assert_not_awaited()
        assert writer.closed

    run_loop(check())


@pytest.mark.parametrize("route", ["tcp", "matched", "direct"])
@pytest.mark.parametrize("error", [
    ConnectionRefusedError(errno.ECONNREFUSED, "refused"), TimeoutError("connect timeout"),
])
def test_connect_errors_name_actual_target_and_keep_verbose_summary(
        run_loop, monkeypatch, route, error):
    async def check():
        connect = AsyncMock(side_effect=error)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        writer = MemoryWriter()
        if route == "tcp":
            reader, options = stream(PAYLOAD), {}
        else:
            requested = "other.example" if route == "direct" else "match.example"
            reader = stream(socks_request(requested, 9443 if route == "direct" else 443))
            options = {"protocol": "socks5", "match_host": "match.example"}
        manager = await handle(reader, writer, verbose=True, **options)
        host, port = ("other.example", 9443) if route == "direct" else (TARGET, 443)
        endpoint = f"{host}:{port}" if route == "direct" else f"[{host}]:{port}"
        keyword = "连接失败" if route == "tcp" else "SOCKS5 上游连接失败"
        assert_diagnostic(manager, keyword, "上游建连", endpoint)
        connect.assert_awaited_once_with(host, port)
        assert writer.closed

    run_loop(check())


@pytest.mark.parametrize(("failure", "verbose"), [
    ("write", False), ("reply", False), ("oob", False), ("oob", True),
])
def test_forward_reply_and_oob_errors_have_precise_context_and_keep_summary(
        run_loop, monkeypatch, failure, verbose):
    async def check():
        remote = MemoryWriter(
            write_error=ConnectionResetError("upstream write reset")
            if failure == "write" else None)
        monkeypatch.setattr(asyncio, "open_connection",
                            AsyncMock(return_value=(stream(), remote)))
        oob = AsyncMock(side_effect=OSError("urgent send unavailable"))
        monkeypatch.setattr(core, "_send_oob", oob)
        writer = MemoryWriter(fail_drain_at=2 if failure == "reply" else None)
        options = {}
        if failure == "reply":
            reader = stream(socks_request())
            options.update(protocol="socks5", match_host="match.example")
        else:
            reader = stream(PAYLOAD)
            options["desync"] = "oob" if failure == "oob" else "none"
        manager = await handle(reader, writer, verbose=verbose, **options)
        phase = {"write": "转发", "reply": "SOCKS5回复", "oob": "转发/OOB"}[failure]
        assert_diagnostic(manager, "转发失败", phase, f"[{TARGET}]:443")
        assert writer.closed and remote.closed
        if failure == "oob":
            oob.assert_awaited_once_with(remote)
            assert b"".join(remote.writes) == PAYLOAD[:2]
            assert "urgent send unavailable" in manager.stats["relay"].last_error
        else:
            oob.assert_not_awaited()

    run_loop(check())


def test_reverse_pump_failure_while_oob_waits_is_not_mislabeled(
        run_loop, monkeypatch):
    async def check():
        entered, cancelled, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send_oob(writer):
            entered.set()
            try:
                await waiting.wait()
            finally:
                cancelled.set()

        async def read(count):
            await entered.wait()
            raise ConnectionResetError("reverse pump reset")

        monkeypatch.setattr(core, "_send_oob", send_oob)
        remote = MemoryWriter()
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(
            SimpleNamespace(read=read), remote)))
        manager = await handle(stream(PAYLOAD), MemoryWriter(), desync="oob")
        assert_diagnostic(manager, "reverse pump reset", "转发", f"[{TARGET}]:443")
        assert "阶段=转发/OOB" not in manager.stats["relay"].last_error
        assert entered.is_set() and cancelled.is_set()

    run_loop(check())


def test_unexpected_connection_error_keeps_identity_without_guessing_phase(
        run_loop, monkeypatch):
    async def check():
        service = ServiceConfig("relay", 8443, TARGET, 443)
        manager = core.RelayManager()
        runtime = core.ServiceRuntime(service, core.ServiceStats())
        manager.routes[service.listen_port] = runtime
        monkeypatch.setattr(manager, "_serve", AsyncMock(side_effect=RuntimeError("unexpected")))
        writer = MemoryWriter()
        manager._accept(service.listen_port, stream(), writer)
        await asyncio.gather(*tuple(manager.tasks), return_exceptions=True)
        errors = [event for event in manager.logs if event.level == "ERROR"]
        assert len(errors) == 1
        assert errors[0].message.startswith("[conn 1] 连接处理异常:")
        assert f"配置目标=[{TARGET}]:443" in errors[0].message
        assert "阶段=" not in errors[0].message
        assert writer.closed and not manager.tasks and not runtime.tasks

    run_loop(check())


def service_changes(manager):
    return [event for event in manager.logs
            if event.level == "INFO" and event.service is not None]


def test_apply_logs_only_real_service_changes_with_routes_and_field_diffs(
        run_loop, offline_listeners):
    async def check():
        manager = core.RelayManager()
        one = ServiceConfig("one", 8443, "old.example", 443, mode="raw", gap_ms=0)
        steady = replace(one, name="steady", listen_port=8444)
        removed = replace(one, name="removed", listen_port=8445, target_host=TARGET)
        try:
            await manager.apply(Config((one, steady, removed)))
            added = service_changes(manager)
            assert [event.service for event in added] == ["one", "steady", "removed"]
            assert all("服务已新增" in event.message for event in added)
            assert added[0].message == (
                "服务已新增 入口=127.0.0.1:8443 协议=tcp 目标=old.example:443 "
                "mode=raw gap=0ms desync=none")
            assert added[0].summary == "入口已新增 · 端口 8443"
            assert manager.logs[-1].summary == "配置已应用，3 个入口"
            old_runtime = manager.runtimes["steady"]
            old_listener = manager.servers[steady.listen_port]
            manager.logs.clear()
            changed = replace(
                one, listen_port=18443, target_host=TARGET, target_port=9443,
                protocol="socks5", match_host="match.example", mode="tls",
                gap_ms=5, desync="oob")
            new = replace(one, name="new", listen_port=8446)
            await manager.apply(Config((changed, steady, new)))
            events = {event.service: event for event in service_changes(manager)}
            assert set(events) == {"one", "removed", "new"}
            assert events["one"].message == (
                "服务已修改 入口=127.0.0.1:8443→127.0.0.1:18443 "
                f"协议=tcp→socks5 目标=old.example:443→[{TARGET}]:9443 "
                "mode=raw→tls gap=0ms→5ms match_host=无→match.example desync=none→oob")
            assert events["removed"].message == (
                f"服务已停用 入口=127.0.0.1:8445 协议=tcp 目标=[{TARGET}]:443")
            assert "服务已新增" in events["new"].message
            assert events["one"].summary == "入口已修改 · 端口 8443→18443"
            assert events["removed"].summary == "入口已停用 · 端口 8445"
            assert events["new"].summary == "入口已新增 · 端口 8446"
            assert manager.runtimes["steady"] is old_runtime
            assert manager.servers[steady.listen_port] is old_listener
            assert manager.logs[-1].message == "配置已应用，运行 3 个服务"
            assert manager.logs[-1].summary == "配置已应用，3 个入口"

            manager.logs.clear()
            await manager.apply(Config((changed, steady, new)))
            await manager.apply(Config((new, changed, steady), verbose=True))
            assert not service_changes(manager)
            assert [event.message for event in manager.logs] == [
                "配置已应用，运行 3 个服务", "配置已应用，运行 3 个服务"]
            manager.logs.clear()
            await manager.apply(Config((replace(changed, gap_ms=10), steady, new)))
            assert [event.message for event in service_changes(manager)] == [
                "服务已修改 gap=5ms→10ms"]
            assert service_changes(manager)[0].summary == "入口已修改 · 端口 18443"
        finally:
            await manager.shutdown()

    run_loop(check())


def test_group_only_apply_saves_metadata_without_service_change_logs(
        config_dir, run_loop, monkeypatch, offline_listeners):
    async def check():
        store = ConfigStore(config_dir / "logging.toml")
        store.load()
        store.set_service(None, "one", {
            "listen_port": 8443, "target_host": TARGET, "target_port": 443,
        }, True)
        store.set_group(None, "old", ["one"])
        manager = core.RelayManager()
        try:
            await manager.apply(store.validate())
            manager.logs.clear()
            store.set_group("old", "renamed", ["one"])
            save = Mock()
            monkeypatch.setattr(store, "save", save)
            monkeypatch.setattr(
                asyncio, "to_thread", AsyncMock(side_effect=lambda function: function()))
            await manager.apply(store.validate(), store)
            save.assert_called_once_with()
            assert store.groups == {"renamed": ("one",)}
            assert not service_changes(manager)
            assert not store.path.exists()
        finally:
            await manager.shutdown()

    run_loop(check())


@pytest.mark.parametrize("failure", ["bind", "save"])
def test_failed_apply_never_logs_service_changes(
        run_loop, monkeypatch, offline_listeners, failure):
    async def check():
        manager = core.RelayManager()
        service = ServiceConfig("one", 8443, TARGET, 443)
        original = Config((service,))
        try:
            await manager.apply(original)
            listener = manager.servers[service.listen_port]
            manager.logs.clear()
            desired = Config((service, replace(service, name="new", listen_port=8444)))
            store = None
            if failure == "bind":
                offline_listeners.side_effect = OSError("cannot bind")
            else:
                store = SimpleNamespace(validate=lambda: desired, save=Mock())
                monkeypatch.setattr(
                    asyncio, "to_thread", AsyncMock(side_effect=OSError("cannot save")))
            with pytest.raises(OSError):
                await manager.apply(desired, store)
            assert not service_changes(manager)
            assert not any("配置已应用" in event.message for event in manager.logs)
            assert manager.config == original
            assert manager.servers[service.listen_port] is listener
            assert not listener.closed
        finally:
            await manager.shutdown()

    run_loop(check())
