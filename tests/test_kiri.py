"""TLS/HTTP 解析、首段切分及回环转发测试；运行方式见 README。"""

import argparse
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress

import pytest

import kiri as cli
import kiri_core as kiri
import kiri_config as config_module
from .helpers import ROOT, PYTHON, _u16, build_client_hello
from .network import Upstream, free_port, recv_exact, relay_exchange

KIRI = ROOT / "kiri.py"
HOSTNAME = "www.example.com"          # 15 字节


@pytest.fixture
def config_data():
    return {
        "enable": ["service1"],
        "service1": {
            "listen_port": 8443,
            "target_host": "example.com",
            "target_port": 443,
        },
    }


def _write_config(config_dir, services, enable=None, verbose=True):
    if enable is None:
        enable = [s.name for s in services]
    lines = [f"enable = {json.dumps(enable)}",
             f"verbose = {str(verbose).lower()}"]
    for s in services:
        lines += [
            "", f"[{json.dumps(s.name)}]",
            f"listen_port = {s.listen_port}",
            f"target_host = {json.dumps(s.target_host)}",
            f"target_port = {s.target_port}",
            f"mode = {json.dumps(s.mode)}",
            f"gap_ms = {s.gap_ms}",
        ]
    path = config_dir / "services.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _start_kiri(config_dir, services, enable=None):
    path = _write_config(config_dir, services, enable=enable)
    argv = [str(PYTHON), KIRI, "--config", str(path)]
    return subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def _wait_listening(port, proc):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            pytest.fail(f"kiri 提前退出 rc={proc.returncode}\n{out}")
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.2)
            s.close()
            return
        except OSError:
            time.sleep(0.05)
    pytest.fail("kiri 未开始监听")


def _stop_kiri(proc):
    proc.send_signal(signal.SIGINT)
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        pytest.fail(f"kiri 收到 SIGINT 后未按时退出\n{out}")
    assert proc.returncode == 0, f"kiri 退出码 {proc.returncode} (期望 0)\n{out}"


def _wait_first(up, timeout=10):
    deadline = time.monotonic() + timeout
    while not up.first_done() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert up.first_done(), "上游迟迟未收满首段"


def test_parse_basic():
    data = build_client_hello(HOSTNAME)
    info = kiri.parse_client_hello(data)
    assert info is not None
    assert info["sni"] == HOSTNAME
    assert info["host_start"] == data.find(HOSTNAME.encode())
    assert info["host_len"] == len(HOSTNAME)
    assert info["record_end"] == len(data)


def test_parse_extra_ext():
    data = build_client_hello(HOSTNAME, extra_ext=True)
    info = kiri.parse_client_hello(data)
    assert info is not None
    assert info["sni"] == HOSTNAME
    assert info["host_start"] == data.find(HOSTNAME.encode())
    assert info["record_end"] == len(data)


def test_parse_no_sni():
    data = build_client_hello(None)
    info = kiri.parse_client_hello(data)
    assert info is not None
    assert info["sni"] is None
    assert info["host_start"] is None
    assert info["record_end"] == len(data)


@pytest.mark.parametrize("cut", [0, 1, 3, 4, 5, 6, 9, 13, 33, 40, 45, 50, 70])
def test_parse_truncated(cut):
    data = build_client_hello(HOSTNAME)
    assert kiri.parse_client_hello(data[:cut]) is None


@pytest.mark.parametrize("data", [
    b"", b"\x16", b"\x16\x03\x01\x00\x00", bytes(64),
    b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
    b"\x17\x03\x03\x00\x05hello",            # application_data 不是 handshake
])
def test_parse_not_client_hello(data):
    assert kiri.parse_client_hello(data) is None


def test_parse_rejects_server_hello():
    hs = b"\x02\x00\x00\x06" + bytes(6)     # handshake type 0x02
    data = b"\x16\x03\x01" + _u16(len(hs)) + hs
    assert kiri.parse_client_hello(data) is None


def test_split_tls():
    data = build_client_hello(HOSTNAME)
    info = kiri.parse_client_hello(data)
    pts = kiri.split_points(data, {"kind": "tls", **info})
    mid = info["host_start"] + info["host_len"] // 2
    assert pts == [1, 2, mid]
    assert pts == sorted(set(pts)) and all(0 < p < len(data) for p in pts)


def test_split_tls_no_sni():
    data = build_client_hello(None)
    pts = kiri.split_points(data, {"kind": "tls"})
    assert pts == [1, 2]


def test_split_tls_short_host():
    data = build_client_hello("a")          # host_len=1 不切中点
    info = kiri.parse_client_hello(data)
    assert info["host_len"] == 1
    pts = kiri.split_points(data, {"kind": "tls", **info})
    assert pts == [1, 2]


def test_split_http():
    req = (b"GET / HTTP/1.1\r\nHost: " + HOSTNAME.encode()
           + b"\r\nUser-Agent: t\r\n\r\n")
    host = kiri.find_http_host(req)
    assert host == (req.find(HOSTNAME.encode()), len(HOSTNAME))
    pts = kiri.split_points(
        req, {"kind": "http", "host_start": host[0], "host_len": host[1]})
    assert pts == [1, 2, host[0] + host[1] // 2]


def test_find_http_host_cases():
    assert kiri.find_http_host(b"no host here") is None
    assert kiri.find_http_host(b"X-Host: y\r\n\r\n") is None  # 非行首
    assert kiri.find_http_host(b"host:  a.test \r\n\r\n") == (7, 6)


def test_find_http_host_ignores_body():
    req = b"POST / HTTP/1.1\r\nContent-Length: 17\r\n\r\nHost: body.test\r\n"
    assert kiri.find_http_host(req) is None


def test_split_raw():
    assert kiri.split_points(b"hello", {"kind": "raw"}) == [1, 2]


def test_detect_kind():
    assert kiri._detect_kind(0x16, "auto") == "tls"
    assert kiri._detect_kind(ord("G"), "auto") == "http"
    assert kiri._detect_kind(0x00, "auto") == "raw"
    assert kiri._detect_kind(0x16, "raw") == "raw"   # 强制模式覆盖


@pytest.mark.parametrize("mode", ["tls", "http"])
def test_recv_first_segment_respects_limit(mode):
    async def check():
        if mode == "tls":
            limit = 5 + kiri.TLS_RECORD_MAX
            prefix = b"\x16\x03\x03" + _u16(kiri.TLS_RECORD_MAX)
        else:
            limit = kiri.HTTP_HEAD_MAX
            prefix = b"POST / HTTP/1.1\r\nX-Padding: "
        payload = prefix + b"X" * (limit - len(prefix)) + b"tail" * 4096
        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        reader.feed_eof()
        first, info = await kiri._recv_first_segment(reader, mode)
        assert len(first) == limit
        assert info["kind"] == mode
        assert first + await reader.read() == payload

    asyncio.run(check())


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_recv_first_segment_delimiter_across_reads(cut):
    async def check():
        head = b"GET / HTTP/1.1\r\nHost: example.com"

        class FragmentedReader:
            def __init__(self):
                self.parts = [head + kiri.CRLF_CRLF[:cut],
                              kiri.CRLF_CRLF[cut:]]

            async def read(self, n):
                part = self.parts.pop(0)
                assert len(part) <= n
                return part

        reader = FragmentedReader()
        data, info = await kiri._recv_first_segment(reader, "auto")
        assert not reader.parts
        assert data == head + kiri.CRLF_CRLF
        start = info["host_start"]
        assert data[start:start + info["host_len"]] == b"example.com"

    asyncio.run(check())


def test_parse_config_enabled_services(config_data):
    config_data.update(
        enable=["service2", "service1"],
        verbose=True,
        service2={"listen_port": 8080, "target_host": "::1",
                  "target_port": 80, "mode": "http", "gap_ms": 0},
        disabled={})                    # 未启用的配置可以暂不填完整
    config = config_module.parse_config(config_data)
    assert config == kiri.Config((
        kiri.ServiceConfig("service2", 8080, "::1", 80, "http", 0),
        kiri.ServiceConfig("service1", 8443, "example.com", 443),
    ), verbose=True)


@pytest.mark.parametrize("enabled", [
    None, "", "service1", {}, True, [1], [""], [" "],
    ["service1", "service1"], ["missing"], ["verbose"],
])
def test_parse_config_bad_enable(config_data, enabled):
    config_data["enable"] = enabled
    with pytest.raises(ValueError, match="enable"):
        config_module.parse_config(config_data)


def test_parse_config_missing_enable(config_data):
    del config_data["enable"]
    with pytest.raises(ValueError, match="enable"):
        config_module.parse_config(config_data)


def test_parse_config_empty_enable(config_data):
    config_data["enable"] = []
    assert config_module.parse_config(config_data) == kiri.Config(())


@pytest.mark.parametrize("value", [0, 1, "true", None, []])
def test_parse_config_bad_verbose(config_data, value):
    config_data["verbose"] = value
    with pytest.raises(ValueError, match="verbose"):
        config_module.parse_config(config_data)


def test_parse_config_unknown_top_level_value(config_data):
    config_data["verbsoe"] = True
    with pytest.raises(ValueError, match="verbsoe"):
        config_module.parse_config(config_data)


@pytest.mark.parametrize("field", ["listen_port", "target_host", "target_port"])
def test_parse_config_missing_field(config_data, field):
    del config_data["service1"][field]
    with pytest.raises(ValueError, match=field):
        config_module.parse_config(config_data)


@pytest.mark.parametrize(("field", "value"), [
    ("listen_port", 0), ("listen_port", 65536), ("listen_port", True),
    ("listen_port", "8443"), ("listen_port", 8443.0),
    ("target_port", 0), ("target_port", 65536), ("target_port", False),
    ("target_port", "443"), ("target_port", 443.0),
    ("target_host", ""), ("target_host", None), ("target_host", True),
    ("target_host", "bad host"), ("target_host", "host\n"),
    ("target_host", "\x00"),
    ("mode", "https"), ("mode", None), ("mode", []),
    ("gap_ms", -1), ("gap_ms", True), ("gap_ms", "2"), ("gap_ms", 0.5),
])
def test_parse_config_bad_field(config_data, field, value):
    config_data["service1"][field] = value
    with pytest.raises(ValueError, match=field):
        config_module.parse_config(config_data)


@pytest.mark.parametrize("mode", ["auto", "tls", "http", "raw"])
def test_parse_config_modes(config_data, mode):
    config_data["service1"]["mode"] = mode
    config = config_module.parse_config(config_data)
    assert config.services[0].mode == mode


def test_parse_config_unknown_field(config_data):
    config_data["service1"]["gap_mS"] = 2
    with pytest.raises(ValueError, match="gap_mS"):
        config_module.parse_config(config_data)


def test_parse_config_duplicate_enabled_port(config_data):
    config_data["enable"].append("service2")
    config_data["service2"] = dict(config_data["service1"])
    with pytest.raises(ValueError, match="listen_port.*service1"):
        config_module.parse_config(config_data)


def test_parse_config_disabled_port_conflict(config_data):
    config_data["disabled"] = dict(config_data["service1"])
    assert len(config_module.parse_config(config_data).services) == 1


def test_load_config(config_dir):
    services = [kiri.ServiceConfig("服务一", 8443, "::1", 443, "tls", 3)]
    path = _write_config(config_dir, services, verbose=False)
    assert config_module.load_config(path) == kiri.Config(tuple(services))


def test_load_example_config():
    config = config_module.load_config(ROOT / "config.example.toml")
    assert [s.name for s in config.services] == ["service1", "service2"]


@pytest.mark.parametrize("content", [
    b"enable = {service1, service2}",
    b'enable = ["service1"\n',
    b'enable = ["service1"]\nenable = ["service2"]\n',
    b"\xff",
])
def test_load_config_bad_toml(config_dir, content):
    path = config_dir / "bad.toml"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="bad.toml"):
        config_module.load_config(path)


@pytest.mark.parametrize("name", ["missing.toml", "."])
def test_load_config_file_error(config_dir, name):
    with pytest.raises(ValueError, match="无法读取配置"):
        config_module.load_config(config_dir / name)


def test_load_config_validation_error(config_dir):
    path = config_dir / "empty.toml"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty.toml.*enable"):
        config_module.load_config(path)


@pytest.mark.parametrize("argv", [
    [], ["--config"], ["--map", "8443=example.com:443"],
    ["--config", "unused.toml", "--map", "8443=example.com:443"],
    ["--config", "unused.toml", "--mode", "tls"],
    ["--config", "unused.toml", "--gap-ms", "2"],
    ["--config", "unused.toml", "--verbose"],
])
def test_main_usage_error(argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2


def test_main_loads_relative_config(config_dir, monkeypatch):
    services = [kiri.ServiceConfig("service1", 8443, "example.com", 443)]
    path = _write_config(config_dir, services)
    seen = []

    async def capture(config):
        seen.append(config)
        return 0

    monkeypatch.setattr(kiri, "_amain", capture)
    monkeypatch.setattr(cli, "_use_tui", lambda _: False)
    monkeypatch.chdir(config_dir)
    assert cli.main(["--config", f"./{path.name}"]) == 0
    assert seen == [kiri.Config(tuple(services), verbose=True)]


def test_main_bad_config_exits_before_startup(config_dir, monkeypatch, capsys):
    path = config_dir / "bad.toml"
    path.write_text('enable = ["missing"]\n', encoding="utf-8")

    def unexpected_run(coro):
        pytest.fail("无效配置不应启动事件循环")

    monkeypatch.setattr(kiri, "_run", unexpected_run)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(path)])
    assert exc.value.code == 2
    assert "missing" in capsys.readouterr().err


def test_run_preserves_application_type_error(monkeypatch):
    calls = []

    def fail_run(awaitable, **kwargs):
        calls.append(awaitable)
        raise TypeError("application error")

    monkeypatch.setattr(kiri.asyncio, "run", fail_run)
    monkeypatch.setattr(kiri, "uvloop", argparse.Namespace(
        new_event_loop=lambda: None, install=lambda: None))
    with pytest.raises(TypeError, match="application error"):
        kiri._run(object())
    assert len(calls) == 1


def test_integration_server_greeting(run_loop):
    async def upstream(reader, writer):
        writer.write(b"ready\r\n")
        await writer.drain()
        assert await reader.readexactly(5) == b"\x00ping"
        writer.write(b"pong")
        await writer.drain()

    async def client(reader, writer):
        assert await asyncio.wait_for(reader.readline(), 1) == b"ready\r\n"
        writer.write(b"\x00ping")
        await writer.drain()
        assert await reader.readexactly(4) == b"pong"

    run_loop(relay_exchange(upstream, client))


@pytest.mark.parametrize("initiator", ["client", "upstream"])
def test_integration_half_close(initiator, run_loop):
    payload = b"\x00request"
    response = b"response" * 32768

    async def upstream(reader, writer):
        if initiator == "upstream":
            writer.write(response)
            writer.write_eof()
            await writer.drain()
        assert await reader.read() == payload
        if initiator == "client":
            writer.write(response)
            await writer.drain()

    async def client(reader, writer):
        if initiator == "upstream":
            assert await reader.read() == response
        writer.write(payload)
        writer.write_eof()
        await writer.drain()
        if initiator == "client":
            assert await reader.read() == response

    run_loop(relay_exchange(upstream, client))


def test_integration_startup_failure_releases_ports(run_loop):
    async def check():
        first_port = free_port()
        async with await asyncio.start_server(
                lambda r, w: w.close(), "127.0.0.1", 0) as occupied:
            busy_port = occupied.sockets[0].getsockname()[1]
            config = kiri.Config((
                kiri.ServiceConfig("service1", first_port, "127.0.0.1", 1),
                kiri.ServiceConfig("service2", busy_port, "127.0.0.1", 1),
            ))
            assert await kiri._amain(config) == 1
            async with await asyncio.start_server(
                    lambda r, w: w.close(), "127.0.0.1", first_port):
                pass

    run_loop(check())


@pytest.mark.timeout(60)
def test_integration_tls(config_dir):
    """TLS ClientHello: [1B, 1B, ...SNI 中点, ...record 尾] 且内容不丢。"""
    hello = build_client_hello(HOSTNAME)
    up = Upstream(first_len=len(hello))
    up.start()
    lport = free_port()
    proc = _start_kiri(config_dir, [
        kiri.ServiceConfig("tls", lport, "127.0.0.1", up.port, gap_ms=8)])
    cli = None
    try:
        _wait_listening(lport, proc)
        cli = socket.create_connection(("127.0.0.1", lport), timeout=5)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.settimeout(10)
        cli.sendall(hello)
        _wait_first(up)
        chunks, first_buf = up.snapshot()
        assert first_buf == hello                   # 内容一字节不差
        mid = hello.find(HOSTNAME.encode()) + len(HOSTNAME) // 2
        assert len(chunks) >= 4
        assert chunks[0] == (1, 1)                  # 第 0 字节单独
        assert chunks[1] == (1, 2)                  # 第 1 字节单独
        assert chunks[2] == (mid - 2, mid)          # 第三块止于 SNI 中点
        assert chunks[-1][1] == len(hello)          # 末块收满 record
        payload = os.urandom(65536)
        cli.sendall(payload)                        # 首段之后全速 echo
        assert recv_exact(cli, len(payload)) == payload
    finally:
        if cli is not None:
            with suppress(Exception):
                cli.close()
        _stop_kiri(proc)
        up.stop()


@pytest.mark.timeout(60)
def test_integration_hello_with_extra(config_dir):
    """ClientHello 与后续数据一起到达：分块照切、超前数据一个字节不丢。"""
    hello = build_client_hello(HOSTNAME)
    extra = b"Y" * 1000
    up = Upstream(first_len=len(hello) + len(extra))
    up.start()
    lport = free_port()
    proc = _start_kiri(config_dir, [
        kiri.ServiceConfig("tls", lport, "127.0.0.1", up.port, gap_ms=8)])
    cli = None
    try:
        _wait_listening(lport, proc)
        cli = socket.create_connection(("127.0.0.1", lport), timeout=5)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.settimeout(10)
        cli.sendall(hello + extra)
        _wait_first(up)
        chunks, first_buf = up.snapshot()
        assert first_buf == hello + extra
        mid = hello.find(HOSTNAME.encode()) + len(HOSTNAME) // 2
        assert chunks[0] == (1, 1)
        assert chunks[1] == (1, 2)
        assert chunks[2] == (mid - 2, mid)
        assert chunks[-1][1] == len(hello) + len(extra)
    finally:
        if cli is not None:
            with suppress(Exception):
                cli.close()
        _stop_kiri(proc)
        up.stop()


@pytest.mark.timeout(60)
def test_integration_http(config_dir):
    """HTTP 头: 在 Host 域名中点切分且内容不丢。"""
    req = (b"GET / HTTP/1.1\r\nHost: " + HOSTNAME.encode()
           + b"\r\nUser-Agent: t\r\n\r\n")
    host = kiri.find_http_host(req)
    up = Upstream(first_len=len(req))
    up.start()
    lport = free_port()
    proc = _start_kiri(config_dir, [
        kiri.ServiceConfig("http", lport, "127.0.0.1", up.port, gap_ms=8)])
    cli = None
    try:
        _wait_listening(lport, proc)
        cli = socket.create_connection(("127.0.0.1", lport), timeout=5)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.settimeout(10)
        cli.sendall(req)
        _wait_first(up)
        chunks, first_buf = up.snapshot()
        assert first_buf == req
        mid = host[0] + host[1] // 2
        assert chunks[0] == (1, 1)
        assert chunks[1] == (1, 2)
        assert chunks[2] == (mid - 2, mid)
        payload = b"B" * 4096
        cli.sendall(payload)
        assert recv_exact(cli, len(payload)) == payload
    finally:
        if cli is not None:
            with suppress(Exception):
                cli.close()
        _stop_kiri(proc)
        up.stop()


@pytest.mark.timeout(60)
def test_integration_raw(config_dir):
    """非 TLS/HTTP: [1B, 1B, 其余] 兜底且内容不丢。"""
    data = b"\x00\x01" + bytes(range(2, 130)) + b"\xff" * 10
    up = Upstream(first_len=len(data))
    up.start()
    lport = free_port()
    proc = _start_kiri(config_dir, [
        kiri.ServiceConfig("raw", lport, "127.0.0.1", up.port, gap_ms=8)])
    cli = None
    try:
        _wait_listening(lport, proc)
        cli = socket.create_connection(("127.0.0.1", lport), timeout=5)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.settimeout(10)
        cli.sendall(data)
        _wait_first(up)
        chunks, first_buf = up.snapshot()
        assert first_buf == data
        assert chunks[0] == (1, 1)
        assert chunks[1] == (1, 2)
        assert chunks[2] == (len(data) - 2, len(data))
        payload = os.urandom(4096)
        cli.sendall(payload)
        assert recv_exact(cli, len(payload)) == payload
    finally:
        if cli is not None:
            with suppress(Exception):
                cli.close()
        _stop_kiri(proc)
        up.stop()


@pytest.mark.timeout(60)
def test_integration_enabled_services(config_dir):
    """两组启用的服务独立转发，端口冲突的未启用组不参与监听。"""
    hello = build_client_hello(HOSTNAME)
    raw = b"plain-raw-without-http-headers"
    up1 = Upstream(first_len=len(hello))
    up2 = Upstream(first_len=len(raw))
    up1.start()
    up2.start()
    lp1, lp2 = free_port(), free_port()
    proc = _start_kiri(config_dir, [
        kiri.ServiceConfig("tls", lp1, "127.0.0.1", up1.port, "tls", 8),
        kiri.ServiceConfig("raw", lp2, "127.0.0.1", up2.port, "raw", 0),
        kiri.ServiceConfig("disabled", lp1, "127.0.0.1", 1),
    ], enable=["tls", "raw"])
    c1 = c2 = None
    try:
        _wait_listening(lp1, proc)
        _wait_listening(lp2, proc)
        c1 = socket.create_connection(("127.0.0.1", lp1), timeout=5)
        c1.settimeout(10)
        c1.sendall(hello)
        c2 = socket.create_connection(("127.0.0.1", lp2), timeout=5)
        c2.settimeout(10)
        c2.sendall(raw)
        _wait_first(up1)
        _wait_first(up2, timeout=1)      # 必须使用组内 raw 模式，不能等 HTTP 头
        assert up1.snapshot()[1] == hello
        assert up2.snapshot()[1] == raw
    finally:
        for c in (c1, c2):
            if c is not None:
                with suppress(Exception):
                    c.close()
        _stop_kiri(proc)
        up1.stop()
        up2.stop()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "--timeout=120"]))
