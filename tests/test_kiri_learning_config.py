"""自学习配置与批量接纳的离线回归；只读写项目临时配置，不启动转发器。"""

import copy
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

import kiri_config as config_module
from kiri_config import Config, ConfigStore, RouteConfig, ServiceConfig, parse_config, parse_service


ROOT = Path(__file__).resolve().parents[1]
HEADER = '# config note\nenable = ["proxy"]\nverbose = false\n\n[proxy] # entry note\n'
FIELDS = 'listen_port = 18443\nprotocol = "socks5" # protocol note\n'
EMPTY = HEADER + FIELDS + 'routes = [] # empty routes\n'
LEGACY = HEADER + FIELDS + """match_host = "API.Example." # legacy match
target_host = "192.0.2.1" # legacy upstream
target_port = 443 # legacy port
mode = "tls" # legacy mode
gap_ms = 7 # legacy gap
desync = "oob" # legacy strategy
fallback_hosts = [
  "192.0.2.2", # legacy backup
]
"""
MANUAL = HEADER + FIELDS + """
[[proxy.routes]] # manual route
name = "api" # manual name
match_host = "API.Example." # manual match
target_host = "192.0.2.1" # manual upstream
target_port = 443
fallback_hosts = ["192.0.2.2"] # manual backup

[[proxy.routes]] # disabled route
name = "held"
match_host = "Held.Example."
target_host = "192.0.2.3"
target_port = 443
enabled = false # manual disabled
"""


@pytest.fixture
def learning_dir():
    with tempfile.TemporaryDirectory(prefix=".kiri-learning-config-", dir=ROOT) as folder:
        yield Path(folder)


def make_store(folder, *, source=EMPTY, history_limit=0):
    path = folder / "learning-test.toml"
    path.write_text(source, encoding="utf-8")
    store = ConfigStore(path, history_limit=history_limit)
    store.load()
    return store


def learned(name="new", host="new.example", port=443, **overrides):
    return replace(RouteConfig(name, host, "192.0.2.10", port), **overrides)


def fields(**overrides):
    result = dict(listen_port=18443, protocol="socks5", routes=[])
    result.update(overrides)
    return result


def test_learning_defaults_preserve_existing_positional_arguments_and_config_equality():
    old = ServiceConfig("proxy", 18443, "192.0.2.1", 443, "tls", 7,
                        "socks5", "api.example", "oob", ("192.0.2.2",), ())
    assert old.learn is False and old.desync == "oob"
    assert ServiceConfig("proxy", 18443).learn is False
    plain = parse_config(dict(enable=["proxy"], proxy=fields()))
    explicit = parse_config(dict(enable=["proxy"], proxy=fields(learn=False)))
    assert plain == explicit and not plain.services[0].learn
    assert "learn" in config_module.SERVICE_FIELDS


@pytest.mark.parametrize("enabled", [False, True])
def test_socks_learning_flag_parses_for_enabled_and_disabled_services(enabled):
    data = dict(enable=["proxy"] if enabled else [], proxy=fields(learn=True))
    before = copy.deepcopy(data)
    config = parse_config(data)
    assert data == before
    if enabled:
        assert config.services[0].learn is True
    else:
        assert config == Config(())


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}, (), 0.0])
@pytest.mark.parametrize("enabled", [False, True])
def test_learning_flag_requires_a_strict_boolean(value, enabled):
    with pytest.raises(ValueError, match="learn.*true.*false"):
        parse_config(dict(enable=["proxy"] if enabled else [], proxy=fields(learn=value)))


@pytest.mark.parametrize("enabled", [False, True])
def test_explicit_tcp_rejects_learning_even_when_service_is_disabled(enabled):
    tcp = dict(listen_port=8443, target_host="old.example", target_port=443,
               protocol="tcp", learn=True)
    with pytest.raises(ValueError, match="learn.*socks5"):
        parse_config(dict(enable=["tcp"] if enabled else [], tcp=tcp))
    assert not parse_service("tcp", dict(tcp, learn=False)).learn


def test_learning_without_protocol_is_only_allowed_in_an_incomplete_disabled_draft():
    assert parse_config(dict(enable=[], draft={"learn": True})) == Config(())
    with pytest.raises(ValueError, match="learn.*socks5"):
        parse_service("tcp", dict(listen_port=8443, target_host="old.example", target_port=443,
                                  learn=True))


def test_learning_parameters_are_not_added_to_route_or_service_schema():
    with pytest.raises(ValueError, match="未知字段.*learn_threshold"):
        parse_service("proxy", fields(learn=True, learn_threshold=2))
    route = dict(name="r", match_host="r.example", target_host="192.0.2.1", target_port=443,
                 learn=True)
    with pytest.raises(ValueError, match="未知字段.*learn"):
        parse_service("proxy", fields(routes=[route]))


def test_set_learning_is_one_undoable_draft_edit_without_migrating_legacy(learning_dir):
    store = make_store(learning_dir, source=LEGACY, history_limit=10)
    before = store.snapshot
    source = store.path.read_bytes()
    store.set_learning("proxy", False)
    assert store.snapshot is before and not store.undo()
    store.set_learning("proxy", True)
    changed = store.text
    assert store.validate().services[0].learn
    assert "match_host" in store.data["proxy"] and "routes" not in store.data["proxy"]
    assert "# legacy match" in changed and "# legacy backup" in changed
    assert store._source == source and store._baseline_text == LEGACY
    assert store.path.read_bytes() == source and store.history() == ()
    cached = store.snapshot
    store.set_learning("proxy", True)
    assert store.snapshot is cached
    assert store.undo() and store.text == LEGACY and not store.dirty
    assert not store.undo()
    assert store.redo() and store.text == changed
    store.set_learning("proxy", False)
    assert not store.validate().services[0].learn
    assert store.undo() and store.text == changed


@pytest.mark.parametrize("value", [None, 0, 1, "true", []])
def test_bad_learning_edits_leave_snapshot_and_history_unchanged(learning_dir, value):
    store = make_store(learning_dir)
    before = store.snapshot
    with pytest.raises(ValueError, match="learn"):
        store.set_learning("proxy", value)
    assert store.snapshot is before and not store.undo()


@pytest.mark.parametrize("value", [False, True])
def test_set_learning_requires_existing_socks_service(learning_dir, value):
    store = make_store(learning_dir, source='enable = []\n[tcp]\nprotocol = "tcp"\n')
    before = store.snapshot
    with pytest.raises(ValueError, match="不存在"):
        store.set_learning("missing", value)
    with pytest.raises(ValueError, match="socks5"):
        store.set_learning("tcp", value)
    assert store.snapshot is before and not store.undo()


def test_set_learning_allows_a_disabled_incomplete_socks_draft_and_preserves_comment(learning_dir):
    source = 'enable = []\n[draft]\nprotocol = "socks5"\nlearn = false # learn note\n'
    store = make_store(learning_dir, source=source)
    store.set_learning("draft", True)
    assert store.data["draft"]["learn"] is True
    assert "learn = true # learn note" in store.text
    assert store.validate() == Config(())
    assert store.undo() and store.text == source


def test_service_edits_preserve_learning_when_omitted_and_can_explicitly_clear_it(learning_dir):
    store = make_store(learning_dir)
    store.set_learning("proxy", True)
    values = dict(listen_port=19443, protocol="socks5")
    store.set_service("proxy", "renamed", values, True)
    assert store.validate().services[0].learn
    assert values == dict(listen_port=19443, protocol="socks5")
    store.set_service("renamed", "renamed", dict(values, learn=False), True)
    assert not store.validate().services[0].learn
    assert store.undo() and store.validate().services[0].learn


def test_bulk_adoption_is_one_update_and_undo_without_disk_or_baseline_changes(learning_dir, monkeypatch):
    store = make_store(learning_dir, history_limit=10)
    source, baseline = store._source, store._baseline_data
    incoming = (learned("one", "ONE.Example.", fallback_hosts=("BACKUP.Example.",)),
                learned("two", "two.example", mode="tls", gap_ms=4, desync="oob"))
    update, calls = store._update, []

    def observed(document, **kwargs):
        calls.append(True)
        return update(document, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_update", observed)
        assert store.adopt_routes("proxy", incoming) == 2
    assert len(calls) == 1
    assert incoming[0].match_host == "ONE.Example."
    adopted = store.validate().services[0].routes
    assert [r.match_host for r in adopted] == ["one.example", "two.example"]
    assert adopted[0].fallback_hosts == ("backup.example",)
    assert (adopted[1].mode, adopted[1].gap_ms, adopted[1].desync) == ("tls", 4, "oob")
    assert store._source == source and store._baseline_data is baseline
    assert store.path.read_bytes() == source and store.history() == ()
    changed = store.text
    assert store.undo() and store.text == EMPTY
    assert not store.undo()
    assert store.redo() and store.text == changed


def test_manual_matches_including_disabled_rules_win_without_overwrite_or_reenable(learning_dir):
    store = make_store(learning_dir, source=MANUAL)
    before = store.snapshot
    candidates = (learned("new-api", "api.example", mode="raw"),
                  learned("new-held", "HELD.EXAMPLE.", desync="oob"))
    assert store.adopt_routes("proxy", candidates) == 0
    assert store.snapshot is before and store.text == MANUAL and not store.undo()
    assert store.adopt_routes("proxy", candidates + (learned("other-port", "api.example", 8443),)) == 1
    current = store.validate().services[0].routes
    assert len(current) == 3
    assert current[0].target_host == "192.0.2.1" and current[0].mode == "auto"
    assert not current[1].enabled and current[1].target_host == "192.0.2.3"
    assert current[2].target_port == 8443
    for comment in ("# manual route", "# manual name", "# manual match", "# manual upstream",
                    "# manual backup", "# disabled route", "# manual disabled"):
        assert comment in store.text


def test_idna_and_trailing_dot_matches_are_compared_canonically(learning_dir):
    store = make_store(learning_dir)
    first = learned("unicode", "例子.测试.")
    same = learned("ascii", "xn--fsqu00a.xn--0zwm56d")
    assert store.adopt_routes("proxy", (first,)) == 1
    before = store.snapshot
    assert store.adopt_routes("proxy", (same,)) == 0
    assert store.snapshot is before


def test_name_collisions_allocate_available_learning_names_deterministically(learning_dir):
    store = make_store(learning_dir)
    candidates = (learned("api", "one.example"), learned("api", "two.example"),
                  learned("api", "three.example"), learned("api", "four.example"))
    assert store.adopt_routes("proxy", candidates) == 4
    assert [r.name for r in store.validate().services[0].routes] == [
        "api", "learn-api", "learn-api-2", "learn-api-3"]
    before = store.snapshot
    assert store.adopt_routes("proxy", tuple(reversed(candidates))) == 0
    assert store.snapshot is before


def test_duplicate_match_in_a_batch_is_first_wins_and_still_only_one_history_step(learning_dir):
    store = make_store(learning_dir)
    candidates = (learned("first", "same.example"),
                  learned("second", "SAME.EXAMPLE.", target_host="192.0.2.20"))
    assert store.adopt_routes("proxy", candidates) == 1
    rule, = store.validate().services[0].routes
    assert rule.name == "first" and rule.target_host == "192.0.2.10"
    assert store.undo() and store.text == EMPTY
    assert not store.undo()


def test_repeated_import_does_not_reenable_a_rule_the_user_disabled(learning_dir):
    store = make_store(learning_dir)
    candidate = learned()
    assert store.adopt_routes("proxy", (candidate,)) == 1
    store.toggle_route("proxy", candidate.name)
    before = store.snapshot
    assert store.adopt_routes("proxy", (candidate,)) == 0
    assert store.snapshot is before and not store.validate().services[0].routes[0].enabled


def test_noop_imports_preserve_redo_and_do_not_migrate_legacy(learning_dir):
    store = make_store(learning_dir, source=LEGACY)
    store.set_learning("proxy", True)
    assert store.undo()
    before = store.snapshot
    assert store.adopt_routes("proxy", ()) == 0
    assert store.adopt_routes("proxy", (learned("collision", "api.example"),)) == 0
    assert store.snapshot is before and store.text == LEGACY
    assert "routes" not in store.data["proxy"]
    assert store.redo() and store.validate().services[0].learn


@pytest.mark.parametrize("name", ["new", "default"])
def test_adoption_migrates_virtual_default_once_and_preserves_legacy_policies_and_comments(
        learning_dir, name):
    store = make_store(learning_dir, source=LEGACY)
    original = store.validate().services[0]
    assert store.adopt_routes("proxy", (learned(name, "new.example"),)) == 1
    current = store.validate().services[0]
    legacy, adopted = current.routes
    assert legacy == RouteConfig("default", original.match_host, original.target_host,
                                 original.target_port, original.mode, original.gap_ms,
                                 original.desync, True, original.fallback_hosts)
    assert adopted.name == ("learn-default" if name == "default" else "new")
    assert "match_host" not in store.data["proxy"]
    for comment in ("# config note", "# entry note", "# protocol note", "# legacy match",
                    "# legacy upstream", "# legacy port", "# legacy mode", "# legacy gap",
                    "# legacy strategy", "# legacy backup"):
        assert comment in store.text
    assert store.path.read_text(encoding="utf-8") == LEGACY
    assert store.undo() and store.text == LEGACY
    assert not store.undo()
    assert store.redo() and len(store.validate().services[0].routes) == 2


@pytest.mark.parametrize("invalid", [
    learned(name=""), learned(host="*.example"), learned(target_host=""),
    learned(target_host="bad host"), learned(port=True), learned(port=0),
    learned(mode="unknown"), learned(gap_ms=-1), learned(desync="unknown"),
    learned(enabled=1), learned(fallback_hosts=("192.0.2.10",)),
    learned(fallback_hosts=("https://backup.example",)),
])
def test_entire_batch_is_prevalidated_before_any_edit_or_legacy_migration(learning_dir, invalid):
    store = make_store(learning_dir, source=LEGACY)
    before, source = store.snapshot, store.path.read_bytes()
    with pytest.raises(ValueError):
        store.adopt_routes("proxy", (learned("valid", "valid.example"), invalid))
    assert store.snapshot is before and not store.undo()
    assert store.path.read_bytes() == source and store.text == LEGACY
    assert "routes" not in store.data["proxy"]


def test_invalid_candidate_is_not_hidden_by_an_existing_manual_match(learning_dir):
    store = make_store(learning_dir, source=MANUAL)
    before = store.snapshot
    with pytest.raises(ValueError):
        store.adopt_routes("proxy", (learned(host="api.example", gap_ms=-1),))
    assert store.snapshot is before and not store.undo()


@pytest.mark.parametrize("invalid", [[], {}, None, ("route",), ({"name": "route"},)])
def test_adoption_requires_a_tuple_of_route_models(learning_dir, invalid):
    store = make_store(learning_dir)
    before = store.snapshot
    with pytest.raises(ValueError, match="RouteConfig"):
        store.adopt_routes("proxy", invalid)
    assert store.snapshot is before and not store.undo()


def test_adoption_requires_an_existing_socks_service_even_for_empty_input(learning_dir):
    store = make_store(learning_dir, source='enable = []\n[tcp]\nprotocol = "tcp"\n')
    before = store.snapshot
    with pytest.raises(ValueError, match="不存在"):
        store.adopt_routes("missing", ())
    with pytest.raises(ValueError, match="socks5"):
        store.adopt_routes("tcp", ())
    assert store.snapshot is before and not store.undo()


def test_adoption_to_disabled_socks_service_does_not_enable_the_service(learning_dir):
    source = 'enable = []\n[draft]\nprotocol = "socks5"\nroutes = []\n'
    store = make_store(learning_dir, source=source)
    assert store.adopt_routes("draft", (learned(),)) == 1
    assert store.enabled == [] and store.validate() == Config(())
    assert store.data["draft"]["routes"][0]["match_host"] == "new.example"
    assert store.path.read_text(encoding="utf-8") == source
    assert store.undo() and store.text == source


def test_learning_edits_and_adoption_keep_save_history_and_baseline_semantics(learning_dir):
    store = make_store(learning_dir, source=LEGACY, history_limit=10)
    store.set_learning("proxy", True)
    learning_text = store.text
    assert store.adopt_routes("proxy", (learned(),)) == 1
    adopted_text = store.text
    assert not store.history()
    assert store.undo() and store.text == learning_text
    assert store.undo() and store.text == LEGACY and not store.dirty
    assert not store.undo()
    assert store.redo() and store.redo() and store.text == adopted_text
    store.save()
    assert not store.dirty
    assert store.history()[0].read_text(encoding="utf-8") == LEGACY
    saved = tomllib.loads(store.path.read_text(encoding="utf-8"))
    assert saved["proxy"]["learn"] is True and len(saved["proxy"]["routes"]) == 2
    assert store.undo() and store.text == learning_text and store.dirty
    assert store.redo() and store.text == adopted_text and not store.dirty
    store.load()
    assert not store.undo() and not store.redo()
    before = store.snapshot
    assert store.adopt_routes("proxy", (learned(),)) == 0
    assert store.snapshot is before
