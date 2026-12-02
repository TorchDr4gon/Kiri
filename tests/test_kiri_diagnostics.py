"""诊断回归使用内存 asyncio 流和真实 SSLContext；所有连接均由桩接管。"""

import asyncio
import json
import ssl
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

import kiri_diagnostics as diagnostics
from kiri_config import RouteConfig, ServiceConfig


SOCKS_OK = b"\x05\x00\x05\x00\x00\x01\x7f\x00\x00\x01\x12\x34"


class FakeTransport:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


class FakeWriter:
    def __init__(self, plan):
        self.plan = plan
        self.transport = FakeTransport()
        self.writes = []
        self.tls_calls = []
        self.closed = False
        self.waited = False

    def write(self, data):
        self.writes.append(bytes(data))
        if event := self.plan.get("write_event"):
            event.set()

    async def drain(self):
        if delay := self.plan.get("drain_delay"):
            await asyncio.sleep(delay)

    async def start_tls(self, context, *, server_hostname, ssl_handshake_timeout):
        self.tls_calls.append((context, server_hostname, ssl_handshake_timeout))
        if event := self.plan.get("tls_event"):
            event.set()
        if self.plan.get("tls_block"):
            await asyncio.Future()
        if delay := self.plan.get("tls_delay"):
            await asyncio.sleep(delay)
        if error := self.plan.get("tls_error"):
            raise error

    def close(self):
        self.closed = True

    async def wait_closed(self):
        self.waited = True
        if self.plan.get("close_block"):
            await asyncio.Future()
        if error := self.plan.get("close_error"):
            raise error


class Connector:
    def __init__(self, plans=()):
        self.plans = plans
        self.calls = []
        self.connections = []

    async def __call__(self, host, port):
        index = len(self.calls)
        self.calls.append((host, port))
        plan = self.plans[index] if index < len(self.plans) else {}
        if event := plan.get("open_event"):
            event.set()
        if plan.get("open_block"):
            await asyncio.Future()
        if delay := plan.get("open_delay"):
            await asyncio.sleep(delay)
        if error := plan.get("open_error"):
            raise error
        reader = asyncio.StreamReader()
        data = plan.get("data", SOCKS_OK)
        if data is not None:
            reader.feed_data(data)
            reader.feed_eof()
        writer = FakeWriter(plan)
        self.connections.append((reader, writer))
        return reader, writer


@pytest.fixture(autouse=True)
def forbid_real_connections(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("诊断测试不得连接真实地址")

    monkeypatch.setattr(diagnostics.asyncio, "open_connection", forbidden)


def use_connector(monkeypatch, plans=()):
    connector = Connector(plans)
    monkeypatch.setattr(diagnostics.asyncio, "open_connection", connector)
    return connector


def service(**changes):
    config = ServiceConfig(
        "one", 18443, "up.example.invalid", 443, mode="tls", gap_ms=0)
    return replace(config, **changes)


def assert_closed(connector):
    for _, writer in connector.connections:
        assert writer.closed
        assert writer.transport.aborted
        assert writer.waited


@pytest.mark.parametrize("mode", ["auto", "tls"])
def test_tcp_diagnostic_checks_authenticated_sni_and_is_readonly(
        run_loop, monkeypatch, mode):
    async def check():
        connector = use_connector(monkeypatch)
        config = service(mode=mode, target_host="UP.Example.Invalid.")
        original = asdict(config)
        report = await diagnostics.diagnose(config, timeout=0.5)
        assert connector.calls == [
            ("UP.Example.Invalid.", 443),
            ("UP.Example.Invalid.", 443),
            ("UP.Example.Invalid.", 443),
            ("127.0.0.1", 18443),
        ]
        assert report.service == "one"
        assert report.host == "up.example.invalid"
        assert report.port == 443
        assert report.target == "UP.Example.Invalid.:443"
        assert report.route == ""
        assert report.ok
        assert isinstance(report.results, tuple)
        assert [result.status for result in report.results] == ["成功"] * 4
        assert all(result.elapsed_ms >= 0 for result in report.results)
        tcp, verified, unchecked, local = [writer for _, writer in connector.connections]
        assert not tcp.tls_calls
        for writer in (verified, local):
            context, sni, timeout = writer.tls_calls[0]
            assert isinstance(context, ssl.SSLContext)
            assert context.check_hostname
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert sni == "up.example.invalid"
            assert timeout == 0.5
        context, sni, _ = unchecked.tls_calls[0]
        assert not context.check_hostname
        assert context.verify_mode == ssl.CERT_NONE
        assert sni == ""
        assert "仅握手" in report.results[2].detail
        assert "不做证书或主机名认证" in report.results[2].detail
        assert not any(writer.writes for _, writer in connector.connections)
        assert asdict(config) == original
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize("bound", [
    b"\x01\x7f\x00\x00\x01\x12\x34",
    b"\x04" + b"\x00" * 15 + b"\x01\x12\x34",
    b"\x03\x04test\x12\x34",
], ids=["ipv4", "ipv6", "domain"])
def test_socks_client_uses_domain_connect_before_upgrading_same_stream(
        run_loop, monkeypatch, bound):
    async def check():
        connector = use_connector(monkeypatch, [
            {}, {}, {}, {"data": b"\x05\x00\x05\x00\x00" + bound + b"unread"},
        ])
        config = service(protocol="socks5", target_host="192.0.2.5",
                         match_host="例子.TEST.")
        report = await diagnostics.diagnose(config)
        assert report.ok
        assert connector.calls[:3] == [("192.0.2.5", 443)] * 3
        reader, writer = connector.connections[-1]
        encoded = b"xn--fsqu00a.test"
        assert writer.writes == [
            b"\x05\x01\x00",
            b"\x05\x01\x00\x03" + bytes((len(encoded),))
            + encoded + b"\x01\xbb",
        ]
        assert writer.tls_calls[0][1] == encoded.decode()
        assert await reader.read() == b"unread", "CONNECT 不能吞掉后续字节"
        assert "unread" not in str(report)
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize(("reply", "message"), [
    (b"\x05\xff", "无认证"),
    (b"\x04\x00", "无认证"),
    (b"\x05\x00\x04\x00\x00\x01", "版本"),
    (b"\x05\x00\x05\x00\x01\x01", "保留字段"),
    (b"\x05\x00\x05\x05\x00\x01", "REP=5"),
    (b"\x05\x00\x05\x00\x00\x09", "地址类型"),
    (b"\x05\x00\x05\x00\x00\x03\x00", "地址为空"),
    (b"\x05\x00\x05", "连接关闭"),
    (b"\x05\x00\x05\x00\x00\x04\x00", "连接关闭"),
])
def test_socks_failures_never_start_tls_or_count_direct_success_as_report_success(
        run_loop, monkeypatch, reply, message):
    async def check():
        connector = use_connector(monkeypatch, [{}, {}, {}, {"data": reply}])
        report = await diagnostics.diagnose(
            service(protocol="socks5", match_host="match.example.invalid"))
        assert [result.status for result in report.results[:3]] == ["成功"] * 3
        assert report.results[-1].status == "失败"
        assert message in report.results[-1].detail
        assert not report.ok
        assert not connector.connections[-1][1].tls_calls
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize(("error", "status"), [
    (ssl.SSLCertVerificationError(1, "private-certificate-content"), "证书错误"),
    (ssl.SSLError(1, "private-certificate-content"), "失败"),
    (ConnectionResetError(54, "private-certificate-content"), "失败"),
    (TimeoutError("private-certificate-content"), "超时"),
])
def test_tls_errors_are_classified_without_disclosing_exception_data(
        run_loop, monkeypatch, error, status):
    async def check():
        connector = use_connector(monkeypatch, [
            {}, {"tls_error": error}, {}, {"tls_error": error},
        ])
        report = await diagnostics.diagnose(service())
        assert [result.status for result in report.results] == [
            "成功", status, "成功", status,
        ]
        assert not report.ok
        assert "private-certificate-content" not in str(report)
        assert "private-certificate-content" not in json.dumps(
            diagnostics.report_to_dict(report), ensure_ascii=False)
        assert_closed(connector)

    run_loop(check())


def test_connection_refusal_is_a_failure_and_does_not_stop_later_probes(
        run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch, [
            {"open_error": ConnectionRefusedError(61, "not-for-report")}
            for _ in range(4)
        ])
        report = await diagnostics.diagnose(service())
        assert len(connector.calls) == 4
        assert [result.status for result in report.results] == ["失败"] * 4
        assert not report.ok
        assert not connector.connections
        assert "not-for-report" not in str(report)

    run_loop(check())


def test_legacy_fallback_hosts_are_probed_in_order_even_if_primary_fails(
        run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch, [
            {"open_error": ConnectionRefusedError(61, "primary failed")},
            {"open_error": ConnectionRefusedError(61, "primary failed")},
            {"open_error": ConnectionRefusedError(61, "primary failed")},
            {}, {}, {}, {},
        ])
        config = service(protocol="socks5", match_host="match.example.invalid",
                         target_host="192.0.2.5", fallback_hosts=("198.51.100.8",))
        original = asdict(config)
        report = await diagnostics.diagnose(config)
        assert connector.calls == [
            ("192.0.2.5", 443), ("192.0.2.5", 443), ("192.0.2.5", 443),
            ("198.51.100.8", 443), ("198.51.100.8", 443), ("198.51.100.8", 443),
            ("127.0.0.1", 18443),
        ]
        assert [result.status for result in report.results] == [
            "失败", "失败", "失败", "成功", "成功", "成功", "成功",
        ]
        assert "198.51.100.8:443" in report.results[3].label
        assert report.ok, "直连主上游失败不否定代理入口实际认证成功"
        assert asdict(config) == original
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize("selection", ["default", "name", "object"])
def test_real_routes_select_first_enabled_or_explicit_route_and_its_fallbacks(
        run_loop, monkeypatch, selection):
    async def check():
        connector = use_connector(monkeypatch)
        disabled = RouteConfig(
            "disabled", "disabled.example.invalid", "192.0.2.99", 9443,
            enabled=False)
        first = RouteConfig(
            "first", "first.example.invalid", "192.0.2.1", 443,
            fallback_hosts=("198.51.100.1",))
        second = RouteConfig(
            "second", "SECOND.Example.Invalid.", "192.0.2.2", 8443,
            mode="tls", fallback_hosts=("2001:db8::2",))
        config = ServiceConfig(
            "routed", 18444, protocol="socks5", mode="raw",
            routes=(disabled, first, second))
        selected = first if selection == "default" else second
        route = None if selection == "default" else (
            second.name if selection == "name" else second)
        original = asdict(config)
        report = await diagnostics.diagnose(config, route)
        assert config.target_host == ""
        assert report.route == selected.name
        assert report.host == selected.match_host.lower().rstrip(".")
        assert report.port == selected.target_port
        expected_target = selected.target_host + f":{selected.target_port}"
        assert report.target == expected_target
        assert connector.calls == [
            *[(selected.target_host, selected.target_port)] * 3,
            *[(selected.fallback_hosts[0], selected.target_port)] * 3,
            ("127.0.0.1", 18444),
        ]
        assert [result.status for result in report.results] == ["成功"] * 7
        assert report.ok
        _, proxy_writer = connector.connections[-1]
        encoded = report.host.encode("ascii")
        assert proxy_writer.writes == [
            b"\x05\x01\x00",
            b"\x05\x01\x00\x03" + bytes((len(encoded),))
            + encoded + selected.target_port.to_bytes(2, "big"),
        ]
        assert proxy_writer.tls_calls[0][1] == report.host
        assert asdict(config) == original
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize("selection", ["missing", "disabled", "all_disabled", "wrong_type"])
def test_unavailable_routes_never_connect(run_loop, selection):
    async def check():
        disabled = RouteConfig(
            "disabled", "disabled.example.invalid", "192.0.2.99", 443,
            enabled=False)
        enabled = RouteConfig("active", "active.example.invalid", "192.0.2.1", 443)
        config = ServiceConfig(
            "routed", 18443, protocol="socks5", routes=(disabled, enabled))
        if selection == "all_disabled":
            config = replace(config, routes=(disabled,))
            route = None
        elif selection == "wrong_type":
            route = 42
        else:
            route = selection
        with pytest.raises(ValueError, match="诊断"):
            await diagnostics.diagnose(config, route)

    run_loop(check())


@pytest.mark.parametrize("mode", ["raw", "http"])
def test_non_tls_modes_only_connect_tcp_and_mark_all_tls_probes_skipped(
        run_loop, monkeypatch, mode):
    async def check():
        connector = use_connector(monkeypatch)
        report = await diagnostics.diagnose(service(mode=mode))
        assert connector.calls == [("up.example.invalid", 443)]
        assert [result.status for result in report.results] == [
            "成功", "跳过", "跳过", "跳过",
        ]
        assert not report.ok
        assert not connector.connections[0][1].tls_calls
        assert all(mode in result.detail for result in report.results[1:])
        assert_closed(connector)

    run_loop(check())


def test_ip_only_tcp_service_does_not_invent_sni(run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch)
        report = await diagnostics.diagnose(service(target_host="192.0.2.9"))
        assert connector.calls == [("192.0.2.9", 443)]
        assert [result.status for result in report.results] == [
            "成功", "跳过", "跳过", "跳过",
        ]
        assert "精确 SNI" in report.results[-1].detail
        assert not report.ok
        assert_closed(connector)

    run_loop(check())


def test_each_probe_has_one_deadline_including_tcp_and_tls(run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch, [
            {"open_delay": 0.025, "tls_delay": 0.025}
            for _ in range(4)
        ])
        report = await diagnostics.diagnose(service(), timeout=0.04)
        assert [result.status for result in report.results] == [
            "成功", "超时", "超时", "超时",
        ]
        assert not report.ok
        assert_closed(connector)

    run_loop(check())


def test_socks_negotiation_and_tls_share_one_probe_deadline(run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch, [
            {}, {}, {}, {"drain_delay": 0.015, "tls_delay": 0.03},
        ])
        report = await diagnostics.diagnose(
            service(protocol="socks5", match_host="match.example.invalid"),
            timeout=0.05)
        assert [result.status for result in report.results] == [
            "成功", "成功", "成功", "超时",
        ]
        assert "TLS 握手" in report.results[-1].detail
        assert len(connector.connections[-1][1].tls_calls) == 1
        assert not report.ok
        assert_closed(connector)

    run_loop(check())


def test_close_errors_do_not_override_a_completed_tls_observation(run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch, [
            {"close_error": ConnectionResetError(54, "private-close-detail")}
            for _ in range(4)
        ])
        report = await diagnostics.diagnose(service())
        assert [result.status for result in report.results] == ["成功"] * 4
        assert report.ok
        assert "private-close-detail" not in str(report)
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize("phase", ["connect", "tls", "socks"])
def test_cancellation_propagates_and_aborts_all_acquired_transports(
        run_loop, monkeypatch, phase):
    async def check():
        entered = asyncio.Event()
        config = service()
        if phase == "connect":
            plans = [{"open_event": entered, "open_block": True}]
        elif phase == "tls":
            plans = [{}, {"tls_event": entered, "tls_block": True, "close_block": True}]
        else:
            config = service(protocol="socks5", match_host="match.example.invalid")
            plans = [{}, {}, {}, {"data": None, "write_event": entered}]
        connector = use_connector(monkeypatch, plans)
        task = asyncio.create_task(diagnostics.diagnose(config))
        try:
            await asyncio.wait_for(entered.wait(), 0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.5)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert_closed(connector)

    run_loop(check())


def test_socks_handshake_timeout_does_not_start_tls(run_loop, monkeypatch):
    async def check():
        connector = use_connector(monkeypatch, [{}, {}, {}, {"data": None}])
        report = await diagnostics.diagnose(
            service(protocol="socks5", match_host="match.example.invalid"),
            timeout=0.02)
        assert report.results[-1].status == "超时"
        assert "SOCKS5 CONNECT" in report.results[-1].detail
        assert not connector.connections[-1][1].tls_calls
        assert not report.ok
        assert_closed(connector)

    run_loop(check())


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "5"])
def test_invalid_timeout_never_connects(run_loop, timeout):
    async def check():
        with pytest.raises(ValueError, match="timeout"):
            await diagnostics.diagnose(service(), timeout=timeout)

    run_loop(check())


def test_report_and_results_are_frozen_json_safe_and_not_automatically_active():
    result = diagnostics.ProbeResult("TCP", "成功", 1.5, "连接成功")
    report = diagnostics.DiagnosticReport(
        "one", "match.example.invalid", 443, "[::1]:443", (result,), "selected")
    assert not report.ok, "单次直连成功不能代替经代理的 TLS 认证"
    assert not replace(report, results=()).ok
    with pytest.raises(FrozenInstanceError):
        result.status = "失败"
    with pytest.raises(FrozenInstanceError):
        report.route = "other"
    exported = diagnostics.report_to_dict(report)
    assert exported["results"] == [
        dict(label="TCP", status="成功", elapsed_ms=1.5, detail="连接成功")]
    assert exported["ok"] is False
    assert json.loads(json.dumps(exported, ensure_ascii=False)) == exported
    assert "路由：selected" in str(report)
    assert "封禁" not in str(report)
