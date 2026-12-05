"""简洁与原始日志的核心契约；全部连接、监听和验证均为内存桩。"""

import asyncio
from dataclasses import replace
import errno
from functools import partial
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import kiri_core as core
from kiri_config import Config, GroupConfig, RouteConfig
from kiri_learning import LearningEngine
from kiri_logging import LogRecorder
from .helpers import build_client_hello
from .socks import request
from .test_kiri_learning import Clock, evidence, eventually, service, submit
from .test_kiri_logging import MemoryServer, MemoryWriter, PAYLOAD, TARGET, stream


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("日志展示测试禁止真实网络")))


def test_event_metadata_preserves_five_positional_arguments_and_raw_string():
    event = core.LogEvent(7, "12:34:56.007", "ERROR", "relay", "[conn 17] raw error")
    assert event.detail is False and event.summary == ""
    decorated = replace(event, detail=True, summary="example.test:443 · 连接被拒绝")
    assert str(event) == str(decorated) == (
        "12:34:56.007 ERROR [relay] [conn 17] raw error")
    assert decorated.message == event.message


@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("detail", [False, True])
def test_memory_capture_and_sink_follow_independent_detail_policies(
        verbose, capture, detail):
    sink = []
    manager = core.RelayManager(log_sink=sink.append)
    assert manager.capture_details is False
    config = Config((), verbose=verbose)
    manager.config = config
    manager.capture_details = capture
    manager.log("INFO", "raw diagnostic", "relay", detail=detail, summary="简短提示")
    retained = not detail or verbose or capture
    assert len(manager.logs) == int(retained)
    assert len(sink) == int(not detail or verbose)
    if retained:
        event, = manager.logs
        assert (event.sequence, event.detail, event.summary, event.message) == (
            1, detail, "简短提示", "raw diagnostic")
        if sink:
            assert sink[0] is event
    assert manager.config is config and manager.config.verbose is verbose


@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("capture", [False, True])
def test_errors_keep_raw_stats_and_sink_in_every_presentation_mode(verbose, capture):
    sink = []
    manager = core.RelayManager(log_sink=sink.append)
    manager.config = Config((), verbose=verbose)
    manager.capture_details = capture
    raw = "[conn 17] ConnectionRefusedError(61, 'synthetic private diagnostic')"
    manager.log("ERROR", raw, "relay", summary="example.test:443 · 连接被拒绝")
    event, = manager.logs
    assert sink == [event] and not event.detail
    assert manager.stats["relay"].last_error == raw
    assert event.summary == "example.test:443 · 连接被拒绝"
    assert str(event).endswith(raw)


@pytest.mark.parametrize("verbose", [False, True])
def test_capture_keeps_details_in_memory_without_changing_file_verbosity(
        config_dir, verbose):
    path = config_dir / "presentation.log"
    with LogRecorder(path) as recorder:
        manager = core.RelayManager(log_sink=recorder)
        manager.config = Config((), verbose=verbose)
        manager.capture_details = True
        manager.log("INFO", "raw detail", detail=True, summary="detail summary")
        manager.log("ERROR", "raw error", "relay", summary="error summary")
    assert [event.detail for event in manager.logs] == [True, False]
    events = list(manager.logs) if verbose else [manager.logs[-1]]
    assert path.read_text(encoding="utf-8").splitlines() == [
        str(event) for event in events]
    assert "summary" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("grouped", [False, True])
def test_apply_summarizes_entry_port_learning_and_rule_count_with_raw_settings_intact(
        run_loop, monkeypatch, grouped):
    async def check():
        monkeypatch.setattr(asyncio, "start_server", AsyncMock(
            side_effect=lambda *args, **kwargs: MemoryServer()))
        rules = (
            RouteConfig("one", "one.test", TARGET, 443),
            RouteConfig("two", "two.test", TARGET, 443),
        )
        entry = service(
            name="entry", listen_port=18443, target_host=TARGET,
            mode="tls", gap_ms=7, desync="oob", routes=rules,
            fallback_hosts=("2001:db8::20",))

        def config(current):
            groups = ((GroupConfig(
                current.name, current.listen_port, current.routes, current.learn),)
                      if grouped else ())
            return Config((current,), groups=groups)

        manager = core.RelayManager()
        try:
            await manager.apply(config(entry))
            added, applied = manager.logs
            label = "分组入口" if grouped else "服务"
            assert added.message.startswith(f"{label}已新增 入口=127.0.0.1:18443 ")
            for text in ("mode=tls", "gap=7ms", "desync=oob",
                         "routes=", "fallback_hosts=2001:db8::20", "learn=on"):
                assert text in added.message
            assert added.summary == "入口已新增 · 端口 18443 · 自学习开 · 规则 2"
            assert applied.summary == "配置已应用，1 个入口"
            assert applied.message == (
                "配置已应用，运行 1 个入口（分组 1，独立服务 0）" if grouped
                else "配置已应用，运行 1 个服务")
            assert all(not event.detail for event in manager.logs)

            manager.logs.clear()
            await manager.apply(config(replace(entry, learn=False, routes=rules[:1])))
            changed, applied = manager.logs
            assert changed.summary == "入口已修改 · 端口 18443 · 自学习关 · 规则 1"
            assert "learn=on→off" in changed.message and "routes=" in changed.message
            assert applied.summary == "配置已应用，1 个入口"

            manager.logs.clear()
            await manager.apply(Config(()))
            stopped, applied = manager.logs
            assert stopped.summary == "入口已停用 · 端口 18443"
            assert stopped.message.startswith(f"{label}已停用 入口=127.0.0.1:18443 ")
            assert applied.summary == "配置已应用，0 个入口"
        finally:
            await manager.shutdown()

    run_loop(check())


@pytest.mark.parametrize("capture", [False, True])
def test_successful_socks_requests_are_only_retained_as_details(
        run_loop, monkeypatch, capture):
    async def check():
        sink = []
        manager = core.RelayManager(log_sink=sink.append)
        manager.capture_details = capture
        remote = MemoryWriter()
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
            return_value=(stream(), remote)))
        client = stream(b"\x05\x01\x00" + request("other.test", 9443) + PAYLOAD)
        await asyncio.wait_for(core._handle_connection(
            client, MemoryWriter(), TARGET, 443, "raw", 0, 17,
            protocol="socks5", log=partial(manager.log, service="relay")), 1)
        assert sink == []
        if capture:
            assert all(event.detail for event in manager.logs)
            assert any("SOCKS5 CONNECT 请求" in event.message for event in manager.logs)
            assert any("SOCKS5 TCP CONNECT 已建立" in event.message
                       for event in manager.logs)
        else:
            assert not manager.logs
        assert b"".join(remote.writes) == PAYLOAD

    run_loop(check())


@pytest.mark.parametrize(("error", "reason"), [
    (TimeoutError("synthetic timeout"), "TCP建连超时"),
    (OSError(errno.ETIMEDOUT, "synthetic timeout"), "TCP建连超时"),
    (ConnectionRefusedError(errno.ECONNREFUSED, "synthetic refused"), "连接被拒绝"),
    (ConnectionResetError(errno.ECONNRESET, "synthetic reset"), "对端重置"),
    (socket.gaierror(socket.EAI_NONAME, "synthetic DNS error"), "DNS失败"),
    (BrokenPipeError(errno.EPIPE, "synthetic pipe error"), "连接已断开"),
    (ConnectionAbortedError(errno.ECONNABORTED, "synthetic abort"), "连接中止"),
    (OSError(errno.ENETUNREACH, "synthetic network error"), "网络不可达"),
    (OSError(errno.EHOSTUNREACH, "synthetic host error"), "目标不可达"),
    (PermissionError(errno.EACCES, "synthetic permission error"), "连接被禁止"),
    (OSError("synthetic unknown error"), "连接失败"),
])
def test_socks_error_summary_names_request_and_chinese_reason_without_repr(
        run_loop, monkeypatch, error, reason):
    async def check():
        manager = core.RelayManager()
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=error))
        client = stream(b"\x05\x01\x00" + request("match.test", 443) + PAYLOAD)
        await asyncio.wait_for(core._handle_connection(
            client, MemoryWriter(), TARGET, 443, "raw", 0, 17,
            protocol="socks5", match_host="match.test",
            log=partial(manager.log, service="relay")), 1)
        event, = manager.logs
        assert event.level == "ERROR" and not event.detail
        assert event.summary == f"match.test:443 · 上游建连：{reason}"
        assert repr(error) in event.message
        assert f"目标=[{TARGET}]:443" in event.message
        assert "conn" not in event.summary and "synthetic" not in event.summary
        assert TARGET not in event.summary

    run_loop(check())


@pytest.mark.parametrize("route", ["direct", "ipv6", "rule", "fallback"])
def test_summary_keeps_exact_requested_endpoint_across_routing(
        run_loop, monkeypatch, route):
    async def check():
        manager = core.RelayManager()
        requested_host = "2001:db8::99" if route == "ipv6" else "requested.test"
        requested_port = 9443 if route in ("direct", "ipv6") else 443
        options = {}
        if route == "rule":
            options["routes"] = (RouteConfig(
                "manual", requested_host, TARGET, requested_port),)
        elif route == "fallback":
            options.update(match_host=requested_host, fallback_hosts=("2001:db8::20",))
        connector = AsyncMock(side_effect=ConnectionRefusedError("synthetic refused"))
        monkeypatch.setattr(asyncio, "open_connection", connector)
        await asyncio.wait_for(core._handle_connection(
            stream(b"\x05\x01\x00" + request(requested_host, requested_port)),
            MemoryWriter(), TARGET, 443, "raw", 0, 17, protocol="socks5",
            log=partial(manager.log, service="relay"), **options), 1)
        event, = [item for item in manager.logs if item.level == "ERROR"]
        expected = core.format_endpoint(requested_host, requested_port)
        assert event.summary == f"{expected} · 上游建连：连接被拒绝"
        actual_host = {"rule": TARGET, "fallback": "2001:db8::20"}.get(
            route, requested_host)
        assert connector.await_args.args == (actual_host, requested_port)
        assert f"目标={core.format_endpoint(actual_host, requested_port)}" in event.message

    run_loop(check())


def test_forward_timeout_summary_preserves_request_and_distinguishes_connect_timeout(
        run_loop, monkeypatch):
    async def check():
        manager = core.RelayManager()
        remote_reader = asyncio.StreamReader()
        remote_reader.set_exception(TimeoutError(errno.ETIMEDOUT, "synthetic response timeout"))
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
            return_value=(remote_reader, MemoryWriter())))
        await asyncio.wait_for(core._handle_connection(
            stream(b"\x05\x01\x00" + request("match.test", 443) + PAYLOAD),
            MemoryWriter(), TARGET, 443, "raw", 0, 17,
            protocol="socks5", match_host="match.test",
            log=partial(manager.log, service="relay")), 1)
        event, = manager.logs
        assert event.summary == "match.test:443 · 读取上游：超时"
        assert "方向=读取上游" in event.message
        assert "synthetic response timeout" in event.message

    run_loop(check())


@pytest.mark.parametrize("host", ["match.test", "other.test", None])
def test_ip_sni_route_details_keep_sni_and_original_payload(
        run_loop, monkeypatch, host):
    async def check():
        sink = []
        manager = core.RelayManager(log_sink=sink.append)
        manager.capture_details = True
        remote = MemoryWriter()
        hello = build_client_hello(host)
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
            return_value=(stream(), remote)))
        client = stream(b"\x05\x01\x00" + request("192.0.2.99", 443) + hello)
        await asyncio.wait_for(core._handle_connection(
            client, MemoryWriter(), "", 443, "auto", 0, 17, protocol="socks5",
            routes=(RouteConfig("manual", "match.test", "192.0.2.10", 443,
                                mode="tls", gap_ms=0),),
            log=partial(manager.log, service="relay")), 1)
        route, = (event for event in manager.logs if "；SNI=" in event.message)
        assert route.detail and route.level == "INFO"
        assert f"SNI={host or '未识别'}" in route.message
        assert ("TLS SNI 命中规则" in route.message) is (host == "match.test")
        assert b"".join(remote.writes) == hello
        assert (len(remote.writes) > 1) is (host == "match.test")
        assert not sink

    run_loop(check())


@pytest.mark.parametrize(("source", "direction"), [
    ("client-read", "读取客户端"),
    ("client-write", "回传客户端"),
    ("upstream-read", "读取上游"),
    ("upstream-write", "发送上游"),
])
def test_forward_errors_identify_the_failing_io_direction(
        run_loop, monkeypatch, source, direction):
    async def check():
        manager = core.RelayManager()
        client = stream(PAYLOAD)
        upstream = stream(b"reply")
        if source == "client-read":
            client.set_exception(ConnectionResetError("client read reset"))
        elif source == "upstream-read":
            upstream.set_exception(ConnectionResetError("upstream read reset"))
        client_writer = MemoryWriter(
            write_error=ConnectionResetError("client write reset")
            if source == "client-write" else None)
        upstream_writer = MemoryWriter(
            write_error=ConnectionResetError("upstream write reset")
            if source == "upstream-write" else None)
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
            return_value=(upstream, upstream_writer)))
        await asyncio.wait_for(core._handle_connection(
            client, client_writer, TARGET, 443, "raw", 0, 17,
            log=partial(manager.log, service="relay")), 1)
        event, = (event for event in manager.logs if event.level == "ERROR")
        assert f"方向={direction}" in event.message
        assert event.summary.startswith(
            f"{core.format_endpoint(TARGET, 443)} · {direction}：")

    run_loop(check())


@pytest.mark.parametrize("capture", [False, True])
def test_learning_progress_is_detail_and_final_enable_keeps_raw_proof(
        run_loop, capture):
    async def check():
        sink = []
        manager = core.RelayManager(log_sink=sink.append)
        manager.capture_details = capture
        entered, release = asyncio.Event(), asyncio.Event()

        async def verify(*args):
            entered.set()
            await release.wait()
            return SimpleNamespace(accepted=True, detail="两轮认证 TLS / 分块 TLS 原始证明")

        engine = LearningEngine(log=manager.log, verify=verify)
        engine.sync((service(),))
        try:
            engine.observe(evidence(
                outcome="connect-failed", bytes_up=0, peer_host="", sni=""))
            engine.observe(evidence(outcome="success", bytes_down=1))
            submit(engine)
            await asyncio.wait_for(entered.wait(), 1)
            assert sink == []
            if capture:
                messages = "\n".join(event.message for event in manager.logs)
                for text in ("TCP 未建连", "诊断已清除", "候选", "验证队列", "正在对同一 IP"):
                    assert text in messages
                assert all(event.detail and not event.summary for event in manager.logs)
            else:
                assert not manager.logs
            release.set()
            await eventually(lambda: bool(engine.routes("socks")))
            terminal = manager.logs[-1]
            assert not terminal.detail and sink == [terminal]
            assert terminal.summary == "learn.test:443 · 自学习临时规则已启用"
            assert "两轮认证 TLS / 分块 TLS 原始证明" in terminal.message
            assert str(terminal).endswith(terminal.message)
        finally:
            release.set()
            await engine.shutdown()

    run_loop(check())


@pytest.mark.parametrize(("outcome", "expected"), [
    ("rejected", "验证未通过，进入冷却"),
    ("exception", "验证未完成，进入冷却"),
    ("rollback", "临时规则已撤回，进入冷却"),
    ("expired", "临时规则已过期"),
    ("disabled", "临时规则已停用"),
])
def test_learning_terminal_results_are_compact_without_peer_or_exception_repr(
        run_loop, outcome, expected):
    async def check():
        manager, clock = core.RelayManager(), Clock()
        verify = AsyncMock(return_value=SimpleNamespace(
            accepted=outcome != "rejected", detail="same-IP comparison proof"))
        if outcome == "exception":
            verify.side_effect = RuntimeError("synthetic probe exception")
        engine = LearningEngine(log=manager.log, verify=verify, clock=clock)
        engine.sync((service(),))
        try:
            submit(engine)
            await eventually(lambda: engine.snapshot()[0].status in ("已启用", "冷却中"))
            if outcome == "rollback":
                for _ in range(2):
                    engine.observe(evidence(learned=True))
            elif outcome == "expired":
                clock.advance(3600)
                engine.snapshot()
            elif outcome == "disabled":
                assert engine.toggle("socks", "learn.test", 443) is False
            assert all(not event.detail for event in manager.logs)
            event = manager.logs[-1]
            assert event.summary == f"learn.test:443 · 自学习{expected}"
            assert "peer=" not in event.summary and "RuntimeError" not in event.summary
            assert "peer=127.0.0.1" in event.message
            if outcome == "rejected":
                assert "same-IP comparison proof" in event.message
            elif outcome == "exception":
                assert "RuntimeError" in event.message
        finally:
            await engine.shutdown()

    run_loop(check())


@pytest.mark.parametrize("variadic", [False, True])
def test_learning_keeps_legacy_three_argument_and_variadic_callbacks(run_loop, variadic):
    async def check():
        logs = []

        def legacy(level, message, service_name):
            logs.append((level, message, service_name))

        callback = (lambda *args: logs.append(args)) if variadic else legacy
        engine = LearningEngine(log=callback, verify=AsyncMock(
            return_value=SimpleNamespace(accepted=True, detail="legacy proof")))
        engine.sync((service(),))
        try:
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            assert all(len(args) == 3 for args in logs)
            assert logs[-1][0] == "INFO" and logs[-1][2] == "socks"
            assert "legacy proof" in logs[-1][1]
        finally:
            await engine.shutdown()

    run_loop(check())


def test_learning_does_not_retry_or_swallow_type_error_inside_metadata_callback():
    calls = []

    def log(level, message, service_name, **kwargs):
        calls.append((level, message, service_name, kwargs))
        raise TypeError("callback body failure")

    engine = LearningEngine(log=log)
    engine.sync((service(),))
    with pytest.raises(TypeError, match="callback body failure"):
        engine.observe(evidence(
            outcome="connect-failed", bytes_up=0, peer_host="", sni=""))
    assert len(calls) == 1
    assert calls[0][-1] == {"detail": True, "summary": ""}
