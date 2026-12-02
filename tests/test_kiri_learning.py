"""学习引擎的确定性回归；验证器全为内存桩，不进行探测。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kiri_config import RouteConfig, ServiceConfig
from kiri_learning import LearningEngine, LearningEvidence


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def service(name="socks", **values):
    return ServiceConfig(**{
        "name": name, "listen_port": 8443, "protocol": "socks5",
        "learn": True, **values,
    })


def evidence(**values):
    return LearningEvidence(**{
        "service": "socks", "host": "learn.test", "port": 443,
        "peer_host": "127.0.0.1", "sni": "learn.test", "bytes_up": 64,
        "bytes_down": 0, "outcome": "reset", "direction": "upstream-read",
        **values,
    })


def submit(engine, count=3, **values):
    for _ in range(count):
        engine.observe(evidence(**values))


async def eventually(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


async def settle():
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    for name in ("open_connection", "start_server"):
        monkeypatch.setattr(asyncio, name, AsyncMock(
            side_effect=AssertionError("学习引擎单元测试禁止真实网络")))


@asynccontextmanager
async def engine_for(*services, verify=None, **options):
    if verify is None:
        verify = AsyncMock(return_value=SimpleNamespace(
            accepted=True, detail="同 IP 对照验证通过"))
    engine = LearningEngine(verify=verify, **options)
    engine.sync(services or (service(),))
    try:
        yield engine, verify
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("config", [
    ServiceConfig("socks", 8443, protocol="socks5"),
    service(protocol="tcp", target_host="127.0.0.1"),
])
def test_learning_is_opt_in_and_tcp_is_never_observed(run_loop, config):
    async def check():
        async with engine_for(config) as (engine, verify):
            submit(engine)
            await settle()
            assert engine.snapshot() == engine.routes("socks") == ()
            verify.assert_not_awaited()

    run_loop(check())


@pytest.mark.parametrize("values", [
    {"service": "missing"},
    {"sni": ""},
    {"sni": "other.test"},
    {"sni": "sub.learn.test"},
    {"sni": "learn.test.evil"},
    {"host": "127.0.0.1", "sni": "127.0.0.1"},
    {"host": "::1", "sni": "::1"},
    {"peer_host": "unresolved.test"},
    {"bytes_up": 0},
    {"bytes_down": 1},
    {"outcome": "cancelled"},
    {"outcome": "success"},
    {"outcome": "client-eof"},
    {"direction": "client-read"},
    {"direction": "client-write"},
    {"direction": ""},
    {"learned": True},
    {"port": 0},
    {"port": 65536},
    {"port": True},
])
def test_ineligible_connection_facts_never_create_candidates(run_loop, values):
    async def check():
        async with engine_for() as (engine, verify):
            submit(engine, **values)
            await settle()
            verify.assert_not_awaited()
            assert engine.snapshot() == engine.routes("socks") == ()

    run_loop(check())


@pytest.mark.parametrize("outcome", ["timeout", "reset", "eof"])
@pytest.mark.parametrize("direction", ["upstream-read", "upstream-write"])
def test_three_matching_failures_verify_same_peer_and_publish_tls_rule(
        run_loop, outcome, direction):
    async def check():
        async with engine_for() as (engine, verify):
            submit(engine, 2, outcome=outcome, direction=direction)
            await settle()
            verify.assert_not_awaited()
            candidate, = engine.snapshot("socks")
            assert candidate.failures == 2 and not candidate.enabled
            submit(engine, 1, host="LEARN.TEST.", sni="learn.test",
                   outcome=outcome, direction=direction)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
            route, = engine.routes("socks")
            assert (route.match_host, route.target_host, route.target_port) == (
                "learn.test", "127.0.0.1", 443)
            assert route.name == "learn.test:443"
            assert route.mode == "tls" and route.desync == "none"
            assert route.enabled and route.fallback_hosts == ()
            learned, = engine.snapshot("socks")
            assert learned.enabled and learned.rule == route
            assert learned.failures == 0
            assert learned.detail == "同 IP 对照验证通过"
            assert engine.snapshot("missing") == ()

    run_loop(check())


@pytest.mark.parametrize("reservation", ["legacy", "enabled-rule", "disabled-rule"])
def test_manual_matches_reserve_host_even_when_rule_is_disabled(run_loop, reservation):
    async def check():
        manual = RouteConfig(
            "manual", "LEARN.TEST.", "127.0.0.1", 443,
            enabled=reservation == "enabled-rule")
        config = (service(match_host="LEARN.TEST.") if reservation == "legacy"
                  else service(routes=(manual,)))
        async with engine_for(config) as (engine, verify):
            submit(engine)
            await settle()
            assert engine.snapshot() == ()
            verify.assert_not_awaited()

    run_loop(check())


def test_manual_reservation_only_applies_to_its_exact_host_and_port(run_loop):
    async def check():
        config = service(
            match_host="learn.test", target_port=8443,
            routes=(RouteConfig("other", "other.test", "127.0.0.1", 443),))
        async with engine_for(config) as (engine, verify):
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once_with("learn.test", 443, "127.0.0.1")

    run_loop(check())


def test_window_discards_old_failures_and_keeps_exact_boundary(run_loop):
    async def check():
        clock = Clock()
        async with engine_for(clock=clock) as (engine, verify):
            submit(engine, 1)
            clock.advance(301)
            submit(engine, 1)
            assert engine.snapshot()[0].failures == 1
            clock.advance(150)
            submit(engine, 1)
            clock.advance(150)
            submit(engine, 1)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once()

    run_loop(check())


def test_different_peers_do_not_pool_or_recover_old_failure_counts(run_loop):
    async def check():
        async with engine_for() as (engine, verify):
            submit(engine, 2)
            submit(engine, 1, peer_host="127.0.0.2")
            candidate, = engine.snapshot()
            assert candidate.peer_host == "127.0.0.2" and candidate.failures == 1
            submit(engine, 1)
            assert engine.snapshot()[0].failures == 1
            await settle()
            verify.assert_not_awaited()
            submit(engine, 2)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once_with("learn.test", 443, "127.0.0.1")

    run_loop(check())


def test_service_host_and_port_have_independent_evidence(run_loop):
    async def check():
        async with engine_for(service(), service("other", listen_port=8444)) as (engine, verify):
            submit(engine, 2)
            submit(engine, 2, service="other")
            submit(engine, 2, host="second.test", sni="second.test")
            submit(engine, 2, port=8443)
            await settle()
            verify.assert_not_awaited()
            assert len(engine.snapshot()) == 4
            submit(engine, 1, port=8443)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once_with("learn.test", 8443, "127.0.0.1")
            assert engine.routes("other") == ()

    run_loop(check())


def test_pending_probe_is_deduplicated_and_pins_its_peer(run_loop):
    async def check():
        release = asyncio.Event()

        async def verify(*args):
            await release.wait()
            return SimpleNamespace(accepted=True, detail="verified")

        verifier = AsyncMock(side_effect=verify)
        async with engine_for(verify=verifier) as (engine, _):
            submit(engine, 20)
            await eventually(lambda: verifier.await_count == 1)
            submit(engine, 3, peer_host="127.0.0.2")
            await settle()
            assert engine.snapshot()[0].peer_host == "127.0.0.1"
            assert engine.snapshot()[0].failures <= 3
            verifier.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
            release.set()
            await eventually(lambda: bool(engine.routes("socks")))
            submit(engine, 10)
            await settle()
            assert verifier.await_count == 1

    run_loop(check())


def test_probe_concurrency_is_bounded_and_queued_candidates_eventually_run(run_loop):
    async def check():
        release = asyncio.Event()
        active = peak = 0

        async def verify(*args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await release.wait()
                return SimpleNamespace(accepted=True, detail="verified")
            finally:
                active -= 1

        verifier = AsyncMock(side_effect=verify)
        async with engine_for(verify=verifier, threshold=1, concurrency=2) as (engine, _):
            for index in range(5):
                submit(engine, 1, host=f"h{index}.test", sni=f"h{index}.test")
            await eventually(lambda: verifier.await_count == 2)
            assert active == peak == 2
            assert len(engine.snapshot()) == 5 and engine.routes("socks") == ()
            release.set()
            await eventually(lambda: len(engine.routes("socks")) == 5)
            assert peak == 2 and active == 0
            assert verifier.await_count == 5

    run_loop(check())


def test_queue_does_not_probe_evidence_that_expires_while_waiting(run_loop):
    async def check():
        clock, release = Clock(), asyncio.Event()

        async def verify(*args):
            await release.wait()
            return SimpleNamespace(accepted=True, detail="verified")

        verifier = AsyncMock(side_effect=verify)
        async with engine_for(
                verify=verifier, clock=clock, threshold=1, concurrency=1) as (engine, _):
            submit(engine, 1)
            submit(engine, 1, host="queued.test", sni="queued.test")
            await eventually(lambda: verifier.await_count == 1)
            clock.advance(301)
            release.set()
            await eventually(lambda: bool(engine.routes("socks")))
            await settle()
            verifier.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
            assert not any(route.match_host == "queued.test"
                           for route in engine.routes("socks"))
            assert all(entry.failures == 0 for entry in engine.snapshot())

    run_loop(check())


def test_capacity_evicts_idle_candidates_but_protects_pending_and_learned_rules(run_loop):
    async def check():
        release = asyncio.Event()

        async def verify(*args):
            await release.wait()
            return SimpleNamespace(accepted=True, detail="verified")

        async with engine_for(capacity=2) as (engine, _):
            for host in ("first.test", "second.test", "third.test"):
                submit(engine, 1, host=host, sni=host)
            assert {entry.host for entry in engine.snapshot()} == {
                "second.test", "third.test"}
        verifier = AsyncMock(side_effect=verify)
        async with engine_for(
                verify=verifier, capacity=2, threshold=1, concurrency=1) as (engine, _):
            for host in ("first.test", "second.test", "discarded.test"):
                submit(engine, 1, host=host, sni=host)
            await eventually(lambda: verifier.await_count == 1)
            assert {entry.host for entry in engine.snapshot()} == {
                "first.test", "second.test"}
            release.set()
            await eventually(lambda: len(engine.routes("socks")) == 2)
            submit(engine, 1, host="discarded.test", sni="discarded.test")
            await settle()
            assert verifier.await_count == 2
            assert len(engine.snapshot()) == 2
            assert {route.match_host for route in engine.routes("socks")} == {
                "first.test", "second.test"}

    run_loop(check())


@pytest.mark.parametrize("failure", ["rejected", "exception"])
def test_failed_verification_cools_down_without_publishing_and_can_retry(
        run_loop, failure):
    async def check():
        clock, log = Clock(), Mock()
        first = (SimpleNamespace(accepted=False, detail="对照结果不足")
                 if failure == "rejected" else RuntimeError("probe failed"))
        verifier = AsyncMock(side_effect=[
            first, SimpleNamespace(accepted=True, detail="verified")])
        async with engine_for(verify=verifier, clock=clock, log=log) as (engine, _):
            submit(engine)
            await eventually(lambda: bool(log.call_args_list)
                             and engine.snapshot()[0].status == "冷却中")
            assert engine.routes("socks") == ()
            submit(engine, 10)
            clock.advance(899)
            submit(engine, 10)
            await settle()
            assert verifier.await_count == 1
            clock.advance(1)
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            assert verifier.await_count == 2

    run_loop(check())


def test_successful_direct_data_invalidates_even_a_cancellation_resistant_probe(run_loop):
    async def check():
        started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def verify(*args):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
            return SimpleNamespace(accepted=True, detail="late result")

        async with engine_for(verify=verify) as (engine, _):
            submit(engine)
            await asyncio.wait_for(started.wait(), 1)
            engine.observe(evidence(bytes_down=1, outcome="success", direction=""))
            await asyncio.wait_for(cancelled.wait(), 1)
            assert engine.snapshot()[0].failures == 0
            release.set()
            await settle()
            assert engine.routes("socks") == ()
            assert not engine.snapshot()[0].enabled

    run_loop(check())


@pytest.mark.parametrize("change", [
    "disabled", "removed", "changed", "listen-port", "protocol", "target-host",
    "target-port", "mode", "match-host", "desync", "fallback-hosts",
    "manual-enabled", "manual-disabled", "shutdown",
])
def test_config_changes_and_shutdown_discard_late_probe_results(run_loop, change):
    async def check():
        started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def verify(*args):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
            return SimpleNamespace(accepted=True, detail="late result")

        config = service()
        async with engine_for(config, verify=verify) as (engine, _):
            submit(engine)
            await asyncio.wait_for(started.wait(), 1)
            closing = None
            if change == "shutdown":
                closing = asyncio.create_task(engine.shutdown())
            elif change == "removed":
                engine.sync(())
            elif change == "disabled":
                engine.sync((replace(config, learn=False),))
            elif change.startswith("manual-"):
                manual = RouteConfig(
                    "manual", "learn.test", "127.0.0.1", 443,
                    enabled=change == "manual-enabled")
                engine.sync((replace(config, routes=(manual,)),))
            else:
                fields = {
                    "changed": {"gap_ms": config.gap_ms + 1},
                    "listen-port": {"listen_port": 9443},
                    "protocol": {"protocol": "tcp"},
                    "target-host": {"target_host": "127.0.0.2"},
                    "target-port": {"target_port": 8443},
                    "mode": {"mode": "raw"},
                    "match-host": {"match_host": "reserved.test"},
                    "desync": {"desync": "oob"},
                    "fallback-hosts": {"fallback_hosts": ("127.0.0.2",)},
                }
                engine.sync((replace(config, **fields[change]),))
            await asyncio.wait_for(cancelled.wait(), 1)
            release.set()
            if closing is not None:
                await asyncio.wait_for(closing, 1)
            await settle()
            assert engine.snapshot() == engine.routes("socks") == ()

    run_loop(check())


def test_unchanged_sync_preserves_learned_rule_and_ttl_expires_without_config_write(run_loop):
    async def check():
        clock, config = Clock(), service()
        async with engine_for(config, clock=clock, lifetime=30) as (engine, verify):
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            before, = engine.snapshot()
            engine.sync((replace(config),))
            clock.advance(29)
            assert engine.routes("socks") == (before.rule,)
            clock.advance(1)
            assert engine.routes("socks") == ()
            expired, = engine.snapshot()
            assert expired.rule is None and not expired.enabled
            assert before.rule is not None and before.enabled
            assert config.routes == ()
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            assert verify.await_count == 2

    run_loop(check())


def test_two_consecutive_learned_failures_roll_back_and_success_resets_streak(run_loop):
    async def check():
        clock = Clock()
        async with engine_for(clock=clock) as (engine, verify):
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            engine.observe(evidence(learned=True))
            assert engine.routes("socks")
            engine.observe(evidence(learned=True, bytes_down=1, outcome="success"))
            engine.observe(evidence(learned=True))
            assert engine.routes("socks")
            engine.observe(evidence(learned=True))
            assert engine.routes("socks") == ()
            rolled_back, = engine.snapshot()
            assert not rolled_back.enabled and rolled_back.rule is None
            submit(engine, 10)
            await settle()
            assert verify.await_count == 1
            clock.advance(900)
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            assert verify.await_count == 2

    run_loop(check())


def test_toggle_retains_verified_rule_and_snapshots_are_frozen(run_loop):
    async def check():
        item = evidence()
        with pytest.raises(FrozenInstanceError):
            item.outcome = "changed"
        async with engine_for() as (engine, verify):
            with pytest.raises(ValueError):
                engine.toggle("socks", "learn.test", 443)
            submit(engine)
            await eventually(lambda: bool(engine.routes("socks")))
            before, = engine.snapshot()
            assert isinstance(engine.snapshot(), tuple)
            with pytest.raises(FrozenInstanceError):
                before.enabled = False
            with pytest.raises(FrozenInstanceError):
                before.rule.target_host = "changed.test"
            assert engine.toggle("socks", "LEARN.TEST.", 443) is False
            assert engine.routes("socks") == ()
            disabled, = engine.routes("socks", enabled_only=False)
            assert not disabled.enabled and before.enabled
            submit(engine, 10)
            await settle()
            verify.assert_awaited_once()
            assert engine.toggle("socks", "learn.test", 443) is True
            assert engine.routes("socks") == (before.rule,)

    run_loop(check())


@pytest.mark.parametrize("edit", ["add", "update", "disable", "delete", "reorder"])
def test_route_only_edits_preserve_unrelated_candidates_and_learning_sessions(
        run_loop, edit):
    async def check():
        manual = RouteConfig("manual", "manual.test", "127.0.0.1", 443)
        second = replace(manual, name="second", match_host="second.manual.test")
        config = service(routes=() if edit == "add" else (manual, second))
        other = service("other", listen_port=8444)
        async with engine_for(config, other) as (engine, verify):
            submit(engine, 2)
            submit(engine, 2, port=8443)
            submit(engine, 2, service="other")
            before = engine.snapshot()
            session, other_session = engine.session("socks"), engine.session("other")
            routes = {
                "add": (manual,),
                "update": (replace(manual, target_host="127.0.0.2", gap_ms=7), second),
                "disable": (replace(manual, enabled=False), second),
                "delete": (second,),
                "reorder": (second, manual),
            }[edit]
            engine.sync((replace(config, routes=routes), other))
            assert engine.session("socks") is session
            assert engine.session("other") is other_session
            assert engine.snapshot() == before
            submit(engine, 1)
            await eventually(lambda: bool(engine.routes("socks")))
            verify.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
            pending = {(entry.service, entry.port): entry.failures
                       for entry in engine.snapshot() if entry.rule is None}
            assert pending == {("socks", 8443): 2, ("other", 443): 2}
            assert engine.routes("other") == ()

    run_loop(check())


@pytest.mark.parametrize("enabled", [False, True])
def test_manual_reservation_removes_only_its_exact_domain_port_and_keeps_rule_state(
        run_loop, enabled):
    async def check():
        clock, config = Clock(), service()
        other = service("other", listen_port=8444)
        async with engine_for(
                config, other, clock=clock, threshold=1, lifetime=30) as (engine, verify):
            submit(engine, 1)
            submit(engine, 1, port=8443)
            submit(engine, 1, host="third.test", sni="third.test")
            submit(engine, 1, service="other")
            await eventually(lambda: len(engine.snapshot()) == 4
                             and all(entry.rule is not None for entry in engine.snapshot()))
            assert engine.toggle("socks", "third.test", 443) is False
            before = {(entry.service, entry.host, entry.port): entry
                      for entry in engine.snapshot()}
            session = engine.session("socks")
            manual = RouteConfig(
                "manual", "LEARN.TEST.", "127.0.0.2", 443, enabled=enabled)
            clock.advance(10)
            engine.sync((replace(config, routes=(manual,)), other))
            remaining = {(entry.service, entry.host, entry.port): entry
                         for entry in engine.snapshot()}
            expected = {key: entry for key, entry in before.items()
                        if key != ("socks", "learn.test", 443)}
            assert remaining == expected
            assert engine.session("socks") is session
            assert [(route.match_host, route.target_port)
                    for route in engine.routes("socks")] == [("learn.test", 8443)]
            disabled = next(route for route in engine.routes(
                "socks", enabled_only=False) if route.match_host == "third.test")
            assert not disabled.enabled
            assert engine.routes("other") == (before[("other", "learn.test", 443)].rule,)
            submit(engine, 5)
            await settle()
            assert verify.await_count == 4
            # 无关编辑不能重新开始临时规则的寿命。
            clock.advance(19)
            assert engine.routes("socks")
            clock.advance(1)
            assert engine.routes("socks", enabled_only=False) == engine.routes("other") == ()

    run_loop(check())


@pytest.mark.parametrize("reservation", ["different-host", "different-port"])
def test_active_and_queued_probes_finish_after_unrelated_routes_change(
        run_loop, reservation):
    async def check():
        release, cancelled = asyncio.Event(), []

        async def verify(host, port, peer):
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append((host, port))
                raise
            return SimpleNamespace(accepted=True, detail="受控验证通过")

        verifier, config = AsyncMock(side_effect=verify), service()
        async with engine_for(
                config, verify=verifier, threshold=1, concurrency=1) as (engine, _):
            try:
                submit(engine, 1)
                submit(engine, 1, host="queued.test", sni="queued.test")
                await eventually(lambda: verifier.await_count == 1)
                before = engine.snapshot()
                session = engine.session("socks")
                manual = RouteConfig(
                    "unrelated",
                    "other.test" if reservation == "different-host" else "learn.test",
                    "127.0.0.2", 443 if reservation == "different-host" else 8443,
                    enabled=False)
                engine.sync((replace(config, routes=(manual,)),))
                await settle()
                assert not cancelled
                assert engine.snapshot() == before
                assert engine.session("socks") is session
                verifier.assert_awaited_once_with("learn.test", 443, "127.0.0.1")
                release.set()
                await eventually(lambda: len(engine.routes("socks")) == 2)
                assert {(route.match_host, route.target_port)
                        for route in engine.routes("socks")} == {
                            ("learn.test", 443), ("queued.test", 443)}
                assert [call.args for call in verifier.await_args_list] == [
                    ("learn.test", 443, "127.0.0.1"),
                    ("queued.test", 443, "127.0.0.1"),
                ]
                assert not cancelled
            finally:
                release.set()

    run_loop(check())


@pytest.mark.parametrize("enabled", [False, True])
def test_reserved_late_probe_cannot_write_back_or_cancel_unrelated_probe(run_loop, enabled):
    async def check():
        started, cancelled = asyncio.Event(), asyncio.Event()
        release_late, release_other, completed = (
            asyncio.Event(), asyncio.Event(), asyncio.Event())

        async def verify(host, port, peer):
            if port == 443 and not started.is_set():
                started.set()
                try:
                    await release_late.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release_late.wait()
                completed.set()
            else:
                await release_other.wait()
            return SimpleNamespace(accepted=True, detail="受控迟到验证结果")

        verifier, config = AsyncMock(side_effect=verify), service()
        async with engine_for(config, verify=verifier, threshold=1) as (engine, _):
            try:
                submit(engine, 1)
                submit(engine, 1, port=8443)
                await eventually(lambda: verifier.await_count == 2)
                other, = (entry for entry in engine.snapshot() if entry.port == 8443)
                reserved = RouteConfig(
                    "reserved", "LEARN.TEST.", "127.0.0.2", 443, enabled=enabled)
                engine.sync((replace(config, routes=(reserved,)),))
                await asyncio.wait_for(cancelled.wait(), 1)
                assert engine.snapshot() == (other,)
                release_late.set()
                await asyncio.wait_for(completed.wait(), 1)
                await settle()
                assert engine.snapshot() == (other,)
                release_other.set()
                await eventually(lambda: bool(engine.routes("socks")))
                assert [(route.match_host, route.target_port)
                        for route in engine.routes("socks")] == [("learn.test", 8443)]
                submit(engine, 5)
                await settle()
                assert verifier.await_count == 2
                engine.sync((config,))
                assert [(entry.host, entry.port) for entry in engine.snapshot()] == [
                    ("learn.test", 8443)]
                submit(engine, 1, peer_host="127.0.0.2")
                await eventually(lambda: len(engine.routes("socks")) == 2)
                renewed = next(route for route in engine.routes("socks")
                               if route.target_port == 443)
                assert renewed.target_host == "127.0.0.2"
                assert verifier.await_count == 3
            finally:
                release_late.set()
                release_other.set()

    run_loop(check())


def test_root_semantic_change_clears_only_changed_group_and_keeps_other_group_probes(run_loop):
    async def check():
        release, cancelled = asyncio.Event(), []

        async def verify(host, port, peer):
            if host.startswith("pending-"):
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.append(host)
            return SimpleNamespace(accepted=True, detail="受控验证通过")

        config, other = service(), service("other", listen_port=8444)
        verifier = AsyncMock(side_effect=verify)
        async with engine_for(config, other, verify=verifier, threshold=1) as (engine, _):
            try:
                submit(engine, 1)
                submit(engine, 1, service="other")
                await eventually(lambda: bool(engine.routes("socks"))
                                 and bool(engine.routes("other")))
                submit(engine, 1, host="pending-one.test", sni="pending-one.test")
                submit(engine, 1, service="other",
                       host="pending-other.test", sni="pending-other.test")
                await eventually(lambda: verifier.await_count == 4)
                other_before = engine.snapshot("other")
                session, other_session = engine.session("socks"), engine.session("other")
                engine.sync((replace(config, listen_port=9443), other))
                await eventually(lambda: bool(cancelled))
                assert cancelled == ["pending-one.test"]
                assert engine.session("socks") is not session
                assert engine.session("other") is other_session
                assert engine.snapshot("socks") == engine.routes("socks") == ()
                assert engine.snapshot("other") == other_before
                release.set()
                await eventually(lambda: len(engine.routes("other")) == 2)
                assert engine.snapshot("socks") == ()
                assert {route.match_host for route in engine.routes("other")} == {
                    "learn.test", "pending-other.test"}
                assert verifier.await_count == 4
            finally:
                release.set()

    run_loop(check())


def test_stop_awaits_cancelled_probe_and_restarts_with_fresh_evidence_and_sessions(run_loop):
    async def check():
        started, cancelled, release, completed = (
            asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event())

        async def verify(host, port, peer):
            if host == "pending.test":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
                completed.set()
            return SimpleNamespace(accepted=True, detail="受控验证结果")

        config, other = service(), service("other", listen_port=8444)
        verifier, stopping = AsyncMock(side_effect=verify), None
        async with engine_for(config, other, verify=verifier) as (engine, _):
            try:
                submit(engine)
                submit(engine, service="other")
                await eventually(lambda: bool(engine.routes("socks"))
                                 and bool(engine.routes("other")))
                submit(engine, 2, host="candidate.test", sni="candidate.test")
                submit(engine, host="pending.test", sni="pending.test")
                await asyncio.wait_for(started.wait(), 1)
                session, other_session = engine.session("socks"), engine.session("other")
                stopping = asyncio.create_task(engine.stop())
                await asyncio.wait_for(cancelled.wait(), 1)
                assert not stopping.done(), "stop 必须等待已取消的验证器完成清理"
                assert engine.snapshot() == ()
                assert engine.routes("socks") == engine.routes("other") == ()
                assert engine.session("socks") is engine.session("other") is None
                release.set()
                await asyncio.wait_for(stopping, 1)
                assert completed.is_set()
                assert engine.snapshot() == ()
                assert verifier.await_count == 3

                engine.sync((config, other))
                assert engine.session("socks") is not session
                assert engine.session("other") is not other_session
                assert engine.snapshot() == ()
                submit(engine, 2, peer_host="127.0.0.2")
                await settle()
                assert verifier.await_count == 3
                candidate, = engine.snapshot()
                assert candidate.failures == 2 and candidate.rule is None
                submit(engine, 1, peer_host="127.0.0.2")
                await eventually(lambda: bool(engine.routes("socks")))
                rule, = engine.routes("socks")
                assert rule.target_host == "127.0.0.2"
                assert engine.routes("other") == ()
                assert {entry.host for entry in engine.snapshot()} == {"learn.test"}
                assert verifier.await_count == 4
                assert verifier.await_args.args == ("learn.test", 443, "127.0.0.2")
            finally:
                release.set()
                if stopping is not None:
                    await asyncio.wait_for(stopping, 1)

    run_loop(check())
