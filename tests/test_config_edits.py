"""配置编辑的幂等、修复和校验顺序回归；不启动服务。"""

import pytest

from kiri_config import ConfigStore

from .helpers import make_store


def no_edit(*args, **kwargs):
    pytest.fail("相同设置不应复制文档或使缓存快照失效")


@pytest.mark.parametrize(("enabled", "method", "args"), [
    ('["two", "one"]', "set_all_enabled", (True,)),
    ("[]", "set_all_enabled", (False,)),
    ('["two", "one"]', "set_group_enabled", ("uu", True)),
    ("[]", "set_group_enabled", ("uu", False)),
    ('["two"]', "set_group_enabled", ("empty", True)),
    ('["two"]', "set_group_enabled", ("empty", False)),
    ('["two"]', "toggle_group", ("empty",)),
])
@pytest.mark.parametrize("dirty", [False, True])
def test_enable_noops_preserve_document_snapshot_and_diff(
        config_dir, monkeypatch, enabled, method, args, dirty):
    source = (
        f"enable = {enabled} # order\nverbose = false\n"
        '[groups]\nuu = ["one", "two"] # members\nempty = []\n[one]\n[two]\n')
    store = make_store(config_dir, source=source)
    if dirty:
        store.set_verbose(True)
    before = store.snapshot
    document = store._document
    diff = store.diff()
    monkeypatch.setattr(store, "_edit", no_edit)
    for _ in range(2):
        getattr(store, method)(*args)
        assert store.snapshot is before
        assert store._document is document
        assert store.diff() == diff
        assert store.dirty is dirty
    assert store.path.read_text(encoding="utf-8") == source


def test_enable_edits_keep_order_comments_and_unknown_disabled_fields(config_dir):
    source = (
        '# config\nenable = [\n  "three", # third\n  "one", # first\n'
        '] # selection\nverbose = false\n'
        '[groups]\nuu = ["two", "one"] # members\n'
        '[one]\nlisten_port = 8101\ntarget_host = "one.example"\ntarget_port = 443\n'
        '[two]\nlisten_port = 8102\ntarget_host = "two.example"\ntarget_port = 443\n'
        '[three]\nlisten_port = 8103\ntarget_host = "three.example"\ntarget_port = 443\n'
        '[disabled]\ncustom = {nested = ["keep"]} # unknown\n')
    store = make_store(config_dir, source=source)
    store.set_group_enabled("uu", True)
    assert store.enabled == ["three", "one", "two"]
    assert '"three", # third' in store.text
    assert '"one", # first' in store.text
    store.toggle_service("one")
    assert store.enabled == ["three", "two"]
    assert '"three", # third' in store.text
    store.set_all_enabled(True)
    assert store.enabled == ["three", "two", "one", "disabled"]
    assert store.snapshot.config is None
    enabled = store.snapshot
    store.set_all_enabled(True)
    assert store.snapshot is enabled
    assert store.groups["uu"] == ("two", "one")
    store.set_all_enabled(False)
    disabled = store.snapshot
    store.set_all_enabled(False)
    assert store.snapshot is disabled
    assert store.enabled == []
    assert store.data["disabled"]["custom"]["nested"] == ("keep",)
    assert 'custom = {nested = ["keep"]} # unknown' in store.text
    assert 'uu = ["two", "one"] # members' in store.text
    assert "# selection" in store.text
    assert store.path.read_text(encoding="utf-8") == source
    store.save()
    store.load()
    assert store.enabled == []
    assert store.groups["uu"] == ("two", "one")
    assert store.data["disabled"]["custom"]["nested"] == ("keep",)


@pytest.mark.parametrize("value", [False, True])
@pytest.mark.parametrize("dirty", [False, True])
def test_explicit_verbose_noop_reuses_cached_draft(config_dir, monkeypatch, value, dirty):
    store = make_store(config_dir, source=(
        f"enable = []\nverbose = {str(value).lower()} # diagnostics\n[one]\n"))
    if dirty:
        store.toggle_service("one")
    before = store.snapshot
    document = store._document
    diff = store.diff()
    monkeypatch.setattr(store, "_edit", no_edit)
    store.set_verbose(value)
    assert store.snapshot is before
    assert store._document is document
    assert store.diff() == diff
    assert store.dirty is dirty


def test_verbose_false_is_written_when_absent(config_dir, monkeypatch):
    source = "enable = [] # selection\n[disabled]\ncustom = 42 # keep\n"
    store = make_store(config_dir, source=source)
    before = store.snapshot
    assert "verbose" not in before.data
    assert store.validate().verbose is False
    store.set_verbose(False)
    assert store.snapshot is not before
    assert store.data["verbose"] is False
    assert "+verbose = false\n" in store.diff()
    assert "# selection" in store.text
    assert "custom = 42 # keep" in store.text
    assert store.path.read_text(encoding="utf-8") == source
    edited = store.snapshot
    with monkeypatch.context() as patch:
        patch.setattr(store, "_edit", no_edit)
        store.set_verbose(False)
        assert store.snapshot is edited
    store.save()
    store.load()
    assert store.data["verbose"] is False
    assert not store.dirty


@pytest.mark.parametrize(("raw", "value"), [
    ("0", False), ("1", True), ('"false"', False), ('"true"', True),
])
def test_verbose_boolean_like_values_are_repaired(config_dir, raw, value):
    source = f"enable = []\nverbose = {raw} # diagnostics\n"
    store = make_store(config_dir, source=source)
    before = store.snapshot
    assert before.error == "verbose 应为 true 或 false"
    store.set_verbose(value)
    assert store.snapshot is not before
    assert store.data["verbose"] is value
    assert store.validate().verbose is value
    assert f"verbose = {str(value).lower()} # diagnostics" in store.text
    assert store.path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize("raw", ["42", '"one"', "[42]"])
def test_empty_projection_group_remains_repairable(config_dir, monkeypatch, raw):
    store = make_store(config_dir, source=(
        f"enable = []\n[groups]\nempty = {raw} # keep\n[one]\n"))
    before = store.snapshot
    assert before.groups["empty"] == ()
    assert before.config is None
    store.set_group("empty", "empty", [])
    assert store.snapshot is not before
    assert store.validate().services == ()
    assert "empty = [] # keep" in store.text
    repaired = store.snapshot
    with monkeypatch.context() as patch:
        patch.setattr(store, "_edit", no_edit)
        store.set_group_enabled("empty", True)
        store.set_group_enabled("empty", False)
        store.toggle_group("empty")
        assert store.snapshot is repaired
    store.save()
    store.load()
    assert store.groups["empty"] == ()
    assert store.validate().services == ()


@pytest.mark.parametrize(("method", "args", "error"), [
    ("toggle_service", ("missing",), "服务 [missing] 不存在"),
    ("set_all_enabled", (0,), "服务启用状态应为 true 或 false"),
    ("set_group_enabled", ("missing", 0), "分组启用状态应为 true 或 false"),
    ("set_group_enabled", ("missing", False), "分组 'missing' 不存在"),
    ("set_group_enabled", ("broken", False), "[groups].broken 应为服务名称列表"),
    ("set_verbose", (0,), "verbose 应为 true 或 false"),
])
def test_edit_validation_precedes_noop_commit(config_dir, monkeypatch, method, args, error):
    store = make_store(config_dir, source="enable = []\n[groups]\nbroken = 42\n")
    before = store.snapshot
    monkeypatch.setattr(store, "_edit", no_edit)
    with pytest.raises(ValueError) as raised:
        getattr(store, method)(*args)
    assert str(raised.value) == error
    assert store.snapshot is before
    assert not store.dirty


@pytest.mark.parametrize(("method", "args", "error"), [
    ("toggle_service", ("missing",), "配置尚未加载"),
    ("set_all_enabled", (0,), "配置尚未加载"),
    ("set_group_enabled", ("missing", 0), "配置尚未加载"),
    ("set_verbose", (0,), "verbose 应为 true 或 false"),
    ("set_verbose", (False,), "配置尚未加载"),
])
def test_unloaded_edit_error_order_is_unchanged(config_dir, method, args, error):
    store = ConfigStore(config_dir / "missing.toml")
    with pytest.raises(ValueError) as raised:
        getattr(store, method)(*args)
    assert str(raised.value) == error
    assert not store.loaded
    assert not list(config_dir.iterdir())
