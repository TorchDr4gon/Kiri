"""真实回环 TLS 诊断；证书、openssl 配置及输出全部留在 config_dir。"""

import asyncio
import os
import shutil
import ssl
import subprocess
from contextlib import suppress

import pytest

import kiri_diagnostics as diagnostics
from kiri_config import RouteConfig, ServiceConfig
from .network import accepted_streams, free_port, running, socket_listener
from .socks import LOOPBACK, LocalConnector


HOST = "diagnostics.kiri.test"
OTHER_HOST = "different.kiri.test"
WAIT = 3


@pytest.fixture
def tls_contexts(config_dir, monkeypatch):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("未安装用于生成本机 TLS 测试证书的 openssl")
    configuration = config_dir / "openssl.cnf"
    certificate = config_dir / "certificate.pem"
    private_key = config_dir / "private-key.pem"
    configuration.write_text(
        "[req]\nprompt = no\ndistinguished_name = subject\n"
        "x509_extensions = extensions\n"
        f"[subject]\nCN = {HOST}\n"
        "[extensions]\nbasicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment,keyCertSign\n"
        "extendedKeyUsage = serverAuth\n"
        f"subjectAltName = DNS:{HOST}\n",
        encoding="ascii")
    environment = os.environ.copy()
    environment.update(
        OPENSSL_CONF=str(configuration),
        OPENSSL_CONF_INCLUDE=str(config_dir),
        TMPDIR=str(config_dir), TMP=str(config_dir), TEMP=str(config_dir),
        RANDFILE=str(config_dir / "openssl.rand"))
    with (config_dir / "openssl.log").open("wb") as output:
        generated = subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-sha256", "-days", "1", "-config", str(configuration),
             "-keyout", str(private_key), "-out", str(certificate)],
            cwd=config_dir, env=environment, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT, timeout=15, check=False)
    assert generated.returncode == 0, (
        f"生成临时 TLS 证书失败，详见 {config_dir / 'openssl.log'}")
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certificate, private_key)
    clients = []

    def authenticated_context():
        # 新建 context 不加载系统 CA；只信任本例的证书，仍认证请求主机名。
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(certificate))
        assert context.check_hostname
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.cert_store_stats()["x509_ca"] == 1
        clients.append(context)
        return context

    monkeypatch.setattr(diagnostics.ssl, "create_default_context", authenticated_context)
    return server, clients


async def close_writer(writer):
    transport = writer.transport
    with suppress(OSError):
        writer.close()
    transport.abort()
    with suppress(OSError):
        async with asyncio.timeout(WAIT):
            await writer.wait_closed()


async def eventually(predicate, message):
    deadline = asyncio.get_running_loop().time() + WAIT
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, message
        await asyncio.sleep(0.005)


class TLSOrigin:
    """真实服务端 TLS；可在指定连接安装 TLS 协议前暂停。"""

    def __init__(self, context, *, hold_connection=None):
        self.context = context
        self.hold_connection = hold_connection
        self.names = []
        self.tasks = []
        self.writers = set()
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.application_bytes = 0
        self.port = None
        self.context.set_servername_callback(self.observe_sni)

    def observe_sni(self, ssl_object, name, initial_context):
        self.names.append(name)

    def accepted(self, sock):
        number = len(self.tasks) + 1
        task = asyncio.create_task(self.serve(sock, number))
        self.tasks.append(task)
        task.add_done_callback(lambda _: sock.close())

    async def serve(self, sock, number):
        writer = None
        try:
            if number == self.hold_connection:
                self.blocked.set()
                await self.release.wait()
            reader, writer = await accepted_streams(
                sock, ssl=self.context, ssl_handshake_timeout=10)
            self.writers.add(writer)
            while data := await reader.read(65536):
                self.application_bytes += len(data)
        except OSError:
            # TCP 探测不发送 ClientHello；认证失败及取消也会提前关闭流。
            pass
        finally:
            if writer is not None:
                try:
                    await close_writer(writer)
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
            writer.transport.abort()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.wait_for(
            asyncio.gather(*self.tasks, return_exceptions=True), WAIT)
        assert all(result is None or isinstance(result, asyncio.CancelledError)
                   for result in results), results
        assert self.idle


def relay_service(protocol, local_port, target_port, host):
    if protocol == "socks5":
        return ServiceConfig(
            "diagnostic-tls", local_port, protocol="socks5",
            routes=(RouteConfig(
                "certificate", host, LOOPBACK, target_port, mode="tls", gap_ms=0),))
    return ServiceConfig(
        "diagnostic-tls", local_port, host, target_port, mode="tls", gap_ms=0)


def local_connector(monkeypatch, protocol, host, target_port, local_port):
    # tcp 的逻辑域名映射到回环以保留 SNI；任何其他地址/端口在 DNS 前失败。
    connector = LocalConnector(
        {target_port, local_port}, routes=(host,) if protocol == "tcp" else ())
    monkeypatch.setattr(asyncio, "open_connection", connector)
    return connector


@pytest.mark.timeout(20)
@pytest.mark.parametrize("protocol", ["socks5", "tcp"])
@pytest.mark.parametrize("host", [HOST, OTHER_HOST], ids=["trusted-name", "wrong-name"])
def test_real_tls_direct_sni_control_and_relay_authentication(
        config_dir, tls_contexts, run_loop, monkeypatch, protocol, host):
    async def check():
        server_context, client_contexts = tls_contexts
        async with TLSOrigin(server_context) as origin:
            local_port = free_port()
            config = relay_service(protocol, local_port, origin.port, host)
            connector = local_connector(
                monkeypatch, protocol, host, origin.port, local_port)
            async with running(config) as manager:
                report = await diagnostics.diagnose(config, timeout=WAIT)
                expected = "成功" if host == HOST else "证书错误"
                assert [result.status for result in report.results] == [
                    "成功", expected, "成功", expected,
                ], (
                    f"{report}\n连接：{manager.connections_snapshot()!r}\n"
                    f"请求：{connector.calls!r}\nSNI：{origin.names!r}\n"
                    + "\n".join(str(event) for event in manager.logs))
                assert report.ok is (host == HOST)
                assert report.host == host
                assert report.route == ("certificate" if protocol == "socks5" else "")
                assert "仅握手" in report.results[2].detail
                assert "不做证书或主机名认证" in report.results[2].detail
                await eventually(
                    lambda: not manager.tasks and origin.idle,
                    "诊断完成后 TLS 上游或中继连接未自然回收")
                assert origin.names == [host, None, host]
                assert len(origin.tasks) == 4
                assert origin.application_bytes == 0
                destination = LOOPBACK if protocol == "socks5" else host
                assert connector.calls == [
                    (destination, origin.port), (destination, origin.port),
                    (destination, origin.port), (LOOPBACK, local_port),
                    (destination, origin.port),
                ]
                snapshot = manager.snapshot()[config.name]
                assert snapshot.accepted == 1
                assert snapshot.active == 0
                assert snapshot.bytes_up > 0
                assert snapshot.bytes_down > 0
                assert all(record.writer.is_closing() for record in connector.connections)
        assert len(client_contexts) == 1
        assert client_contexts[0].check_hostname
        assert client_contexts[0].verify_mode == ssl.CERT_REQUIRED

    run_loop(check())


@pytest.mark.timeout(20)
@pytest.mark.parametrize("protocol", ["socks5", "tcp"])
def test_cancel_real_proxy_tls_handshake_reclaims_both_ends(
        config_dir, tls_contexts, run_loop, monkeypatch, protocol):
    async def check():
        server_context, _ = tls_contexts
        async with TLSOrigin(server_context, hold_connection=4) as origin:
            local_port = free_port()
            config = relay_service(protocol, local_port, origin.port, HOST)
            connector = local_connector(
                monkeypatch, protocol, HOST, origin.port, local_port)
            async with running(config) as manager:
                task = asyncio.create_task(diagnostics.diagnose(config, timeout=10))
                try:
                    await asyncio.wait_for(origin.blocked.wait(), WAIT)
                    await eventually(
                        lambda: manager.snapshot()[config.name].bytes_up > 0,
                        "代理入口未将真实 TLS ClientHello 写给上游")
                    assert not task.done()
                    assert manager.snapshot()[config.name].active == 1
                    assert origin.names == [HOST, None]
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 0.5)
                    # 只恢复上游读取，不主动关连接；泄漏不能靠 teardown 掩盖。
                    origin.release.set()
                    await eventually(
                        lambda: not manager.tasks and origin.idle,
                        "取消诊断后 TLS 上游或中继连接仍然存活")
                    assert manager.snapshot()[config.name].active == 0
                    assert origin.application_bytes == 0
                    assert all(record.writer.is_closing()
                               for record in connector.connections)
                finally:
                    origin.release.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    run_loop(check())
