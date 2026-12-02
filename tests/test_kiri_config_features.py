"""配置扩展的独立离线测试；仅使用项目内临时目录，不加载转发器。"""

import copy
import stat
import tempfile
import tomllib
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

import kiri_config as config_module
from kiri_config import (
    ConfigConflictError, ConfigStore, RouteConfig, ServiceConfig, parse_config,
    parse_service,
)


ROOT = Path(__file__).resolve().parents[1]
SOURCE = """# config note
enable = ["proxy"] # selected
verbose = false

[proxy] # entry note
listen_port = 18443
protocol = "socks5" # protocol note
target_host = "primary.example"
fallback_hosts = [
  "backup.example", # service fallback
]

[[proxy.routes]] # first route
name = "api" # name note
match_host = "API.Example." # exact name
target_host = "192.0.2.1" # target note
target_port = 443 # port note
fallback_hosts = [
  "192.0.2.2", # route fallback
]

[[proxy.routes]] # second route
name = "web"
match_host = "web.example"
target_host = "192.0.2.3"
target_port = 443
enabled = false # disabled note
"""


@pytest.fixture
def feature_dir():
    with tempfile.TemporaryDirectory(prefix=".kiri-config-feature-", dir=ROOT) as folder:
        yield Path(folder)


def make_store(folder, *, source=SOURCE, history_limit=0):
    path = folder / "features.toml"
    if source is not None:
        path.write_text(source, encoding="utf-8")
    store = ConfigStore(path, history_limit=history_limit)
    store.load()
    return store


def route(**overrides):
    result = dict(name="api", match_host="API.Example.", target_host="192.0.2.1",
                  target_port=443)
    result.update(overrides)
    return result


def proxy(routes=None, **overrides):
    result = dict(listen_port=18443, protocol="socks5",
                  routes=[route()] if routes is None else routes)
    result.update(overrides)
    return result


def test_models_preserve_old_positional_arguments_and_are_frozen():
    old = ServiceConfig("old", 8443, "example.com", 443, "tls", 3,
                        "socks5", "example.com", "oob")
    assert old.target_host == "example.com" and old.desync == "oob"
    assert old.routes == old.fallback_hosts == ()
    pure = ServiceConfig("proxy", 18443, protocol="socks5")
    assert (pure.target_host, pure.target_port) == ("", 443)
    rule = RouteConfig("api", "api.example", "192.0.2.1", 443)
    assert (rule.mode, rule.gap_ms, rule.desync, rule.enabled, rule.fallback_hosts) == (
        "auto", 2, "none", True, ())
    with pytest.raises(FrozenInstanceError):
        rule.enabled = False


def test_pure_socks_routes_are_normalized_without_mutating_input():
    data = proxy([route(fallback_hosts=["BACKUP.Example.", "backup.example"]),
                  route(name="other", match_host="例子.测试.", target_port=8443)])
    before = copy.deepcopy(data)
    service = parse_service("proxy", data)
    assert data == before
    assert service.target_host == "" and service.target_port == 443
    assert isinstance(service.routes, tuple)
    assert service.routes[0].match_host == "api.example"
    assert service.routes[0].fallback_hosts == ("backup.example",)
    assert service.routes[1].match_host == "xn--fsqu00a.xn--0zwm56d"
    assert parse_config(dict(enable=["proxy"], proxy=data)).services == (service,)


def test_empty_rules_allow_a_pure_socks_entry():
    assert parse_service("proxy", proxy([])).routes == ()
    assert parse_service("proxy", proxy([], target_host="")).target_host == ""


@pytest.mark.parametrize("missing", ["listen_port", "target_host", "target_port"])
@pytest.mark.parametrize("socks", [False, True])
def test_legacy_required_fields_are_unchanged(missing, socks):
    fields = dict(listen_port=8443, target_host="old.example", target_port=443)
    if socks:
        fields.update(protocol="socks5", match_host="old.example")
    del fields[missing]
    with pytest.raises(ValueError, match=missing):
        parse_service("legacy", fields)


def test_legacy_socks_requires_match_and_tcp_rejects_it():
    fields = dict(listen_port=8443, target_host="old.example", target_port=443)
    with pytest.raises(ValueError, match="match_host.*必填"):
        parse_service("legacy", dict(fields, protocol="socks5"))
    with pytest.raises(ValueError, match="match_host.*socks5"):
        parse_service("legacy", dict(fields, match_host="old.example"))
    assert parse_config(dict(enable=[], draft={"match_host": "old.example"})).services == ()


@pytest.mark.parametrize("routes", [[], [route()]])
def test_tcp_forbids_routes_even_when_empty(routes):
    with pytest.raises(ValueError, match="routes.*socks5"):
        parse_service("tcp", dict(listen_port=8443, target_host="old.example",
                                  target_port=443, routes=routes))


def test_routes_and_legacy_match_cannot_mix():
    with pytest.raises(ValueError, match="routes.*match_host"):
        parse_service("proxy", proxy(match_host="api.example"))


def test_exact_rule_conflicts_only_apply_to_enabled_host_port_pairs():
    first = route()
    same = route(name="duplicate", match_host="api.example")
    with pytest.raises(ValueError, match="冲突"):
        parse_service("proxy", proxy([first, same]))
    disabled = parse_service("proxy", proxy([first, dict(same, enabled=False)]))
    assert [r.enabled for r in disabled.routes] == [True, False]
    assert len(parse_service("proxy", proxy([first, dict(same, target_port=8443)])).routes) == 2
    with pytest.raises(ValueError, match="名称.*重复"):
        parse_service("proxy", proxy([first, route(enabled=False)]))


def test_disabled_route_can_keep_missing_fields_but_present_fields_are_validated():
    service = parse_service("proxy", proxy([dict(name="draft", enabled=False)]))
    assert not service.routes[0].enabled
    with pytest.raises(ValueError, match="缺少字段"):
        parse_service("proxy", proxy([dict(name="draft")]))
    with pytest.raises(ValueError, match="target_port"):
        parse_service("proxy", proxy([dict(name="draft", enabled=False, target_port=True)]))


@pytest.mark.parametrize(("field", "value"), [
    ("name", ""), ("name", 1), ("match_host", "*.example"),
    ("target_host", ""), ("target_port", True), ("target_port", 65536),
    ("mode", "unknown"), ("gap_ms", -1), ("desync", "unknown"),
    ("enabled", 1), ("enabled", "false"), ("unknown", 1),
])
def test_bad_route_fields_are_rejected(field, value):
    with pytest.raises(ValueError):
        parse_service("proxy", proxy([route(**{field: value})]))


@pytest.mark.parametrize("values", [None, "route", {}, [1]])
def test_routes_require_an_array_of_tables(values):
    with pytest.raises(ValueError, match="routes"):
        parse_service("proxy", dict(listen_port=18443, protocol="socks5", routes=values))


def test_fallbacks_are_ordered_normalized_tuples_for_services_and_routes():
    fields = dict(listen_port=8443, target_host="primary.example", target_port=443,
                  fallback_hosts=["BÜCHER.Example.", "xn--bcher-kva.example",
                                  "2001:0db8::1", "2001:db8::1", "192.0.2.9"])
    service = parse_service("tcp", fields)
    assert service.fallback_hosts == ("xn--bcher-kva.example", "2001:db8::1", "192.0.2.9")
    assert parse_service("tcp", dict(fields, fallback_hosts=[])).fallback_hosts == ()
    assert parse_service("tcp", dict(fields, fallback_hosts=("backup.example",))).fallback_hosts == (
        "backup.example",)


@pytest.mark.parametrize("values", [None, "backup.example", 1, [""], [" "], [True],
                                    ["https://backup.example"], ["backup.example:443"],
                                    ["[::1]"], ["*.example"], ["bad\x00host"]])
def test_bad_fallback_hosts_are_rejected(values):
    with pytest.raises(ValueError, match="fallback_hosts"):
        parse_service("proxy", proxy([route(fallback_hosts=values)]))


@pytest.mark.parametrize(("primary", "fallback"), [
    ("PRIMARY.Example.", "primary.example"),
    ("2001:0db8::1", "2001:db8::1"), ("192.0.2.1", "192.0.2.1"),
])
def test_fallbacks_cannot_repeat_primary(primary, fallback):
    with pytest.raises(ValueError, match="fallback_hosts.*主目标"):
        parse_service("proxy", proxy([route(target_host=primary, fallback_hosts=[fallback])]))


def test_pure_service_cannot_have_fallbacks_without_a_primary():
    with pytest.raises(ValueError, match="target_host"):
        parse_service("proxy", proxy(fallback_hosts=["backup.example"]))


def test_set_service_preserves_omitted_extensions_and_explicit_arrays_clear(feature_dir):
    store = make_store(feature_dir)
    source = store.path.read_bytes()
    values = dict(listen_port=19443, target_host="primary.example", target_port=443)
    store.set_service("proxy", "renamed", values, True)
    assert store.data["renamed"]["fallback_hosts"] == ("backup.example",)
    assert len(store.data["renamed"]["routes"]) == 2
    assert store.validate().services[0].routes[0].match_host == "api.example"
    assert "# first route" in store.text and "# service fallback" in store.text
    store.set_service("renamed", "renamed", dict(values, routes=[], fallback_hosts=[]), True)
    service = store.validate().services[0]
    assert service.routes == service.fallback_hosts == ()
    assert store.path.read_bytes() == source


def test_route_editing_preserves_comments_and_does_not_touch_disk(feature_dir):
    store = make_store(feature_dir)
    original = store.path.read_bytes()
    store.set_route("proxy", "api", "api", {"target_host": "192.0.2.10", "gap_ms": 4})
    rule = store.validate().services[0].routes[0]
    assert rule.target_host == "192.0.2.10" and rule.gap_ms == 4
    assert rule.fallback_hosts == ("192.0.2.2",)
    for comment in ("# config note", "# first route", "# name note", "# exact name",
                    "# target note", "# port note", "# route fallback", "# second route",
                    "# disabled note"):
        assert comment in store.text
    store.set_route("proxy", "api", "renamed", {"fallback_hosts": []})
    assert store.validate().services[0].routes[0].name == "renamed"
    assert store.validate().services[0].routes[0].fallback_hosts == ()
    store.toggle_route("proxy", "renamed")
    assert not store.validate().services[0].routes[0].enabled
    store.set_route("proxy", None, "new", route(name="new", match_host="new.example"))
    assert len(store.validate().services[0].routes) == 3
    store.delete_route("proxy", "web")
    store.delete_route("proxy", "new")
    store.delete_route("proxy", "renamed")
    assert store.validate().services[0].routes == ()
    assert "routes = []" in store.text
    assert store.path.read_bytes() == original


def test_route_toggle_rejects_enabling_conflicts_atomically(feature_dir):
    store = make_store(feature_dir)
    store.set_route("proxy", None, "duplicate", route(name="duplicate"), enabled=False)
    before = store.snapshot
    with pytest.raises(ValueError, match="冲突"):
        store.toggle_route("proxy", "duplicate")
    assert store.snapshot is before
    assert store.undo()
    assert len(store.validate().services[0].routes) == 2
    assert store.redo()
    assert len(store.validate().services[0].routes) == 3


@pytest.mark.parametrize("operation", ["missing_service", "missing_route", "duplicate", "bad_flag"])
def test_invalid_route_edits_preserve_snapshot_and_history(feature_dir, operation):
    store = make_store(feature_dir)
    before = store.snapshot
    with pytest.raises(ValueError):
        if operation == "missing_service":
            store.set_route("missing", None, "new", route())
        elif operation == "missing_route":
            store.delete_route("proxy", "missing")
        elif operation == "duplicate":
            store.set_route("proxy", "api", "web", {})
        else:
            store.set_route("proxy", "api", "api", {}, enabled=1)
    assert store.snapshot is before
    assert not store.undo()


def test_route_edits_cannot_be_applied_to_tcp_service(feature_dir):
    store = make_store(feature_dir, source="enable = []\n[tcp]\n")
    with pytest.raises(ValueError, match="socks5"):
        store.set_route("tcp", None, "api", route())


def test_all_edit_kinds_are_undoable_and_redoable_without_disk_changes(feature_dir):
    store = make_store(feature_dir)
    original = store.path.read_bytes()
    texts = [store.text]
    operations = [
        lambda: store.set_verbose(True),
        lambda: store.set_group(None, "team", ["proxy"]),
        lambda: store.toggle_service("proxy"),
        lambda: store.set_route("proxy", "api", "renamed", {}),
        lambda: store.toggle_route("proxy", "renamed"),
        lambda: store.delete_route("proxy", "web"),
        lambda: store.delete_group("team"),
        lambda: store.delete_service("proxy"),
    ]
    for operation in operations:
        operation()
        texts.append(store.text)
    for expected in reversed(texts[:-1]):
        assert store.undo()
        assert store.text == expected
    assert not store.undo()
    assert not store.dirty
    for expected in texts[1:]:
        assert store.redo()
        assert store.text == expected
    assert not store.redo()
    assert store.path.read_bytes() == original


def test_noop_edits_keep_redo_but_new_changes_clear_it(feature_dir):
    store = make_store(feature_dir)
    store.set_verbose(True)
    assert store.undo()
    cached = store.snapshot
    store.set_verbose(False)
    store.restore_text(store.text)
    assert store.snapshot is cached
    assert store.redo()
    assert store.undo()
    store.set_group(None, "team", ["proxy"])
    assert not store.redo()


def test_memory_history_is_bounded_and_independent_of_disk_history(feature_dir):
    store = make_store(feature_dir, source="enable = []\n")
    for i in range(config_module.EDIT_HISTORY_LIMIT + 7):
        store.restore_text(f"enable = [] # edit {i}\n")
    undone = 0
    while store.undo():
        undone += 1
    assert undone == config_module.EDIT_HISTORY_LIMIT
    assert not (feature_dir / ".kiri-history").exists()


def test_restore_text_keeps_baseline_source_and_allows_semantic_errors(feature_dir):
    store = make_store(feature_dir)
    baseline = store._baseline_text
    source = store._source
    store.restore_text('enable = ["missing"] # invalid draft\n')
    assert store.snapshot.config is None
    assert store._baseline_text == baseline and store._source == source
    assert store.dirty
    assert store.path.read_bytes() == source
    assert "missing" in store.diff()
    assert store.undo() and not store.dirty
    assert store.redo() and store.snapshot.config is None
    before = store.snapshot
    with pytest.raises(ValueError):
        store.restore_text("enable = [")
    assert store.snapshot is before


def test_save_preserves_edit_history_and_updates_current_baseline(feature_dir):
    store = make_store(feature_dir)
    old = store.text
    store.set_verbose(True)
    changed = store.text
    store.save()
    assert not store.dirty
    assert store.undo() and store.text == old and store.dirty
    assert store.redo() and store.text == changed and not store.dirty
    assert store.undo()
    store.save()
    assert store.redo() and store.text == changed and store.dirty


def test_load_resets_memory_history_and_failed_load_clears_it(feature_dir):
    store = make_store(feature_dir)
    store.set_verbose(True)
    store.load()
    assert not store.undo() and not store.redo()
    store.set_verbose(True)
    store.path.write_text("enable = [", encoding="utf-8")
    with pytest.raises(ValueError):
        store.load()
    assert not store.undo() and not store.redo()


def test_failed_save_does_not_advance_baseline_or_create_backup(feature_dir, monkeypatch):
    store = make_store(feature_dir, history_limit=10)
    original = store.path.read_bytes()
    store.set_verbose(True)

    def fail_replace(*args):
        raise OSError("replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(config_module.os, "replace", fail_replace)
        with pytest.raises(OSError, match="replace failure"):
            store.save()
    assert store.path.read_bytes() == original and store.dirty
    assert store.history() == ()
    assert store.undo() and not store.dirty


def test_history_is_opt_in_and_first_file_creation_has_no_old_source(feature_dir):
    store = make_store(feature_dir, source=None, history_limit=10)
    assert store.history() == ()
    store.set_verbose(True)
    store.save()
    assert store.history() == ()
    assert not (feature_dir / ".kiri-history").exists()
    store.set_verbose(False)
    store.save()
    assert store.history()[0].read_bytes() == b"enable = []\nverbose = true\n"
    assert store.history_error == ""


@pytest.mark.parametrize(("limit", "expected"), [(2, 2), (10, 10), (50, 10)])
def test_disk_backups_keep_exact_old_bytes_newest_first_and_private(feature_dir, limit, expected):
    store = make_store(feature_dir, source="enable = []\n", history_limit=limit)
    store.path.chmod(0o640)
    originals = []
    for i in range(12):
        originals.append(store.path.read_bytes())
        store.restore_text(f"enable = [] # version {i}\n")
        store.save()
    backups = store.history()
    assert len(backups) == expected
    assert tuple(path.read_bytes() for path in backups) == tuple(reversed(originals[-expected:]))
    assert all(path.parent == feature_dir / ".kiri-history" / "features.toml" for path in backups)
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in backups)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o640
    assert not list(backups[0].parent.glob("*.tmp"))
    assert store.history_error == ""


def test_backups_are_isolated_by_config_name_and_survive_new_store(feature_dir):
    first = make_store(feature_dir, source="enable = []\n", history_limit=10)
    first.set_verbose(True)
    first.save()
    second_path = feature_dir / "second.toml"
    second_path.write_text("enable = [] # second\n", encoding="utf-8")
    second = ConfigStore(second_path, history_limit=10)
    second.load()
    second.set_verbose(True)
    second.save()
    assert first.history()[0].parent != second.history()[0].parent
    reloaded = ConfigStore(first.path)
    reloaded.load()
    assert reloaded.history() == first.history()


def test_backup_failure_does_not_report_committed_save_as_failure(feature_dir, monkeypatch):
    store = make_store(feature_dir, history_limit=10)
    store.set_verbose(True)
    expected = store.text
    with monkeypatch.context() as patch:
        def fail_backup(source):
            raise RuntimeError("backup unavailable")
        patch.setattr(store, "_backup_source", fail_backup)
        store.save()
    assert store.path.read_text(encoding="utf-8") == expected
    assert not store.dirty and store._source == expected.encode("utf-8")
    assert "backup unavailable" in store.history_error
    store.set_verbose(False)
    store.save()
    assert store.history_error == ""
    assert store.history()[0].read_text(encoding="utf-8") == expected


def test_history_directory_failure_is_nonfatal_after_save(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    (feature_dir / ".kiri-history").write_text("blocked", encoding="utf-8")
    store.set_verbose(True)
    store.save()
    assert store.history_error and not store.dirty
    assert tomllib.loads(store.path.read_text(encoding="utf-8"))["verbose"] is True


def test_restoring_history_changes_only_draft_and_remains_undoable(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    original = store.text
    store.set_verbose(True)
    store.save()
    saved = store.path.read_bytes()
    backup = store.history()[0]
    baseline = store._baseline_text
    store.restore_history(backup)
    assert store.text == original and store.dirty
    assert store.path.read_bytes() == saved and store._source == saved
    assert store._baseline_text == baseline
    assert len(store.history()) == 1
    assert store.undo() and not store.dirty
    assert store.redo() and store.dirty
    store.save()
    assert store.path.read_text(encoding="utf-8") == original
    assert store.history()[0].read_bytes() == saved


def test_restore_keeps_external_change_conflict_detection(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    store.set_verbose(True)
    store.save()
    backup = store.history()[0]
    external = store.path.read_bytes() + b"# external\n"
    store.path.write_bytes(external)
    store.restore_history(backup)
    with pytest.raises(ConfigConflictError):
        store.save()
    assert store.path.read_bytes() == external
    assert len(store.history()) == 1


def test_history_restore_rejects_outside_paths_and_symlinks(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    store.set_verbose(True)
    store.save()
    outside = feature_dir / "outside.toml"
    outside.write_text("enable = []\n", encoding="utf-8")
    link = store.history()[0].parent / "link.toml"
    link.symlink_to(outside)
    before = store.snapshot
    for path in (outside, link, link.parent / ".." / "outside.toml"):
        with pytest.raises(ValueError, match="历史目录"):
            store.restore_history(path)
    assert store.snapshot is before
    assert link not in store.history()


def test_history_directory_symlink_cannot_redirect_backups(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    other = feature_dir / "other"
    other.mkdir()
    (feature_dir / ".kiri-history").symlink_to(other, target_is_directory=True)
    store.set_verbose(True)
    store.save()
    assert store.history_error and not store.dirty
    assert list(other.iterdir()) == []
    with pytest.raises(ValueError, match="符号链接"):
        store.history()


@pytest.mark.parametrize("limit", [-1, True, "10", None])
def test_bad_history_limits_are_rejected(feature_dir, limit):
    with pytest.raises(ValueError, match="history_limit"):
        ConfigStore(feature_dir / "features.toml", history_limit=limit)


@pytest.mark.parametrize(("new_name", "legacy_name"), [("other", "default"), ("default", "legacy")])
def test_first_route_add_migrates_legacy_once_with_all_policies_and_comments(
        feature_dir, new_name, legacy_name):
    source = """# legacy config
enable = ["proxy"]
[proxy] # service note
listen_port = 18443
protocol = "socks5"
match_host = "OLD.Example." # legacy match
target_host = "192.0.2.1" # legacy target
target_port = 8443 # legacy port
mode = "tls" # legacy mode
gap_ms = 7 # legacy gap
desync = "oob" # legacy strategy
fallback_hosts = [
  "192.0.2.2", # legacy fallback
]
"""
    store = make_store(feature_dir, source=source)
    store.set_route("proxy", None, new_name, route(name=new_name, match_host="new.example"))
    service = store.validate().services[0]
    assert "match_host" not in store.data["proxy"]
    assert service.match_host is None
    legacy, added = service.routes
    assert legacy == RouteConfig(legacy_name, "old.example", "192.0.2.1", 8443,
                                 "tls", 7, "oob", True, ("192.0.2.2",))
    assert added.name == new_name and added.match_host == "new.example"
    for comment in ("# legacy config", "# service note", "# legacy match", "# legacy target",
                    "# legacy port", "# legacy mode", "# legacy gap", "# legacy strategy",
                    "# legacy fallback"):
        assert comment in store.text
    assert store.path.read_text(encoding="utf-8") == source
    migrated = store.text
    assert store.undo() and store.text == source
    assert not store.undo()
    assert store.redo() and store.text == migrated
    store.set_route("proxy", None, "third", route(name="third", match_host="third.example"))
    assert len(store.validate().services[0].routes) == 3


def test_failed_legacy_migration_keeps_original_snapshot_and_undo_empty(feature_dir):
    source = ('enable = ["proxy"]\n[proxy]\nlisten_port = 18443\nprotocol = "socks5"\n'
              'match_host = "api.example"\ntarget_host = "192.0.2.1"\ntarget_port = 443\n')
    store = make_store(feature_dir, source=source)
    before = store.snapshot
    with pytest.raises(ValueError, match="冲突"):
        store.set_route("proxy", None, "new", route())
    assert store.snapshot is before and not store.undo()
    assert store.path.read_text(encoding="utf-8") == source


def test_route_rename_retains_its_table_and_member_comments(feature_dir):
    store = make_store(feature_dir)
    store.set_route("proxy", "api", "renamed", {})
    for comment in ("# first route", "# name note", "# exact name", "# target note",
                    "# port note", "# route fallback"):
        assert comment in store.text
    assert store.validate().services[0].routes[0].name == "renamed"



def test_explicit_empty_routes_can_clear_rules_when_switching_to_tcp(feature_dir):
    store = make_store(feature_dir)
    fields = dict(listen_port=18443, target_host="primary.example", target_port=443,
                  protocol="tcp")
    before = store.snapshot
    with pytest.raises(ValueError, match="routes.*socks5"):
        store.set_service("proxy", "proxy", fields, True)
    assert store.snapshot is before
    store.set_service("proxy", "proxy", dict(fields, routes=[]), True)
    assert "routes" not in store.data["proxy"]
    assert store.validate().services[0].protocol == "tcp"
    assert store.undo() and len(store.validate().services[0].routes) == 2


def test_foreign_history_filename_only_sets_backup_diagnostic_after_commit(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    directory = feature_dir / ".kiri-history" / store.path.name
    directory.mkdir(parents=True)
    foreign = directory / "foreign.toml"
    foreign.write_text("enable = [] # foreign\n", encoding="utf-8")
    store.set_verbose(True)
    expected = store.text
    store.save()
    assert store.path.read_text(encoding="utf-8") == expected
    assert not store.dirty and store.history_error
    assert foreign.read_text(encoding="utf-8") == "enable = [] # foreign\n"


def test_nested_route_snapshots_stay_immutable_and_keep_original_data(feature_dir):
    store = make_store(feature_dir)
    before = store.snapshot
    with pytest.raises(TypeError):
        before.data["proxy"]["routes"][0]["enabled"] = False
    with pytest.raises(TypeError):
        before.data["proxy"]["routes"][0]["fallback_hosts"][0] = "192.0.2.99"
    store.toggle_route("proxy", "api")
    assert before.services["proxy"].routes[0].enabled
    assert not store.snapshot.services["proxy"].routes[0].enabled



@pytest.mark.parametrize("operation", ["edit", "rename", "toggle", "delete"])
def test_legacy_virtual_default_changes_migrate_once_and_preserve_policy(feature_dir, operation):
    source = """# virtual legacy
enable = ["proxy"]
[proxy] # original entry
listen_port = 18443
protocol = "socks5"
match_host = "OLD.Example." # exact legacy match
target_host = "192.0.2.1" # old upstream
target_port = 8443 # old port
mode = "tls" # old mode
gap_ms = 7 # old gap
desync = "oob" # old strategy
fallback_hosts = ["192.0.2.2"] # old fallback
"""
    store = make_store(feature_dir, source=source)
    before = store.snapshot
    _, _, virtual = store._route_data("proxy")
    assert len(virtual) == 1 and virtual[0]["name"] == "default"
    assert store.snapshot is before and store.text == source
    assert not store.undo()
    if operation in {"edit", "rename"}:
        store.set_route("proxy", "default", "renamed" if operation == "rename" else "default", {})
    elif operation == "toggle":
        store.toggle_route("proxy", "default")
    else:
        store.delete_route("proxy", "default")
    service = store.validate().services[0]
    assert "match_host" not in store.data["proxy"]
    if operation == "delete":
        assert service.routes == ()
    else:
        migrated, = service.routes
        assert migrated == RouteConfig(
            "renamed" if operation == "rename" else "default",
            "old.example", "192.0.2.1", 8443, "tls", 7, "oob",
            operation != "toggle", ("192.0.2.2",))
        assert "# exact legacy match" in store.text
    for comment in ("# virtual legacy", "# original entry", "# old upstream",
                    "# old port", "# old mode", "# old gap", "# old strategy", "# old fallback"):
        assert comment in store.text
    migrated_text = store.text
    assert store.path.read_text(encoding="utf-8") == source
    assert store.undo() and store.text == source
    assert not store.undo()
    assert store.redo() and store.text == migrated_text


@pytest.mark.parametrize("operation", ["edit", "toggle", "delete"])
def test_unknown_legacy_virtual_rule_does_not_migrate_or_record_history(feature_dir, operation):
    source = ('enable = ["proxy"]\n[proxy]\nlisten_port = 18443\nprotocol = "socks5"\n'
              'match_host = "api.example"\ntarget_host = "192.0.2.1"\ntarget_port = 443\n')
    store = make_store(feature_dir, source=source)
    before = store.snapshot
    with pytest.raises(ValueError, match="不存在"):
        if operation == "edit":
            store.set_route("proxy", "missing", "default", {})
        elif operation == "toggle":
            store.toggle_route("proxy", "missing")
        else:
            store.delete_route("proxy", "missing")
    assert store.snapshot is before and not store.undo()
    assert store.text == source



def broken_source_store(folder, source):
    store = make_store(folder, history_limit=10)
    store.set_verbose(True)
    store.save()
    backup, = store.history()
    store.path.write_bytes(source)
    with pytest.raises(ValueError):
        store.load()
    assert not store.loaded
    return store, backup


@pytest.mark.parametrize("source", [b"enable = [\n", b"enable = []\n# invalid \xff\n"],
                         ids=["toml-syntax", "invalid-utf8"])
def test_history_recovers_unloaded_broken_source_to_dirty_draft_without_disk_write(
        feature_dir, source):
    store, backup = broken_source_store(feature_dir, source)
    backups = store.history()
    store.restore_history(backup)
    assert store.loaded and not store.error and store.dirty
    assert store.validate().services[0].name == "proxy"
    assert store._source == source
    assert store._baseline_text == source.decode("utf-8", errors="replace")
    assert store.snapshot.baseline_data is store._baseline_data
    assert store.snapshot.baseline_data == ({"enable": ()} if b"\xff" in source else {})
    assert store.path.read_bytes() == source
    assert store.history() == backups
    assert store.text == SOURCE and store.diff()
    assert not store.undo() and not store.redo()
    store.set_verbose(True)
    assert store.undo() and store.text == SOURCE and store.dirty


@pytest.mark.parametrize("source", [b"enable = [\n", b"enable = []\n# invalid \xff\n"])
def test_recovered_save_keeps_both_conflict_checks_and_backs_up_exact_broken_bytes(
        feature_dir, source, monkeypatch):
    store, backup = broken_source_store(feature_dir, source)
    store.restore_history(backup)
    checks = []
    check_source = store._check_source

    def observed_check():
        checks.append(True)
        check_source()

    with monkeypatch.context() as patch:
        patch.setattr(store, "_check_source", observed_check)
        store.save()
    assert len(checks) == 2
    assert store.path.read_text(encoding="utf-8") == SOURCE
    assert not store.dirty
    assert store._source == SOURCE.encode("utf-8")
    assert store.history()[0].read_bytes() == source
    assert not store.history_error


@pytest.mark.parametrize("when", ["before-save", "before-replace"])
@pytest.mark.parametrize("source", [b"enable = [\n", b"enable = []\n# invalid \xff\n"])
def test_recovered_source_changes_are_rejected_before_save_or_replace(
        feature_dir, source, when, monkeypatch):
    store, backup = broken_source_store(feature_dir, source)
    store.restore_history(backup)
    baseline = store._baseline_text
    backups = store.history()
    external = b"enable = [] # changed after recovery\n"
    if when == "before-save":
        store.path.write_bytes(external)
        with pytest.raises(ConfigConflictError):
            store.save()
    else:
        fsync = config_module.os.fsync

        def change_after_flush(fd):
            fsync(fd)
            store.path.write_bytes(external)

        with monkeypatch.context() as patch:
            patch.setattr(config_module.os, "fsync", change_after_flush)
            with pytest.raises(ConfigConflictError):
                store.save()
    assert store.path.read_bytes() == external
    assert store._source == source and store._baseline_text == baseline and store.dirty
    assert store.history() == backups
    assert not tuple(feature_dir.glob(".features.toml.*.tmp"))


@pytest.mark.parametrize("backup_bytes", [b"enable = [", b"enable = []\n# bad \xff\n",
                                         b'enable = ["missing"]\n'])
def test_failed_history_recovery_leaves_unloaded_store_completely_unchanged(
        feature_dir, backup_bytes):
    source = b"enable = [\n"
    store, backup = broken_source_store(feature_dir, source)
    backup.write_bytes(backup_bytes)
    before = store.__dict__.copy()
    with pytest.raises(ValueError):
        store.restore_history(backup)
    assert store.__dict__ == before
    assert not store.loaded and store.snapshot is None
    assert store.path.read_bytes() == source


def test_history_recovery_read_or_snapshot_failure_does_not_initialize_store(feature_dir, monkeypatch):
    source = b"enable = [\n"
    store, backup = broken_source_store(feature_dir, source)
    before = store.__dict__.copy()

    def fail_read():
        raise PermissionError("source unreadable")

    def fail_snapshot(*args):
        raise RuntimeError("snapshot failure")

    for method, failure, error in (("_read_source", fail_read, PermissionError),
                                   ("_make_snapshot", fail_snapshot, RuntimeError)):
        with monkeypatch.context() as patch:
            patch.setattr(store, method, failure)
            with pytest.raises(error):
                store.restore_history(backup)
        assert store.__dict__ == before
        assert not store.loaded and store.path.read_bytes() == source


def test_invalid_utf8_recovery_stays_dirty_even_when_replacement_preview_matches_backup(feature_dir):
    recovered = "# damaged comment \ufffd\nenable = []\n"
    store = make_store(feature_dir, source=recovered, history_limit=10)
    store.set_verbose(True)
    store.save()
    backup, = store.history()
    source = b"# damaged comment \xff\nenable = []\n"
    store.path.write_bytes(source)
    with pytest.raises(ValueError):
        store.load()
    store.restore_history(backup)
    assert store.text == store._baseline_text == recovered
    assert store.dirty and store.path.read_bytes() == source
    store.set_verbose(True)
    assert store.undo() and store.dirty
    store.restore_text(store.text)
    assert store.dirty
    store.save()
    assert not store.dirty and store.path.read_bytes() == recovered.encode("utf-8")


def test_loaded_history_restore_keeps_allowing_semantically_invalid_drafts(feature_dir):
    store = make_store(feature_dir, history_limit=10)
    store.set_verbose(True)
    store.save()
    backup, = store.history()
    backup.write_text('enable = ["missing"]\n', encoding="utf-8")
    baseline, source = store._baseline_text, store._source
    store.restore_history(backup)
    assert store.loaded and store.snapshot.config is None and store.dirty
    assert store._baseline_text == baseline and store._source == source
    assert store.undo() and not store.dirty
