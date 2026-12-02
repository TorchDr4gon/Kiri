"""每组一个 SOCKS5 监听的回归；所有实际 socket 仅使用 127.0.0.1。"""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import kiri_core as core
from kiri_config import Config, RouteConfig, ServiceConfig, parse_config
from kiri_learning import LearningEngine
from .helpers import build_client_hello
from .network import echo_server, exchange, free_port
from .socks import (
    LocalConnector, client, eventually, negotiate, read_exact, read_reply, request,
    tunnel, upstream,
)


HOST = "shared.test"


def port_except(*excluded):
    port = free_port()
    while port in excluded:
        port = free_port()
    return port


def route(host, port, **values):
    return RouteConfig(**{
        "name": f"{host.lower().removesuffix('.')}:{port}", "match_host": host,
        "target_host": "127.0.0.1", "target_port": port,
        "mode": "raw", "gap_ms": 0, **values,
    })


def group(port, *services, learn=False):
    return {
        "listen_port": port, "learn": learn,
        "services": [{key: value for key, value in asdict(service).items()
                      if key != "name"} for service in services],
    }


def configuration(groups, *, enabled=None):
    return parse_config({
        "enable": list(groups) if enabled is None else enabled,
        "groups": groups,
    })


def compiled(config, name):
    return next(service for service in config.services if service.name == name)


@asynccontextmanager
async def managed(config):
    manager = core.RelayManager()
    try:
        await manager.apply(config)
        yield manager
    finally:
        await asyncio.wait_for(manager.shutdown(), 3)
    assert not manager.tasks and not manager.servers


@asynccontextmanager
async def tagged_upstream(tag):
    async def echo(reader, writer):
        writer.write(tag)
        await writer.drain()
        while data := await reader.read(65535):
            writer.write(data)
            await writer.drain()

    async with upstream(echo) as port:
        yield port


async def assert_released(port):
    def close_client(reader, writer):
        writer.close()

    server = await asyncio.start_server(
        close_client, "127.0.0.1", port, reuse_address=True)
    server.close()
    await server.wait_closed()


def test_enabled_empty_group_listens_and_learns_in_its_own_namespace(
        run_loop, monkeypatch):
    async def check():
        hello = build_client_hello(HOST)

        async def close_after_tls(reader, writer):
            assert await read_exact(reader, len(hello)) == hello

        verifier = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
        monkeypatch.setattr(
            core, "LearningEngine", lambda **kwargs: LearningEngine(verify=verifier, **kwargs))
        async with upstream(close_after_tls) as target:
            first_port = port_except(target)
            second_port = port_except(target, first_port)
            config = configuration({
                "uu": group(first_port, learn=True),
                "other": group(second_port, learn=True),
            })
            connector = LocalConnector({target}, routes=(HOST,))
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager:
                assert set(manager.servers) == {first_port, second_port}
                assert compiled(config, "uu").routes == ()
                for _ in range(3):
                    async with tunnel(compiled(config, "uu"), HOST, target) as (
                            reader, writer, reply):
                        assert reply.host == "127.0.0.1"
                        writer.write(hello)
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(), 1) == b""
                    await eventually(lambda: not manager.tasks)
                await eventually(lambda: bool(manager.learned_routes("uu")))
                verifier.assert_awaited_once_with(HOST, target, "127.0.0.1")
                assert manager.learned_routes("uu")[0].name == f"{HOST}:{target}"
                assert manager.learning_snapshot("other") == ()
                assert manager.learned_routes("other") == ()
                assert config == manager.config
                assert all(not descriptor.services for descriptor in config.groups)
                assert [record.writes for record in connector.connections] == [[hello]] * 3
                stats = manager.snapshot()["uu"]
                assert stats.running and stats.accepted == 3
                assert stats.bytes_up == 3 * len(hello) and stats.bytes_down == 0
                async with client(second_port) as (reader, writer):
                    await negotiate(reader, writer)

    run_loop(check())


def test_one_group_port_routes_exact_host_and_port_to_multiple_real_upstreams(
        run_loop, monkeypatch):
    async def check():
        async with tagged_upstream(b"A") as first, tagged_upstream(b"B") as second:
            listen = port_except(first, second)
            definitions = {"uu": group(
                listen, route(f"{HOST.upper()}.", first), route(HOST, second))}
            definitions["uu"]["services"][0]["name"] = "legacy-display-name"
            config = configuration(definitions)
            assert {rule.name for rule in compiled(config, "uu").routes} == {
                f"{HOST}:{first}", f"{HOST}:{second}"}
            connector = LocalConnector({first, second})
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager, AsyncExitStack() as clients:
                for port, tag in ((first, b"A"), (second, b"B")):
                    reader, writer, reply = await clients.enter_async_context(
                        tunnel(compiled(config, "uu"), HOST, port))
                    assert reply.host == "127.0.0.1"
                    assert await read_exact(reader, 1) == tag
                    await exchange(reader, writer)
                assert set(manager.servers) == {listen}
                assert set(manager.runtimes) == {"uu"}
                assert manager.snapshot()["uu"].active == 2
                assert {item.route for item in manager.connections_snapshot()} == {
                    f"{HOST}:{first}", f"{HOST}:{second}"}
                assert {item.service for item in manager.connections_snapshot()} == {"uu"}
                assert connector.calls == [("127.0.0.1", first), ("127.0.0.1", second)]

    run_loop(check())


def test_group_routing_and_learning_edits_preserve_runtime_stats_and_existing_connections(
        run_loop, monkeypatch):
    async def check():
        async with echo_server() as target:
            uu_port = port_except(target)
            other_port = port_except(target, uu_port)
            one = route("one.test", target, target_host="one-upstream.test")
            two = route("two.test", target, target_host="two-upstream.test")
            other = route("outside.test", target)
            definitions = {
                "uu": group(uu_port, one, two),
                "other": group(other_port, other),
            }
            config = configuration(definitions)
            connector = LocalConnector(
                {target}, routes=("one-upstream.test", "two-upstream.test",
                                  "updated-upstream.test", "one.test"))
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager, AsyncExitStack() as clients:
                channels = []
                for name, host in (("uu", "one.test"), ("uu", "two.test"),
                                   ("other", "outside.test")):
                    reader, writer, _ = await clients.enter_async_context(
                        tunnel(compiled(config, name), host, target))
                    await exchange(reader, writer)
                    channels.append((reader, writer))
                runtime, stats = manager.runtimes["uu"], manager.stats["uu"]
                other_runtime = manager.runtimes["other"]
                listeners = dict(manager.servers)
                original_tasks = set(manager.tasks)
                stats.last_error = "existing diagnostic"
                revisions = (
                    (group(uu_port, replace(one, target_host="updated-upstream.test"), two),
                     "updated-upstream.test"),
                    (group(uu_port, replace(one, enabled=False), two), "one.test"),
                    (group(uu_port, learn=True), "one.test"),
                    (group(uu_port, one, two), "one-upstream.test"),
                )
                for revision, expected_host in revisions:
                    definitions["uu"] = revision
                    desired = configuration(definitions)
                    await manager.apply(desired)
                    assert manager.runtimes["uu"] is runtime
                    assert runtime.stats is stats and stats.last_error == "existing diagnostic"
                    assert runtime.config == compiled(desired, "uu")
                    assert original_tasks <= manager.tasks
                    assert all(not task.done() for task in original_tasks)
                    assert manager.runtimes["other"] is other_runtime
                    assert all(manager.servers[port] is listener
                               for port, listener in listeners.items())
                    for reader, writer in channels:
                        await exchange(reader, writer, payload=b"still-alive",
                                       expected=b"still-alive")
                    async with tunnel(compiled(desired, "uu"), "one.test", target) as (
                            reader, writer, _):
                        await exchange(reader, writer)
                        assert connector.calls[-1] == (expected_host, target)
                assert stats.accepted == 6
                assert stats.bytes_up > 0 and stats.bytes_down > 0
                assert manager.snapshot()["other"].accepted == 1

    run_loop(check())


def test_same_exact_route_in_different_groups_is_independent(run_loop, monkeypatch):
    async def check():
        hello = build_client_hello(HOST)
        async with echo_server() as target:
            first_port = port_except(target)
            second_port = port_except(target, first_port)
            first_rule = route(HOST, target, mode="tls")
            second_rule = replace(first_rule, mode="raw")
            definitions = {
                "first": group(first_port, first_rule),
                "second": group(second_port, second_rule),
            }
            config = configuration(definitions)
            connector = LocalConnector({target}, routes=(HOST,))
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager, AsyncExitStack() as clients:
                for name in ("first", "second"):
                    reader, writer, _ = await clients.enter_async_context(
                        tunnel(compiled(config, name), HOST, target))
                    await exchange(reader, writer, payload=hello, expected=hello)
                assert [len(record.writes) for record in connector.connections] == [4, 3]
                assert manager.snapshot()["first"].accepted == 1
                assert manager.snapshot()["second"].accepted == 1
                definitions["first"] = group(first_port, replace(first_rule, enabled=False))
                await manager.apply(configuration(definitions))
                for name, expected in (("first", HOST), ("second", "127.0.0.1")):
                    async with tunnel(compiled(manager.config, name), HOST, target) as (
                            reader, writer, _):
                        await exchange(reader, writer, payload=hello, expected=hello)
                        assert connector.calls[-1] == (expected, target)
                await eventually(lambda: manager.snapshot()["first"].active == 1
                                 and manager.snapshot()["second"].active == 1)

    run_loop(check())


@pytest.mark.parametrize("change", ["disabled", "port"])
def test_disabling_or_moving_group_closes_only_its_connections(
        run_loop, monkeypatch, change):
    async def check():
        async with echo_server() as target:
            first_port = port_except(target)
            second_port = port_except(target, first_port)
            new_port = port_except(target, first_port, second_port)
            rule = route("one.test", target)
            definitions = {
                "uu": group(first_port, rule), "other": group(second_port, rule),
            }
            config = configuration(definitions)
            connector = LocalConnector({target})
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager, AsyncExitStack() as clients:
                channels = {}
                for name in definitions:
                    reader, writer, _ = await clients.enter_async_context(
                        tunnel(compiled(config, name), "one.test", target))
                    await exchange(reader, writer)
                    channels[name] = (reader, writer)
                other_runtime = manager.runtimes["other"]
                other_listener = manager.servers[second_port]
                old_runtime = manager.runtimes["uu"]
                if change == "port":
                    definitions["uu"] = group(new_port, rule)
                desired = configuration(
                    definitions, enabled=["other"] if change == "disabled" else None)
                await manager.apply(desired)
                assert await asyncio.wait_for(channels["uu"][0].read(), 1) == b""
                assert manager.runtimes["other"] is other_runtime
                assert manager.servers[second_port] is other_listener
                await exchange(*channels["other"])
                assert first_port not in manager.servers
                assert not old_runtime.tasks
                await assert_released(first_port)
                if change == "disabled":
                    assert "uu" not in manager.runtimes
                else:
                    assert manager.runtimes["uu"] is not old_runtime
                    async with tunnel(compiled(desired, "uu"), "one.test", target) as (
                            reader, writer, _):
                        await exchange(reader, writer)

    run_loop(check())


@pytest.mark.parametrize("failure", ["bind", "save"])
def test_failed_group_apply_preserves_old_routes_connections_and_learning_session(
        run_loop, monkeypatch, failure):
    async def check():
        async with echo_server() as target, AsyncExitStack() as resources:
            first_port = port_except(target)
            other_port = port_except(target, first_port)
            prepared_port = port_except(target, first_port, other_port)
            last_port = port_except(target, first_port, other_port, prepared_port)
            rule = route("one.test", target)
            definitions = {
                "uu": group(first_port, rule, learn=True),
                "other": group(other_port, rule),
            }
            config = configuration(definitions)
            connector = LocalConnector({target})
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager, AsyncExitStack() as clients:
                channels = {}
                for name in definitions:
                    reader, writer, _ = await clients.enter_async_context(
                        tunnel(compiled(config, name), "one.test", target))
                    await exchange(reader, writer)
                    channels[name] = (reader, writer)
                runtimes, listeners = dict(manager.runtimes), dict(manager.servers)
                tasks = set(manager.tasks)
                learning_session = manager._learning.session("uu")
                desired = configuration({
                    **definitions,
                    "uu": group(first_port, replace(rule, enabled=False), learn=True),
                    "prepared": group(prepared_port),
                    "last": group(last_port),
                }, enabled=["uu", "prepared", "last"])
                save = Mock(side_effect=OSError(errno.ENOSPC, "synthetic save failure"))
                store = SimpleNamespace(validate=lambda: desired, save=save)
                if failure == "bind":
                    def close_client(reader, writer):
                        writer.close()

                    blocker = await asyncio.start_server(close_client, "127.0.0.1", last_port)
                    await resources.enter_async_context(blocker)
                else:
                    monkeypatch.setattr(
                        asyncio, "to_thread", AsyncMock(side_effect=lambda fn: fn()))
                with pytest.raises(OSError) as caught:
                    await manager.apply(desired, store)
                assert caught.value.errno == (
                    errno.EADDRINUSE if failure == "bind" else errno.ENOSPC)
                assert manager.config is config
                assert all(manager.runtimes[name] is runtime
                           for name, runtime in runtimes.items())
                assert manager.runtimes["uu"].config == compiled(config, "uu")
                assert all(manager.servers[port] is listener
                           for port, listener in listeners.items())
                assert tasks <= manager.tasks
                assert manager._learning.session("uu") is learning_session
                assert manager.learned_routes("uu") == ()
                for reader, writer in channels.values():
                    await exchange(reader, writer)
                await assert_released(prepared_port)
                if failure == "save":
                    save.assert_called_once_with()
                    await assert_released(last_port)
                else:
                    save.assert_not_called()

    run_loop(check())


def test_group_port_conflict_is_rejected_without_affecting_running_groups(
        run_loop, monkeypatch):
    async def check():
        async with echo_server() as target:
            first_port = port_except(target)
            other_port = port_except(target, first_port)
            rule = route("one.test", target)
            config = configuration({
                "uu": group(first_port, rule), "other": group(other_port, rule),
            })
            connector = LocalConnector({target})
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager, AsyncExitStack() as clients:
                channels = []
                for name in ("uu", "other"):
                    reader, writer, _ = await clients.enter_async_context(
                        tunnel(compiled(config, name), "one.test", target))
                    await exchange(reader, writer)
                    channels.append((reader, writer))
                with pytest.raises(ValueError, match="冲突"):
                    configuration({
                        "uu": group(first_port, rule), "other": group(first_port, rule),
                    })
                assert manager.config is config
                assert set(manager.servers) == {first_port, other_port}
                for reader, writer in channels:
                    await exchange(reader, writer)

    run_loop(check())


def test_legacy_service_forwarding_edit_still_closes_existing_connection(
        run_loop, monkeypatch):
    async def check():
        async with echo_server() as target:
            listen = port_except(target)
            original = ServiceConfig(
                "legacy", listen, protocol="socks5",
                routes=(RouteConfig("legacy-route", "one.test", "127.0.0.1",
                                    target, mode="raw", gap_ms=0),))
            connector = LocalConnector({target})
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(Config((original,))) as manager:
                async with tunnel(original, "one.test", target) as (reader, writer, _):
                    await exchange(reader, writer)
                    assert manager.connections_snapshot()[0].route == "legacy-route"
                    runtime = manager.runtimes["legacy"]
                    listener = manager.servers[listen]
                    changed = replace(
                        original, routes=(replace(original.routes[0], enabled=False),))
                    await manager.apply(Config((changed,)))
                    assert await asyncio.wait_for(reader.read(), 1) == b""
                    assert manager.runtimes["legacy"] is not runtime
                    assert manager.servers[listen] is listener
                    assert not runtime.tasks

    run_loop(check())


def delay_serve(manager, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    original = manager._serve

    def queued(*args):
        pending = original(*args)

        async def run():
            try:
                entered.set()
                await release.wait()
                await pending
            finally:
                pending.close()

        return run()

    monkeypatch.setattr(manager, "_serve", queued)
    return entered, release


def test_accepted_connection_keeps_old_routes_before_processing_starts(
        run_loop, monkeypatch):
    async def check():
        hello = build_client_hello(HOST)
        async with echo_server() as target:
            listen = port_except(target)
            old_rule = route(HOST, target,
                             target_host="old.test", mode="tls")
            config = configuration({"uu": group(listen, old_rule)})
            connector = LocalConnector({target}, routes=("old.test", "new.test"))
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager:
                entered, release = delay_serve(manager, monkeypatch)
                try:
                    async with client(listen) as (reader, writer):
                        await asyncio.wait_for(entered.wait(), 1)
                        runtime = manager.runtimes["uu"]
                        new_rule = replace(old_rule, target_host="new.test", mode="raw")
                        changed = configuration({"uu": group(listen, new_rule)})
                        await manager.apply(changed)
                        assert manager.runtimes["uu"] is runtime
                        assert runtime.config == compiled(changed, "uu")
                        release.set()
                        await negotiate(reader, writer)
                        writer.write(request(HOST, target))
                        await writer.drain()
                        assert (await read_reply(reader)).code == 0
                        await exchange(reader, writer, payload=hello, expected=hello)
                        assert connector.calls == [("old.test", target)]
                        assert len(connector.connections[0].writes) == 4
                        async with tunnel(compiled(changed, "uu"), HOST, target) as (
                                new_reader, new_writer, _):
                            await exchange(new_reader, new_writer, payload=hello, expected=hello)
                            assert connector.calls[-1] == ("new.test", target)
                            assert len(connector.connections[-1].writes) == 3
                        await exchange(reader, writer)
                finally:
                    release.set()

    run_loop(check())


def test_delayed_connection_cannot_join_learning_session_after_off_on(
        run_loop, monkeypatch):
    async def check():
        hello = build_client_hello(HOST)

        async def close_after_tls(reader, writer):
            assert await read_exact(reader, len(hello)) == hello

        verifier = AsyncMock(return_value=SimpleNamespace(accepted=True, detail="verified"))
        monkeypatch.setattr(
            core, "LearningEngine", lambda **kwargs: LearningEngine(verify=verifier, **kwargs))
        async with upstream(close_after_tls) as target:
            listen = port_except(target)
            config = configuration({"uu": group(listen, learn=True)})
            connector = LocalConnector({target}, routes=(HOST,))
            monkeypatch.setattr(asyncio, "open_connection", connector)
            async with managed(config) as manager:
                entered, release = delay_serve(manager, monkeypatch)
                try:
                    async with client(listen) as (reader, writer):
                        await asyncio.wait_for(entered.wait(), 1)
                        old_session = manager._learning.session("uu")
                        await manager.apply(configuration({"uu": group(listen, learn=False)}))
                        await manager.apply(config)
                        assert manager._learning.session("uu") is not old_session
                        release.set()
                        await negotiate(reader, writer)
                        writer.write(request(HOST, target))
                        await writer.drain()
                        assert (await read_reply(reader)).code == 0
                        writer.write(hello)
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(), 1) == b""
                    await eventually(lambda: not manager.tasks)
                    assert manager.learning_snapshot("uu") == ()
                    async with tunnel(compiled(config, "uu"), HOST, target) as (
                            reader, writer, _):
                        writer.write(hello)
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(), 1) == b""
                    await eventually(lambda: not manager.tasks)
                    candidate, = manager.learning_snapshot("uu")
                    assert candidate.failures == 1
                    assert manager.learned_routes("uu") == ()
                    verifier.assert_not_awaited()
                finally:
                    release.set()

    run_loop(check())
