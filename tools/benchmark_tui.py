"""Measure TUI ticks in memory, without config I/O or networking."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from types import MappingProxyType, SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from kiri_config import Config, ConfigSnapshot, ServiceConfig
from kiri_core import LISTEN_HOST, LOG_BUFFER_LIMIT, RelayManager, ServiceRuntime, ServiceStats
from kiri_tui import KiriApp


class MemoryApp(KiriApp):
    """Populate the UI without loading a file or applying a runtime configuration."""

    async def _load(self):
        self.refresh_view()


async def measure(count: int, *, logs=LOG_BUFFER_LIMIT, batches=5, ticks=10,
                  activity="idle") -> dict:
    manager = RelayManager()
    services = tuple(
        ServiceConfig(f"service{index:03}", 18000 + index, LISTEN_HOST, 443,
                      mode="raw", gap_ms=0)
        for index in range(count)
    )
    manager.config = Config(services)
    manager.running = True
    manager.stats = {service.name: ServiceStats() for service in services}
    sections = {
        service.name: {
            "listen_port": service.listen_port, "target_host": service.target_host,
            "target_port": service.target_port, "mode": service.mode, "gap_ms": 0,
        }
        for service in services
    }
    names = tuple(sections)
    data = MappingProxyType({"enable": names, **sections})
    snapshot = ConfigSnapshot(
        text="", data=data, baseline_data=data, names=names, enabled=names,
        dirty=False, config=manager.config, error="",
        services=MappingProxyType({service.name: service for service in services}),
        groups=MappingProxyType({}),
    )
    for index in range(logs):
        manager.log("INFO", f"retained event {index}", names[index % count])
    path = PROJECT_ROOT / ".tmp" / "benchmark-memory.toml"
    app = MemoryApp(path, manager)
    app.store = SimpleNamespace(
        path=path, snapshot=snapshot, loaded=True, dirty=False)
    first = services[0]
    runtime = ServiceRuntime(first, manager.stats[first.name])
    if activity == "connections":
        manager.runtimes[first.name] = runtime
    connection = object()

    def tick():
        if activity == "traffic":
            runtime.stats.bytes_up += 1024
            runtime.stats.bytes_down += 2048
            manager.bytes_up += 1024
            manager.bytes_down += 2048
        elif activity == "connections":
            if runtime.tasks:
                runtime.tasks.clear()
            else:
                runtime.tasks.add(connection)
                runtime.stats.accepted += 1
                manager.accepted += 1
        app._tick()

    async with app.run_test(size=(120, 36)) as pilot:
        app._refresh_timer.stop()
        await pilot.pause()
        for _ in range(ticks):
            tick()
        samples = []
        for _ in range(batches):
            before = perf_counter()
            for _ in range(ticks):
                tick()
            samples.append((perf_counter() - before) * 1000)
    return {
        "services": count, "logs": len(manager.logs), "activity": activity,
        "batches": batches, "ticks_per_batch": ticks,
        "median_tick_ms": round(median(samples) / ticks, 6),
        "batches_ms": [round(sample, 6) for sample in samples],
    }


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--services", type=positive_int, nargs="+",
                        default=(2, 100, 500), metavar="N")
    parser.add_argument("--logs", type=int, default=LOG_BUFFER_LIMIT,
                        help=f"events to seed; log buffer retains at most {LOG_BUFFER_LIMIT}")
    parser.add_argument("--batches", type=positive_int, default=5)
    parser.add_argument("--ticks", type=positive_int, default=10,
                        help="ticks per measured batch and for warmup")
    parser.add_argument("--activity", choices=("idle", "traffic", "connections"),
                        default="idle",
                        help="keep counters idle, transfer bytes, or toggle one connection")
    args = parser.parse_args()
    if args.logs < 0:
        parser.error("--logs must be non-negative")
    for count in args.services:
        result = await measure(
            count, logs=args.logs, batches=args.batches, ticks=args.ticks,
            activity=args.activity)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
