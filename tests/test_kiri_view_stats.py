"""统计增量更新与完整视图计算的等价性，以及纯视图层依赖回归。"""

from dataclasses import replace
import os
import subprocess

import pytest

from kiri_config import ConfigStore, RouteConfig
from kiri_core import ServiceSnapshot
from kiri_learning import LearningSnapshot
from kiri_view import MainRow, RateSampler, group_views, main_rows, service_views, update_stats
from .helpers import PYTHON, ROOT


SOURCE = (
    'enable = ["one", "two"]\n'
    '[one]\nlisten_port = 8443\ntarget_host = "127.0.0.1"\ntarget_port = 443\n'
    '[two]\nlisten_port = 9443\ntarget_host = "127.0.0.1"\ntarget_port = 443\n'
    '[three]\nlisten_port = 10443\ntarget_host = "127.0.0.1"\ntarget_port = 443\n'
    '[groups]\nuu = ["one", "two", "three"]\none = ["one"]\nempty = []\n'
)


def snapshot(name, *, active=0, up=0, down=0, error=""):
    return ServiceSnapshot(name, True, active, 3, up, down, error)


@pytest.mark.parametrize("state", [
    "loaded", "disabled", "deleted", "reloaded", "invalid", "unreadable",
])
def test_incremental_stats_match_full_views_without_mutating_prior_models(config_dir, state):
    path = config_dir / "views.toml"
    path.write_text(SOURCE, encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    running = store.validate()
    if state == "disabled":
        store.toggle_service("one")
    elif state == "deleted":
        store.delete_service("one")
    elif state == "reloaded":
        path.write_text("enable = []\n", encoding="utf-8")
        store.load()
    elif state == "invalid":
        store.set_service(None, "broken", {}, False)
        store.toggle_service("broken")
    draft = None if state == "unreadable" else store.snapshot
    stats = {
        "one": snapshot("one", active=2),
        "two": snapshot("two", active=1),
        "three": snapshot("three", active=9),
    }
    services = service_views(draft, running, stats)
    groups = group_views(draft, running, stats)
    steps = [
        {name: replace(value) for name, value in stats.items()},
        {**stats, "one": snapshot("one", active=4, up=100, down=200, error="new")},
        {"two": snapshot("two", up=512), "history": snapshot("history", active=7)},
        {},
        {"one": snapshot("one", active=1), "broken": snapshot("broken", active=8)},
    ]
    for current in steps:
        previous_services, previous_groups = services, groups
        previous_values = tuple((view, view.stats) for view in services)
        services, groups = update_stats(services, groups, current)
        assert services == service_views(draft, running, current)
        assert groups == group_views(draft, running, current)
        for old, updated in zip(previous_services, services):
            if old.stats == current.get(old.name):
                assert updated is old
            assert updated.section is old.section
            assert updated.groups is old.groups
        for old, updated in zip(previous_groups, groups):
            if old.active == updated.active:
                assert updated is old
        assert all(view.stats is original for view, original in previous_values)


@pytest.mark.parametrize("status", ["观察中", "等待验证", "验证中", "TCP失败", "冷却中"])
@pytest.mark.parametrize("unreadable", [False, True])
def test_learning_diagnostics_without_rules_stay_out_of_routes_and_stats_models(
        config_dir, status, unreadable):
    path = config_dir / "learning-views.toml"
    path.write_text(
        'enable = ["one", "two"]\n'
        '[groups.one]\nlisten_port = 18443\nlearn = true\n'
        '[groups.two]\nlisten_port = 19443\nlearn = true\n',
        encoding="utf-8")
    store = ConfigStore(path)
    store.load()
    running = store.validate()
    draft = None if unreadable else store.snapshot
    candidate = LearningSnapshot(
        "one", "candidate.example", 443, "192.0.2.1", status, 1,
        "尚无已验证规则", False, None, 0)
    rule = RouteConfig("verified.example:443", "verified.example", "192.0.2.2", 443)
    verified = LearningSnapshot(
        "one", "verified.example", 443, "192.0.2.2", "已启用", 1,
        "两轮认证通过", True, rule, 0)
    learning = (candidate, verified)
    services = service_views(draft, running, {})
    groups = group_views(draft, running, {}, learning=learning)
    first, second = groups
    assert first.learned == (verified,)
    assert first.members == (rule.name,)
    assert (first.total, first.enabled, first.running) == (1, 1, 1)
    assert second.learned == () and second.members == ()
    assert main_rows(services, groups) == (
        MainRow("group", "one"), MainRow("learned", rule.name, "one"),
        MainRow("group", "two"))
    assert main_rows(services, groups, collapsed={"one"}) == (
        MainRow("group", "one"), MainRow("group", "two"))

    stats = {"one": snapshot("one", active=3)}
    updated_services, updated_groups = update_stats(services, groups, stats)
    assert updated_services == service_views(draft, running, stats)
    assert updated_groups == group_views(draft, running, stats, learning=learning)
    assert updated_groups[0].active == 3
    assert updated_groups[0].learned is first.learned
    assert updated_groups[1] is second


@pytest.mark.parametrize(("previous", "current", "expected"), [
    ((3, 8), (3, 8), (0, 0)),
    ((3, 8), (7, 8), (2, 0)),
    ((3, 8), (3, 14), (0, 3)),
    ((3, 8), (7, 14), (2, 3)),
    ((3, 8), (0, 0), (0, 0)),
    ((3, 8), (0, 14), (0, 3)),
])
def test_rate_sampling_zero_resets_and_independent_directions(previous, current, expected):
    sampler = RateSampler(now=0)
    sampler.sample(
        {"one": snapshot("one", up=previous[0], down=previous[1])},
        previous, now=1)
    sampler.sample(
        {"one": snapshot("one", up=current[0], down=current[1])},
        current, now=3)
    assert sampler.services["one"] == expected
    assert sampler.total == expected


def test_view_module_can_load_without_runtime_or_ui_dependencies(config_dir):
    program = """
import sys
for name in ("kiri_core", "textual", "tomlkit", "uvloop"):
    sys.modules[name] = None
from kiri_view import RateSampler, format_bytes, update_stats
sampler = RateSampler(now=0)
sampler.sample({}, (0, 0), now=1)
assert sampler.total == (0, 0)
assert format_bytes(1024) == "1.0 KiB"
assert update_stats((), (), {}) == ((), ())
"""
    result = subprocess.run(
        [str(PYTHON), "-B", "-W", "error", "-c", program],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(config_dir)})
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert not list(config_dir.iterdir())
