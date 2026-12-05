"""Kiri 入口：配置检查、交互 TUI 及普通输出。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import kiri_core as core
from kiri_config import Config, load_config


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kiri", description="本地 TCP / SOCKS5 中继与配置控制台")
    if hasattr(parser, "color"):
        parser.color = False
    parser.add_argument("--config", required=True, type=Path, metavar="FILE",
                        help="TOML 配置路径；交互终端默认只编辑，F5 启停转发")
    parser.add_argument("--no-tui", action="store_true",
                        help="使用普通输出，不显示终端界面")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="仅校验配置并列出启用入口，不启动转发或终端界面")
    mode.add_argument("--diagnose", metavar="ENTRY",
                      help="主动诊断指定的启用入口，不启动监听或修改配置")
    parser.add_argument("--diagnose-route", metavar="RULE",
                        help="诊断指定规则；省略时选择首个启用规则")
    parser.add_argument("--diagnose-timeout", type=float, default=5.0,
                        metavar="SECONDS", help="每项诊断的超时，默认 5 秒，上限 30 秒")
    parser.add_argument("--json", action="store_true", help="诊断结果使用 JSON 输出")
    parser.add_argument("--log-file", type=Path, metavar="FILE",
                        help="持续保存运行日志，5 MiB 轮转，保留 3 个备份")
    return parser


def _use_tui(no_tui: bool) -> bool:
    return (not no_tui and sys.stdin.isatty() and sys.stdout.isatty()
            and os.environ.get("TERM") != "dumb")


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if (args.diagnose_route is not None or args.json) and args.diagnose is None:
        parser.error("--diagnose-route 和 --json 仅用于 --diagnose")
    if args.diagnose is not None and not args.diagnose.strip():
        parser.error("--diagnose 必须指定非空服务名")
    if not 0 < args.diagnose_timeout <= 30:
        parser.error("--diagnose-timeout 必须大于 0 且不超过 30 秒")
    if args.log_file is not None and not args.check and args.diagnose is None:
        try:
            _validate_log_path(args.config, args.log_file)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if not args.check and args.diagnose is None and _use_tui(args.no_tui):
        try:
            from kiri_tui import run_tui

            if args.log_file is not None:
                return _logged_run(args.log_file, lambda sink: run_tui(
                    args.config, log_sink=sink))
            return core._run(run_tui(args.config))
        except ModuleNotFoundError as exc:
            if exc.name not in ("textual", "tomlkit"):
                raise
            parser.error("TUI 依赖未安装，请使用项目 .venv 安装 requirements.txt，"
                         "或加 --no-tui 使用普通模式")
        except OSError as exc:
            parser.error(str(exc))
    try:
        config = load_config(args.config)
    except ValueError as exc:
        parser.error(str(exc))
    if args.check:
        _print_config(config, args.config)
        return 0
    if args.diagnose is not None:
        service = next((item for item in config.services
                        if item.name == args.diagnose), None)
        if service is None:
            parser.error(f"启用服务 [{args.diagnose}] 不存在")
        try:
            return core._run(_diagnose_cli(service, args))
        except ValueError as exc:
            parser.error(str(exc))
    if args.log_file is not None:
        try:
            return _logged_run(args.log_file, lambda sink: core._amain(
                config, log_sink=sink))
        except OSError as exc:
            parser.error(str(exc))
    return core._run(core._amain(config))


def _print_config(config: Config, path: Path) -> None:
    print(f"配置有效：{path}")
    group_names = {group.name for group in config.groups}
    active_groups = sum(service.name in group_names for service in config.services)
    if group_names:
        print(f"启用入口：{len(config.services)}"
              f"（分组 {active_groups}，独立服务 {len(config.services) - active_groups}）")
    else:
        print(f"启用服务：{len(config.services)}")
    for service in config.services:
        target = (f"{sum(route.enabled for route in service.routes)} 条启用规则"
                  if service.routes or not service.target_host else
                  core.format_endpoint(service.target_host, service.target_port))
        print(f"  [{service.name}] {core.format_endpoint(core.LISTEN_HOST, service.listen_port)} "
              f"-> {target}"
              + (" · 分组入口" if service.name in group_names else "")
              + (" · 自学习已开启" if service.learn else ""))


def _validate_log_path(config_path: Path, log_path: Path) -> None:
    from kiri_logging import ROTATION_BACKUPS

    config_path = config_path.resolve()
    destinations = (log_path, *(log_path.with_name(f"{log_path.name}.{index}")
                              for index in range(1, ROTATION_BACKUPS + 1)))
    for path in destinations:
        if (path.resolve() == config_path
                or (path.exists() and config_path.exists()
                    and path.samefile(config_path))):
            raise ValueError("--log-file 及轮转文件不能与配置文件指向同一文件")


async def _diagnose_cli(service, args):
    from kiri_diagnostics import diagnose, report_to_dict

    report = await diagnose(
        service, args.diagnose_route, timeout=args.diagnose_timeout)
    print(json.dumps(report_to_dict(report), ensure_ascii=False, indent=2)
          if args.json else str(report))
    return 0 if report.ok else 1


def _logged_run(path, start):
    from kiri_logging import LogRecorder

    with LogRecorder(path) as recorder:
        result = core._run(start(recorder))
    if recorder.error:
        print(f"kiri: {recorder.error}", file=sys.stderr)
    if recorder.dropped:
        print(f"kiri: 日志队列繁忙，跳过 {recorder.dropped} 条文件记录",
              file=sys.stderr)
    return result


if __name__ == "__main__":
    sys.exit(main())
