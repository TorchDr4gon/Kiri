"""草稿和运行状态的合并及传输速率测试，无需终端或网络。"""

from kiri_config import Config, ConfigStore
from kiri_core import ServiceSnapshot
from kiri_view import MainRow, RateSampler, group_views, main_rows, service_views


SOURCE = (
    'enable = ["one"]\n[one]\nlisten_port = 8443\n'
    'target_host = "127.0.0.1"\ntarget_port = 443\n'
)


def test_saved_and_reloaded_changes_remain_pending_until_applied(config_dir):
    path = config_dir / "config.toml"
    path.write_text(SOURCE, encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    active = store.validate()
    path.write_text(SOURCE.replace("127.0.0.1", "example.org"), encoding="utf-8")
    store.load()
    row, = service_views(store.snapshot, active, {})
    assert not store.dirty
    assert row.state == "待修改"
    assert row.running
    assert row.section["target_host"] == "example.org"
    row, = service_views(store.snapshot, store.validate(), {})
    assert row.state == "运行"

    path.write_text("enable = []\n", encoding="utf-8")
    store.load()
    row, = service_views(store.snapshot, active, {})
    assert row.state == "待应用"
    assert row.section["listen_port"] == 8443
    assert row.section["target_host"] == "127.0.0.1"
    assert row.running
    assert service_views(store.snapshot, Config(()), {}) == ()


def test_disable_and_delete_preserve_running_group_until_apply(config_dir):
    path = config_dir / "config.toml"
    path.write_text(SOURCE, encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    active = store.validate()
    stats = ServiceSnapshot("one", True, 2, 3, 1024, 2048, "last-error")
    store.toggle_service("one")
    row, = service_views(store.snapshot, active, {"one": stats})
    assert row.state == "待停用"
    assert row.running and not row.enabled
    assert row.stats == stats
    store.delete_service("one")
    row, = service_views(store.snapshot, active, {"one": stats})
    assert row.state == "待删除"
    store.save()
    row, = service_views(store.snapshot, active, {"one": stats})
    assert row.state == "待应用"
    assert row.stats.active == 2


def test_incomplete_draft_is_only_an_error_when_enabled(config_dir):
    store = ConfigStore(config_dir / "new.toml")
    store.load()
    store.set_service(None, "one", {}, False)
    row, = service_views(store.snapshot, Config(()), {})
    assert row.state == "新增"
    assert store.validate() == Config(())
    store.toggle_service("one")
    row, = service_views(store.snapshot, Config(()), {})
    assert row.state == "配置错误"
    assert store.snapshot.config is None


def test_unreadable_draft_still_displays_actual_running_config(config_dir):
    path = config_dir / "config.toml"
    path.write_text(SOURCE, encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    row, = service_views(None, store.validate(), {})
    assert row.running
    assert row.section["target_host"] == "127.0.0.1"
    assert row.section["target_port"] == 443


def test_group_views_separate_draft_selection_from_actual_connections(config_dir):
    path = config_dir / "config.toml"
    path.write_text(
        SOURCE + '[two]\nlisten_port = 9443\ntarget_host = "127.0.0.1"\n'
        'target_port = 443\n[three]\nlisten_port = 8080\n'
        'target_host = "127.0.0.1"\ntarget_port = 80\n',
        encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    active = store.validate()
    store.set_group(None, "uu", ["one", "two"])
    store.set_group(None, "overlap", ["two", "three"])
    store.set_group(None, "empty", [])
    stats = {"one": ServiceSnapshot("one", True, 2, 4, 100, 200, "")}
    views = {row.name: row for row in group_views(store.snapshot, active, stats)}
    assert views["uu"].state == "部分启用"
    assert (views["uu"].enabled, views["uu"].total) == (1, 2)
    assert (views["uu"].running, views["uu"].active) == (1, 2)
    assert views["overlap"].state == "全部停用"
    assert views["empty"].state == "空分组"

    store.set_group_enabled("uu", True)
    uu, overlap, empty = group_views(store.snapshot, active, stats)
    assert uu.state == "全部启用"
    assert (uu.enabled, uu.running) == (2, 1)
    assert overlap.state == "部分启用"
    store.toggle_service("one")
    uu, overlap, empty = group_views(store.snapshot, active, stats)
    assert uu.state == "部分启用"
    assert (uu.enabled, uu.running, uu.active) == (1, 1, 2)
    assert empty.enabled == empty.total == empty.running == empty.active == 0
    assert group_views(None, active, stats) == ()


def test_service_views_report_memberships_without_treating_groups_as_services(config_dir):
    path = config_dir / "config.toml"
    path.write_text(
        SOURCE + '[two]\nlisten_port = 9443\ntarget_host = "127.0.0.1"\n'
        'target_port = 443\n',
        encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    store.set_group(None, "uu", ["one", "two"])
    store.set_group(None, "other", ["two"])
    views = {row.name: row for row in service_views(store.snapshot, store.validate(), {})}
    assert set(views) == {"one", "two"}
    assert views["one"].groups == ("uu",)
    assert views["two"].groups == ("uu", "other")
    assert views["one"].state == "运行"
    store.delete_group("uu")
    views = {row.name: row for row in service_views(store.snapshot, store.validate(), {})}
    assert views["one"].groups == ()
    assert views["two"].groups == ("other",)


def test_main_rows_keep_overlaps_empty_groups_and_ungrouped_services(config_dir):
    store = ConfigStore(config_dir / "hierarchy.toml")
    store.load()
    for name in ("one", "two", "three"):
        store.set_service(None, name, {}, False)
    store.set_group(None, "uu", ["two", "one"])
    store.set_group(None, "shared", ["two"])
    store.set_group(None, "empty", [])
    services = service_views(store.snapshot, Config(()), {})
    groups = group_views(store.snapshot, Config(()), {})
    assert main_rows(services, groups) == (
        MainRow("group", "uu"),
        MainRow("service", "two", "uu"),
        MainRow("service", "one", "uu"),
        MainRow("group", "shared"),
        MainRow("service", "two", "shared"),
        MainRow("group", "empty"),
        MainRow("service", "three"),
    )
    assert main_rows(services, groups, {"uu"}) == (
        MainRow("group", "uu"),
        MainRow("group", "shared"),
        MainRow("service", "two", "shared"),
        MainRow("group", "empty"),
        MainRow("service", "three"),
    )
    assert not store.enabled


def test_main_rows_distinguish_identical_group_and_service_names(config_dir):
    store = ConfigStore(config_dir / "names.toml")
    store.load()
    names = ('uu, [蓝] "组"', '["group", "uu"]')
    for name in names:
        store.set_service(None, name, {}, False)
    store.set_group(None, names[0], names)
    store.set_group(None, names[1], [names[0]])
    rows = main_rows(service_views(store.snapshot, Config(()), {}),
                     group_views(store.snapshot, Config(()), {}))
    assert len(set(rows)) == len(rows) == 5
    assert rows[0] == MainRow("group", names[0])
    assert rows[1] == MainRow("service", names[0], names[0])
    assert rows[4] == MainRow("service", names[0], names[1])


def test_main_rows_keep_deleted_runtime_visible_until_apply(config_dir):
    path = config_dir / "pending.toml"
    path.write_text(SOURCE + '[groups]\none = ["one"]\n', encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    active = store.validate()
    store.delete_service("one")
    services = service_views(store.snapshot, active, {})
    groups = group_views(store.snapshot, active, {})
    assert services[0].state == "待删除"
    assert main_rows(services, groups) == (
        MainRow("group", "one"), MainRow("service", "one"))
    assert main_rows(service_views(store.snapshot, store.validate(), {}),
                     groups) == (MainRow("group", "one"), MainRow("service", "one"))
    store.save()
    assert main_rows(service_views(store.snapshot, store.validate(), {}),
                     group_views(store.snapshot, store.validate(), {})) == (
                         MainRow("group", "one"),)


def test_rates_use_interval_deltas_and_keep_global_counters():
    sampler = RateSampler(now=0)
    one = ServiceSnapshot("one", True, 1, 1, 1024, 2048, "")
    sampler.sample({"one": one}, (1536, 4096), now=2)
    assert sampler.services["one"] == (512, 1024)
    assert sampler.total == (768, 2048)

    one = ServiceSnapshot("one", False, 0, 1, 1536, 2560, "")
    sampler.sample({"one": one}, (2048, 4608), now=2.5)
    assert sampler.services["one"] == (1024, 1024)
    assert sampler.total == (1024, 1024)
    sampler.sample({}, (2048, 4608), now=3)
    assert sampler.services == {}
    assert sampler.total == (0, 0)
    sampler.sample({"one": one}, (0, 0), now=3)  # 计数重置及同一时刻采样不能产生负速率
    assert sampler.total == (0, 0)
    assert all(value >= 0 for value in sampler.services["one"])
