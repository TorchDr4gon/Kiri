"""分组操作的真实中继回归；临时配置留在项目内，网络仅使用 127.0.0.1。"""

import asyncio
import errno
import tomllib
from contextlib import asynccontextmanager

import pytest

import kiri_config as config_module
import kiri_core as core
from .network import echo_server, exchange, free_port
from .helpers import make_store, values


def _store_with_services(folder, target, names, *, enabled=()):
    store = make_store(folder)
    ports = {}
    for name in names:
        port = free_port()
        while port in ports.values():
            port = free_port()
        ports[name] = port
        store.set_service(
            None, name, values(port, "127.0.0.1", target), name in enabled)
    return store, ports


@asynccontextmanager
async def _relay():
    manager = core.RelayManager()
    writers = []
    try:
        yield manager, writers
    finally:
        try:
            await core._close_writers(*writers)
        finally:
            await manager.shutdown()
        assert not manager.tasks
        assert not manager.servers


async def _connect(port, writers):
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection("127.0.0.1", port), 1)
    writers.append(writer)
    await exchange(reader, writer)
    return reader, writer


async def _assert_ports_released(*ports):
    """实际重新监听，验证失败事务没有遗留已绑定的预备端口。"""
    servers = []
    try:
        for port in ports:
            servers.append(await asyncio.start_server(
                lambda reader, writer: writer.close(), "127.0.0.1", port,
                reuse_address=False))
    finally:
        for server in servers:
            server.close()
        await asyncio.gather(*(server.wait_closed() for server in servers))


def _assert_saved(store):
    saved = tomllib.loads(store.path.read_text(encoding="utf-8"))
    assert saved["enable"] == store.enabled
    assert {name: tuple(members) for name, members
            in saved.get("groups", {}).items()} == dict(store.groups)
    assert not store.dirty


def test_group_and_individual_switches_preserve_unaffected_connections(
        config_dir, run_loop):
    async def check():
        async with echo_server() as target, _relay() as (manager, writers):
            store, ports = _store_with_services(
                config_dir, target, ("one", "two", "other"), enabled=("other",))
            store.set_group(None, "uu", ["one", "two"])
            store.set_group(None, "outside", ["other"])
            await manager.apply(store.validate(), store)
            other = await _connect(ports["other"], writers)
            other_listener = manager.servers[ports["other"]]
            original = store.path.read_bytes()
            original_config = manager.config

            store.set_group_enabled("uu", True)
            assert set(store.enabled) == {"one", "two", "other"}
            assert store.path.read_bytes() == original
            assert manager.config == original_config
            await _assert_ports_released(ports["one"], ports["two"])
            await exchange(*other)

            await manager.apply(store.validate(), store)
            _assert_saved(store)
            one = await _connect(ports["one"], writers)
            two = await _connect(ports["two"], writers)
            two_listener = manager.servers[ports["two"]]
            running_config = manager.config
            original = store.path.read_bytes()

            store.toggle_service("one")
            assert set(store.snapshot.enabled) & set(store.snapshot.groups["uu"]) == {"two"}
            assert store.path.read_bytes() == original
            assert manager.config == running_config
            await exchange(*one)
            await exchange(*two)
            await manager.apply(store.validate(), store)
            assert await asyncio.wait_for(one[0].read(), 1) == b""
            assert ports["one"] not in manager.servers
            assert manager.servers[ports["two"]] is two_listener
            assert manager.servers[ports["other"]] is other_listener
            await exchange(*two)
            await exchange(*other)

            # 部分启用的组再次切换应全部启用，已有的另一个成员保持原连接。
            store.toggle_group("uu")
            assert set(store.enabled) == {"one", "two", "other"}
            await exchange(*two)
            await manager.apply(store.validate(), store)
            assert manager.servers[ports["two"]] is two_listener
            one_again = await _connect(ports["one"], writers)
            await exchange(*two)

            original = store.path.read_bytes()
            store.toggle_group("uu")
            assert store.enabled == ["other"]
            assert store.path.read_bytes() == original
            await exchange(*one_again)
            await exchange(*two)
            await exchange(*other)
            await manager.apply(store.validate(), store)
            assert await asyncio.wait_for(one_again[0].read(), 1) == b""
            assert await asyncio.wait_for(two[0].read(), 1) == b""
            assert manager.servers == {ports["other"]: other_listener}
            await exchange(*other)
            _assert_saved(store)

    run_loop(check())


def test_group_metadata_apply_reuses_listeners_and_live_writers(config_dir, run_loop):
    async def check():
        async with echo_server() as target, _relay() as (manager, writers):
            store, ports = _store_with_services(
                config_dir, target, ("one", "two", "off"), enabled=("one", "two"))
            store.set_group(None, "uu", ["one", "two"])
            store.set_group(None, "fixed", ["two"])
            await manager.apply(store.validate(), store)
            original_config = manager.config
            listeners = dict(manager.servers)
            clients = {name: await _connect(ports[name], writers)
                       for name in ("one", "two")}
            changes = (
                ("members", lambda: store.set_group("uu", "uu", ["one", "off"]),
                 {"uu": ("one", "off"), "fixed": ("two",)}),
                ("rename", lambda: store.set_group("uu", "renamed", ["one", "off"]),
                 {"renamed": ("one", "off"), "fixed": ("two",)}),
                ("empty", lambda: store.set_group("renamed", "renamed", []),
                 {"renamed": (), "fixed": ("two",)}),
                ("toggle-empty", lambda: store.toggle_group("renamed"),
                 {"renamed": (), "fixed": ("two",)}),
                ("delete", lambda: store.delete_group("renamed"),
                 {"fixed": ("two",)}),
            )
            for label, edit, expected_groups in changes:
                original_file = store.path.read_bytes()
                edit()
                assert dict(store.groups) == expected_groups
                assert dict(store.snapshot.groups) == expected_groups
                assert store.validate() == original_config
                assert manager.config == original_config
                assert store.path.read_bytes() == original_file
                for name, client in clients.items():
                    payload = f"draft-{label}-{name}".encode()
                    await exchange(*client, expected=payload, payload=payload)

                await manager.apply(store.validate(), store)
                assert manager.config == original_config
                assert set(manager.servers) == set(listeners)
                for port, listener in listeners.items():
                    assert manager.servers[port] is listener
                for name, client in clients.items():
                    payload = f"saved-{label}-{name}".encode()
                    await exchange(*client, expected=payload, payload=payload)
                    assert manager.snapshot()[name].accepted == 1
                _assert_saved(store)
            assert ports["off"] not in manager.servers

    run_loop(check())


@pytest.mark.parametrize("failure", ["bind", "save"])
def test_group_enable_failure_rolls_back_every_listener_and_file(
        config_dir, run_loop, monkeypatch, failure):
    async def check():
        async with echo_server() as target, _relay() as (manager, writers):
            store, ports = _store_with_services(
                config_dir, target, ("old", "other", "first", "second"),
                enabled=("old", "other"))
            store.set_group(None, "batch", ["first", "second"])
            store.set_group(None, "retiring", ["old"])
            await manager.apply(store.validate(), store)
            old = await _connect(ports["old"], writers)
            other = await _connect(ports["other"], writers)
            original_file = store.path.read_bytes()
            original_config = manager.config
            listeners = dict(manager.servers)
            blocker = None
            blocked_port = None
            try:
                store.set_group_enabled("batch", True)
                # 同一事务还计划关闭旧服务；失败时其活连接也必须保留。
                store.set_group_enabled("retiring", False)
                desired = store.validate()
                assert {service.name for service in desired.services} == {
                    "other", "first", "second"}
                if failure == "bind":
                    new_services = [service for service in desired.services
                                    if service.name in store.groups["batch"]]
                    blocked_port = new_services[-1].listen_port
                    blocker = await asyncio.start_server(
                        lambda reader, writer: writer.close(), "127.0.0.1", blocked_port)
                    with pytest.raises(OSError) as error:
                        await manager.apply(desired, store)
                    assert error.value.errno == errno.EADDRINUSE
                else:
                    attempted_writes = []

                    def fail_replace(source, destination):
                        attempted_writes.append((source, destination))
                        raise OSError(errno.ENOSPC, "group test: disk full")

                    with monkeypatch.context() as patch:
                        patch.setattr(config_module.os, "replace", fail_replace)
                        with pytest.raises(OSError, match="group test: disk full"):
                            await manager.apply(desired, store)
                    assert attempted_writes

                assert store.path.read_bytes() == original_file
                assert set(config_dir.iterdir()) == {store.path}
                assert store.dirty
                assert store.validate() == desired
                assert manager.config == original_config
                assert set(manager.servers) == set(listeners)
                for port, listener in listeners.items():
                    assert manager.servers[port] is listener
                await exchange(*old)
                await exchange(*other)
                await _assert_ports_released(
                    *(ports[name] for name in ("first", "second")
                      if ports[name] != blocked_port))

                if blocker is not None:
                    blocker.close()
                    await blocker.wait_closed()
                    blocker = None
                await _assert_ports_released(ports["first"], ports["second"])

                # 解除失败条件后同一份草稿可重试，没有残留监听阻碍整组启动。
                await manager.apply(desired, store)
                assert manager.config == desired
                assert await asyncio.wait_for(old[0].read(), 1) == b""
                assert manager.servers[ports["other"]] is listeners[ports["other"]]
                await exchange(*other)
                for name in ("first", "second"):
                    await _connect(ports[name], writers)
                _assert_saved(store)
            finally:
                if blocker is not None:
                    blocker.close()
                    await blocker.wait_closed()

    run_loop(check())


def test_overlapping_group_switches_use_only_current_service_selection(
        config_dir, run_loop):
    async def check():
        async with echo_server() as target, _relay() as (manager, writers):
            store, ports = _store_with_services(
                config_dir, target, ("one", "shared", "three"))
            store.set_group(None, "uu", ["one", "shared"])
            store.set_group(None, "vv", ["shared", "three"])
            store.set_group_enabled("uu", True)
            store.set_group_enabled("vv", True)
            await manager.apply(store.validate(), store)
            clients = {name: await _connect(port, writers) for name, port in ports.items()}

            store.toggle_service("one")
            await exchange(*clients["one"])
            await manager.apply(store.validate(), store)
            assert await asyncio.wait_for(clients["one"][0].read(), 1) == b""
            await exchange(*clients["shared"])
            await exchange(*clients["three"])
            assert set(store.enabled) == {"shared", "three"}

            # vv 全启用时切换会关闭其成员；uu 没有独立的“已启用”状态补回 shared。
            store.toggle_group("vv")
            assert not store.enabled
            await manager.apply(store.validate(), store)
            assert await asyncio.wait_for(clients["shared"][0].read(), 1) == b""
            assert await asyncio.wait_for(clients["three"][0].read(), 1) == b""
            assert not manager.servers

            # 再打开 vv 只恢复 vv 成员，不恢复在 uu 中被手工停掉的 one。
            store.toggle_group("vv")
            assert set(store.enabled) == {"shared", "three"}
            await manager.apply(store.validate(), store)
            assert set(manager.servers) == {ports["shared"], ports["three"]}
            shared = await _connect(ports["shared"], writers)
            three = await _connect(ports["three"], writers)
            shared_listener = manager.servers[ports["shared"]]

            store.toggle_service("three")
            await manager.apply(store.validate(), store)
            assert await asyncio.wait_for(three[0].read(), 1) == b""
            await exchange(*shared)
            store.set_group_enabled("uu", True)
            assert set(store.enabled) == {"one", "shared"}
            await manager.apply(store.validate(), store)
            assert set(manager.servers) == {ports["one"], ports["shared"]}
            assert manager.servers[ports["shared"]] is shared_listener
            one = await _connect(ports["one"], writers)
            await exchange(*shared)
            _assert_saved(store)

            store.set_group_enabled("uu", False)
            assert not store.enabled
            await manager.apply(store.validate(), store)
            assert await asyncio.wait_for(one[0].read(), 1) == b""
            assert await asyncio.wait_for(shared[0].read(), 1) == b""
            assert not manager.servers
            _assert_saved(store)

    run_loop(check())


def test_incomplete_group_member_validation_keeps_file_and_live_service(
        config_dir, run_loop):
    async def check():
        async with echo_server() as target, _relay() as (manager, writers):
            store, ports = _store_with_services(
                config_dir, target, ("old", "ready"), enabled=("old",))
            store.set_service(None, "incomplete", {"target_host": "127.0.0.1"}, False)
            store.set_group(None, "batch", ["ready", "incomplete"])
            await manager.apply(store.validate(), store)
            old = await _connect(ports["old"], writers)
            listener = manager.servers[ports["old"]]
            original_file = store.path.read_bytes()
            original_config = manager.config

            store.set_group_enabled("batch", True)
            with pytest.raises(ValueError, match=r"\[incomplete\].*缺少字段"):
                store.validate()
            assert store.snapshot.config is None
            assert store.dirty
            assert store.path.read_bytes() == original_file
            assert manager.config == original_config
            assert manager.servers == {ports["old"]: listener}
            await exchange(*old)
            await _assert_ports_released(ports["ready"])

            repaired_port = free_port()
            while repaired_port in ports.values():
                repaired_port = free_port()
            store.set_service("incomplete", "incomplete",
                              values(repaired_port, "127.0.0.1", target), True)
            await manager.apply(store.validate(), store)
            assert manager.servers[ports["old"]] is listener
            assert set(manager.servers) == {
                ports["old"], ports["ready"], repaired_port}
            await exchange(*old)
            await _connect(ports["ready"], writers)
            await _connect(repaired_port, writers)
            _assert_saved(store)

    run_loop(check())


def test_keyboard_group_apply_and_individual_stop_use_real_listeners(config_dir, run_loop):
    from textual.widgets import DataTable

    from kiri_tui import KiriApp
    from .tui import settle

    async def check():
        async with echo_server() as target:
            store, ports = _store_with_services(
                config_dir, target, ("one", "two", "other"), enabled=("other",))
            store.set_group(None, "uu", ["one", "two"])
            store.save()
            app = KiriApp(store.path)
            writers = []
            async with app.run_test(size=(80, 24)) as pilot:
                try:
                    async def press_main(*keys):
                        for key in keys:
                            await pilot.press(key)
                            await settle(app, pilot)
                            assert len(app.screen_stack) == 1

                    await settle(app, pilot)
                    assert len(app.screen_stack) == 1
                    table = app.query_one("#services", DataTable)
                    assert app.focused is table
                    assert [(row.kind, row.name) for row in app._rows] == [
                        ("group", "uu"), ("service", "one"),
                        ("service", "two"), ("service", "other")]
                    assert app._rows[1].group == app._rows[2].group == "uu"
                    group_row = app.selected_row
                    assert group_row == app._rows[0]
                    assert app.selected == "uu"

                    assert not app.manager.running and not app.manager.servers
                    await press_main("f5")
                    other = await _connect(ports["other"], writers)
                    other_listener = app.manager.servers[ports["other"]]
                    original = store.path.read_bytes()
                    await press_main("plus")
                    assert app.selected_row == group_row
                    assert set(app.store.enabled) == {"one", "two", "other"}
                    assert store.path.read_bytes() == original
                    assert {service.name for service in app.manager.config.services} == {
                        "one", "two", "other"}
                    await exchange(*other)
                    await press_main("ctrl+s")
                    await settle(app, pilot)
                    assert len(app.screen_stack) == 1
                    assert app.selected_row == group_row
                    assert {service.name for service in app.manager.config.services} == {
                        "one", "two", "other"}
                    assert app.manager.servers[ports["other"]] is other_listener
                    one = await _connect(ports["one"], writers)
                    two = await _connect(ports["two"], writers)
                    two_listener = app.manager.servers[ports["two"]]

                    await press_main("down")
                    assert app.selected_row == app._rows[1]
                    assert app.selected_row.kind == "service"
                    assert app.selected_row.group == "uu"
                    assert app.selected == "one"
                    original = store.path.read_bytes()
                    await press_main("space")
                    assert set(app.store.enabled) == {"two", "other"}
                    assert store.path.read_bytes() == original
                    assert {service.name for service in app.manager.config.services} == {
                        "two", "other"}
                    assert await asyncio.wait_for(one[0].read(), 1) == b""
                    await exchange(*two)
                    await exchange(*other)
                    await press_main("ctrl+s")
                    await settle(app, pilot)
                    assert len(app.screen_stack) == 1
                    assert await asyncio.wait_for(one[0].read(), 1) == b""
                    assert ports["one"] not in app.manager.servers
                    assert app.manager.servers[ports["two"]] is two_listener
                    assert app.manager.servers[ports["other"]] is other_listener
                    await exchange(*two)
                    await exchange(*other)
                    group_key = app._row_keys[group_row]
                    assert "部分启用" in str(table.get_cell(group_key, "state"))
                    assert str(table.get_cell(group_key, "active")) == "1"

                    await press_main("up")
                    assert app.selected_row == group_row
                    assert app.selected == "uu"
                    original = store.path.read_bytes()
                    await press_main("minus")
                    assert app.store.enabled == ["other"]
                    assert store.path.read_bytes() == original
                    assert {service.name for service in app.manager.config.services} == {"other"}
                    assert await asyncio.wait_for(two[0].read(), 1) == b""
                    await exchange(*other)
                    await press_main("ctrl+s")
                    await settle(app, pilot)
                    assert len(app.screen_stack) == 1
                    assert app.selected_row == group_row
                    assert await asyncio.wait_for(two[0].read(), 1) == b""
                    await exchange(*other)
                    assert app.manager.servers == {ports["other"]: other_listener}
                    assert app.manager.snapshot()["other"].accepted == 1
                    assert app.store.groups["uu"] == ("one", "two")
                    assert app.store.enabled == ["other"]
                    assert config_module.load_config(store.path) == app.manager.config
                    _assert_saved(app.store)
                finally:
                    await core._close_writers(*writers)
            assert not app.manager.tasks
            assert not app.manager.servers

    run_loop(check())
