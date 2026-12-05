"""学习验证器的内存边界及真实回环 TLS 对照；不读取用户配置。"""

import asyncio
import os
import shutil
import ssl
import subprocess
from contextlib import suppress
from dataclasses import FrozenInstanceError

import pytest

import kiri_core
import kiri_learning_probe as probe
from .network import accepted_streams, socket_listener
from .socks import LOOPBACK, LocalConnector


HOST = "learning.kiri.test"
OTHER_HOST = "different.kiri.test"
WAIT = 3


@pytest.fixture
def offline(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("离线用例不得建立真实连接或监听")

    monkeypatch.setattr(asyncio, "open_connection", forbidden)
    monkeypatch.setattr(asyncio, "start_server", forbidden)


@pytest.mark.parametrize(("statuses", "accepted", "message"), [
    (["超时", "成功", "传输失败", "成功"], True, "连续 2 轮"),
    (["传输失败", "成功", "超时", "成功"], True, "连续 2 轮"),
    (["成功"], False, "直连 TLS 已认证成功"),
    (["证书错误"], False, "直连未满足对照条件"),
    (["TLS失败"], False, "直连未满足对照条件"),
    (["超时", "证书错误"], False, "分块 TLS 未完成认证"),
    (["超时", "超时"], False, "分块 TLS 未完成认证"),
    (["超时", "传输失败"], False, "分块 TLS 未完成认证"),
    (["超时", "本地失败"], False, "分块 TLS 未完成认证"),
    (["超时", "成功", "成功"], False, "第 2 轮直连"),
    (["超时", "成功", "证书错误"], False, "第 2 轮直连"),
    (["超时", "成功", "超时", "TLS失败"], False, "第 2 轮分块"),
])
def test_only_repeated_authenticated_pairs_are_accepted(
        offline, run_loop, monkeypatch, statuses, accepted, message):
    async def check():
        calls = []

        async def attempt(host, peer, port, context, **kwargs):
            index = len(calls)
            calls.append((host, peer, port, context, kwargs))
            status = statuses[index]
            return probe._Outcome(status, f"受控结果：{status}", "tls")

        monkeypatch.setattr(probe, "_probe", attempt)
        result = await probe.verify_fragmentation(HOST, 443, "192.0.2.1")
        assert result.accepted is accepted
        assert message in result.detail
        assert len(calls) == len(statuses), "决定性失败之后不能继续主动探测"
        assert [call[4]["fragmented"] for call in calls] == [
            bool(index % 2) for index in range(len(statuses))]
        assert all(call[:3] == (HOST, "192.0.2.1", 443) for call in calls)
        assert all(call[3] is calls[0][3] for call in calls)
        assert calls[0][3].check_hostname
        assert calls[0][3].verify_mode == ssl.CERT_REQUIRED
        assert "封禁" not in result.detail

    run_loop(check())


def test_normalization_fixed_endpoint_and_extra_rounds(offline, run_loop, monkeypatch):
    async def check():
        calls = []

        async def attempt(host, peer, port, context, **kwargs):
            calls.append((host, peer, port, kwargs))
            return probe._Outcome(
                "成功" if kwargs["fragmented"] else "超时", "对照", "tls")

        monkeypatch.setattr(probe, "_probe", attempt)
        result = await probe.verify_fragmentation(
            "例子.TEST.", 9443, "2001:0db8:0:0::1",
            rounds=3, timeout=0.25, gap_ms=7)
        assert result.accepted
        assert len(calls) == 6
        assert all(call[:3] == ("xn--fsqu00a.test", "2001:db8::1", 9443) for call in calls)
        assert all(call[3]["gap_ms"] == 7 and call[3]["timeout"] == 0.25 for call in calls)
        assert "[2001:db8::1]:9443" in result.detail
        assert "连续 3 轮" in result.detail
        with pytest.raises(FrozenInstanceError):
            result.accepted = False

    run_loop(check())


@pytest.mark.parametrize("changes", [
    {"host": ""}, {"host": "*.example.test"}, {"host": "https://example.test"},
    {"host": "127.0.0.1"}, {"peer_host": "example.test"}, {"peer_host": ""},
    {"peer_host": "fe80::1%en0"}, {"port": 0}, {"port": True},
    {"timeout": 0}, {"timeout": float("inf")}, {"timeout": float("nan")},
    {"rounds": 1}, {"rounds": True}, {"gap_ms": -1}, {"gap_ms": True},
])
def test_invalid_parameters_never_initialize_tls_or_connect(
        offline, run_loop, monkeypatch, changes):
    async def check():
        def unexpected():
            pytest.fail("参数无效时不能创建 TLS 上下文")

        monkeypatch.setattr(probe.ssl, "create_default_context", unexpected)
        arguments = dict(host=HOST, port=443, peer_host=LOOPBACK)
        arguments.update(changes)
        result = await probe.verify_fragmentation(**arguments)
        assert not result.accepted
        assert "参数无效" in result.detail

    run_loop(check())


def test_disabled_hostname_authentication_is_never_accepted(offline, run_loop, monkeypatch):
    async def check():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        monkeypatch.setattr(probe.ssl, "create_default_context", lambda: context)
        result = await probe.verify_fragmentation(HOST, 443, LOOPBACK)
        assert not result.accepted
        assert "未启用证书及主机名认证" in result.detail

    run_loop(check())


@pytest.mark.parametrize("error", [
    ConnectionRefusedError(61, "private-tcp-error"),
    OSError(101, "private-tcp-error"),
    TimeoutError("private-tcp-error"),
    None,
], ids=["refused", "unreachable", "explicit-timeout", "deadline"])
def test_tcp_connect_failure_is_never_a_positive_control(
        offline, run_loop, monkeypatch, error):
    async def check():
        calls = []

        async def connect(host, port):
            calls.append((host, port))
            if error is not None:
                raise error
            await asyncio.Future()

        monkeypatch.setattr(asyncio, "open_connection", connect)
        result = await probe.verify_fragmentation(
            HOST, 443, LOOPBACK, timeout=0.02)
        assert not result.accepted
        assert "未完成 TCP 建连" in result.detail
        assert "private-tcp-error" not in result.detail
        assert calls == [(LOOPBACK, 443)], "TCP 失败之后不得启动分块探测或下一轮"

    run_loop(check())


@pytest.mark.parametrize("status", ["超时", "传输失败"])
def test_phase_filter_does_not_parse_detail_text(offline, run_loop, monkeypatch, status):
    async def check():
        calls = []

        async def attempt(*args, **kwargs):
            calls.append(kwargs["fragmented"])
            return probe._Outcome(status, "TLS 握手超时，描述不能决定阶段", "tcp")

        monkeypatch.setattr(probe, "_probe", attempt)
        result = await probe.verify_fragmentation(HOST, 443, LOOPBACK)
        assert not result.accepted
        assert "未完成 TCP 建连" in result.detail
        assert calls == [False]

    run_loop(check())


class MemoryWriter:
    def __init__(self, *, error=None, delay=0, block=None, closing=None):
        self.error, self.delay, self.block = error, delay, block
        self.closing = closing
        self.transport = self
        self.closed = False
        self.aborted = False
        self.waited = False
        self.tls = []

    async def start_tls(self, context, *, server_hostname, ssl_handshake_timeout):
        self.tls.append((context, server_hostname, ssl_handshake_timeout))
        if self.block is not None:
            self.block.set()
            await asyncio.Future()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error

    def close(self):
        self.closed = True

    def abort(self):
        self.aborted = True

    async def wait_closed(self):
        self.waited = True
        if self.closing is not None:
            self.closing.set()
            await asyncio.Future()


@pytest.mark.parametrize(("error", "status"), [
    (ssl.SSLCertVerificationError(1, "sensitive-certificate"), "证书错误"),
    (ssl.SSLEOFError(8, "sensitive-certificate"), "传输失败"),
    (ssl.SSLError(1, "sensitive-certificate"), "TLS失败"),
    (ConnectionResetError(54, "sensitive-certificate"), "传输失败"),
    (TimeoutError("sensitive-certificate"), "超时"),
])
def test_tls_failure_classes_are_distinct_and_do_not_disclose_certificate_data(
        offline, run_loop, monkeypatch, error, status):
    async def check():
        writer = MemoryWriter(error=error)
        destinations = []

        async def connect(host, port):
            destinations.append((host, port))
            return asyncio.StreamReader(), writer

        monkeypatch.setattr(asyncio, "open_connection", connect)
        outcome = await probe._probe(
            HOST, LOOPBACK, 443, ssl.create_default_context(),
            fragmented=False, timeout=0.25, gap_ms=2)
        assert outcome.status == status
        assert outcome.phase == "tls"
        assert "sensitive-certificate" not in outcome.detail
        assert destinations == [(LOOPBACK, 443)]
        assert writer.tls[0][1] == HOST
        assert writer.closed and writer.aborted and writer.waited

    run_loop(check())


def test_tcp_and_tls_share_a_single_probe_deadline(offline, run_loop, monkeypatch):
    async def check():
        writer = MemoryWriter(delay=0.03)

        async def connect(host, port):
            await asyncio.sleep(0.03)
            return asyncio.StreamReader(), writer

        monkeypatch.setattr(asyncio, "open_connection", connect)
        outcome = await probe._probe(
            HOST, LOOPBACK, 443, ssl.create_default_context(),
            fragmented=False, timeout=0.05, gap_ms=2)
        assert outcome.status == "超时"
        assert writer.closed and writer.aborted and writer.waited

    run_loop(check())


def test_direct_tls_cancellation_closes_transport_and_propagates(
        offline, run_loop, monkeypatch):
    async def check():
        entered = asyncio.Event()
        writer = MemoryWriter(block=entered)

        async def connect(host, port):
            return asyncio.StreamReader(), writer

        monkeypatch.setattr(asyncio, "open_connection", connect)
        task = asyncio.create_task(probe.verify_fragmentation(HOST, 443, LOOPBACK))
        try:
            await asyncio.wait_for(entered.wait(), WAIT)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert writer.closed and writer.aborted and writer.waited

    run_loop(check())


@pytest.mark.parametrize("cancel_cleanup", [False, True])
def test_fragmented_probe_uses_pinned_core_relay_and_cleans_resources(
        offline, run_loop, monkeypatch, cancel_cleanup):
    async def check():
        accepted = None
        closing = asyncio.Event() if cancel_cleanup else None
        client, upstream = MemoryWriter(closing=closing), MemoryWriter()
        handling = []
        stopped = asyncio.Event()

        class Server:
            sockets = (type("Bound", (), {"getsockname": lambda self: (LOOPBACK, 12345)})(),)
            closed = False
            waited = False

            async def start_serving(self):
                pass

            def close(self):
                self.closed = True

            async def wait_closed(self):
                self.waited = True

        server = Server()

        async def listen(callback, host, port, **kwargs):
            nonlocal accepted
            assert (host, port) == (LOOPBACK, 0)
            assert not kwargs["start_serving"]
            accepted = callback
            return server

        async def handle(reader, writer, peer, port, mode, gap, number, **kwargs):
            handling.append((peer, port, mode, gap, kwargs))
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def connect(host, port):
            assert (host, port) == (LOOPBACK, 12345)
            accepted(asyncio.StreamReader(), upstream)
            await asyncio.sleep(0)
            return asyncio.StreamReader(), client

        monkeypatch.setattr(asyncio, "start_server", listen)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        monkeypatch.setattr(kiri_core, "_handle_connection", handle)
        task = asyncio.create_task(probe._probe(
            HOST, "192.0.2.5", 8443, ssl.create_default_context(),
            fragmented=True, timeout=0.5, gap_ms=7))
        try:
            if cancel_cleanup:
                await asyncio.wait_for(closing.wait(), WAIT)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 0.5)
            else:
                outcome = await task
                assert outcome.status == "成功"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert handling == [("192.0.2.5", 8443, "tls", 7, dict(
            protocol="tcp", desync="none", routes=(), fallback_hosts=()))]
        assert server.closed and server.waited and stopped.is_set()
        assert client.closed and client.aborted and client.waited
        assert upstream.closed and upstream.aborted
        assert not any(task.get_name() == "kiri-learning-probe-relay"
                       for task in asyncio.all_tasks())

    run_loop(check())


@pytest.fixture
def trusted_tls(config_dir, monkeypatch):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("未安装生成回环测试证书所需的 openssl")
    configuration = config_dir / "openssl.cnf"
    certificate, key = config_dir / "certificate.pem", config_dir / "private-key.pem"
    configuration.write_text(
        "[req]\nprompt=no\ndistinguished_name=subject\nx509_extensions=extensions\n"
        f"[subject]\nCN={HOST}\n"
        "[extensions]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\n"
        f"extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{HOST}\n", encoding="ascii")
    environment = os.environ.copy()
    environment.update(
        OPENSSL_CONF=str(configuration), OPENSSL_CONF_INCLUDE=str(config_dir),
        TMPDIR=str(config_dir), TMP=str(config_dir), TEMP=str(config_dir),
        RANDFILE=str(config_dir / "openssl.rand"))
    with (config_dir / "openssl.log").open("wb") as output:
        completed = subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
             "-days", "1", "-config", str(configuration),
             "-keyout", str(key), "-out", str(certificate)],
            cwd=config_dir, env=environment, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT, timeout=15, check=False)
    assert completed.returncode == 0, f"临时证书生成失败：{config_dir / 'openssl.log'}"
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certificate, key)

    def authenticated_context():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(certificate))
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert context.cert_store_stats()["x509_ca"] == 1
        return context

    monkeypatch.setattr(probe.ssl, "create_default_context", authenticated_context)
    return server


async def eventually(predicate):
    deadline = asyncio.get_running_loop().time() + WAIT
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "回环连接未在期限内自然回收"
        await asyncio.sleep(0.005)


class TLSPeer:
    """奇数连接可不响应 TLS，以稳定构造超时对照，不模拟网络阻断。"""

    def __init__(self, context, *, direct_succeeds=False, hold_fragment=False):
        self.context = context
        self.direct_succeeds, self.hold_fragment = direct_succeeds, hold_fragment
        self.tasks, self.writers, self.names = [], set(), []
        self.held, self.release = asyncio.Event(), asyncio.Event()
        self.application_bytes = 0
        self.context.set_servername_callback(
            lambda ssl_object, name, initial_context: self.names.append(name))

    def accepted(self, sock):
        number = len(self.tasks) + 1
        task = asyncio.create_task(self.serve(sock, number))
        self.tasks.append(task)
        task.add_done_callback(lambda _: sock.close())

    async def serve(self, sock, number):
        writer = None
        try:
            if number % 2 and not self.direct_succeeds:
                reader, writer = await accepted_streams(sock)
                self.writers.add(writer)
                while await reader.read(65536):
                    pass                       # 仅收取 TLS 握手字节，不发送任何回复
            else:
                if self.hold_fragment:
                    self.held.set()
                    await self.release.wait()
                reader, writer = await accepted_streams(
                    sock, ssl=self.context, ssl_handshake_timeout=10)
                self.writers.add(writer)
                while data := await reader.read(65536):
                    self.application_bytes += len(data)
        except OSError:
            pass
        finally:
            if writer is not None:
                try:
                    probe._abort(writer)
                    with suppress(OSError):
                        async with asyncio.timeout(WAIT):
                            await writer.wait_closed()
                finally:
                    self.writers.discard(writer)

    @property
    def idle(self):
        return not self.writers and all(task.done() for task in self.tasks)

    async def __aenter__(self):
        self._listener = socket_listener(self.accepted)
        self.port = await self._listener.__aenter__()
        return self

    async def __aexit__(self, *args):
        self.release.set()
        await self._listener.__aexit__(*args)
        for writer in tuple(self.writers):
            probe._abort(writer)
        for task in self.tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.wait_for(
            asyncio.gather(*self.tasks, return_exceptions=True), WAIT)
        assert all(result is None or isinstance(result, asyncio.CancelledError)
                   for result in results), results
        assert self.idle


def guarded_loopback(monkeypatch, target_port):
    connector = LocalConnector({target_port})
    servers = []
    real_listen = asyncio.start_server

    async def listen(callback, host, port, **kwargs):
        assert (host, port) == (LOOPBACK, 0)
        server = await real_listen(callback, host, port, **kwargs)
        connector.ports.add(server.sockets[0].getsockname()[1])
        servers.append(server)
        return server

    monkeypatch.setattr(asyncio, "open_connection", connector)
    monkeypatch.setattr(asyncio, "start_server", listen)
    return connector, servers


async def assert_reclaimed(peer, connector, servers):
    await eventually(lambda: peer.idle and not any(
        task.get_name() == "kiri-learning-probe-relay" for task in asyncio.all_tasks()))
    assert all(not server.is_serving() and not server.sockets for server in servers)
    assert all(record.writer.is_closing() for record in connector.connections)
    assert peer.application_bytes == 0


@pytest.mark.timeout(20)
def test_real_two_rounds_authenticate_fragmented_tls_without_application_data(
        trusted_tls, run_loop, monkeypatch):
    async def check():
        async with TLSPeer(trusted_tls) as peer:
            connector, servers = guarded_loopback(monkeypatch, peer.port)
            result = await probe.verify_fragmentation(HOST, peer.port, LOOPBACK, timeout=1)
            assert result.accepted, result.detail
            assert peer.names == [HOST, HOST]
            assert len(peer.tasks) == 4 and len(servers) == 2
            assert sum(port == peer.port for host, port in connector.calls) == 4
            assert all(host == LOOPBACK for host, port in connector.calls)
            await assert_reclaimed(peer, connector, servers)

    run_loop(check())


@pytest.mark.timeout(20)
def test_real_successful_direct_tls_rejects_learning_without_opening_relay(
        trusted_tls, run_loop, monkeypatch):
    async def check():
        async with TLSPeer(trusted_tls, direct_succeeds=True) as peer:
            connector, servers = guarded_loopback(monkeypatch, peer.port)
            result = await probe.verify_fragmentation(HOST, peer.port, LOOPBACK, timeout=1)
            assert not result.accepted
            assert "直连 TLS 已认证成功" in result.detail
            assert connector.calls == [(LOOPBACK, peer.port)]
            assert not servers and peer.names == [HOST]
            await assert_reclaimed(peer, connector, servers)

    run_loop(check())


@pytest.mark.timeout(20)
def test_real_fragmented_tls_still_requires_exact_certificate_hostname(
        trusted_tls, run_loop, monkeypatch):
    async def check():
        async with TLSPeer(trusted_tls) as peer:
            connector, servers = guarded_loopback(monkeypatch, peer.port)
            result = await probe.verify_fragmentation(
                OTHER_HOST, peer.port, LOOPBACK, timeout=1)
            assert not result.accepted
            assert "分块 TLS 未完成认证" in result.detail and "证书" in result.detail
            assert len(peer.tasks) == 2 and len(servers) == 1
            assert peer.names == [OTHER_HOST]
            await assert_reclaimed(peer, connector, servers)

    run_loop(check())


@pytest.mark.timeout(20)
def test_real_fragmented_handshake_cancellation_releases_listener_and_connections(
        trusted_tls, run_loop, monkeypatch):
    async def check():
        async with TLSPeer(trusted_tls, hold_fragment=True) as peer:
            connector, servers = guarded_loopback(monkeypatch, peer.port)
            task = asyncio.create_task(
                probe.verify_fragmentation(HOST, peer.port, LOOPBACK, timeout=1))
            try:
                await asyncio.wait_for(peer.held.wait(), WAIT)
                await eventually(lambda: any(record.writes for record in connector.connections))
                assert not task.done()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
                peer.release.set()             # 只恢复读取，让对端实际关闭可被观察
                await assert_reclaimed(peer, connector, servers)
                assert len(servers) == 1
            finally:
                peer.release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    run_loop(check())
