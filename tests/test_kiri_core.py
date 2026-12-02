"""配置持久化与动态运行管理的回归测试；只使用项目临时目录和回环地址。"""

import asyncio
import stat
import threading

import pytest

import kiri_core as core
import kiri_config as config_module
from .helpers import make_store, values
from .network import free_port, echo_server, exchange


def test_store_missing_file_is_only_created_on_save(config_dir):
    store = make_store(config_dir)
    assert not store.path.exists()
    assert not store.dirty
    assert store.validate() == core.Config(())
    store.save()
    assert store.path.exists()
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_store_crud_preserves_comments_and_selection_order(config_dir):
    store = make_store(config_dir, source=(
        '# 顶层注释\nenable = ["one", "two"] # 启用顺序\n'
        'verbose = false\n\n'
        '[one] # 服务注释\nlisten_port = 8443 # 端口注释\n'
        'target_host = "example.com"\ntarget_port = 443\n\n'
        '[two]\nlisten_port = 8080\ntarget_host = "example.org"\ntarget_port = 80\n'
        '\n[disabled]\n# 保留未完成配置\ncustom = "keep"\n'))
    store.set_service("one", "renamed", values(), True)
    assert store.enabled == ["renamed", "two"]
    assert store.dirty
    store.set_service(None, "new", values(9443), False)
    store.toggle_service("new")
    store.delete_service("two")
    assert store.enabled == ["renamed", "new"]
    store.set_verbose(True)
    store.save()
    text = store.path.read_text(encoding="utf-8")
    assert "# 顶层注释" in text
    assert "# 服务注释" in text
    assert "# 端口注释" in text
    assert "# 保留未完成配置" in text
    assert 'custom = "keep"' in text
    assert not store.dirty
    loaded = config_module.load_config(store.path)
    assert [s.name for s in loaded.services] == ["renamed", "new"]
    assert loaded.verbose


@pytest.mark.parametrize("name", ["", " ", "enable", "verbose", "one"])
def test_store_bad_new_name_does_not_mutate_draft(config_dir, name):
    store = make_store(config_dir)
    store.set_service(None, "one", values(), False)
    before = store.text
    with pytest.raises(ValueError):
        store.set_service(None, name, values(), False)
    assert store.text == before


def test_store_unknown_fields_only_removed_explicitly(config_dir):
    store = make_store(config_dir, source=(
        'enable = []\n[one]\ncustom = 123\n'))
    store.set_service("one", "one", values(), False)
    assert store.data["one"]["custom"] == 123
    with pytest.raises(ValueError, match="custom"):
        store.set_service("one", "one", values(), True)
    store.set_service("one", "one", values(), True, drop_unknown=True)
    assert "custom" not in store.data["one"]
    assert store.validate().services[0].name == "one"


@pytest.mark.parametrize("external", [b"enable = [] # external\n", None])
def test_store_external_change_is_not_overwritten(config_dir, external):
    store = make_store(config_dir, source="enable = []\n")
    store.set_verbose(True)
    if external is None:
        store.path.unlink()
    else:
        store.path.write_bytes(external)
    with pytest.raises(config_module.ConfigConflictError):
        store.save()
    assert store.dirty
    assert (store.path.read_bytes() if store.path.exists() else None) == external


def test_store_new_file_created_by_someone_else_is_not_overwritten(config_dir):
    store = make_store(config_dir)
    store.path.write_text("enable = [] # created externally\n", encoding="utf-8")
    with pytest.raises(config_module.ConfigConflictError):
        store.save()


def test_store_atomic_write_failure_preserves_file_and_permissions(config_dir, monkeypatch):
    store = make_store(config_dir, source="enable = []\n")
    store.path.chmod(0o640)
    before = store.path.read_bytes()
    store.set_verbose(True)

    def fail_replace(*args):
        raise OSError("disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(config_module.os, "replace", fail_replace)
        with pytest.raises(OSError, match="disk failure"):
            store.save()
    assert store.path.read_bytes() == before
    assert list(config_dir.iterdir()) == [store.path]
    assert store.dirty
    store.save()
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o640


def test_store_invalid_toml_cannot_be_saved(config_dir):
    path = config_dir / "broken.toml"
    path.write_text("enable = [", encoding="utf-8")
    store = config_module.ConfigStore(path)
    with pytest.raises(ValueError):
        store.load()
    with pytest.raises(ValueError):
        store.save()
    assert path.read_text(encoding="utf-8") == "enable = ["
    assert not store.dirty


def test_store_can_reload_after_syntax_error(config_dir):
    path = config_dir / "broken.toml"
    path.write_bytes(b"\xff")
    store = config_module.ConfigStore(path)
    with pytest.raises(ValueError):
        store.load()
    path.write_text("enable = []\n", encoding="utf-8")
    store.load()
    assert store.validate() == core.Config(())
    assert not store.error


def test_store_snapshots_are_immutable_and_follow_draft_changes(config_dir):
    store = make_store(config_dir, source=(
        'enable = []\n[one]\ncustom = {nested = ["keep"]}\n'))
    original = store.snapshot
    with pytest.raises(TypeError):
        original.data["verbose"] = True
    with pytest.raises(TypeError):
        original.data["one"]["custom"]["nested"] = ()
    assert original.data["one"]["custom"]["nested"] == ("keep",)

    store.set_service("one", "renamed", values(), False)
    edited = store.snapshot
    assert edited.names == ("renamed",)
    assert edited.dirty
    assert edited.baseline_data == original.data
    assert original.names == ("one",)
    assert not original.dirty
    store.toggle_service("renamed")
    assert store.snapshot.config is None       # 未显式删除的未知字段阻止启用
    assert "custom" in store.snapshot.error
    store.set_service("renamed", "renamed", values(), True, drop_unknown=True)
    store.set_verbose(True)
    assert store.validate().verbose
    assert store.snapshot.enabled == ("renamed",)
    store.save()
    saved = store.snapshot
    assert not saved.dirty
    assert saved.baseline_data == saved.data
    assert edited.dirty                         # 已发布的快照不随保存改变
    store.delete_service("renamed")
    assert store.snapshot.names == ()
    assert store.snapshot.dirty
    store.load()
    assert store.snapshot.names == ("renamed",)
    assert not store.snapshot.dirty


def test_store_reads_and_save_reuse_parsed_snapshot(config_dir, monkeypatch):
    store = make_store(config_dir)
    store.set_service(None, "one", values(), True)
    cached = store.snapshot

    def unexpected_parse(*args, **kwargs):
        pytest.fail("草稿没有变化时不应重新序列化、解析或校验")

    monkeypatch.setattr(store._toml, "dumps", unexpected_parse)
    monkeypatch.setattr(config_module.tomllib, "loads", unexpected_parse)
    monkeypatch.setattr(config_module, "parse_config", unexpected_parse)
    for _ in range(3):
        assert store.snapshot is cached
        assert store.text == cached.text
        assert store.names == ["one"]
        assert store.enabled == ["one"]
        assert store.dirty
        assert store.data["one"]["target_host"] == "example.com"
        assert store.validate() == cached.config
    store.save()
    assert not store.dirty
    assert store.snapshot.data == cached.data
    assert store.path.read_text(encoding="utf-8") == cached.text


def test_store_missing_parent_is_reported_without_creating_directories(config_dir):
    store = config_module.ConfigStore(config_dir / "missing" / "config.toml")
    store.load()
    store.set_verbose(True)
    with pytest.raises(FileNotFoundError):
        store.save()
    assert not store.path.parent.exists()
    assert store.dirty
    assert not list(config_dir.iterdir())


def test_manager_selective_change_and_disable(run_loop):
    async def check():
        async with echo_server(b"A", frame_size=4) as a, echo_server(
                b"B", frame_size=4) as b:
            # 假上游按 4B 帧加前缀：故意拆开 ping，随后合并发送余段和下一帧。
            framed_reader, framed_writer = await asyncio.open_connection("127.0.0.1", a)
            try:
                for part in (b"p", b"i"):
                    framed_writer.write(part)
                    await framed_writer.drain()
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(framed_reader.read(1), 0.02)
                await exchange(
                    framed_reader, framed_writer, b"ApingAping", payload=b"ngping")
            finally:
                await core._close_writers(framed_writer)
            manager = core.RelayManager()
            p1, p2 = free_port(), free_port()
            one = core.ServiceConfig("one", p1, "127.0.0.1", a, "raw", 0)
            two = core.ServiceConfig("two", p2, "127.0.0.1", a, "raw", 0)
            clients = []
            try:
                await manager.apply(core.Config((one, two)))
                r1, w1 = await asyncio.open_connection("127.0.0.1", p1)
                r2, w2 = await asyncio.open_connection("127.0.0.1", p2)
                clients += [w1, w2]
                await exchange(r1, w1, b"Aping")
                await exchange(r2, w2, b"Aping")
                changed = core.ServiceConfig("one", p1, "127.0.0.1", b, "raw", 0)
                listener = manager.servers[p1]
                await manager.apply(core.Config((changed, two)))
                assert manager.servers[p1] is listener
                assert await asyncio.wait_for(r1.read(), 1) == b""
                await exchange(r2, w2, b"Aping")
                nr, nw = await asyncio.open_connection("127.0.0.1", p1)
                clients.append(nw)
                await exchange(nr, nw, b"Bping")
                snapshot = manager.snapshot()["one"]
                assert snapshot.accepted == 2
                assert snapshot.bytes_up == 8
                assert snapshot.bytes_down == 10
                await manager.apply(core.Config((two,)))
                assert await asyncio.wait_for(nr.read(), 1) == b""
                await exchange(r2, w2, b"Aping")
                await manager.apply(core.Config(()))
                assert await asyncio.wait_for(r2.read(), 1) == b""
                assert not manager.servers
            finally:
                await core._close_writers(*clients)
                await manager.shutdown()
            assert not manager.tasks
            assert manager.config == core.Config(())

    run_loop(check())


def test_manager_port_swap_and_verbose_change(run_loop):
    async def check():
        async with echo_server(b"A", frame_size=4) as a, echo_server(
                b"B", frame_size=4) as b:
            manager = core.RelayManager()
            p1, p2 = free_port(), free_port()
            one = core.ServiceConfig("one", p1, "127.0.0.1", a, "raw", 0)
            two = core.ServiceConfig("two", p2, "127.0.0.1", b, "raw", 0)
            writers = []
            try:
                await manager.apply(core.Config((one, two)))
                reader, writer = await asyncio.open_connection("127.0.0.1", p1)
                writers.append(writer)
                await exchange(reader, writer, b"Aping")
                await manager.apply(core.Config((one, two), verbose=True))
                await exchange(reader, writer, b"Aping")
                swapped = core.Config((
                    core.ServiceConfig("one", p2, "127.0.0.1", a, "raw", 0),
                    core.ServiceConfig("two", p1, "127.0.0.1", b, "raw", 0)))
                await manager.apply(swapped)
                assert await asyncio.wait_for(reader.read(), 1) == b""
                for port, expected in ((p1, b"Bping"), (p2, b"Aping")):
                    r, w = await asyncio.open_connection("127.0.0.1", port)
                    writers.append(w)
                    await exchange(r, w, expected)
            finally:
                await core._close_writers(*writers)
                await manager.shutdown()

    run_loop(check())


@pytest.mark.parametrize("failure", ["bind", "save"])
def test_manager_failed_apply_keeps_connections_and_file(
        config_dir, run_loop, monkeypatch, failure):
    async def check():
        async with echo_server() as target, echo_server() as occupied:
            manager = core.RelayManager()
            old_port, new_port = free_port(), free_port()
            store = make_store(config_dir)
            store.set_service(None, "one", values(old_port, "127.0.0.1", target), True)
            await manager.apply(store.validate(), store)
            original = store.path.read_bytes()
            original_config = manager.config
            reader, writer = await asyncio.open_connection("127.0.0.1", old_port)
            try:
                await exchange(reader, writer)
                store.set_service(None, "two", values(new_port, "127.0.0.1", target), True)
                if failure == "bind":
                    store.set_service(None, "busy",
                                      values(occupied, "127.0.0.1", target), True)
                else:
                    def fail_save():
                        raise OSError("cannot save")
                    monkeypatch.setattr(store, "save", fail_save)
                with pytest.raises(OSError):
                    await manager.apply(store.validate(), store)
                assert store.path.read_bytes() == original
                assert manager.config == original_config
                assert store.dirty
                await exchange(reader, writer)
                async with await asyncio.start_server(
                        lambda r, w: w.close(), "127.0.0.1", new_port):
                    pass
            finally:
                await core._close_writers(writer)
                await manager.shutdown()

    run_loop(check())


def test_manager_cancellation_waits_for_save_and_commit(config_dir, run_loop, monkeypatch):
    async def check():
        manager = core.RelayManager()
        store = make_store(config_dir)
        store.set_verbose(True)
        desired = store.validate()
        entered, release = threading.Event(), threading.Event()
        original_save = store.save

        def delayed_save():
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test did not release save")
            original_save()

        monkeypatch.setattr(store, "save", delayed_save)
        try:
            task = asyncio.create_task(manager.apply(desired, store))
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()                # 重复取消也不能中断落盘后的提交
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert store.path.exists()
            assert not store.dirty
            assert manager.config == desired
        finally:
            release.set()
            await manager.shutdown()

    run_loop(check())


def test_manager_errors_visible_without_verbose(run_loop):
    async def check():
        manager = core.RelayManager()
        port, refused = free_port(), free_port()
        writer = None
        try:
            await manager.apply(core.Config((
                core.ServiceConfig("one", port, "127.0.0.1", refused, "raw", 0),)))
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            assert await asyncio.wait_for(reader.read(), 1) == b""
            await asyncio.sleep(0)
            assert manager.snapshot()["one"].last_error
            assert any(e.level == "ERROR" and e.service == "one" for e in manager.logs)
        finally:
            await core._close_writers(writer)
            await manager.shutdown()

    run_loop(check())


def test_log_history_is_bounded():
    manager = core.RelayManager()
    for number in range(1500):
        manager.log("INFO", str(number))
    assert len(manager.logs) == 1000
    assert manager.logs[0].message == "500"
