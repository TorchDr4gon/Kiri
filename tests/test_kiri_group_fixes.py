"""组草稿和实际配置分离；只使用项目内临时配置，不启动监听。"""

import pytest

from kiri_config import Config, RouteConfig, group_service_key
from kiri_learning import LearningSnapshot
from kiri_view import MainRow, group_views, main_rows, service_views

from .helpers import make_store


GROUP = "demo-proxy"
API = "api.example:443"
OTHER = "other.example:443"
SOURCE = '''enable = ["demo-proxy"] # selected entry
[groups.demo-proxy] # group comment
listen_port = 18443 # entry port
learn = true # learning switch
[[groups.demo-proxy.services]] # held rule
match_host = "api.example"
target_host = "192.0.2.1"
enabled = false # keep this selection
[[groups.demo-proxy.services]]
match_host = "other.example"
target_host = "192.0.2.2"
enabled = true
'''


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("learn", [False, True])
def test_entry_and_bulk_switches_preserve_children_and_group_settings(config_dir, selected, learn):
    source = SOURCE.replace(
        'enable = ["demo-proxy"]', 'enable = ["demo-proxy"]' if selected else 'enable = []')
    source = source.replace("learn = true", f"learn = {str(learn).lower()}")
    store = make_store(config_dir, source=source)
    original = store.data["groups"][GROUP]
    for enabled in (False, True, False):
        store.set_group_enabled(GROUP, enabled)
        assert store.enabled == ([GROUP] if enabled else [])
        assert store.data["groups"][GROUP] == original
        store.toggle_group(GROUP)
        assert store.enabled == ([] if enabled else [GROUP])
        assert store.data["groups"][GROUP] == original
        store.set_all_enabled(enabled)
        assert store.enabled == ([GROUP] if enabled else [])
        assert store.data["groups"][GROUP] == original
    assert not store.listener_groups[GROUP].services[0].enabled
    assert store.path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(("field", "invalid"), [
    ("listen_port", "bad"), ("target_port", True), ("match_host", "*.example"),
])
def test_invalid_group_can_be_disabled_without_revalidating_its_fields(config_dir, field, invalid):
    store = make_store(config_dir, source=SOURCE)
    document = store._toml.parse(SOURCE)
    section = document["groups"][GROUP]
    if field == "listen_port":
        section[field] = invalid
    else:
        section["services"][1][field] = invalid
    source = store._toml.dumps(document)
    store.restore_text(source)
    assert store.snapshot.config is None
    original = store.data["groups"][GROUP]
    store.set_group_enabled(GROUP, False)
    assert store.enabled == []
    assert store.data["groups"][GROUP] == original
    assert store.undo() and store.text == source
    store.toggle_group(GROUP)
    assert store.enabled == []
    assert store.data["groups"][GROUP] == original


def test_group_running_count_uses_actual_rules_while_draft_selection_changes(config_dir):
    store = make_store(config_dir, source=SOURCE)
    actual = store.validate()
    store.toggle_route(GROUP, API)
    group, = group_views(store.snapshot, actual, {})
    assert group.enabled == 2 and group.running == 1
    assert group.state == "待修改"
    store.toggle_route(GROUP, OTHER)
    store.set_group_enabled(GROUP, False)
    group, = group_views(store.snapshot, actual, {})
    assert group.enabled == 1 and group.running == 1
    assert not group.selected and group.listening and group.state == "待停用"
    assert not actual.services[0].routes[0].enabled
    assert actual.services[0].routes[1].enabled


def test_running_learning_count_uses_actual_reservations_and_learning_switch(config_dir):
    source = ('enable = ["demo-proxy"]\n[groups.demo-proxy]\n'
              'listen_port = 18443\nlearn = true\nservices = []\n')
    store = make_store(config_dir, source=source)
    actual = store.validate()
    rule = RouteConfig("learn.example:443", "learn.example", "192.0.2.3", 443)
    record = LearningSnapshot(
        GROUP, "learn.example", 443, "192.0.2.3", "已启用", 0, "验证通过", True, rule, 1.0)
    store.set_group_service(
        GROUP, None, {"match_host": "learn.example", "target_host": "192.0.2.99"}, False)
    store.set_group_learning(GROUP, False)
    store.set_group_enabled(GROUP, False)
    group, = group_views(store.snapshot, actual, {}, (record,))
    assert group.enabled == 0 and group.running == 1
    assert not group.learn and group.learned == ()
    assert actual.services[0].learn
    assert store.listener_groups[GROUP].services[0].target_host == "192.0.2.99"


@pytest.mark.parametrize("selected", [False, True])
def test_group_rename_preserves_flags_and_tracks_old_actual_entry(config_dir, selected):
    source = SOURCE if selected else SOURCE.replace('enable = ["demo-proxy"]', 'enable = []')
    store = make_store(config_dir, source=source)
    actual = store.validate()
    before = store.listener_groups[GROUP]
    store.set_listener_group(GROUP, "renamed", before.listen_port, before.learn, selected)
    renamed = store.listener_groups["renamed"]
    assert renamed.services == before.services and renamed.learn == before.learn
    assert not renamed.services[0].enabled
    assert store.enabled == (["renamed"] if selected else [])
    groups = {group.name: group for group in group_views(store.snapshot, actual, {})}
    assert groups["renamed"].state == ("待启用" if selected else "新增")
    assert groups["renamed"].enabled == 1 and groups["renamed"].running == 0
    assert groups[GROUP].state == "待删除"
    assert groups[GROUP].enabled == 0 and groups[GROUP].running == int(selected)
    assert "# keep this selection" in store.text
    assert store.undo() and store.text == source


def test_deleted_group_has_no_draft_enabled_count_and_preserves_actual_count(config_dir):
    store = make_store(config_dir, source=SOURCE)
    actual = store.validate()
    store.delete_group(GROUP)
    group, = group_views(store.snapshot, actual, {})
    assert group.state == "待删除" and group.listening and not group.selected
    assert group.enabled == 0 and group.running == 1
    assert group_views(store.snapshot, store.validate(), {}) == ()
    assert store.undo() and store.text == SOURCE
    assert not store.listener_groups[GROUP].services[0].enabled


def test_disabled_group_changes_and_new_group_have_visible_draft_states(config_dir):
    source = SOURCE.replace('enable = ["demo-proxy"]', "enable = []")
    store = make_store(config_dir, source=source)
    actual = store.validate()
    store.set_listener_group(GROUP, GROUP, 18444, learn=False, enabled=False)
    group, = group_views(store.snapshot, actual, {})
    assert group.state == "待修改" and not group.selected and not group.listening
    assert group.enabled == 1 and group.running == 0
    assert store.undo()
    group, = group_views(store.snapshot, actual, {})
    assert group.state == "停用"
    store.set_listener_group(None, "empty", 18444)
    groups = {group.name: group for group in group_views(store.snapshot, actual, {})}
    assert groups["empty"].state == "新增"
    assert groups["empty"].total == groups["empty"].enabled == groups["empty"].running == 0
    assert not groups["empty"].selected and groups["empty"].learn


@pytest.mark.parametrize(("field", "invalid", "repaired"), [
    ("target_port", "bad", 443), ("target_port", True, 443),
    ("match_host", "*.example", "other.example"),
    ("mode", "bad", "auto"), ("gap_ms", -1, 2), ("enabled", "false", True),
])
def test_bad_child_remains_visible_and_repairable_without_hiding_disabled_sibling(
        config_dir, field, invalid, repaired):
    store = make_store(config_dir, source=SOURCE)
    actual = store.validate()
    document = store._toml.parse(SOURCE)
    document["groups"][GROUP]["services"][1][field] = invalid
    store.restore_text(store._toml.dumps(document))
    assert store.snapshot.config is None
    key = group_service_key(store.data["groups"][GROUP]["services"][1], 1)
    group, = group_views(store.snapshot, actual, {})
    assert group.state == "配置错误"
    assert [route.name for route in group.services] == [API, key]
    assert not group.services[0].enabled and group.services[0].target_host == "192.0.2.1"
    assert group.running == 1
    assert main_rows((), (group,)) == (
        MainRow("group", GROUP), MainRow("route", API, GROUP), MainRow("route", key, GROUP))
    store.set_group_service(GROUP, key, {field: repaired})
    assert store.validate() == actual
    group, = group_views(store.snapshot, actual, {})
    assert group.state == "运行" and [route.name for route in group.services] == [API, OTHER]
    assert not group.services[0].enabled


def test_valid_legacy_group_replaces_same_named_actual_listener_without_false_error(config_dir):
    store = make_store(config_dir, source=SOURCE)
    actual = store.validate()
    legacy = (
        'enable = ["root"]\n[groups]\ndemo-proxy = ["root"]\n[root]\n'
        'listen_port = 19443\ntarget_host = "192.0.2.3"\ntarget_port = 443\n')
    store.restore_text(legacy)
    assert store.snapshot.config is not None
    group, = group_views(store.snapshot, actual, {})
    assert group.selected is None and group.listen_port is None
    assert group.members == ("root",) and group.services == ()
    assert group.state == "全部启用" and group.enabled == 1 and group.running == 0
    services = service_views(store.snapshot, actual, {})
    assert services[0].groups == (GROUP,)
    assert main_rows(services, (group,)) == (
        MainRow("group", GROUP), MainRow("service", "root", GROUP))


def test_disabled_group_port_is_reserved_until_delete_and_bad_renames_are_atomic(config_dir):
    source = SOURCE.replace('enable = ["demo-proxy"]', "enable = []")
    store = make_store(config_dir, source=source)
    before = store.snapshot
    with pytest.raises(ValueError, match="冲突"):
        store.set_listener_group(None, "other", 18443, enabled=False)
    assert store.snapshot is before
    store.set_listener_group(None, "other", 18444, enabled=False)
    before = store.snapshot
    for name, port in (("other", 18443), ("renamed", 18444)):
        with pytest.raises(ValueError):
            store.set_listener_group(GROUP, name, port, enabled=False)
        assert store.snapshot is before
    store.delete_group("other")
    store.set_listener_group(GROUP, "renamed", 18444, enabled=False)
    assert store.validate().services == ()
    assert store.listener_groups["renamed"].listen_port == 18444
    assert not store.listener_groups["renamed"].services[0].enabled


def test_legacy_group_switch_preserves_new_listener_child_flags(config_dir):
    source = SOURCE.replace(
        "[groups.demo-proxy]", '[groups]\nlegacy = ["root"]\n[groups.demo-proxy]')
    source += ('\n[root]\nlisten_port = 19443\ntarget_host = "192.0.2.4"\ntarget_port = 443\n')
    store = make_store(config_dir, source=source)
    listener = store.data["groups"][GROUP]
    store.set_group_enabled("legacy", True)
    assert store.enabled == [GROUP, "root"] and store.data["groups"][GROUP] == listener
    store.toggle_group("legacy")
    assert store.enabled == [GROUP] and store.data["groups"][GROUP] == listener
    groups = {group.name: group for group in group_views(store.snapshot, Config(()), {})}
    assert groups["legacy"].state == "全部停用" and groups["legacy"].running == 0
    assert groups[GROUP].selected and not groups[GROUP].services[0].enabled
