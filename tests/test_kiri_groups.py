"""分组配置回归；不启动服务、不访问网络，临时文件仅位于项目内。"""

from collections.abc import Mapping
import stat
import tomllib

import pytest

import kiri_config as config_module
from kiri_config import ConfigConflictError, ConfigStore, parse_config

from .helpers import make_store as make_config_store


SERVICES = (
    '\n[service1]\nlisten_port = 8101\ntarget_host = "one.example"\ntarget_port = 443\n'
    '\n[service2]\nlisten_port = 8102\ntarget_host = "two.example"\ntarget_port = 443\n'
    '\n[service3]\nlisten_port = 8103\ntarget_host = "three.example"\ntarget_port = 443\n'
)
BASE = '# 配置注释\nenable = ["service3"] # 启用顺序\nverbose = false\n'


def make_store(folder, groups="", *, enabled='["service3"]'):
    return make_config_store(
        folder, filename="groups.toml",
        source=BASE.replace('["service3"]', enabled) + groups + SERVICES)


def service_values():
    return dict(listen_port=8101, target_host="one.example", target_port=443)


@pytest.fixture
def group_data():
    return dict(
        enable=["service1"],
        service1=service_values(),
        service2={},               # 禁用服务可以尚未填完整
        service3=dict(listen_port=8103, target_host="three.example", target_port=443),
    )


def test_old_config_has_no_group_metadata_or_runtime_change(config_dir, group_data):
    expected = parse_config(group_data)
    assert expected.services[0].name == "service1"
    store = make_store(config_dir)
    assert store.groups == {}
    assert store.snapshot.groups is store.groups
    assert store.snapshot.names == ("service1", "service2", "service3")
    assert "groups" not in store.data
    assert "groups" in config_module.ROOT_FIELDS


@pytest.mark.parametrize("groups", [
    {},
    {"empty": []},
    {"uu": ["service1", "service2"]},
    {"uu": ("service2", "service1"), "overlap": ["service2", "service3"]},
    {"service1": ["service1"], "enable": [], "verbose": [], "groups": []},
])
def test_parse_groups_only_adds_metadata(group_data, groups):
    expected = parse_config(group_data)
    assert parse_config(dict(group_data, groups=groups)) == expected


@pytest.mark.parametrize("groups", [
    None, [], "", 0, True,
    {"": []}, {" ": []}, {1: []},
    {"uu": "service1"}, {"uu": None}, {"uu": True}, {"uu": {}},
    {"uu": {"service1"}},
    {"uu": [1]}, {"uu": [True]}, {"uu": [None]}, {"uu": [{}]},
    {"uu": [""]}, {"uu": [" "]},
    {"uu": ["service1", "service1"]},
    {"uu": ["missing"]}, {"uu": ["enable"]},
    {"uu": ["verbose"]}, {"uu": ["groups"]},
])
def test_parse_groups_rejects_invalid_metadata(group_data, groups):
    with pytest.raises(ValueError, match="groups"):
        parse_config(dict(group_data, groups=groups))


def test_group_reference_requires_service_table(group_data):
    group_data.update(groups={"uu": ["service2"]}, service2=42)
    with pytest.raises(ValueError, match="service2"):
        parse_config(group_data)


def test_groups_cannot_be_enabled_as_a_service(group_data):
    group_data.update(enable=["groups"], groups={"uu": ["service1"]})
    with pytest.raises(ValueError, match="enable.*groups"):
        parse_config(group_data)


@pytest.mark.parametrize("groups", [
    '[groups]\nuu = "service1"\n',
    '[groups]\nuu = ["service1", "service1"]\n',
    '[groups]\nuu = ["missing"]\n',
    '[groups]\nuu = ["groups"]\n',
    '[groups]\n"" = []\n',
    'groups = []\n',
])
def test_load_config_validates_group_semantics(config_dir, groups):
    store = make_store(config_dir, groups)
    assert store.loaded
    assert store.snapshot.config is None
    with pytest.raises(ValueError, match="groups.toml.*groups"):
        config_module.load_config(store.path)


def test_group_snapshot_is_readonly_and_invalidated_with_draft(config_dir):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1"]\n')
    original = store.snapshot
    assert isinstance(original.groups, Mapping)
    with pytest.raises(TypeError):
        original.groups["uu"] = ("service2",)
    with pytest.raises(TypeError):
        original.groups["uu"][0] = "service2"
    store.set_group("uu", "renamed", ("service2", "service1"))
    edited = store.snapshot
    assert edited is not original
    assert edited.groups == {"renamed": ("service2", "service1")}
    assert original.groups == {"uu": ("service1",)}
    assert original.data["groups"] == {"uu": ("service1",)}
    assert edited.dirty
    store.save()
    assert store.groups is store.snapshot.groups
    assert not store.dirty
    assert edited.dirty
    assert store.snapshot.baseline_data == store.snapshot.data


def test_semantically_invalid_groups_remain_visible_and_repairable(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nuu = ["service1", 42, "missing", "service1", "groups"]\n'
        'broken = 42\n" " = ["service2"]\nnested = {inside = "service1"}\n'))
    assert store.snapshot.config is None
    assert "groups" in store.snapshot.error
    assert store.groups == {
        "uu": ("service1", "missing", "service1", "groups"),
        "broken": (), " ": ("service2",), "nested": (),
    }
    assert "groups" not in store.names
    store.set_group("uu", "uu", ["service1"])
    store.set_group("broken", "fixed", ["service2"])
    store.set_group(" ", "named", ["service2"])
    store.delete_group("nested")
    assert store.groups == {
        "uu": ("service1",), "fixed": ("service2",), "named": ("service2",),
    }
    assert [service.name for service in store.validate().services] == ["service3"]


@pytest.mark.parametrize("root_value", ['"broken"', "[]", "42", "false"])
def test_new_group_repairs_invalid_groups_root(config_dir, root_value):
    store = make_store(config_dir, f"groups = {root_value}\n")
    assert not store.groups
    assert store.snapshot.config is None
    store.set_group(None, "uu", ["service1"])
    assert store.groups == {"uu": ("service1",)}
    assert store.validate().services[0].name == "service3"


def test_group_with_nested_invalid_members_can_be_repaired(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nuu = ["service1", {name = "service2"}, ["service3"], false]\n'))
    assert store.groups["uu"] == ("service1",)
    assert store.snapshot.config is None
    store.set_group("uu", "uu", ["service1", "service2"])
    assert store.groups["uu"] == ("service1", "service2")
    assert store.validate().services[0].name == "service3"


def test_empty_group_in_missing_file_is_only_persisted_on_save(config_dir):
    path = config_dir / "new.toml"
    store = ConfigStore(path)
    store.load()
    store.set_group(None, "empty", ())
    edited = store.snapshot
    store.toggle_group("empty")
    assert store.snapshot is edited
    assert store.groups == {"empty": ()}
    assert not path.exists()
    store.save()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert tomllib.loads(path.read_text(encoding="utf-8"))["groups"] == {"empty": []}
    store.load()
    assert store.groups == {"empty": ()}
    assert not store.dirty


def test_group_create_edit_and_service_namespace_are_independent(config_dir):
    store = make_store(config_dir)
    on_disk = store.path.read_bytes()
    config = store.validate()
    store.set_group(None, "service1", ["service2", "service1"])
    store.set_group(None, "enable", [])
    store.set_group(None, "groups", [])
    assert store.groups == {
        "service1": ("service2", "service1"), "enable": (), "groups": (),
    }
    assert store.enabled == ["service3"]
    assert store.validate() == config
    assert store.path.read_bytes() == on_disk
    store.set_group("service1", "service1", ["service1"])
    assert store.groups["service1"] == ("service1",)
    assert store.validate() == config
    assert "groups" not in store.names


@pytest.mark.parametrize(("old_name", "name", "members"), [
    (None, "", []), (None, " ", []), (None, None, []),
    (None, "new", "service1"), (None, "new", None),
    (None, "new", ["service1", "service1"]),
    (None, "new", ["missing"]), (None, "new", ["groups"]),
    (None, "new", ["enable"]), (None, "new", ["verbose"]),
    (None, "new", [42]), (None, "new", [""]),
    (None, "uu", []),
    ("missing", "new", []),
    ("uu", "other", ["service1"]),
])
def test_invalid_group_edit_never_mutates_document(config_dir, old_name, name, members):
    store = make_store(config_dir, (
        '\n[groups]\nuu = ["service1"]\nother = ["service2"]\n'))
    before = store.snapshot
    on_disk = store.path.read_bytes()
    with pytest.raises(ValueError):
        store.set_group(old_name, name, members)
    assert store.snapshot is before
    assert store.text == before.text
    assert store.path.read_bytes() == on_disk
    assert not store.dirty


def test_failed_group_edit_does_not_publish_partial_document(config_dir, monkeypatch):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1"]\n')
    before = store.snapshot

    def fail(document, old_name, name):
        del document["groups"][old_name]
        raise ValueError("edit failed")

    monkeypatch.setattr(store, "_rename_group", fail)
    with pytest.raises(ValueError, match="edit failed"):
        store.set_group("uu", "renamed", ["service1"])
    assert store.snapshot is before
    assert store.groups == {"uu": ("service1",)}


def test_group_rename_preserves_order_comments_and_member_formatting(config_dir):
    store = make_store(config_dir, (
        '\n[groups] # 分组注释\nfirst = []\n'
        '# uu 分组说明\nuu  = [\n'
        '  "service1", # 成员一\n  "service2", # 成员二\n'
        '] # 行尾注释\nlast = ["service3"]\n'))
    before = store.text
    store.set_group("uu", "renamed", ["service1", "service2"])
    assert store.text == before.replace("uu  =", "renamed  =")
    assert tuple(store.groups) == ("first", "renamed", "last")
    store.set_group("renamed", "工作组 B", ["service1", "service2"])
    assert tuple(store.groups) == ("first", "工作组 B", "last")
    assert store.groups["工作组 B"] == ("service1", "service2")
    store.save()
    store.load()
    assert tuple(store.groups) == ("first", "工作组 B", "last")


def test_group_edit_preserves_unmodified_member_comments(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nuu = [\n'
        '  "service1", # keep one\n'
        '  "service2", # keep two\n'
        '] # keep group\n'))
    store.set_group("uu", "uu", ["service2", "service3"])
    assert store.groups == {"uu": ("service2", "service3")}
    assert '"service2", # keep two' in store.text
    assert "# keep group" in store.text


def test_group_reorder_preserves_member_inline_comments(config_dir):
    path = config_dir / "groups.toml"
    source = (
        'enable = []\n[groups]\nuu = [\n'
        '  "one", # first\n  "two", # second\n]\n[one]\n[two]\n')
    path.write_text(source, encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    store.set_group("uu", "uu", ["two", "one"])
    text = store.text
    assert tomllib.loads(text)["groups"]["uu"] == ["two", "one"]
    assert '"one", # first' in text
    assert '"two", # second' in text
    assert text.count("# first") == text.count("# second") == 1
    assert path.read_text(encoding="utf-8") == source
    store.save()
    store.load()
    assert store.groups["uu"] == ("two", "one")
    assert store.text == text


@pytest.mark.parametrize("members", [
    ["service1", "service3", "service2"],
    ["service2", "service1", "service3"],
    ["service2", "service3", "service1"],
    ["service3", "service1", "service2"],
    ["service3", "service2", "service1"],
])
def test_group_reorder_and_rename_preserves_literals_and_standalone_comments(
        config_dir, members):
    store = make_store(config_dir, (
        '\n[groups] # groups\nbefore = []\n'
        '# group heading\nuu = [\n'
        '  # array heading\n'
        '  "service1", # first\n'
        '  # middle comment\n'
        "  'service2', # second\n"
        '  "service3", # third\n'
        '  # array ending\n'
        '] # members\nlast = []\n'))
    store.set_group("uu", "renamed", members)
    text = store.text
    parsed = tomllib.loads(text)
    assert parsed["groups"]["renamed"] == members
    assert tuple(store.groups) == ("before", "renamed", "last")
    for literal, comment in [
        ('"service1"', "# first"), ("'service2'", "# second"), ('"service3"', "# third"),
    ]:
        assert text.count(comment) == 1
        assert literal in next(line for line in text.splitlines() if comment in line)
    comments = ["# array heading", "# middle comment", "# array ending"]
    assert all(text.count(comment) == 1 for comment in comments)
    assert [text.index(comment) for comment in comments] == sorted(
        text.index(comment) for comment in comments)
    assert all(comment in text for comment in ["# groups", "# group heading", "# members"])
    store.save()
    store.load()
    assert store.groups["renamed"] == tuple(members)
    assert store.text == text


@pytest.mark.parametrize("array", [
    '["service1", \'service2\', # second\n "service3"]',
    '[\n "service1", # first\n \'service2\', # second\n "service3" # third\n]',
    '[\n "service1"\n , \'service2\' # second\n , "service3" # third\n]',
])
def test_group_reorder_keeps_toml_valid_with_mixed_comment_and_comma_layouts(
        config_dir, array):
    store = make_store(config_dir, f'\n[groups]\nuu = {array}\n')
    members = ["service2", "service3", "service1"]
    store.set_group("uu", "uu", members)
    text = store.text
    assert tomllib.loads(text)["groups"]["uu"] == members
    assert text.count("# second") == 1
    assert "'service2'" in next(line for line in text.splitlines() if "# second" in line)
    for comment in ("# first", "# third"):
        assert text.count(comment) == array.count(comment)
    store.save()
    assert config_module.load_config(store.path) == store.validate()


@pytest.mark.parametrize("members", [
    ["service3", "service4", "service1"],
    ["service4", "service3", "service1", "service2"],
])
def test_group_reorder_with_add_and_delete_keeps_retained_comments(config_dir, members):
    store = make_store(config_dir, (
        '\n[groups]\nuu = [\n'
        '  "service1", # first\n'
        '  "service2", # second\n'
        '  "service3", # third\n'
        ']\n'))
    store.set_service(None, "service4", {}, False)
    store.set_group("uu", "uu", members)
    text = store.text
    assert tomllib.loads(text)["groups"]["uu"] == members
    for member, comment in [
        ("service1", "# first"), ("service2", "# second"), ("service3", "# third"),
    ]:
        assert text.count(comment) == int(member in members)
        if member in members:
            assert member in next(line for line in text.splitlines() if comment in line)
    store.save()
    store.load()
    assert store.groups["uu"] == tuple(members)


def test_shared_array_editor_preserves_enable_comments_when_reordered(config_dir):
    store = make_store(config_dir, enabled=(
        '[\n  "service1", # first\n  "service2", # second\n  "service3", # third\n]'))
    document = store._edit()
    members = ["service3", "service2", "service1"]
    store._set_array(document, "enable", members)
    store._update(document)
    text = store.text
    assert tomllib.loads(text)["enable"] == members
    assert [service.name for service in store.validate().services] == members
    for member, comment in [
        ("service1", "# first"), ("service2", "# second"), ("service3", "# third"),
    ]:
        assert text.count(comment) == 1
        assert member in next(line for line in text.splitlines() if comment in line)
    store.save()
    assert config_module.load_config(store.path) == store.validate()


def test_delete_group_preserves_services_and_enable(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nuu = ["service1", "service3"]\n'
        'overlap = ["service3"]\n'))
    before = store.snapshot
    store.delete_group("uu")
    assert store.groups == {"overlap": ("service3",)}
    assert store.names == list(before.names)
    assert store.enabled == list(before.enabled)
    assert store.validate() == before.config
    store.delete_group("overlap")
    assert store.groups == {}
    assert "groups" in store.data
    assert store.validate() == before.config


@pytest.mark.parametrize(("enabled", "expected"), [
    ("[]", ["service2", "service1"]),
    ('["service1"]', ["service1", "service2"]),
    ('["service3", "service1"]', ["service3", "service1", "service2"]),
    ('["service1", "service2", "service3"]', ["service3"]),
    ('["service2", "service3", "service1"]', ["service3"]),
])
def test_group_toggle_enables_all_when_partial_and_disables_when_all(
        config_dir, enabled, expected):
    store = make_store(config_dir, '\n[groups]\nuu = ["service2", "service1"]\n',
                       enabled=enabled)
    before = store.path.read_bytes()
    store.toggle_group("uu")
    assert store.enabled == expected
    assert store.groups == {"uu": ("service2", "service1")}
    assert store.path.read_bytes() == before


def test_group_enable_preserves_order_and_idempotent_operations_reuse_snapshot(config_dir):
    store = make_store(config_dir, '\n[groups]\nuu = ["service2", "service1"]\n',
                       enabled='["service1", "service3"]')
    store.set_group_enabled("uu", True)
    assert store.enabled == ["service1", "service3", "service2"]
    enabled = store.snapshot
    store.set_group_enabled("uu", True)
    assert store.snapshot is enabled
    store.set_group_enabled("uu", False)
    assert store.enabled == ["service3"]
    disabled = store.snapshot
    store.set_group_enabled("uu", False)
    assert store.snapshot is disabled


@pytest.mark.parametrize("operation", ["toggle", True, False])
def test_empty_group_operation_is_noop(config_dir, operation):
    store = make_store(config_dir, '\n[groups]\nempty = []\n')
    before = store.snapshot
    if operation == "toggle":
        store.toggle_group("empty")
    else:
        store.set_group_enabled("empty", operation)
    assert store.snapshot is before
    assert not store.dirty
    assert store.enabled == ["service3"]


@pytest.mark.parametrize("action", ["delete", "toggle", "enable", "disable", "bad_bool"])
def test_invalid_group_operation_preserves_snapshot(config_dir, action):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1"]\n')
    before = store.snapshot
    with pytest.raises(ValueError):
        if action == "delete":
            store.delete_group("missing")
        elif action == "toggle":
            store.toggle_group("missing")
        elif action == "bad_bool":
            store.set_group_enabled("uu", 1)
        else:
            store.set_group_enabled("missing", action == "enable")
    assert store.snapshot is before


@pytest.mark.parametrize("members", ['["missing"]', '["service1", 42]', "42"])
def test_invalid_group_cannot_change_enabled_list(config_dir, members):
    store = make_store(config_dir, f'\n[groups]\nuu = {members}\n')
    before = store.snapshot
    with pytest.raises(ValueError, match="groups"):
        store.toggle_group("uu")
    assert store.snapshot is before
    with pytest.raises(ValueError, match="groups"):
        store.set_group_enabled("uu", False)
    assert store.snapshot is before
    store.delete_group("uu")             # 可以删除并修复无效分组
    assert store.validate().services[0].name == "service3"


def test_overlapping_groups_and_individual_service_overrides(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nuu = ["service1", "service2"]\n'
        'overlap = ["service2", "service3"]\n'), enabled="[]")
    metadata = store.groups
    store.set_group_enabled("uu", True)
    store.set_group_enabled("overlap", True)
    assert store.enabled == ["service1", "service2", "service3"]
    store.toggle_service("service2")
    assert store.enabled == ["service1", "service3"]
    store.toggle_group("uu")             # 部分启用时，补全缺失成员
    assert store.enabled == ["service1", "service3", "service2"]
    store.set_group_enabled("overlap", False)
    assert store.enabled == ["service1"]
    store.toggle_service("service2")
    assert store.enabled == ["service1", "service2"]
    store.toggle_group("uu")             # 全部启用时，停用所有成员
    assert store.enabled == []
    assert store.groups == metadata
    assert set(store.data) == {"enable", "verbose", "groups", "service1", "service2", "service3"}


def test_incomplete_disabled_group_member_can_be_drafted_but_not_applied(config_dir):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1", "unfinished"]\n')
    store.set_service(None, "unfinished", {}, False)
    assert store.validate().services[0].name == "service3"
    on_disk = store.path.read_bytes()
    store.set_group_enabled("uu", True)
    assert store.enabled == ["service3", "service1", "unfinished"]
    assert store.snapshot.config is None
    with pytest.raises(ValueError, match="unfinished.*缺少字段"):
        store.validate()
    with pytest.raises(ValueError, match="unfinished"):
        store.save()
    assert store.path.read_bytes() == on_disk
    store.toggle_service("unfinished")
    assert [service.name for service in store.validate().services] == ["service3", "service1"]


def test_service_rename_updates_all_groups_without_renaming_group_names(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nservice1 = ["service1"]\n'
        'uu = [\n  "service1", # one\n  "service2", # two\n]\n'
        'overlap = ["service3", "service1"]\nempty = []\n'),
        enabled='["service1", "service3"]')
    on_disk = store.path.read_bytes()
    store.set_service("service1", "renamed", service_values(), True)
    assert store.enabled == ["renamed", "service3"]
    assert store.groups == {
        "service1": ("renamed",), "uu": ("renamed", "service2"),
        "overlap": ("service3", "renamed"), "empty": (),
    }
    assert '"renamed", # one' in store.text
    assert '"service2", # two' in store.text
    assert store.path.read_bytes() == on_disk


def test_service_delete_removes_all_references_and_retains_empty_groups(config_dir):
    store = make_store(config_dir, (
        '\n[groups]\nservice1 = ["service1"]\n'
        'uu = [\n  "service1", # one\n  "service2", # keep two\n]\n'
        'overlap = ["service3", "service1"]\nempty = []\n'),
        enabled='["service1", "service3"]')
    store.delete_service("service1")
    assert store.enabled == ["service3"]
    assert store.groups == {
        "service1": (), "uu": ("service2",), "overlap": ("service3",), "empty": (),
    }
    assert '"service2", # keep two' in store.text
    assert store.validate().services[0].name == "service3"
    store.save()
    store.load()
    assert store.groups["service1"] == ()


def test_service_name_groups_is_reserved_without_draft_mutation(config_dir):
    store = make_store(config_dir)
    before = store.snapshot
    with pytest.raises(ValueError, match="groups"):
        store.set_service(None, "groups", service_values(), False)
    assert store.snapshot is before


def test_unchanged_group_reads_and_save_reuse_cached_snapshot(config_dir, monkeypatch):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1", "service2"]\n')
    store.set_group(None, "other", ["service2"])
    cached = store.snapshot

    def unexpected(*args, **kwargs):
        pytest.fail("分组草稿不变时不应重新生成快照")

    monkeypatch.setattr(store._toml, "dumps", unexpected)
    monkeypatch.setattr(config_module.tomllib, "loads", unexpected)
    monkeypatch.setattr(config_module, "parse_config", unexpected)
    for _ in range(3):
        assert store.snapshot is cached
        assert store.groups is cached.groups
        assert store.groups["uu"] == ("service1", "service2")
        assert store.text == cached.text
        assert store.validate() == cached.config
    store.save()
    assert store.groups is cached.groups
    assert not store.dirty


def test_unchanged_group_edit_does_not_invalidate_snapshot(config_dir):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1", "service2"]\n')
    cached = store.snapshot
    store.set_group("uu", "uu", ("service1", "service2"))
    assert store.snapshot is cached
    assert not store.dirty


def test_group_changes_roundtrip_with_comments_permissions_and_service_order(config_dir):
    store = make_store(config_dir, (
        '\n[groups] # grouping\n'
        '# user group\nuu = ["service2", "service1"] # members\n'
        'empty = [] # empty\n'))
    store.path.chmod(0o640)
    store.set_group("uu", "renamed", ["service2", "service1"])
    store.set_group_enabled("renamed", True)
    store.save()
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o640
    text = store.path.read_text(encoding="utf-8")
    assert all(comment in text for comment in [
        "# 配置注释", "# 启用顺序", "# grouping", "# user group", "# members", "# empty",
    ])
    parsed = tomllib.loads(text)
    assert parsed["groups"] == {"renamed": ["service2", "service1"], "empty": []}
    assert parsed["enable"] == ["service3", "service2", "service1"]
    assert config_module.load_config(store.path) == store.validate()
    store.load()
    assert not store.dirty
    assert store.groups == {"renamed": ("service2", "service1"), "empty": ()}


def test_group_save_detects_external_change(config_dir):
    store = make_store(config_dir, '\n[groups]\nuu = ["service1"]\n')
    store.set_group("uu", "uu", ["service1", "service2"])
    external = store.path.read_bytes() + b"\n# external\n"
    store.path.write_bytes(external)
    with pytest.raises(ConfigConflictError):
        store.save()
    assert store.path.read_bytes() == external
    assert store.dirty
    assert store.groups == {"uu": ("service1", "service2")}


def test_group_save_failure_preserves_disk_and_cleans_temporary_file(config_dir, monkeypatch):
    store = make_store(config_dir)
    before = store.path.read_bytes()
    store.set_group(None, "uu", ["service1"])

    def fail_replace(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(config_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        store.save()
    assert store.path.read_bytes() == before
    assert list(config_dir.iterdir()) == [store.path]
    assert store.groups == {"uu": ("service1",)}
    assert store.dirty


@pytest.mark.parametrize("root", [
    'groups = {first = [], uu = ["service1"], last = []}\n',
    'groups.first = []\ngroups.uu = ["service1"]\ngroups.last = []\n',
])
def test_inline_and_dotted_group_tables_remain_editable(config_dir, root):
    store = make_store(config_dir, root)
    store.set_group("uu", "renamed", ["service1"])
    store.set_group_enabled("renamed", True)
    assert tuple(store.groups) == ("first", "renamed", "last")
    assert store.enabled == ["service3", "service1"]
    store.save()
    assert config_module.load_config(store.path) == store.validate()
    assert store.names == ["service1", "service2", "service3"]
