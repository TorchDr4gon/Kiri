"""独立分组入口、共享端口子服务及学习结果的视图状态。"""

import pytest

from kiri_config import Config, RouteConfig
from kiri_core import ServiceSnapshot
from kiri_learning import LearningSnapshot
from kiri_view import MainRow, group_views, main_rows, service_views, update_stats

from .helpers import make_store


SOURCE = '''enable = ["uu"]
[groups.uu]
listen_port = 18443
learn = true
services = []
'''


def learned(group="uu", host="learn.example", *, enabled=True):
    rule = RouteConfig(f"{host}:443", host, "127.0.0.1", 443, mode="tls")
    return LearningSnapshot(
        group, host, 443, "127.0.0.1", "已启用" if enabled else "已停用",
        0, "验证通过", enabled, rule, 1.0)


def test_empty_enabled_group_is_a_listener_without_a_duplicate_root_service(config_dir):
    store = make_store(config_dir, source=SOURCE)
    config = store.validate()
    group, = group_views(store.snapshot, config, {})
    assert group.selected and group.listening and group.learn
    assert group.listen_port == 18443 and group.state == "运行"
    assert group.total == group.enabled == group.running == 0
    services = service_views(store.snapshot, config, {})
    assert services == ()
    assert main_rows(services, (group,)) == (MainRow("group", "uu"),)


def test_empty_group_draft_enable_and_disable_have_independent_states(config_dir):
    store = make_store(config_dir, source=SOURCE)
    active = store.validate()
    group, = group_views(store.snapshot, Config(()), {})
    assert group.selected and not group.listening and group.state == "待启用"
    store.set_group_enabled("uu", False)
    group, = group_views(store.snapshot, active, {})
    assert not group.selected and group.listening and group.state == "待停用"
    group, = group_views(store.snapshot, store.validate(), {})
    assert not group.selected and not group.listening and group.state == "停用"


def test_manual_and_learned_services_are_children_of_their_own_groups(config_dir):
    store = make_store(config_dir, source=SOURCE)
    store.set_group_service("uu", None, {
        "match_host": "api.example", "target_host": "127.0.0.1", "target_port": 443,
    })
    store.set_listener_group(None, "work", 19443, learn=True, enabled=True)
    records = (learned(), learned("work"))
    groups = group_views(store.snapshot, store.validate(), {}, records)
    rows = main_rows((), groups)
    assert [(row.kind, row.name, row.group) for row in rows] == [
        ("group", "uu", None), ("route", "api.example:443", "uu"),
        ("learned", "learn.example:443", "uu"),
        ("group", "work", None), ("learned", "learn.example:443", "work"),
    ]
    assert [(row.kind, row.name) for row in main_rows((), groups, {"uu"})] == [
        ("group", "uu"), ("group", "work"), ("learned", "learn.example:443"),
    ]
    assert groups[0].enabled == groups[0].total == 2
    assert groups[1].enabled == groups[1].total == 1


def test_disabled_manual_service_reserves_its_match_against_learned_children(config_dir):
    store = make_store(config_dir, source=SOURCE)
    store.set_group_service("uu", None, {
        "match_host": "learn.example", "target_host": "127.0.0.1", "target_port": 443,
    }, enabled=False)
    group, = group_views(store.snapshot, store.validate(), {}, (learned(),))
    assert group.selected and group.total == 1 and group.enabled == 0
    assert group.learned == ()
    assert [row.kind for row in main_rows((), (group,))] == ["group", "route"]


def test_learning_records_do_not_create_children_for_inactive_groups(config_dir):
    store = make_store(config_dir, source=SOURCE)
    active = store.validate()
    for config in (Config(()), active):
        store.set_group_enabled("uu", False)
        group, = group_views(store.snapshot, config, {}, (learned(),))
        assert group.learned == ()
    store.set_group_enabled("uu", True)
    store.set_group_learning("uu", False)
    group, = group_views(store.snapshot, active, {}, (learned(),))
    assert group.learned == ()


def test_group_stats_include_passthrough_connections_per_listener(config_dir):
    store = make_store(config_dir, source=SOURCE)
    active = store.validate()
    stats = {"uu": ServiceSnapshot("uu", True, 3, 7, 120, 240, "")}
    groups = group_views(store.snapshot, active, {}, (learned(),))
    services, updated = update_stats((), groups, stats)
    assert services == ()
    assert updated == group_views(store.snapshot, active, stats, (learned(),))
    assert updated[0].active == 3
    assert groups[0].active == 0


def test_deleted_running_listener_stays_visible_until_apply(config_dir):
    store = make_store(config_dir, source=SOURCE)
    active = store.validate()
    store.delete_group("uu")
    group, = group_views(store.snapshot, active, {})
    assert group.state == "待删除" and group.listening and not group.selected
    assert service_views(store.snapshot, active, {}) == ()
    assert group_views(store.snapshot, store.validate(), {}) == ()


def test_invalid_toml_reload_keeps_actual_group_ports_and_learning_visible(config_dir):
    store = make_store(config_dir, source=SOURCE)
    active = store.validate()
    store.path.write_text("enable = [", encoding="utf-8")
    with pytest.raises(ValueError):
        store.load()
    assert store.snapshot is None
    stats = {"uu": ServiceSnapshot("uu", True, 2, 5, 40, 80, "")}
    groups = group_views(store.snapshot, active, stats, (learned(),))
    group, = groups
    assert group.listening and group.selected and group.listen_port == 18443
    assert group.state == "配置不可用" and group.active == 2
    assert group.learned == (learned(),)
    assert service_views(store.snapshot, active, stats) == ()
    assert main_rows((), groups) == (
        MainRow("group", "uu"), MainRow("learned", "learn.example:443", "uu"))
