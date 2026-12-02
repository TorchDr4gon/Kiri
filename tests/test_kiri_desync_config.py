"""desync 配置回归；只读写项目内临时配置，不使用网络。"""

import tomllib

import pytest

from kiri_config import (
    Config, ConfigStore, DESYNC_MODES, SERVICE_FIELDS, ServiceConfig, load_config,
    parse_config, parse_service,
)

from .helpers import make_store as make_config_store


def fields(**overrides):
    values = dict(
        listen_port=18443, target_host="127.0.0.1", target_port=443,
        mode="auto", gap_ms=2,
    )
    values.update(overrides)
    return values


def make_store(folder, *, protocol="tcp", extra=""):
    socks = (
        'protocol = "socks5"\nmatch_host = "Game.Example."\n'
        if protocol == "socks5" else ""
    )
    return make_config_store(
        folder, filename="desync.toml",
        source='# 测试配置\nenable = ["proxy"]\n'
        '\n[groups]\nuu = ["proxy"]\n'
        '\n[proxy]\nlisten_port = 18443\n'
        'target_host = "127.0.0.1"\ntarget_port = 443\n'
        + socks + 'desync = "oob" # 发送策略\n' + extra)


def test_default_and_old_positional_service_arguments_remain_compatible():
    assert DESYNC_MODES == ("none", "oob")
    assert SERVICE_FIELDS.count("desync") == 1
    default = parse_service("proxy", fields())
    assert default == ServiceConfig("proxy", 18443, "127.0.0.1", 443, "auto", 2)
    assert default.desync == "none"
    assert parse_config(dict(enable=["proxy"], proxy=fields())) == Config((default,))

    old_socks = ServiceConfig(
        "proxy", 18443, "127.0.0.1", 443, "tls", 7, "socks5", "game.example")
    assert old_socks.protocol == "socks5"
    assert old_socks.match_host == "game.example"
    assert old_socks.desync == "none"
    explicit = ServiceConfig(
        "proxy", 18443, "127.0.0.1", 443, "tls", 7, "socks5", "game.example", "oob")
    assert explicit.desync == "oob"
    assert explicit == parse_service(
        "proxy", fields(mode="tls", gap_ms=7, protocol="socks5",
                        match_host="game.example", desync="oob"))


@pytest.mark.parametrize("desync", ["none", "oob"])
@pytest.mark.parametrize(("protocol", "mode"), [("tcp", "raw"), ("socks5", "tls")])
def test_desync_is_independent_of_protocol_and_segment_mode(desync, protocol, mode):
    values = fields(protocol=protocol, mode=mode, gap_ms=0, desync=desync)
    if protocol == "socks5":
        values["match_host"] = "Game.Example."
    original = dict(values)
    service = parse_service("proxy", values)
    assert service.desync == desync
    assert service.protocol == protocol
    assert service.mode == mode
    assert service.gap_ms == 0
    assert service.target_host == "127.0.0.1"
    assert service.target_port == 443
    assert parse_config(dict(enable=["proxy"], proxy=values)) == Config((service,))
    assert values == original


@pytest.mark.parametrize("value", [
    None, True, 1, 0.5, b"oob", [], {}, "", "OOB", " oob ", "urgent",
])
def test_invalid_desync_is_rejected_in_complete_and_disabled_services(value):
    error = r'\[proxy\]\.desync.*"none".*"oob"'
    with pytest.raises(ValueError, match=error):
        parse_service("proxy", fields(desync=value))
    with pytest.raises(ValueError, match=error):
        parse_config(dict(enable=["proxy"], proxy=fields(desync=value)))
    # 禁用草稿允许缺失必填字段和自定义字段，但 desync 是必须校验的已知字段。
    with pytest.raises(ValueError, match=error):
        parse_config(dict(enable=[], proxy={"desync": value, "custom": "keep"}))


@pytest.mark.parametrize("desync", ["none", "oob"])
def test_incomplete_disabled_desync_draft_can_be_saved_and_completed(config_dir, desync):
    assert parse_config(dict(
        enable=[], draft={"desync": desync, "custom": "keep"},
    )) == Config(())
    store = ConfigStore(config_dir / "disabled-desync.toml")
    store.load()
    store.set_service(None, "draft", {"desync": desync}, False)
    assert store.validate() == Config(())
    assert not store.path.exists()
    store.save()
    store.load()
    assert store.data["draft"]["desync"] == desync
    assert not store.dirty
    assert load_config(store.path) == Config(())

    store.toggle_service("draft")
    original = store.path.read_bytes()
    with pytest.raises(ValueError, match=r"\[draft\].*缺少字段"):
        store.save()
    assert store.path.read_bytes() == original
    store.set_service("draft", "draft", fields(), True)
    assert store.validate().services[0].desync == desync
    store.save()
    assert load_config(store.path).services[0].desync == desync


def test_legacy_toml_does_not_gain_explicit_desync_on_edit_or_save(config_dir):
    path = config_dir / "legacy-desync.toml"
    path.write_text(
        'enable = ["proxy"]\n[proxy]\nlisten_port = 18443\n'
        'target_host = "127.0.0.1"\ntarget_port = 443\n',
        encoding="utf-8",
    )
    store = ConfigStore(path)
    store.load()
    assert store.snapshot.services["proxy"].desync == "none"
    store.set_service("proxy", "proxy", fields(gap_ms=5), True)
    assert "desync" not in store.data["proxy"]
    store.save()
    assert "desync" not in tomllib.loads(path.read_text(encoding="utf-8"))["proxy"]
    store.load()
    assert store.validate() == load_config(path)
    assert store.validate().services[0].desync == "none"


@pytest.mark.parametrize("protocol", ["tcp", "socks5"])
def test_edit_rename_and_roundtrip_preserve_desync_until_explicit_reset(config_dir, protocol):
    store = make_store(config_dir, protocol=protocol)
    original = store.path.read_bytes()
    assert load_config(store.path).services[0].desync == "oob"
    values = fields(gap_ms=9)
    store.set_service("proxy", "renamed", values, True)
    assert values == fields(gap_ms=9)
    assert store.path.read_bytes() == original
    assert store.dirty
    assert store.enabled == ["renamed"]
    assert store.groups == {"uu": ("renamed",)}
    service = store.snapshot.services["renamed"]
    assert service.desync == "oob"
    assert service.protocol == protocol
    assert service.match_host == ("game.example" if protocol == "socks5" else None)
    store.save()
    assert "# 发送策略" in store.path.read_text(encoding="utf-8")
    assert load_config(store.path) == store.validate()
    store.load()
    assert not store.dirty
    assert store.data["renamed"]["desync"] == "oob"
    if protocol == "socks5":
        assert store.data["renamed"]["match_host"] == "Game.Example."

    store.set_service("renamed", "renamed", fields(desync="none"), True)
    assert store.validate().services[0].desync == "none"
    store.save()
    store.load()
    assert store.data["renamed"]["desync"] == "none"
    assert store.validate() == load_config(store.path)
    assert store.validate().services[0].desync == "none"
    assert "# 发送策略" in store.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("value", [True, [], "invalid"])
def test_invalid_desync_edit_preserves_existing_draft_and_disk(config_dir, enabled, value):
    store = make_store(config_dir)
    before = store.snapshot
    original = store.path.read_bytes()
    with pytest.raises(ValueError, match=r"\[renamed\]\.desync"):
        store.set_service("proxy", "renamed", fields(desync=value), enabled)
    assert store.snapshot is before
    assert store.data["proxy"]["desync"] == "oob"
    assert store.path.read_bytes() == original
    assert not store.dirty


@pytest.mark.parametrize("enabled", [True, False])
def test_invalid_toml_desync_blocks_save_but_can_be_repaired(config_dir, enabled):
    path = config_dir / "invalid-desync.toml"
    path.write_text(
        ('enable = ["proxy"]\n' if enabled else "enable = []\n")
        + '[proxy]\ndesync = true\n'
        + ('listen_port = 18443\ntarget_host = "127.0.0.1"\ntarget_port = 443\n'
           if enabled else ""),
        encoding="utf-8",
    )
    original = path.read_bytes()
    store = ConfigStore(path)
    store.load()
    assert store.snapshot.config is None
    assert "[proxy].desync" in store.snapshot.error
    for operation in (store.validate, store.save, lambda: load_config(path)):
        with pytest.raises(ValueError, match=r"\[proxy\]\.desync"):
            operation()
    assert path.read_bytes() == original
    assert not store.dirty

    values = fields(desync="oob") if enabled else {"desync": "oob"}
    store.set_service("proxy", "proxy", values, enabled)
    assert store.data["proxy"]["desync"] == "oob"
    store.save()
    store.load()
    assert not store.snapshot.error
    assert store.validate() == load_config(path)
    assert store.data["proxy"]["desync"] == "oob"


def test_drop_unknown_keeps_recognized_desync_field(config_dir):
    store = make_store(config_dir, extra='custom = "remove explicitly"\n')
    assert store.snapshot.config is None
    before = store.snapshot
    with pytest.raises(ValueError, match="未知字段.*custom"):
        store.set_service("proxy", "proxy", fields(), True)
    assert store.snapshot is before
    store.set_service("proxy", "proxy", fields(), True, drop_unknown=True)
    assert "custom" not in store.data["proxy"]
    assert store.data["proxy"]["desync"] == "oob"
    assert store.validate().services[0].desync == "oob"
    store.save()
    assert load_config(store.path).services[0].desync == "oob"
