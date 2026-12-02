"""多规则、建连备用与连接详情；默认测试只使用内存流和监听桩。

test_loopback_* 使用真实回环连接，纯内存验证可排除它们。
"""

import asyncio
from dataclasses import FrozenInstanceError, fields, replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

import kiri_core as core
from kiri_config import Config, RouteConfig, ServiceConfig
from .helpers import build_client_hello
from .socks import read_reply, request


REAL_OPEN_CONNECTION = asyncio.open_connection
REAL_START_SERVER = asyncio.start_server
PAYLOAD = b"\x00application-data-never-replay"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
        side_effect=AssertionError("离线单元测试禁止真实连接")))
    monkeypatch.setattr(asyncio, "start_server", AsyncMock(
        side_effect=lambda *args, **kwargs: MemoryServer()))


@pytest.fixture
def loopback_network(monkeypatch):
    monkeypatch.setattr(asyncio, "open_connection", REAL_OPEN_CONNECTION)
    monkeypatch.setattr(asyncio, "start_server", REAL_START_SERVER)


class MemoryServer:
    async def start_serving(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


class MemoryWriter:
    def __init__(self, *, bound=("2001:db8::9", 32100), fail_write=None, fail_drain=None):
        self.bound = bound
        self.writes = []
        self.closed = False
        self.fail_write = fail_write
        self.fail_drain = fail_drain
        self.drains = 0
        self.written = asyncio.Event()
        self.transport = SimpleNamespace(abort=Mock())

    def write(self, data):
        if len(self.writes) + 1 == self.fail_write:
            raise ConnectionResetError("upstream write reset")
        self.writes.append(bytes(data))
        self.written.set()

    async def drain(self):
        self.drains += 1
        if self.drains == self.fail_drain:
            raise ConnectionResetError("upstream drain reset")

    def get_extra_info(self, key):
        return self.bound if key == "sockname" else None

    def can_write_eof(self):
        return True

    def write_eof(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def stream(data=b"", *, eof=True):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


def socks_data(host, port, payload=PAYLOAD):
    return b"\x05\x01\x00" + request(host, port) + payload


def rule(name="one", **values):
    return RouteConfig(**{
        "name": name, "match_host": f"{name}.test",
        "target_host": f"{name}-upstream.test", "target_port": 443,
        "mode": "tls", "gap_ms": 0, **values,
    })


async def handle(data=PAYLOAD, *, host="primary.test", port=443,
                 protocol="tcp", mode="raw", **options):
    writer = MemoryWriter()
    manager = core.RelayManager()
    manager.config = Config((), verbose=True)
    state, updates = {}, []

    def observe(**changes):
        state.update(changes)
        updates.append(changes)

    await asyncio.wait_for(core._handle_connection(
        stream(data), writer, host, port, mode, 0, 8,
        protocol=protocol, log=partial(manager.log, service="relay"),
        observe=observe, **options), 2)
    return writer, state, updates, list(manager.logs)


@pytest.mark.parametrize(("requested", "port", "target", "route_name"), [
    ("ONE.TEST.", 443, "one-upstream.test", "one"),
    ("two.test", 9443, "two-upstream.test", "two"),
    ("sub.one.test", 443, "sub.one.test", "直通"),
    ("one.test.evil", 443, "one.test.evil", "直通"),
    ("one.test", 9443, "one.test", "直通"),
    ("disabled.test", 443, "disabled.test", "直通"),
])
def test_socks_rules_connect_exact_enabled_domain_and_port_with_real_framing(
        run_loop, monkeypatch, requested, port, target, route_name):
    async def check():
        hello = build_client_hello("one.test")
        remote = MemoryWriter()
        connector = AsyncMock(return_value=(stream(b"welcome"), remote))
        monkeypatch.setattr(asyncio, "open_connection", connector)
        rules = (
            rule("disabled", enabled=False),
            rule("one", target_host="disabled-upstream.test", enabled=False),
            rule(), rule("two", target_port=9443, mode="raw"),
        )
        writer, state, _, logs = await handle(
            socks_data(requested, port, hello), protocol="socks5", host="",
            mode="http", routes=rules)
        connector.assert_awaited_once_with(target, port)
        assert state["requested"] == core.format_endpoint(
            requested.lower().removesuffix("."), port)
        assert state["target"] == core.format_endpoint(target, port)
        assert state["route"] == route_name
        assert state["result"] == "双向结束"
        assert state["bytes_up"] == len(hello)
        assert state["bytes_down"] == len(b"welcome")
        assert isinstance(state["first_byte_ms"], float)
        assert b"".join(remote.writes) == hello
        if route_name == "one":
            middle = hello.index(b"one.test") + len("one.test") // 2
            assert remote.writes == [
                hello[:1], hello[1:2], hello[2:middle], hello[middle:]]
            assert any("命中规则 one" in event.message for event in logs)
        elif route_name == "two":
            assert remote.writes == [hello[:1], hello[1:2], hello[2:]]
        else:
            assert remote.writes == [hello]
        replies = b"".join(writer.writes)
        assert replies[:2] == b"\x05\x00"
        reader = stream(replies[2:])
        bound = await read_reply(reader)
        assert (bound.code, bound.host, bound.port) == (0, *remote.bound)
        assert await reader.read() == b"welcome"

    run_loop(check())


@pytest.mark.parametrize("address", ["192.0.2.33", "2001:db8::33"])
@pytest.mark.parametrize(("sni", "port", "matched"), [
    ("one.test", 443, True),
    ("ONE.TEST.", 443, True),
    ("one.test", 9443, False),
    ("disabled.test", 443, False),
    ("other.test", 443, False),
    (None, 443, False),
])
def test_ip_rules_keep_requested_ip_and_only_apply_exact_sni_policy(
        run_loop, monkeypatch, address, sni, port, matched):
    async def check():
        hello = build_client_hello(sni)
        remote = MemoryWriter()
        connector = AsyncMock(return_value=(stream(), remote))
        urgent = AsyncMock()
        monkeypatch.setattr(asyncio, "open_connection", connector)
        monkeypatch.setattr(core, "_send_oob", urgent)
        rules = (
            rule(desync="oob", fallback_hosts=("rule-backup.test",)),
            rule("disabled", enabled=False),
        )
        _, state, _, _ = await handle(
            socks_data(address, port, hello), protocol="socks5", host="",
            routes=rules, fallback_hosts=("service-backup.test",))
        connector.assert_awaited_once_with(address, port)
        assert state["target"] == core.format_endpoint(address, port)
        assert state["route"] == ("one" if matched else "直通")
        assert b"".join(remote.writes) == hello
        assert state["bytes_up"] == len(hello)
        assert state["first_byte_ms"] is None
        if matched:
            assert len(remote.writes) == 4
            urgent.assert_awaited_once_with(remote)
        else:
            assert remote.writes == [hello]
            urgent.assert_not_awaited()

    run_loop(check())


def test_ip_rule_uses_its_gap_and_mode_without_rewriting_target(run_loop, monkeypatch):
    async def check():
        hello = build_client_hello("one.test")
        remote = MemoryWriter()
        connector = AsyncMock(return_value=(stream(), remote))
        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "open_connection", connector)
        monkeypatch.setattr(asyncio, "sleep", sleep)
        _, state, _, _ = await handle(
            socks_data("192.0.2.33", 443, hello), protocol="socks5", host="",
            mode="raw", routes=(rule(gap_ms=7),))
        connector.assert_awaited_once_with("192.0.2.33", 443)
        assert sleep.await_args_list == [call(0.007)] * 3
        assert len(remote.writes) == 4
        assert state["route"] == "one"

    run_loop(check())


@pytest.mark.parametrize("protocol", ["tcp", "legacy", "rule"])
def test_fallbacks_retry_only_connect_in_order_and_reply_with_actual_bound(
        run_loop, monkeypatch, protocol):
    async def check():
        remote = MemoryWriter(bound=("127.0.0.1", 32101))
        connector = AsyncMock(side_effect=[
            ConnectionRefusedError("primary refused"),
            OSError("first backup unavailable"), (stream(), remote),
        ])
        monkeypatch.setattr(asyncio, "open_connection", connector)
        options = {"fallback_hosts": ("backup-one.test", "backup-two.test")}
        data = PAYLOAD
        if protocol != "tcp":
            data = socks_data("one.test", 443)
            options["protocol"] = "socks5"
            if protocol == "legacy":
                options["match_host"] = "one.test"
            else:
                options["routes"] = (rule(
                    mode="raw", fallback_hosts=options.pop("fallback_hosts")),)
        primary = "one-upstream.test" if protocol == "rule" else "primary.test"
        writer, state, _, logs = await handle(data, **options)
        assert connector.await_args_list == [
            call(primary, 443), call("backup-one.test", 443), call("backup-two.test", 443)]
        assert state["target"] == "backup-two.test:443"
        assert state["result"] == "双向结束"
        assert state["connect_ms"] >= 0
        assert b"".join(remote.writes) == PAYLOAD
        assert not [event for event in logs if event.level == "ERROR"]
        assert any("上游候选失败" in event.message and primary in event.message
                   for event in logs)
        assert any("备用上游已连接 backup-two.test:443" in event.message for event in logs)
        if protocol != "tcp":
            reply = await read_reply(stream(b"".join(writer.writes)[2:]))
            assert (reply.code, reply.host, reply.port) == (0, *remote.bound)

    run_loop(check())


@pytest.mark.parametrize("kind", ["domain-miss", "ip"])
def test_socks_direct_failures_do_not_use_rule_or_service_fallbacks(
        run_loop, monkeypatch, kind):
    async def check():
        destination = "other.test" if kind == "domain-miss" else "192.0.2.33"
        connector = AsyncMock(side_effect=ConnectionRefusedError("direct refused"))
        monkeypatch.setattr(asyncio, "open_connection", connector)
        writer, state, _, logs = await handle(
            socks_data(destination, 443), protocol="socks5", host="",
            routes=(rule(fallback_hosts=("rule-backup.test",)),),
            fallback_hosts=("service-backup.test",))
        connector.assert_awaited_once_with(destination, 443)
        assert state["target"] == f"{destination}:443"
        assert state["result"] == "失败"
        assert state["first_byte_ms"] is None
        assert state["bytes_up"] == 0
        assert any(f"目标={destination}:443" in event.message for event in logs
                   if event.level == "ERROR")
        assert (await read_reply(stream(b"".join(writer.writes)[2:]))).code != 0

    run_loop(check())


def test_candidates_share_one_deadline_and_error_names_last_attempt(
        run_loop, monkeypatch):
    async def check():
        original_timeout = asyncio.timeout
        budgets, attempts = [], []
        cancelled = asyncio.Event()

        def timeout(delay):
            budget = original_timeout(delay)
            budgets.append(budget)
            return budget

        async def connect(host, port):
            attempts.append((host, asyncio.get_running_loop().time()))
            if host == "primary.test":
                await asyncio.sleep(0.04)
                raise ConnectionRefusedError("primary refused")
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(core, "CONNECT_TIMEOUT", 0.12)
        monkeypatch.setattr(asyncio, "timeout", timeout)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        _, state, _, logs = await handle(fallback_hosts=("backup.test", "last.test"))
        assert [host for host, _ in attempts] == ["primary.test", "backup.test", "last.test"]
        assert len(budgets) == 1
        assert budgets[0].expired()
        assert budgets[0].when() - attempts[1][1] < 0.09
        assert cancelled.is_set()
        assert state["target"] == "last.test:443"
        assert state["result"] == "失败" and state["bytes_up"] == 0
        assert state["connect_ms"] >= 100
        errors = [event.message for event in logs if event.level == "ERROR"]
        assert len(errors) == 1 and "目标=last.test:443" in errors[0]

    run_loop(check())


@pytest.mark.parametrize("protocol", ["tcp", "rule"])
@pytest.mark.parametrize("failure", ["first-write", "write", "drain", "oob"])
def test_payload_prefix_failure_never_connects_backup_or_replays(
        run_loop, monkeypatch, protocol, failure):
    async def check():
        remote = MemoryWriter(
            fail_write=1 if failure == "first-write" else 2 if failure == "write" else None,
            fail_drain=1 if failure == "drain" else None)
        connector = AsyncMock(return_value=(stream(), remote))
        monkeypatch.setattr(asyncio, "open_connection", connector)
        monkeypatch.setattr(core, "_send_oob", AsyncMock(side_effect=OSError("urgent failed")))
        options = {"fallback_hosts": ("backup.test",),
                   "desync": "oob" if failure == "oob" else "none"}
        data, target = PAYLOAD, "primary.test"
        if protocol == "rule":
            data, target = socks_data("one.test", 443), "one-upstream.test"
            options = {
                "protocol": "socks5", "fallback_hosts": ("service-backup.test",),
                "routes": (rule(mode="raw", **options),),
            }
        _, state, _, _ = await handle(data, **options)
        connector.assert_awaited_once_with(target, 443)
        prefix = (b"" if failure == "first-write" else
                  PAYLOAD[:2] if failure == "oob" else PAYLOAD[:1])
        assert b"".join(remote.writes) == prefix
        assert state["bytes_up"] == len(prefix)
        assert state["first_byte_ms"] is None
        assert state["result"] == "异常"
        assert remote.closed

    run_loop(check())


def test_live_rule_edits_change_next_target_and_policy_without_rebinding(
        run_loop, monkeypatch):
    async def check():
        hello = build_client_hello("one.test")
        remotes = []

        async def connect(host, port):
            remote = MemoryWriter()
            remotes.append(remote)
            return stream(), remote

        connector = AsyncMock(side_effect=connect)
        monkeypatch.setattr(asyncio, "open_connection", connector)
        manager = core.RelayManager()
        service = ServiceConfig("relay", 8443, protocol="socks5", routes=(rule(),))
        changed_rule = replace(service.routes[0], target_host="updated.test", mode="raw")
        revisions = (
            (service, "one-upstream.test", "one", 4),
            (replace(service, routes=(changed_rule,)), "updated.test", "one", 3),
            (replace(service, routes=(replace(changed_rule, enabled=False),)),
             "one.test", "直通", 1),
        )
        try:
            for config, target, route_name, chunks in revisions:
                await manager.apply(Config((config,)))
                manager._accept(8443, stream(socks_data("one.test", 443, hello)),
                                MemoryWriter())
                await asyncio.gather(*tuple(manager.tasks))
                connection = manager.connections_snapshot()[0]
                assert connection.target == f"{target}:443"
                assert connection.route == route_name
                assert connection.result == "双向结束"
                assert b"".join(remotes[-1].writes) == hello
                assert len(remotes[-1].writes) == chunks
            assert connector.await_args_list == [
                call("one-upstream.test", 443), call("updated.test", 443),
                call("one.test", 443)]
            assert asyncio.start_server.await_count == 1
        finally:
            await manager.shutdown()

    run_loop(check())


@pytest.mark.parametrize("protocol", ["tcp", "socks5"])
def test_manager_first_byte_waits_for_downstream_data_and_tracks_accept_latency(
        run_loop, monkeypatch, protocol):
    async def check():
        manager = core.RelayManager()
        client_reader = stream(
            socks_data("one.test", 443) if protocol == "socks5" else PAYLOAD, eof=False)
        client_writer = MemoryWriter()
        remote_reader = stream(eof=False)
        remote = MemoryWriter()
        monkeypatch.setattr(asyncio, "open_connection",
                            AsyncMock(return_value=(remote_reader, remote)))
        service = ServiceConfig(
            "relay", 8443, "primary.test", 443, mode="raw", gap_ms=0,
            protocol=protocol, routes=(rule(mode="raw"),) if protocol == "socks5" else ())
        target = "one-upstream.test:443" if protocol == "socks5" else "primary.test:443"
        original_serve = manager._serve
        release = asyncio.Event()

        async def queued(*args):
            await release.wait()
            await original_serve(*args)

        monkeypatch.setattr(manager, "_serve", queued)
        try:
            await manager.apply(Config((service,)))
            manager._accept(8443, client_reader, client_writer)
            accepted = manager.connections_snapshot()[0]
            assert accepted.finished_at is None
            await asyncio.sleep(0.015)
            release.set()
            await asyncio.wait_for(remote.written.wait(), 1)
            current = manager.connections_snapshot()[0]
            assert current.started_at == accepted.started_at
            assert current.first_byte_ms is None
            assert current.bytes_down == 0
            assert isinstance(current.connect_ms, float)
            assert current.phase == "转发" and current.finished_at is None
            assert current.target == target
            assert current.bytes_up == len(PAYLOAD)
            with pytest.raises(FrozenInstanceError):
                current.result = "changed"
            client_writer.written.clear()
            remote_reader.feed_data(b"response")
            await asyncio.wait_for(client_writer.written.wait(), 1)
            received = manager.connections_snapshot()[0]
            assert received.started_at == accepted.started_at
            assert received.first_byte_ms >= 10
            assert received.bytes_down == len(b"response")
            assert received.last_activity > current.last_activity
            assert current.first_byte_ms is None
            client_reader.feed_eof()
            remote_reader.feed_eof()
            await asyncio.gather(*tuple(manager.tasks))
            finished = manager.connections_snapshot()[0]
            assert finished is not current
            assert finished.number == 1 and finished.service == "relay"
            assert finished.result == "双向结束"
            assert finished.bytes_up == manager.bytes_up == len(PAYLOAD)
            assert finished.bytes_down == manager.bytes_down == len(b"response")
            assert finished.first_byte_ms == received.first_byte_ms
            assert finished.started_at <= finished.last_activity <= finished.finished_at
            assert current.finished_at is None
            assert all(isinstance(getattr(finished, key), str)
                       for key in ("requested", "target", "route", "phase", "result"))
        finally:
            await manager.shutdown()

    run_loop(check())


def test_manager_records_cancel_before_connection_task_starts(run_loop, monkeypatch):
    async def check():
        manager = core.RelayManager()
        service = ServiceConfig("relay", 8443, "primary.test", 443)
        serve = AsyncMock()
        monkeypatch.setattr(manager, "_serve", serve)
        try:
            await manager.apply(Config((service,)))
            writer = MemoryWriter()
            manager._accept(8443, stream(), writer)
            task = next(iter(manager.tasks))
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            serve.assert_not_awaited()
            finished, = manager.connections_snapshot()
            assert finished.result == "取消"
            assert finished.phase == "入站协议检查"
            assert finished.finished_at >= finished.started_at
            assert finished.connect_ms is None and finished.first_byte_ms is None
            assert finished.bytes_up == finished.bytes_down == 0
            assert writer.closed and not manager.tasks
        finally:
            await manager.shutdown()

    run_loop(check())


def test_connection_history_keeps_every_active_and_only_200_finished(
        run_loop, monkeypatch):
    async def check():
        manager = core.RelayManager()
        release = asyncio.Event()

        async def serve(runtime, reader, writer, number):
            if number in (1, 2):
                await release.wait()

        monkeypatch.setattr(manager, "_serve", serve)
        try:
            await manager.apply(Config((ServiceConfig("relay", 8443, "primary.test", 443),)))
            for _ in range(207):
                manager._accept(8443, stream(), MemoryWriter())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            connections = manager.connections_snapshot()
            assert isinstance(connections, tuple)
            assert [item.number for item in connections] == [
                *range(207, 7, -1), 2, 1]
            assert sum(item.finished_at is None for item in connections) == 2
            assert sum(item.finished_at is not None for item in connections) == 200
            assert len(manager.tasks) == 2
        finally:
            await manager.shutdown()
        assert not manager.tasks
        assert len(manager.connections_snapshot()) == 200

    run_loop(check())


def test_connection_snapshot_schema():
    assert tuple(field.name for field in fields(core.ConnectionSnapshot)) == (
        "number", "service", "requested", "target", "route", "phase", "result",
        "started_at", "connect_ms", "first_byte_ms", "bytes_up", "bytes_down",
        "last_activity", "finished_at")


def test_rules_and_fallback_changes_are_logged_after_commit_without_changing_old_fields(
        run_loop):
    async def check():
        manager = core.RelayManager()
        service = ServiceConfig("relay", 8443, protocol="socks5", routes=(rule(),))
        try:
            await manager.apply(Config((service,)))
            added = next(event for event in manager.logs if event.service == "relay")
            assert "目标=请求目标" in added.message
            assert "routes=one[on] one.test:443→one-upstream.test:443" in added.message
            manager.logs.clear()
            changed = replace(service, routes=(replace(
                service.routes[0], gap_ms=5, fallback_hosts=("backup.test",)),))
            await manager.apply(Config((changed,)))
            events = [event for event in manager.logs if event.service == "relay"]
            assert len(events) == 1
            assert events[0].message.startswith("服务已修改 routes=")
            assert "5ms" in events[0].message and "backup.test" in events[0].message
        finally:
            await manager.shutdown()

    run_loop(check())


def test_amain_combines_standard_print_and_external_event_sink(
        run_loop, monkeypatch, capsys):
    async def check():
        sink = Mock()
        loop = SimpleNamespace(
            add_signal_handler=lambda sig, callback: callback(),
            remove_signal_handler=lambda sig: True)
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
        service = ServiceConfig("relay", 8443, "primary.test", 443)
        assert await core._amain(Config((service,)), log_sink=sink) == 0
        events = [item.args[0] for item in sink.call_args_list]
        output = capsys.readouterr().out.splitlines()
        assert events and all(isinstance(event, core.LogEvent) for event in events)
        assert all(output.count(str(event)) == 1 for event in events)
        assert any("已开启" in line for line in output)
        assert output[-1] == "kiri: 已退出"

    run_loop(check())


def test_loopback_multirule_routes_reach_distinct_real_upstreams(run_loop, loopback_network):
    from .network import echo_server, exchange, free_port
    from .socks import client, negotiate

    async def check():
        async with echo_server(b"A", frame_size=4) as first, echo_server(
                b"B", frame_size=4) as second:
            service = ServiceConfig(
                "multi", free_port(), protocol="socks5",
                routes=(rule(target_host="127.0.0.1", target_port=first, mode="raw"),
                        rule("two", target_host="127.0.0.1",
                             target_port=second, mode="raw")))
            manager = core.RelayManager()
            try:
                await manager.apply(Config((service,)))
                for host, port, expected in (("one.test", first, b"Aping"),
                                             ("two.test", second, b"Bping")):
                    async with client(service.listen_port) as (reader, writer):
                        await negotiate(reader, writer)
                        writer.write(request(host, port))
                        await writer.drain()
                        assert (await read_reply(reader)).code == 0
                        await exchange(reader, writer, expected=expected)
                assert {item.route for item in manager.connections_snapshot()} == {"one", "two"}
            finally:
                await manager.shutdown()

    run_loop(check())


def test_loopback_fallback_connects_before_any_application_payload(
        run_loop, loopback_network, monkeypatch):
    import socket

    from .network import echo_server, exchange, free_port
    from .socks import client, negotiate

    async def check():
        # macOS 未必将 127.0.0.2 配为回环别名；用已绑定但未监听的
        # 127.0.0.1 端口产生真实拒绝或超时，连接桩仅映射首个候选的物理端点。
        monkeypatch.setattr(core, "CONNECT_TIMEOUT", 0.6)
        with socket.socket() as refused:
            refused.bind(("127.0.0.1", 0))
            refused_port = refused.getsockname()[1]
            await check_fallback(refused_port)

    async def check_fallback(refused_port):
        async with echo_server() as port:
            attempts = []

            async def connect(host, requested_port):
                attempts.append((host, requested_port))
                assert requested_port == port
                if host == "primary.kiri.test":
                    return await REAL_OPEN_CONNECTION("127.0.0.1", refused_port)
                assert host == "127.0.0.1"
                return await REAL_OPEN_CONNECTION(host, requested_port)

            monkeypatch.setattr(asyncio, "open_connection", connect)
            service = ServiceConfig(
                "fallback", free_port(), protocol="socks5",
                routes=(rule(target_host="primary.kiri.test", target_port=port, mode="raw",
                             fallback_hosts=("127.0.0.1",)),))
            manager = core.RelayManager()
            try:
                await manager.apply(Config((service,)))
                async with client(service.listen_port) as (reader, writer):
                    await negotiate(reader, writer)
                    writer.write(request("one.test", port))
                    await writer.drain()
                    try:
                        reply = await read_reply(reader)
                    except TimeoutError:
                        pytest.fail(
                            f"SOCKS 回复超时，尝试={attempts!r}，"
                            f"日志={[event.message for event in manager.logs]!r}")
                    assert reply.code == 0
                    await exchange(reader, writer)
                    connection, = manager.connections_snapshot()
                    assert connection.target == f"127.0.0.1:{port}"
                    assert connection.bytes_up == len(b"ping")
                    assert attempts == [("primary.kiri.test", port), ("127.0.0.1", port)]
            finally:
                await manager.shutdown()

    run_loop(check())
