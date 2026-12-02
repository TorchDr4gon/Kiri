"""--check 的精确输出、错误退出码及无 UI、无运行时副作用回归。"""

import io
import os
import subprocess
from pathlib import Path

import pytest

import kiri as cli
from .helpers import ROOT, PYTHON

SOURCE = (
    'enable = ["v6", "web"]\nverbose = true\n'
    '[groups]\nuu = ["web", "v6"]\n'
    '[web]\nlisten_port = 8080\ntarget_host = "web.example.invalid"\n'
    'target_port = 80\nmode = "http"\n'
    '[v6]\nlisten_port = 18443\ntarget_host = "2001:db8::7"\n'
    'target_port = 443\nprotocol = "socks5"\n'
    'match_host = "api.example.invalid"\ndesync = "oob"\n'
    '[disabled]\ncustom = "retain incomplete disabled service"\n'
)
SERVICE_LINES = (
    "启用服务：2\n"
    "  [v6] 127.0.0.1:18443 -> [2001:db8::7]:443\n"
    "  [web] 127.0.0.1:8080 -> web.example.invalid:80\n"
)


@pytest.fixture
def no_startup(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("--check 不应判断 TUI 或启动运行时")

    monkeypatch.setattr(cli, "_use_tui", unexpected)
    monkeypatch.setattr(cli.core, "_amain", unexpected)
    monkeypatch.setattr(cli.core, "_run", unexpected)


@pytest.mark.parametrize("extra", [[], ["--no-tui"]], ids=["default", "no-tui"])
def test_check_reuses_loader_and_lists_enabled_services_in_order(
        config_dir, monkeypatch, capsys, no_startup, extra):
    path = config_dir / "check.toml"
    path.write_text(SOURCE, encoding="utf-8")
    seen = []
    loader = cli.load_config

    def load(path):
        seen.append(path)
        return loader(path)

    monkeypatch.setattr(cli, "load_config", load)
    monkeypatch.chdir(config_dir)
    assert cli.main(["--config", "./check.toml", "--check", *extra]) == 0
    assert seen == [Path("check.toml")]
    output = capsys.readouterr()
    assert output.out == "配置有效：check.toml\n" + SERVICE_LINES
    assert output.err == ""
    assert path.read_text(encoding="utf-8") == SOURCE
    assert list(config_dir.iterdir()) == [path]


def test_check_empty_enable_is_valid_without_runtime(config_dir, capsys, no_startup):
    path = config_dir / "empty.toml"
    source = "enable = []\n[disabled]\n"
    path.write_text(source, encoding="utf-8")
    assert cli.main(["--config", str(path), "--check"]) == 0
    output = capsys.readouterr()
    assert output.out == f"配置有效：{path}\n启用服务：0\n"
    assert output.err == ""
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(("source", "error"), [
    (b"enable = [\n", "无法读取配置"),
    (b"\xff", "无法读取配置"),
    (b'enable = ["missing"]\n', "[missing]"),
    (b'enable = ["one"]\n[one]\n', "listen_port"),
    (SOURCE.replace("listen_port = 8080", "listen_port = 18443").encode("utf-8"),
     "冲突"),
    (b'enable = []\n[groups]\nuu = ["missing"]\n', "[groups].uu"),
    (b'enable = ["one"]\n[one]\nlisten_port = 8443\n'
     b'target_host = "example.invalid"\ntarget_port = 443\n'
     b'protocol = "http"\n', ".protocol"),
    (b'enable = ["one"]\n[one]\nlisten_port = 8443\n'
     b'target_host = "example.invalid"\ntarget_port = 443\n'
     b'protocol = "socks5"\n', ".match_host"),
], ids=["syntax", "utf8", "unknown-service", "incomplete", "port-conflict", "group",
        "protocol", "socks-match"])
def test_check_errors_exit_two_without_startup_or_changes(
        config_dir, capsys, no_startup, source, error):
    path = config_dir / "invalid.toml"
    path.write_bytes(source)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(path), "--check"])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert error in output.err
    assert str(path) in output.err
    assert "Traceback" not in output.err
    assert path.read_bytes() == source
    assert list(config_dir.iterdir()) == [path]


def test_check_missing_file_does_not_create_parent(config_dir, capsys, no_startup):
    path = config_dir / "missing" / "check.toml"
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(path), "--check"])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "无法读取配置" in output.err
    assert str(path) in output.err
    assert not path.parent.exists()


def test_check_still_requires_config(capsys, no_startup):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--check"])
    assert exc.value.code == 2
    assert "--config" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["valid", "invalid", "usage"])
def test_check_tty_output_and_errors_are_plain_with_forced_color(
        config_dir, monkeypatch, no_startup, case):
    class TTYStream(io.StringIO):
        def isatty(self):
            return True

    path = config_dir / "tty.toml"
    path.write_text(SOURCE if case == "valid" else 'enable = ["missing"]\n',
                    encoding="utf-8")
    stdout, stderr = TTYStream(), TTYStream()
    monkeypatch.setattr(cli.sys, "stdout", stdout)
    monkeypatch.setattr(cli.sys, "stderr", stderr)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    parser = cli._build_parser()
    if hasattr(parser, "color"):
        assert parser.color is False
    argv = ["--check"] if case == "usage" else ["--config", str(path), "--check"]
    if case == "valid":
        assert cli.main(argv) == 0
        assert stdout.getvalue() == f"配置有效：{path}\n" + SERVICE_LINES
        assert stderr.getvalue() == ""
    else:
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2
        assert stdout.getvalue() == ""
        assert ("[missing]" if case == "invalid" else "--config") in stderr.getvalue()
    assert "\x1b" not in stdout.getvalue()
    assert "\x1b" not in stderr.getvalue()


GUARDED_ENTRY = r'''
import os
import runpy
import sys

write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
mutations = {
    "os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.chmod", "os.chown",
    "os.link", "os.symlink", "os.truncate", "os.utime",
}

def reject_effects(event, args):
    if event == "import" and args[0].partition(".")[0] in {
            "textual", "tomlkit", "kiri_tui"}:
        raise AssertionError("UI dependency imported: " + args[0])
    if event.startswith("socket.") or event in mutations:
        raise AssertionError("unexpected side effect: " + event)
    if event == "open" and args[2] & write_flags:
        raise AssertionError("unexpected file write: " + str(args[0]))

sys.addaudithook(reject_effects)
sys.argv = ["kiri.py", *sys.argv[1:]]
runpy.run_path("kiri.py", run_name="__main__")
'''


@pytest.mark.parametrize(("source", "code", "error"), [
    (SOURCE.encode("utf-8"), 0, None),
    (b"enable = []\n", 0, None),
    (None, 2, "无法读取配置"),
    (b'enable = ["missing"]\n', 2, "[missing]"),
], ids=["enabled", "empty", "missing", "invalid"])
def test_check_entry_needs_no_ui_import_file_write_or_socket(
        config_dir, source, code, error):
    path = config_dir / "check.toml"
    if source is not None:
        path.write_bytes(source)
        path.chmod(0o640)
    before = {
        item: (item.read_bytes(), item.stat().st_mode, item.stat().st_mtime_ns)
        for item in config_dir.iterdir()
    }
    result = subprocess.run(
        [str(PYTHON), "-B", "-W", "error", "-c", GUARDED_ENTRY,
         "--config", str(path), "--check"],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(config_dir)})
    assert result.returncode == code, result.stderr
    if code == 0:
        expected = SERVICE_LINES if source == SOURCE.encode("utf-8") else "启用服务：0\n"
        assert result.stdout == f"配置有效：{path}\n" + expected
        assert result.stderr == ""
    else:
        assert result.stdout == ""
        assert error in result.stderr
        assert "Traceback" not in result.stderr
    after = {
        item: (item.read_bytes(), item.stat().st_mode, item.stat().st_mtime_ns)
        for item in config_dir.iterdir()
    }
    assert after == before
