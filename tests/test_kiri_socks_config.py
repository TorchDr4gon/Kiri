"""SOCKS5 配置校验与草稿持久化；只读写项目内临时配置，不使用网络。"""

import stat
import tomllib

import pytest

import kiri_config as config_module
from kiri_config import Config, ConfigConflictError, ConfigStore, ServiceConfig

from .helpers import make_store as make_config_store


def fields(**overrides):
    result = dict(
        listen_port=18443, target_host="192.0.2.10", target_port=443,
        mode="auto", gap_ms=2,
    )
    result.update(overrides)
    return result


def make_store(folder, *, extra=""):
    return make_config_store(
        folder, filename="socks.toml",
        source='# 配置注释\nenable = ["proxy"] # 服务顺序\nverbose = false\n'
        '\n[groups]\nuu = ["proxy"]\n'
        '\n[proxy] # 入口\nlisten_port = 18443\n'
        'target_host = "192.0.2.10"\ntarget_port = 443\n'
        'protocol = "socks5" # 协议\n'
        'match_host = "Game.Example." # 精确域名\n' + extra)


def test_tcp_defaults_and_old_positional_arguments_are_compatible():
    service = config_module.parse_service("proxy", fields())
    assert service == ServiceConfig("proxy", 18443, "192.0.2.10", 443, "auto", 2)
    assert service.protocol == "tcp"
    assert service.match_host is None
    assert config_module.parse_config(dict(enable=["proxy"], proxy=fields())) == Config((service,))
    assert config_module.PROTOCOLS == ("tcp", "socks5")
    assert {"protocol", "match_host"}.issubset(config_module.SERVICE_FIELDS)


def test_socks_fields_follow_existing_positional_fields():
    service = config_module.parse_service(
        "proxy", fields(protocol="socks5", match_host="game.example"))
    assert service == ServiceConfig(
        "proxy", 18443, "192.0.2.10", 443, "auto", 2, "socks5", "game.example")


@pytest.mark.parametrize("mode", config_module.MODES)
@pytest.mark.parametrize("protocol", config_module.PROTOCOLS)
def test_protocol_and_segment_mode_are_independent(mode, protocol):
    values = fields(mode=mode, protocol=protocol)
    if protocol == "socks5":
        values["match_host"] = "game.example"
    service = config_module.parse_service("proxy", values)
    assert service.protocol == protocol
    assert service.mode == mode


@pytest.mark.parametrize("value", [
    None, True, 0, "", "SOCKS5", "socks4", "http", " tcp", [], {}, b"tcp", ("tcp",),
])
def test_invalid_protocol_is_rejected(value):
    with pytest.raises(ValueError, match=r"\[proxy\]\.protocol"):
        config_module.parse_service("proxy", fields(protocol=value))


def test_enabled_socks_service_requires_match_host():
    with pytest.raises(ValueError, match=r"\[proxy\]\.match_host.*必填"):
        config_module.parse_service("proxy", fields(protocol="socks5"))


@pytest.mark.parametrize("field", ["listen_port", "target_host", "target_port"])
def test_enabled_socks_service_still_requires_fixed_upstream_fields(field):
    values = fields(protocol="socks5", match_host="game.example")
    del values[field]
    with pytest.raises(ValueError, match=field):
        config_module.parse_service("proxy", values)


@pytest.mark.parametrize("value", [
    None, True, 42, [], {},
    "", " ", "*.example.com", "game.*.com", "g*ame.example",
    "https://game.example", "socks5://game.example", "game.example:443",
    "game.example/path", "game.example?x=1", "game.example#fragment",
    "user@game.example", "game\\example", "game example", "game.example\n",
    "\x00game.example", ".game.example", "game..example", "game.example..",
    "-game.example", "game-.example", "game_example.com",
    "[::1]", "::1", "127.0.0.1", "a" * 64 + ".example", "\ud800",
])
def test_match_host_requires_one_exact_domain(value):
    with pytest.raises(ValueError, match=r"\[proxy\]\.match_host"):
        config_module.parse_service("proxy", fields(protocol="socks5", match_host=value))


@pytest.mark.parametrize(("original", "normalized"), [
    ("GAME.Example.", "game.example"),
    ("例子.测试.", "xn--fsqu00a.xn--0zwm56d"),
    ("BÜCHER.Example", "xn--bcher-kva.example"),
    ("game。example．", "game.example"),
    ("localhost", "localhost"),
    ("sub-game.example", "sub-game.example"),
])
def test_runtime_match_host_is_normalized_without_mutating_source(original, normalized):
    values = fields(protocol="socks5", match_host=original)
    service = config_module.parse_service("proxy", values)
    assert service.match_host == normalized
    assert values["match_host"] == original
    assert service.target_host == "192.0.2.10"
    assert service.target_port == 443


@pytest.mark.parametrize("explicit_protocol", [False, True])
def test_tcp_does_not_silently_accept_a_match_host(explicit_protocol):
    values = fields(match_host="game.example")
    if explicit_protocol:
        values["protocol"] = "tcp"
    with pytest.raises(ValueError, match=r"match_host.*socks5"):
        config_module.parse_service("proxy", values)


@pytest.mark.parametrize("values", [
    {}, {"protocol": "socks5"}, {"match_host": "Game.Example."},
    {"protocol": "socks5", "match_host": "Game.Example."},
    {"protocol": "socks5", "listen_port": 18443},
])
def test_disabled_service_can_be_incomplete(values):
    data = dict(enable=[], draft=values, groups={"uu": ["draft"]})
    assert config_module.parse_config(data) == Config(())


@pytest.mark.parametrize(("values", "field"), [
    ({"protocol": "socks4"}, "protocol"),
    ({"protocol": None}, "protocol"),
    ({"match_host": "*.example.com"}, "match_host"),
    ({"protocol": "socks5", "match_host": ""}, "match_host"),
    ({"match_host": None}, "match_host"),
    ({"protocol": "tcp", "match_host": "game.example"}, "match_host"),
    ({"protocol": "socks5", "listen_port": True}, "listen_port"),
    ({"target_port": "443"}, "target_port"),
])
def test_disabled_service_validates_fields_that_are_present(values, field):
    with pytest.raises(ValueError, match=field):
        config_module.parse_config(dict(enable=[], draft=values))


def test_unknown_fields_remain_blocked_for_enabled_services():
    values = fields(protocol="socks5", match_host="game.example", match_hosts=["game.example"])
    with pytest.raises(ValueError, match="未知字段.*match_hosts"):
        config_module.parse_service("proxy", values)
    assert config_module.parse_config(dict(enable=[], draft=values)) == Config(())


def test_protocols_share_the_same_listening_port_conflict_check():
    values = fields(protocol="socks5", match_host="game.example")
    with pytest.raises(ValueError, match="listen_port.*tcp"):
        config_module.parse_config(dict(enable=["tcp", "proxy"], tcp=fields(), proxy=values))


def test_load_and_save_preserve_raw_domain_comments_and_permissions(config_dir):
    store = make_store(config_dir)
    store.path.chmod(0o640)
    assert config_module.load_config(store.path).services[0].match_host == "game.example"
    store.set_service(
        "proxy", "proxy", fields(protocol="socks5", match_host="BÜCHER.Example."), True)
    assert store.data["proxy"]["match_host"] == "BÜCHER.Example."
    assert store.validate().services[0].match_host == "xn--bcher-kva.example"
    store.save()
    text = store.path.read_text(encoding="utf-8")
    assert all(comment in text for comment in [
        "# 配置注释", "# 服务顺序", "# 入口", "# 协议", "# 精确域名",
    ])
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o640
    assert tomllib.loads(text)["proxy"]["match_host"] == "BÜCHER.Example."
    assert config_module.load_config(store.path) == store.validate()
    store.load()
    assert store.data["proxy"]["protocol"] == "socks5"
    assert store.data["proxy"]["match_host"] == "BÜCHER.Example."
    assert not store.dirty


def test_rename_preserves_protocol_match_and_all_group_references(config_dir):
    store = make_store(config_dir)
    original = store.path.read_bytes()
    submitted = fields()
    store.set_service("proxy", "renamed", submitted, True)
    assert submitted == fields()             # 不修改调用者传入的数据
    assert store.enabled == ["renamed"]
    assert store.groups == {"uu": ("renamed",)}
    assert store.data["renamed"]["protocol"] == "socks5"
    assert store.data["renamed"]["match_host"] == "Game.Example."
    assert store.validate().services[0].match_host == "game.example"
    assert store.path.read_bytes() == original
    assert "# 协议" in store.text and "# 精确域名" in store.text
    store.save()
    assert config_module.load_config(store.path).services[0].protocol == "socks5"


def test_explicit_tcp_switch_clears_old_socks_match(config_dir):
    store = make_store(config_dir)
    store.set_service("proxy", "proxy", fields(protocol="tcp"), True)
    assert "match_host" not in store.data["proxy"]
    assert store.validate().services[0].protocol == "tcp"
    assert store.validate().services[0].match_host is None
    store.save()
    assert config_module.load_config(store.path).services[0].match_host is None


def test_removing_unknown_fields_keeps_recognized_socks_fields(config_dir):
    store = make_store(config_dir, extra='custom = "keep until requested"\n')
    assert store.snapshot.config is None
    with pytest.raises(ValueError, match="custom"):
        store.set_service("proxy", "renamed", fields(), True)
    store.set_service("proxy", "renamed", fields(), True, drop_unknown=True)
    assert "custom" not in store.data["renamed"]
    service = store.validate().services[0]
    assert service.protocol == "socks5"
    assert service.match_host == "game.example"
    assert store.groups == {"uu": ("renamed",)}


@pytest.mark.parametrize(("values", "enabled"), [
    (fields(protocol="socks4"), True),
    (fields(protocol="socks5"), True),
    (fields(protocol="tcp", match_host="game.example"), True),
    (fields(protocol="socks5", match_host="*.example.com"), True),
    ({"protocol": "socks4"}, False),
    ({"match_host": "game.example:443"}, False),
    ({"protocol": "socks5", "match_host": None}, False),
])
def test_invalid_service_edit_does_not_mutate_draft(config_dir, values, enabled):
    store = make_store(config_dir)
    before = store.snapshot
    source = store.path.read_bytes()
    with pytest.raises(ValueError):
        store.set_service(None, "invalid", values, enabled)
    assert store.snapshot is before
    assert store.path.read_bytes() == source
    assert not store.dirty


@pytest.mark.parametrize("enabled", [True, False])
def test_explicit_empty_match_is_rejected_instead_of_restoring_old_value(config_dir, enabled):
    store = make_store(config_dir)
    before = store.snapshot
    source = store.path.read_bytes()
    with pytest.raises(ValueError, match=r"\[proxy\]\.match_host"):
        store.set_service(
            "proxy", "proxy", fields(protocol="socks5", match_host=""), enabled)
    assert store.snapshot is before
    assert store.data["proxy"]["match_host"] == "Game.Example."
    assert store.path.read_bytes() == source
    assert not store.dirty


def test_incomplete_socks_draft_cannot_be_enabled_until_completed(config_dir):
    store = ConfigStore(config_dir / "new.toml")
    store.load()
    store.set_service(None, "draft", {"protocol": "socks5"}, False)
    store.save()
    original = store.path.read_bytes()
    store.toggle_service("draft")
    assert store.snapshot.config is None
    with pytest.raises(ValueError, match="draft.*缺少字段"):
        store.save()
    assert store.path.read_bytes() == original
    store.set_service("draft", "draft", fields(match_host="Game.Example."), True)
    assert store.validate().services[0].protocol == "socks5"
    assert store.validate().services[0].match_host == "game.example"
    store.save()
    assert config_module.load_config(store.path) == store.validate()


def test_new_socks_file_is_only_created_on_save(config_dir):
    store = ConfigStore(config_dir / "new.toml")
    store.load()
    store.set_service(
        None, "proxy", fields(protocol="socks5", match_host="game.example"), True)
    assert not store.path.exists()
    store.save()
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert config_module.load_config(store.path) == store.validate()


def test_socks_snapshot_is_readonly_and_reused_without_reparsing(config_dir, monkeypatch):
    store = make_store(config_dir)
    store.set_service("proxy", "proxy", fields(match_host="Other.Example."), True)
    cached = store.snapshot
    with pytest.raises(TypeError):
        cached.data["proxy"]["match_host"] = "replaced.example"
    assert cached.services["proxy"].match_host == "other.example"

    def unexpected(*args, **kwargs):
        pytest.fail("未修改的 SOCKS5 草稿不应重复解析")

    monkeypatch.setattr(store._toml, "dumps", unexpected)
    monkeypatch.setattr(config_module.tomllib, "loads", unexpected)
    monkeypatch.setattr(config_module, "parse_config", unexpected)
    for _ in range(3):
        assert store.snapshot is cached
        assert store.validate().services[0].protocol == "socks5"
        assert store.validate().services[0].match_host == "other.example"
        assert store.data["proxy"]["match_host"] == "Other.Example."
    store.save()
    assert not store.dirty
    assert store.snapshot.services is cached.services


def test_socks_save_detects_external_change(config_dir):
    store = make_store(config_dir)
    store.set_service("proxy", "proxy", fields(match_host="other.example"), True)
    external = store.path.read_bytes() + b"\n# external\n"
    store.path.write_bytes(external)
    with pytest.raises(ConfigConflictError):
        store.save()
    assert store.path.read_bytes() == external
    assert store.dirty


def test_failed_socks_save_retains_original_file_and_draft(config_dir, monkeypatch):
    store = make_store(config_dir)
    original = store.path.read_bytes()
    store.set_service("proxy", "proxy", fields(match_host="other.example"), True)

    def fail_replace(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(config_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        store.save()
    assert store.path.read_bytes() == original
    assert list(config_dir.iterdir()) == [store.path]
    assert store.validate().services[0].match_host == "other.example"
    assert store.dirty
