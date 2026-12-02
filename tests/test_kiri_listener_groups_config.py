"""监听分组配置合同；只用项目内临时文件，不启动监听或连接网络。"""

import copy
import tempfile
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from kiri_config import (
    Config, ConfigConflictError, ConfigSnapshot, ConfigStore, GroupConfig,
    RouteConfig, ServiceConfig, group_service_key, load_config, parse_config,
    parse_listener_group,
)


ROOT = Path(__file__).resolve().parents[1]
API_KEY = "api.example:443"
HELD_KEY = "held.example:443"
EMPTY = """# original config
enable = [] # selected
verbose = false
"""
GROUP = """# group config
enable = ["uu"] # selected
verbose = false

[groups.uu] # listener note
listen_port = 18443 # listener port
learn = true # learning note

[[groups.uu.services]] # first child
name = "api" # child name
match_host = "API.Example." # exact domain
target_host = "192.0.2.1" # upstream note
target_port = 443
mode = "tls"
gap_ms = 3
desync = "oob"
fallback_hosts = [
  "192.0.2.2", # fallback note
]

[[groups.uu.services]] # disabled child
name = "held"
match_host = "held.example"
target_host = "192.0.2.3"
target_port = 443
enabled = false # disabled note
"""


@pytest.fixture
def listener_dir():
    with tempfile.TemporaryDirectory(prefix=".kiri-listener-config-", dir=ROOT) as folder:
        yield Path(folder)


def make_store(folder, source=EMPTY, *, history_limit=0):
    path = folder / "listener-test.toml"
    path.write_text(source, encoding="utf-8")
    store = ConfigStore(path, history_limit=history_limit)
    store.load()
    return store


def child(match_host="api.example", **overrides):
    data = dict(match_host=match_host, target_host="192.0.2.1", target_port=443)
    data.update(overrides)
    return data


def group(**overrides):
    data = dict(listen_port=18443, services=[])
    data.update(overrides)
    return data


def root_service(port=19443, **overrides):
    data = dict(listen_port=port, target_host="root.example", target_port=443)
    data.update(overrides)
    return data


def test_group_model_config_and_snapshot_keep_positional_compatibility():
    assert GroupConfig("uu", 18443) == GroupConfig("uu", 18443, (), False)
    with pytest.raises(FrozenInstanceError):
        GroupConfig("uu", 18443).learn = True
    assert Config((), True).groups == ()
    snapshot = ConfigSnapshot("", {}, {}, (), (), False, Config(()), "", {}, {})
    assert snapshot.listener_groups == {}
    with pytest.raises(TypeError):
        snapshot.listener_groups["uu"] = GroupConfig("uu", 18443)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("learn", [False, True])
def test_empty_group_compiles_one_socks_entry_and_records_disabled_metadata(enabled, learn):
    data = dict(enable=["uu"] if enabled else [], groups={"uu": group(learn=learn)})
    before = copy.deepcopy(data)
    config = parse_config(data)
    assert data == before
    assert config.groups == (GroupConfig("uu", 18443, (), learn),)
    assert config.services == ((ServiceConfig("uu", 18443, protocol="socks5", learn=learn),)
                               if enabled else ())


def test_parse_learning_is_opt_in_but_group_creator_defaults_to_true(listener_dir):
    assert parse_listener_group("uu", group()).learn is False
    store = make_store(listener_dir)
    store.set_listener_group(None, "uu", 18443)
    assert store.is_listener_group("uu")
    assert store.listener_groups["uu"].learn is True
    assert store.data["groups"]["uu"]["learn"] is True
    assert store.enabled == [] and store.validate().services == ()
    assert store.validate().groups == (GroupConfig("uu", 18443, (), True),)
    assert store.groups == {"uu": ()}
    assert store.names == []
    assert store.undo() and store.text == EMPTY
    assert not store.undo()


def test_child_services_share_one_listener_and_never_become_root_names(listener_dir):
    store = make_store(listener_dir, GROUP)
    config = store.validate()
    assert store.names == []
    assert store.groups == {"uu": (API_KEY, HELD_KEY)}
    metadata, = config.groups
    entry, = config.services
    assert metadata.services == entry.routes
    assert entry.name == "uu" and entry.listen_port == 18443 and entry.protocol == "socks5"
    assert entry.learn and metadata.learn
    assert [r.name for r in entry.routes] == [API_KEY, HELD_KEY]
    assert not entry.routes[1].enabled
    assert store.snapshot.listener_groups["uu"] == metadata
    with pytest.raises(TypeError):
        store.snapshot.listener_groups["uu"] = metadata
    assert load_config(store.path) == config


def test_root_enable_can_mix_group_and_root_service_in_order():
    config = parse_config(dict(
        enable=["one", "uu", "two"], one=root_service(19443), two=root_service(19444),
        groups={"uu": group(), "off": group(listen_port=18444, learn=True)}))
    assert [service.name for service in config.services] == ["one", "uu", "two"]
    assert [g.name for g in config.groups] == ["uu", "off"]
    assert config.services[1].protocol == "socks5"


@pytest.mark.parametrize(("field", "value"), [
    ("listen_port", None), ("listen_port", True), ("listen_port", 0),
    ("listen_port", 65536), ("listen_port", "18443"),
    ("learn", None), ("learn", 1), ("learn", "true"),
    ("services", "api"), ("services", ["api"]), ("unknown", 1),
])
@pytest.mark.parametrize("enabled", [False, True])
def test_disabled_and_enabled_groups_validate_present_types(field, value, enabled):
    with pytest.raises(ValueError):
        parse_config(dict(enable=["uu"] if enabled else [], groups={"uu": group(**{field: value})}))


def test_disabled_group_children_can_be_incomplete_but_still_validate_present_fields():
    data = dict(enable=[], groups={"uu": group(services=[{}])})
    assert parse_config(data).groups[0].services[0].name == "@0"
    with pytest.raises(ValueError, match="缺少字段"):
        parse_config(dict(data, enable=["uu"]))
    with pytest.raises(ValueError, match="target_port"):
        parse_config(dict(enable=[], groups={"uu": group(services=[child(target_port=True)])}))


def test_group_ports_are_unique_even_when_both_groups_are_disabled():
    with pytest.raises(ValueError, match="listen_port.*冲突"):
        parse_config(dict(enable=[], groups={"one": group(), "two": group()}))
    with pytest.raises(ValueError, match="listen_port.*冲突"):
        parse_config(dict(enable=["root"], root=root_service(18443), groups={"off": group()}))
    # 停用的独立服务保留端口字段，不占用运行监听。
    assert parse_config(dict(enable=[], root=root_service(18443), groups={"off": group()})).services == ()


def test_listener_group_names_cannot_collide_with_root_definitions_or_reserved_names():
    with pytest.raises(ValueError, match="根服务同名"):
        parse_config(dict(enable=[], uu=root_service(), groups={"uu": group()}))
    for name in ("enable", "verbose", "groups"):
        with pytest.raises(ValueError, match="名称"):
            parse_config(dict(enable=[], groups={name: group()}))


def test_legacy_arrays_keep_original_membership_and_overlapping_names():
    config = parse_config(dict(enable=["uu"], uu=root_service(), groups={"uu": ["uu"], "other": ["uu"]}))
    assert config == Config((ServiceConfig("uu", 19443, "root.example", 443),))
    assert config.groups == ()
    with pytest.raises(ValueError, match="不存在"):
        parse_config(dict(enable=["empty"], groups={"empty": []}))


def test_mixed_legacy_and_listener_groups_keep_separate_enable_semantics(listener_dir):
    source = EMPTY + '[groups]\nlegacy = ["root"] # legacy note\n' + (
        '[groups.uu]\nlisten_port = 18443\nservices = []\nlearn = true\n'
        '[root]\nlisten_port = 19443\ntarget_host = "root.example"\ntarget_port = 443\n')
    store = make_store(listener_dir, source)
    assert store.groups == {"legacy": ("root",), "uu": ()}
    store.set_group_enabled("legacy", True)
    assert store.enabled == ["root"]
    store.set_group_enabled("uu", True)
    assert store.enabled == ["root", "uu"]
    store.set_group_enabled("legacy", False)
    assert store.enabled == ["uu"]
    store.toggle_group("uu")
    assert store.enabled == []
    assert "# legacy note" in store.text


def test_empty_listener_toggle_and_all_enable_include_group_without_enabling_children(listener_dir):
    source = GROUP.replace('enable = ["uu"]', 'enable = []')
    store = make_store(listener_dir, source)
    store.toggle_group("uu")
    assert store.enabled == ["uu"]
    assert store.data["groups"]["uu"]["services"][1]["enabled"] is False
    store.toggle_group("uu")
    assert store.enabled == []
    store.set_all_enabled(True)
    assert store.enabled == ["uu"]
    store.set_all_enabled(False)
    assert store.enabled == []
    assert store.listener_groups["uu"].learn is True
    assert store.path.read_text(encoding="utf-8") == source


def test_editing_listener_group_preserves_children_comments_and_enable_position(listener_dir):
    store = make_store(listener_dir, GROUP)
    store.set_listener_group("uu", "renamed", 18444, learn=True, enabled=True)
    assert store.enabled == ["renamed"]
    assert store.groups == {"renamed": (API_KEY, HELD_KEY)}
    assert len(store.listener_groups["renamed"].services) == 2
    assert store.validate().services[0].listen_port == 18444
    for comment in ("# listener note", "# listener port", "# learning note", "# first child",
                    "# child name", "# exact domain", "# upstream note", "# fallback note",
                    "# disabled child", "# disabled note"):
        assert comment in store.text
    assert store.path.read_text(encoding="utf-8") == GROUP
    assert store.undo() and store.text == GROUP
    assert not store.undo()


def test_group_learning_changes_are_single_step_and_keep_root_learning_untouched(listener_dir):
    source = GROUP + ('\n[root]\nlisten_port = 19443\nprotocol = "socks5"\n'
                      'routes = []\nlearn = true # root learn\n')
    store = make_store(listener_dir, source)
    store.set_group_learning("uu", False)
    assert not store.listener_groups["uu"].learn
    assert not store.validate().services[0].learn
    assert store.data["root"]["learn"] is True and "# root learn" in store.text
    assert "learn = false # learning note" in store.text
    assert store.undo() and store.text == source
    store.set_learning("uu", False)
    assert not store.listener_groups["uu"].learn
    assert store.undo() and store.text == source


@pytest.mark.parametrize("value", [None, 0, 1, "true", []])
def test_group_learning_rejects_nonbooleans_without_editing(listener_dir, value):
    store = make_store(listener_dir, GROUP)
    before = store.snapshot
    with pytest.raises(ValueError, match="learn"):
        store.set_group_learning("uu", value)
    assert store.snapshot is before and not store.undo()


def test_root_service_name_cannot_overwrite_listener_group_and_old_group_api_cannot_replace_it(listener_dir):
    store = make_store(listener_dir, GROUP)
    before = store.snapshot
    with pytest.raises(ValueError, match="同名"):
        store.set_service(None, "uu", root_service(), True)
    with pytest.raises(ValueError, match="set_listener_group"):
        store.set_group("uu", "uu", [])
    assert store.snapshot is before and not store.undo()


def test_child_route_crud_writes_group_services_and_retains_its_comments(listener_dir):
    store = make_store(listener_dir, GROUP)
    identity = store.set_group_service(
        "uu", API_KEY, {"match_host": "Renamed.Example.", "target_port": 8443, "gap_ms": 5})
    assert identity == "renamed.example:8443"
    assert store.listener_groups["uu"].services[0].gap_ms == 5
    assert store.listener_groups["uu"].services[0].name == identity
    for comment in ("# first child", "# exact domain", "# upstream note", "# fallback note"):
        assert comment in store.text
    assert all("name" not in row for row in store.data["groups"]["uu"]["services"])
    assert "routes" not in store.data["groups"]["uu"] and "uu" not in store.data
    store.toggle_route("uu", identity)
    assert not store.listener_groups["uu"].services[0].enabled
    store.set_route("uu", None, "ignored alias", child("new.example"))
    assert store.groups["uu"] == (identity, HELD_KEY, "new.example:443")
    store.delete_route("uu", "new.example:443")
    store.delete_route("uu", HELD_KEY)
    store.delete_route("uu", identity)
    assert store.listener_groups["uu"].services == ()
    assert store.validate().services == (ServiceConfig("uu", 18443, protocol="socks5", learn=True),)
    assert store.path.read_text(encoding="utf-8") == GROUP


def test_adoption_is_batch_atomic_and_does_not_replace_disabled_manual_children(listener_dir):
    store = make_store(listener_dir, GROUP)
    before = store.snapshot
    same = RouteConfig("other", "held.example", "192.0.2.99", 443)
    assert store.adopt_routes("uu", (same,)) == 0
    assert store.snapshot is before
    candidates = (RouteConfig("api", "one.example", "192.0.2.10", 443),
                  RouteConfig("api", "two.example", "192.0.2.11", 443))
    assert store.adopt_routes("uu", candidates) == 2
    assert store.groups["uu"] == (API_KEY, HELD_KEY, "one.example:443", "two.example:443")
    assert all("name" not in row for row in store.data["groups"]["uu"]["services"])
    assert store.undo() and store.text == GROUP
    assert not store.undo()
    assert store.redo()
    before = store.snapshot
    assert store.adopt_routes("uu", candidates) == 0
    assert store.snapshot is before


def test_failed_batch_or_bad_route_does_not_change_group_snapshot_or_history(listener_dir):
    store = make_store(listener_dir, GROUP)
    before = store.snapshot
    with pytest.raises(ValueError):
        store.adopt_routes("uu", (RouteConfig("good", "good.example", "192.0.2.1", 443),
                                  RouteConfig("bad", "*.example", "192.0.2.1", 443)))
    with pytest.raises(ValueError, match="冲突"):
        store.set_route("uu", None, "duplicate", child())
    assert store.snapshot is before and not store.undo()
    assert store.path.read_text(encoding="utf-8") == GROUP


def test_legacy_child_alias_does_not_identify_or_rename_root_service(listener_dir):
    source = GROUP + ('\n[api]\nlisten_port = 19443\ntarget_host = "root.example"\ntarget_port = 443\n')
    store = make_store(listener_dir, source)
    root = store.data["api"]
    store.set_route("uu", API_KEY, "ignored alias", {"gap_ms": 4})
    assert store.names == ["api"] and store.data["api"] == root
    store.set_service("api", "root-renamed", root_service(), False)
    assert store.groups["uu"] == (API_KEY, HELD_KEY)


def test_listener_group_delete_removes_its_enable_name_and_is_reversible(listener_dir):
    store = make_store(listener_dir, GROUP)
    store.delete_group("uu")
    assert store.enabled == [] and store.groups == {} and store.listener_groups == {}
    assert store.validate() == Config(())
    assert store.undo() and store.text == GROUP
    assert not store.undo()


def test_invalid_group_edits_or_duplicate_reserved_ports_leave_snapshot_unchanged(listener_dir):
    store = make_store(listener_dir, GROUP)
    before = store.snapshot
    for args in ((None, "new", 18443), ("missing", "new", 18444), (None, "enable", 18444),
                 ("uu", "uu", True)):
        with pytest.raises(ValueError):
            store.set_listener_group(*args)
        assert store.snapshot is before and not store.undo()


def test_empty_legacy_array_can_be_explicitly_promoted_without_losing_comment(listener_dir):
    source = EMPTY + '\n[groups]\nuu = [] # keep array note\n'
    store = make_store(listener_dir, source)
    store.set_listener_group("uu", "uu", 18443, enabled=True)
    assert store.enabled == ["uu"] and store.is_listener_group("uu")
    assert "# keep array note" in store.text
    assert store.validate().services[0].learn is True
    assert store.undo() and store.text == source


def test_nonempty_legacy_array_is_not_silently_overwritten(listener_dir):
    source = EMPTY + ('\n[groups]\nold = ["root"]\n[root]\nlisten_port = 19443\n'
                      'target_host = "root.example"\ntarget_port = 443\n')
    store = make_store(listener_dir, source)
    before = store.snapshot
    with pytest.raises(ValueError, match="非空成员分组不能覆盖为监听分组"):
        store.set_listener_group("old", "new", 18443)
    assert store.snapshot is before and not store.undo()


def test_listener_group_save_history_and_external_conflict_keep_transaction_semantics(listener_dir):
    store = make_store(listener_dir, GROUP, history_limit=10)
    store.set_group_learning("uu", False)
    changed = store.text
    store.save()
    assert store.history()[0].read_text(encoding="utf-8") == GROUP
    assert not store.dirty
    assert store.undo() and store.text == GROUP and store.dirty
    assert store.redo() and store.text == changed and not store.dirty
    store.set_route("uu", None, "new", child("new.example"))
    external = store.path.read_bytes() + b"# external\n"
    store.path.write_bytes(external)
    with pytest.raises(ConfigConflictError):
        store.save()
    assert store.path.read_bytes() == external and store.dirty
    store.load()
    assert not store.undo() and not store.redo()
    assert store.validate().groups[0].learn is False


def test_invalid_group_metadata_remains_visible_without_hiding_valid_groups(listener_dir):
    source = EMPTY + ('\n[groups.good]\nlisten_port = 18443\nservices = []\n'
                      '[groups.bad]\nlisten_port = "broken"\nservices = []\n')
    store = make_store(listener_dir, source)
    assert store.snapshot.config is None
    assert store.groups == {"good": (), "bad": ()}
    assert set(store.listener_groups) == {"good"}
    assert store.is_listener_group("bad")
    store.set_listener_group("bad", "bad", 18444, learn=False)
    assert len(store.validate().groups) == 2


@pytest.mark.parametrize(("section", "expected"), [
    ({"match_host": "API.Example."}, "api.example:443"),
    ({"match_host": "BÜCHER.Example.", "target_port": 8443}, "xn--bcher-kva.example:8443"),
    ({"match_host": "api.example", "name": "ignored"}, API_KEY),
    ({}, "@7"),
    ({"name": "old alias"}, "@7"),
    ({"match_host": "*.example"}, "@7"),
    ({"match_host": "127.0.0.1"}, "@7"),
    ({"match_host": "bad host"}, "@7"),
    ({"match_host": "api.example", "target_port": True}, "@7"),
    ({"match_host": "api.example", "target_port": "443"}, "@7"),
    ({"match_host": "api.example", "target_port": 0}, "@7"),
    ({"match_host": "api.example", "target_port": 65536}, "@7"),
])
def test_group_service_key_normalizes_valid_identity_and_tolerates_bad_drafts(section, expected):
    original = copy.deepcopy(section)
    assert group_service_key(section, 7) == expected
    assert section == original


def test_group_service_key_accepts_editable_toml_tables_without_losing_numeric_identity(listener_dir):
    store = make_store(listener_dir, GROUP)
    row = store._document["groups"]["uu"]["services"][0]
    assert group_service_key(row) == API_KEY
    row["target_port"] = True
    assert group_service_key(row, 3) == "@3"


@pytest.mark.parametrize("old_name", ["same", "", None, 0, True, {"old": "alias"}])
def test_anonymous_services_default_port_and_ignore_legacy_names(old_name):
    first = child("API.Example.", name=old_name)
    del first["target_port"]
    second = child("other.example", name=old_name, enabled=False)
    data = dict(enable=["uu"], groups={"uu": group(services=[first, second])})
    original = copy.deepcopy(data)
    config = parse_config(data)
    routes = config.services[0].routes
    assert [route.name for route in routes] == [API_KEY, "other.example:443"]
    assert routes[0].match_host == "api.example" and routes[0].target_port == 443
    assert not routes[1].enabled
    assert data == original


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize(("first_enabled", "second_enabled"), [
    (True, True), (True, False), (False, True), (False, False),
])
def test_anonymous_group_rejects_duplicate_complete_matches_even_when_disabled(
        selected, first_enabled, second_enabled):
    first = child("API.Example.", enabled=first_enabled)
    del first["target_port"]
    second = child("api.example", enabled=second_enabled, target_host="192.0.2.99")
    with pytest.raises(ValueError, match="冲突.*api.example:443"):
        parse_config(dict(
            enable=["uu"] if selected else [], groups={"uu": group(services=[first, second])}))


def test_anonymous_group_can_match_same_domain_on_distinct_ports():
    config = parse_config(dict(enable=["uu"], groups={
        "uu": group(services=[child(), child(target_port=8443, enabled=False)])}))
    assert [route.name for route in config.services[0].routes] == [API_KEY, "api.example:8443"]


def test_root_routes_keep_required_names_and_explicit_target_port():
    service = root_service(protocol="socks5", routes=[child()])
    with pytest.raises(ValueError, match="name"):
        parse_config(dict(enable=["root"], root=service))
    service["routes"] = [child(name="named")]
    del service["routes"][0]["target_port"]
    with pytest.raises(ValueError, match="缺少字段.*target_port"):
        parse_config(dict(enable=["root"], root=service))
    service["routes"][0]["target_port"] = 443
    route, = parse_config(dict(enable=["root"], root=service)).services[0].routes
    assert route.name == "named"


def test_group_service_can_be_repaired_through_tolerant_bad_draft_identity(listener_dir):
    source = (
        'enable = ["uu"]\n[groups.uu]\nlisten_port = 18443\n'
        '[[groups.uu.services]] # repair this child\n'
        'name = "old alias"\nmatch_host = "bad host" # domain note\n'
        'target_host = "192.0.2.1" # upstream note\ntarget_port = "443"\n')
    store = make_store(listener_dir, source)
    assert store.snapshot.config is None
    assert store.groups == {"uu": ("@0",)}
    identity = store.set_group_service(
        "uu", "@0", {"match_host": "Fixed.Example.", "target_port": 443})
    assert identity == "fixed.example:443"
    assert store.validate().services[0].routes[0].name == identity
    assert store.groups == {"uu": (identity,)}
    assert "name" not in store.data["groups"]["uu"]["services"][0]
    assert all(comment in store.text for comment in (
        "# repair this child", "# domain note", "# upstream note"))
    assert store.undo() and store.text == source
    assert not store.undo()


def test_incomplete_anonymous_children_reindex_without_losing_each_others_comments(listener_dir):
    source = (
        'enable = ["uu"]\n[groups.uu]\nlisten_port = 18443\n'
        '[[groups.uu.services]] # first draft\nname = "old first"\n'
        'enabled = false # first switch\n'
        '[[groups.uu.services]] # second draft\nname = "old second"\n'
        'enabled = false # second switch\ngap_ms = 7 # second gap\n')
    store = make_store(listener_dir, source)
    assert store.groups == {"uu": ("@0", "@1")}
    store.delete_route("uu", "@0")
    deleted = store.text
    assert store.groups == {"uu": ("@0",)}
    assert "# first draft" not in deleted and "# first switch" not in deleted
    assert all(comment in deleted for comment in ("# second draft", "# second switch", "# second gap"))
    assert "name" not in store.data["groups"]["uu"]["services"][0]
    identity = store.set_group_service(
        "uu", "@0", {"match_host": "Fixed.Example.", "target_host": "192.0.2.1"})
    assert identity == "fixed.example:443"
    assert store.listener_groups["uu"].services[0].gap_ms == 7
    assert all(comment in store.text for comment in ("# second draft", "# second switch", "# second gap"))
    assert store.undo() and store.text == deleted
    assert store.undo() and store.text == source
    assert not store.undo()
    assert store.redo() and store.redo()
    assert store.groups == {"uu": (identity,)}


def test_adding_anonymous_disabled_drafts_returns_distinct_position_keys(listener_dir):
    store = make_store(listener_dir)
    store.set_listener_group(None, "uu", 18443, enabled=True)
    before = store.text
    assert store.set_group_service("uu", None, {}, False) == "@0"
    assert store.set_group_service("uu", None, {}, False) == "@1"
    assert store.groups == {"uu": ("@0", "@1")}
    assert all("name" not in row for row in store.data["groups"]["uu"]["services"])
    snapshot = store.snapshot
    with pytest.raises(ValueError, match="缺少字段"):
        store.toggle_route("uu", "@0")
    assert store.snapshot is snapshot
    assert store.undo() and store.groups == {"uu": ("@0",)}
    assert store.undo() and store.text == before


@pytest.mark.parametrize(("old_key", "values", "enabled"), [
    (None, child("API.Example."), False),
    (API_KEY, {"match_host": "held.example"}, True),
    ("api", {"gap_ms": 4}, True),
    ("missing.example:443", {}, True),
    (API_KEY, {"target_port": True}, True),
    (API_KEY, {"unexpected": "field"}, True),
    (API_KEY, {}, 1),
])
def test_group_service_invalid_edit_keeps_snapshot_and_history(listener_dir, old_key, values, enabled):
    store = make_store(listener_dir, GROUP)
    before = store.snapshot
    with pytest.raises(ValueError):
        store.set_group_service("uu", old_key, values, enabled)
    assert store.snapshot is before and not store.undo()
    assert store.path.read_text(encoding="utf-8") == GROUP


def test_group_route_compatibility_ignores_name_argument_and_payload_alias(listener_dir):
    store = make_store(listener_dir, GROUP)
    store.set_route("uu", API_KEY, "held", {"name": "also ignored", "gap_ms": 4})
    assert store.groups == {"uu": (API_KEY, HELD_KEY)}
    assert store.listener_groups["uu"].services[0].gap_ms == 4
    assert all("name" not in row for row in store.data["groups"]["uu"]["services"])
    assert store.undo() and store.text == GROUP
    assert not store.undo()


@pytest.mark.parametrize("incoming_name", ["", None, "held", API_KEY])
def test_group_adoption_discards_incoming_aliases_and_is_idempotent(listener_dir, incoming_name):
    store = make_store(listener_dir, GROUP)
    incoming = (
        RouteConfig(incoming_name, "New.Example.", "192.0.2.4", 443),
        RouteConfig(incoming_name, "Other.Example.", "192.0.2.5", 443),
        RouteConfig(incoming_name, "Held.Example.", "192.0.2.99", 443),
    )
    assert store.adopt_routes("uu", incoming) == 2
    assert store.groups["uu"] == (API_KEY, HELD_KEY, "new.example:443", "other.example:443")
    assert not store.listener_groups["uu"].services[1].enabled
    assert store.listener_groups["uu"].services[1].target_host == "192.0.2.3"
    assert all("name" not in row for row in store.data["groups"]["uu"]["services"])
    before = store.snapshot
    assert store.adopt_routes("uu", incoming) == 0 and store.snapshot is before
    assert store.undo() and store.text == GROUP
    assert not store.undo()
