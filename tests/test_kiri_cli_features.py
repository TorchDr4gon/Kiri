"""命令行检查、诊断和日志选项的输出、退出码与文件边界。"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

import kiri as cli
import kiri_diagnostics
from kiri_core import LogEvent
from kiri_diagnostics import DiagnosticReport, ProbeResult
from .helpers import ROOT, make_store, values


def configured(folder):
    store = make_store(folder)
    store.set_service(None, "one", values(host="api.example"), True)
    store.save()
    return store.path


def test_check_with_log_file_still_has_no_output_file_side_effects(
        config_dir, monkeypatch, capsys):
    path = configured(config_dir)
    source = path.read_bytes()
    monkeypatch.setattr(cli, "_use_tui", lambda *args: pytest.fail("只读检查不选择 TUI"))
    assert cli.main(["--config", str(path), "--check", "--log-file",
                     str(config_dir / "logs" / "unused.log")]) == 0
    assert "配置有效" in capsys.readouterr().out
    assert path.read_bytes() == source
    assert list(config_dir.iterdir()) == [path]


@pytest.mark.parametrize("ok", [True, False])
def test_diagnose_json_uses_selected_service_and_returns_proxy_result(
        config_dir, monkeypatch, capsys, ok):
    path = configured(config_dir)
    source = path.read_bytes()
    report = DiagnosticReport(
        "one", "api.example", 443, "api.example:443",
        (ProbeResult("经 Kiri 本地入口 / TLS 带 SNI",
                     "成功" if ok else "失败", 12.5, "test-result"),))
    diagnose = AsyncMock(return_value=report)
    monkeypatch.setattr(kiri_diagnostics, "diagnose", diagnose)
    monkeypatch.setattr(cli.core, "_run", asyncio.run)
    monkeypatch.setattr(cli, "_use_tui", lambda *args: pytest.fail("诊断不启动 TUI"))
    assert cli.main(["--config", str(path), "--diagnose", "one",
                     "--diagnose-timeout", "2", "--json"]) == (0 if ok else 1)
    output = json.loads(capsys.readouterr().out)
    assert output["service"] == "one" and output["ok"] == ok
    assert output["results"][0]["detail"] == "test-result"
    call = diagnose.await_args
    assert call.args[0].name == "one" and call.args[1] is None
    assert call.kwargs == {"timeout": 2.0}
    assert path.read_bytes() == source
    assert list(config_dir.iterdir()) == [path]


@pytest.mark.parametrize("extra", [
    ["--json"], ["--diagnose-route", "api"], ["--diagnose-route", ""],
    ["--check", "--diagnose", "one"],
    ["--diagnose", ""], ["--diagnose", "  "],
    ["--diagnose", "missing"],
    ["--diagnose", "one", "--diagnose-timeout", "nan"],
    ["--diagnose", "one", "--diagnose-timeout", "inf"],
    ["--diagnose", "one", "--diagnose-timeout", "0"],
    ["--diagnose", "one", "--diagnose-timeout", "31"],
])
def test_bad_diagnostic_options_fail_without_network_or_file_writes(
        config_dir, monkeypatch, extra):
    path = configured(config_dir)
    source = path.read_bytes()
    monkeypatch.setattr(cli, "_use_tui", lambda *args: False)
    monkeypatch.setattr(cli.core, "_run", lambda *args: pytest.fail("不应启动运行时"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(path), *extra])
    assert exc.value.code == 2
    assert path.read_bytes() == source
    assert list(config_dir.iterdir()) == [path]


@pytest.mark.parametrize("tui", [False, True])
@pytest.mark.parametrize("alias", [
    "direct", "relative", "symlink", "hardlink", "rotation-1", "rotation-2", "rotation-3",
])
def test_log_destination_cannot_modify_config_or_rotate_over_it(
        config_dir, monkeypatch, tui, alias):
    path = configured(config_dir)
    output = path
    if alias == "relative":
        monkeypatch.chdir(config_dir)
        output = path.relative_to(config_dir)
    elif alias in ("symlink", "hardlink"):
        output = config_dir / "alias.log"
        if alias == "symlink":
            output.symlink_to(path)
        else:
            output.hardlink_to(path)
    elif alias.startswith("rotation-"):
        output = config_dir / "run.log"
        rotation = config_dir / f"run.log.{alias.rsplit('-', 1)[1]}"
        path.rename(rotation)
        path = rotation
    source, mode = path.read_bytes(), path.stat().st_mode
    original_entries = set(config_dir.iterdir())
    monkeypatch.setattr(cli, "_use_tui", lambda *args: tui)
    monkeypatch.setattr(cli, "_logged_run", lambda *args: pytest.fail("不得打开日志"))
    monkeypatch.setattr(cli.core, "_run", lambda *args: pytest.fail("不得启动运行时"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(path), "--log-file", str(output)])
    assert exc.value.code == 2
    assert path.read_bytes() == source and path.stat().st_mode == mode
    assert set(config_dir.iterdir()) == original_entries


def test_plain_mode_can_record_logs_and_close_listener(config_dir, monkeypatch):
    path = configured(config_dir)
    output = config_dir / "logs" / "run.log"

    async def run(config, *, log_sink=None):
        assert config.services[0].name == "one"
        log_sink(LogEvent(1, "12:00:00.001", "INFO", "one", "recorded"))
        return 0

    monkeypatch.setattr(cli.core, "_amain", run)
    monkeypatch.setattr(cli.core, "_run", asyncio.run)
    assert cli.main(["--config", str(path), "--no-tui",
                     "--log-file", str(output)]) == 0
    assert output.read_text(encoding="utf-8") == "12:00:00.001 INFO [one] recorded\n"


def test_route_example_is_valid_and_check_lists_rules(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_use_tui", lambda *args: pytest.fail("不应启动 TUI"))
    assert cli.main(["--config", str(ROOT / "config.routes.example.toml"), "--check"]) == 0
    assert "1 条启用规则" in capsys.readouterr().out
