"""草稿文本 diff 的基线、格式、分组及只读行为回归。"""

from pathlib import Path

import pytest

import kiri_config as config_module
from kiri_config import ConfigConflictError, ConfigStore

from .helpers import make_store as make_config_store


def make_store(config_dir, source):
    return make_config_store(config_dir, source=source, filename="draft.toml")


def headers(store):
    return f"--- {store.path}\n+++ {store.path} (draft)\n"


def test_diff_requires_a_loaded_document(config_dir):
    store = ConfigStore(config_dir / "missing.toml")
    with pytest.raises(ValueError, match="配置尚未加载"):
        store.diff()
    assert not store.loaded
    assert list(config_dir.iterdir()) == []


@pytest.mark.parametrize("nested", [False, True])
def test_diff_missing_file_uses_loaded_default_without_creating_files(config_dir, nested):
    path = (config_dir / "missing" if nested else config_dir) / "draft.toml"
    store = ConfigStore(path)
    store.load()
    assert store.diff() == ""
    assert not store.dirty
    store.set_verbose(True)
    assert store.diff() == (
        headers(store) + "@@ -1,2 +1,2 @@\n"
        " enable = []\n-verbose = false\n+verbose = true\n")
    assert not path.exists()
    assert list(config_dir.iterdir()) == []


def test_diff_preserves_exact_spacing_comments_and_cached_snapshot(config_dir, monkeypatch):
    source = "# 配置说明\nenable  = [] # 启用列表\nverbose = false # 保留说明\n"
    store = make_store(config_dir, source)
    assert store.diff() == ""
    store.set_verbose(True)
    cached = store.snapshot
    document = store._document
    baseline = store._baseline_text
    baseline_data = store._baseline_data
    original_source = store._source
    expected = (
        headers(store) + "@@ -1,3 +1,3 @@\n"
        " # 配置说明\n enable  = [] # 启用列表\n"
        "-verbose = false # 保留说明\n+verbose = true # 保留说明\n")

    def unexpected(*args, **kwargs):
        pytest.fail("只读 diff 不应重读、序列化、解析、校验或保存缓存草稿")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", unexpected)
        patch.setattr(store._toml, "dumps", unexpected)
        patch.setattr(config_module, "parse_config", unexpected)
        patch.setattr(store, "_check_source", unexpected)
        patch.setattr(store, "save", unexpected)
        for _ in range(2):
            assert store.diff() == expected
            assert store.snapshot is cached
            assert store._document is document
            assert store._baseline_text == baseline
            assert store._baseline_data is baseline_data
            assert store._source == original_source
            assert store.dirty
    assert store.path.read_text(encoding="utf-8") == source


def test_diff_includes_service_edit_without_losing_inline_comments(config_dir):
    source = (
        'enable = ["one"] # selected\n[one] # service\nlisten_port = 8443\n'
        'target_host = "old.example.invalid"\ntarget_port  = 443 # port\n')
    store = make_store(config_dir, source)
    values = dict(store.data["one"])
    values["target_port"] = 9443
    store.set_service("one", "one", values, True)
    assert store.diff() == (
        headers(store) + "@@ -2,4 +2,4 @@\n"
        " [one] # service\n listen_port = 8443\n"
        ' target_host = "old.example.invalid"\n'
        "-target_port  = 443 # port\n+target_port  = 9443 # port\n")
    assert store.path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize("ending", ["\n", "\r\n", ""], ids=["lf", "crlf", "no-newline"])
def test_diff_retains_line_endings_and_marks_missing_final_newline(config_dir, ending):
    source = "enable = []\nverbose = false # note" + ending
    store = make_store(config_dir, source)
    store.set_verbose(True)
    old = "-verbose = false # note" + ending
    new = "+verbose = true # note" + ending
    if not ending:
        marker = "\n\\ No newline at end of file\n"
        old += marker
        new += marker
    assert store.diff() == (
        headers(store) + "@@ -1,2 +1,2 @@\n enable = []\n" + old + new)
    assert store.path.read_bytes() == source.encode("utf-8")


def test_diff_missing_newline_separates_removed_line_from_added_lines(config_dir):
    store = make_store(config_dir, "enable = []")
    store.set_verbose(True)
    assert store.diff() == (
        headers(store) + "@@ -1 +1,2 @@\n"
        "-enable = []\n\\ No newline at end of file\n"
        "+enable = []\n+verbose = true\n")
    assert store.path.read_bytes() == b"enable = []"


def test_diff_save_resets_baseline_and_later_edits_compare_to_saved_text(config_dir):
    store = make_store(config_dir, "enable = []\nverbose = false # note\n")
    store.path.chmod(0o640)
    store.set_verbose(True)
    first = store.diff()
    assert "-verbose = false # note\n+verbose = true # note\n" in first
    store.save()
    saved = store.snapshot
    assert store.diff() == ""
    assert store.snapshot is saved
    assert not store.dirty
    assert store.path.stat().st_mode & 0o777 == 0o640
    store.set_verbose(False)
    assert store.diff() == (
        headers(store) + "@@ -1,2 +1,2 @@\n enable = []\n"
        "-verbose = true # note\n+verbose = false # note\n")
    assert store.path.read_text(encoding="utf-8") == "enable = []\nverbose = true # note\n"


def test_diff_external_changes_still_conflict_and_reload_replaces_baseline(config_dir):
    store = make_store(config_dir, "enable = []\nverbose = false # original\n")
    store.set_verbose(True)
    pending = store.diff()
    external = "# external\nenable = []\nverbose = true # external\n"
    store.path.write_text(external, encoding="utf-8")
    assert store.diff() == pending
    with pytest.raises(ConfigConflictError):
        store.save()
    assert store.diff() == pending
    assert store.dirty
    assert store.path.read_text(encoding="utf-8") == external
    store.load()
    assert store.diff() == ""
    assert not store.dirty
    store.set_verbose(False)
    assert store.diff() == (
        headers(store) + "@@ -1,3 +1,3 @@\n # external\n enable = []\n"
        "-verbose = true # external\n+verbose = false # external\n")
    assert store.path.read_text(encoding="utf-8") == external


@pytest.mark.parametrize(("operation", "removed", "added"), [
    ("create", None, 'ops = ["two"]'),
    ("rename", 'uu = ["one", "two"] # group note',
     'team = ["one", "two"] # group note'),
    ("reorder", 'uu = ["one", "two"] # group note',
     'uu = ["two","one"] # group note'),
    ("delete", 'uu = ["one", "two"] # group note', None),
])
def test_diff_shows_group_metadata_even_when_runtime_config_is_unchanged(
        config_dir, operation, removed, added):
    source = (
        'enable = []\n[groups]\nuu = ["one", "two"] # group note\n'
        '[one]\n[two]\n')
    store = make_store(config_dir, source)
    original_config = store.validate()
    if operation == "create":
        store.set_group(None, "ops", ["two"])
    elif operation == "rename":
        store.set_group("uu", "team", ["one", "two"])
    elif operation == "reorder":
        store.set_group("uu", "uu", ["two", "one"])
    else:
        store.delete_group("uu")
    diff = store.diff()
    assert diff.startswith(headers(store))
    if removed is not None:
        assert "\n-" + removed + "\n" in diff
    if added is not None:
        assert "\n+" + added + "\n" in diff
    assert store.validate() == original_config
    assert store.enabled == []
    assert store.dirty
    assert store.path.read_text(encoding="utf-8") == source


def test_diff_service_rename_includes_synchronized_group_references(config_dir):
    store = make_store(config_dir, 'enable = []\n[groups]\nuu = ["one"]\n[one]\n')
    store.set_service("one", "renamed", {}, False)
    diff = store.diff()
    assert '-uu = ["one"]\n' in diff
    assert '+uu = ["renamed"]\n' in diff
    assert "-[one]\n" in diff
    assert "+[renamed]\n" in diff
    assert store.groups["uu"] == ("renamed",)


def test_diff_is_available_for_semantically_invalid_draft(config_dir):
    source = 'enable = ["one"]\nverbose = false\n[one]\n'
    store = make_store(config_dir, source)
    assert store.snapshot.config is None
    assert store.diff() == ""
    store.set_verbose(True)
    snapshot = store.snapshot
    assert snapshot.config is None
    assert "缺少字段" in snapshot.error
    assert "-verbose = false\n+verbose = true\n" in store.diff()
    assert store.snapshot is snapshot
    assert store.path.read_text(encoding="utf-8") == source
