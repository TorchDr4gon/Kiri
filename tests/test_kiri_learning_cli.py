"""自学习配置检查保持只读，不创建探测或业务监听。"""

from unittest.mock import Mock

import kiri
from .helpers import ROOT


def test_learning_example_check_reports_mode_without_starting_runtime(monkeypatch, capsys):
    monkeypatch.setattr(kiri.core, "_run", Mock(side_effect=AssertionError("禁止启动事件循环")))
    monkeypatch.setattr(kiri, "_use_tui", Mock(side_effect=AssertionError("禁止启动界面")))
    path = ROOT / "config.learning.example.toml"
    source = path.read_bytes()
    assert kiri.main(["--config", str(path), "--check"]) == 0
    output = capsys.readouterr().out
    assert "自学习已开启" in output and "0 条启用规则" in output
    assert "启用入口：1（分组 1，独立服务 0）" in output
    assert path.read_bytes() == source
