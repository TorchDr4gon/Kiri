"""保留无关路由编辑前的业务证据；重启学习时隔离旧连接。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

import kiri_core as core
from kiri_config import Config, GroupConfig, RouteConfig
from .test_kiri_learning_runtime import (
    HOST, MemoryServer, accept, connection, eventually, running_manager,
)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(
        side_effect=AssertionError("会话测试禁止真实网络")))
    monkeypatch.setattr(asyncio, "start_server", AsyncMock(
        side_effect=lambda *args, **kwargs: MemoryServer()))


@pytest.mark.parametrize("change", [
    "restart-learning", "equivalent-config", "unrelated-route", "reserved-route",
])
def test_live_group_connections_follow_exact_reservation_and_session_changes(
        run_loop, monkeypatch, change):
    async def check():
        def config_for(service, *, verbose=False):
            return Config(
                (service,), verbose=verbose,
                groups=(GroupConfig(
                    service.name, service.listen_port, service.routes, service.learn),))

        async with running_manager(monkeypatch, group=True) as (
                manager, service, connector, verify):
            connections = [await accept(manager, connector) for _ in range(3)]
            runtime, server = manager.runtimes["socks"], manager.servers[8443]
            if change == "restart-learning":
                await manager.apply(config_for(replace(service, learn=False)))
                await manager.apply(config_for(service))
            elif change.endswith("-route"):
                manual = RouteConfig(
                    "reserved", HOST if change == "reserved-route" else "unrelated.test",
                    "127.0.0.1", 443, enabled=False)
                await manager.apply(config_for(replace(service, routes=(manual,))))
            else:
                await manager.apply(config_for(replace(service), verbose=True))
            assert manager.runtimes["socks"] is runtime
            assert manager.servers[8443] is server
            assert all(not conn.task.done() for conn in connections)
            for conn in connections:
                conn.remote.set_exception(ConnectionResetError("old upstream reset"))
                await asyncio.wait_for(conn.task, 1)
            if change in ("restart-learning", "reserved-route"):
                await asyncio.sleep(0)
                verify.assert_not_awaited()
                assert not manager.learning_snapshot("socks")
            else:
                await eventually(lambda: bool(manager.learned_routes("socks")))
                verify.assert_awaited_once()

    run_loop(check())


def test_cancellation_during_error_cleanup_is_not_reported_as_a_training_failure(
        run_loop, monkeypatch):
    async def check():
        closing = asyncio.Event()

        async def wait_for_close(*writers):
            closing.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(core, "_close_writers", wait_for_close)
        async with connection(monkeypatch) as conn:
            await asyncio.wait_for(conn.remote_writer.written.wait(), 1)
            conn.remote.set_exception(TimeoutError("upstream timeout"))
            await asyncio.wait_for(closing.wait(), 1)
            conn.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await conn.task
            assert len(conn.events) == 1
            assert conn.events[0].outcome == "cancelled"
            assert conn.events[0].bytes_up > 0

    run_loop(check())
