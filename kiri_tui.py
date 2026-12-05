"""Kiri 配置控制台；所有网络工作交由 kiri_core 的 RelayManager。"""

from __future__ import annotations

import asyncio
import signal
import tempfile
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.worker import Worker, WorkerState
from textual.widgets import ContentSwitcher, DataTable, Input, OptionList, RichLog, Static

from kiri_config import DEFAULT_GAP_MS, DISK_HISTORY_LIMIT, ConfigStore
from kiri_core import LISTEN_HOST, LOG_BUFFER_LIMIT, RelayManager, format_endpoint
from kiri_forms import ChoiceDialog, GroupEditor, RoutesEditor, ServiceEditor
from kiri_interaction import (
    MENU_ACTIONS, NAVIGATION, PANEL_BY_ID, PANELS as PANEL_SPECS,
    FocusArea, InteractionContext, footer_hint,
)
from kiri_panels import ConnectionsPanel, DiagnosticsPanel, HistoryPanel, LearnPanel, MorePanel
from kiri_view import (
    MainRow, RateSampler, format_bytes, format_learning_counts, group_views,
    main_rows, service_views, update_stats,
)
from kiri_widgets import (
    THEME, KeyboardChoice, KeyboardToggle, detail_text, key_hint_text, selection_text,
    state_text,
)


class MainTable(DataTable):
    """左右键在当前列表里展开、折叠分组。"""

    BINDINGS = [
        Binding("home", "first_row", show=False),
        Binding("end", "last_row", show=False),
    ]

    def on_resize(self):
        self.call_after_refresh(self.app._fit_columns)

    def action_cursor_left(self):
        self.app.action_collapse_group()

    def action_cursor_right(self):
        self.app.action_expand_group()

    def action_first_row(self):
        self.move_cursor(row=0, animate=False)

    def action_last_row(self):
        self.move_cursor(row=max(0, self.row_count - 1), animate=False)


class ActivityLog(RichLog):
    """空格只在日志区域暂停显示，不影响主列表的勾选。"""

    BINDINGS = [Binding("space", "pause", show=False)]

    def action_pause(self):
        self.app.action_toggle_log_pause()

    def watch_scroll_y(self, old_value, new_value):
        super().watch_scroll_y(old_value, new_value)
        if self.is_mounted:
            self.call_after_refresh(self.app._refresh_panel_label)


class KiriApp(App[int]):
    TITLE = "Kiri"
    ENABLE_COMMAND_PALETTE = False
    COLUMNS = (
        ("选", "enabled"), ("入口 / 目标", "name"), ("状态", "state"),
        ("端口", "port"), ("上游 / 概况", "target"), ("连接", "active"),
    )
    PANELS = NAVIGATION
    CSS = """
    Screen {
        background: $background; color: $foreground;
        scrollbar-color: $panel; scrollbar-color-hover: $secondary;
        scrollbar-color-active: $accent; scrollbar-background: $background;
    }
    #masthead {
        height: 1; padding: 0 1; background: $panel;
    }
    #title { width: auto; min-width: 0; padding-right: 2; text-style: bold; color: $accent; }
    #runtime-switch {
        width: auto; height: 1; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $panel;
    }
    #runtime-switch:focus {
        border: none; border-left: solid $accent; background: $background;
    }
    #save-state { width: 1fr; min-width: 0; padding-left: 1; text-align: right; }
    #summary {
        height: 1;
        padding: 0 2; color: $text-muted;
    }
    .narrow #summary { height: 2; }
    #notice { display: none; height: auto; max-height: 3; padding: 0 1; color: $error; }
    .has-error #notice, .has-feedback #notice { display: block; }
    #workspace { height: 6; min-height: 5; padding: 0 1; }
    #services {
        width: 1fr; height: 1fr; border: round $panel;
        border-title-color: $text-muted; border-title-style: bold; background: $background;
    }
    #services:focus { border: round $accent; border-title-color: $accent; }
    #services > .datatable--header {
        background: $background; color: $secondary; text-style: bold;
    }
    #services > .datatable--odd-row { background: $background; }
    #services > .datatable--even-row { background: $background; }
    #services > .datatable--cursor {
        background: $accent; color: $background; text-style: bold;
    }
    #services:blur > .datatable--cursor {
        background: $panel; color: $foreground; text-style: none;
    }
    #group-form { display: none; width: 50; max-width: 48%; }
    .editing-group #group-form { display: block; }
    .editing-group #bottom {
        display: none;
    }
    .narrow.editing-group #workspace { layout: vertical; }
    .narrow.editing-group #services { height: 6; width: 1fr; }
    .narrow.editing-group #group-form { width: 1fr; max-width: 100%; }
    #routes-form { display: none; width: 76; max-width: 55%; }
    .editing-routes #routes-form { display: block; }
    .editing-routes #bottom {
        display: none;
    }
    #routes-form #routes-help { display: none; }
    .narrow.editing-routes #workspace { layout: vertical; }
    .narrow.editing-routes #services { height: 5; width: 1fr; }
    .narrow.editing-routes #routes-form { width: 1fr; max-width: 100%; }
    #bottom {
        height: 1fr; min-height: 6; margin: 1 1 0 1; border: round $panel;
        border-title-color: $foreground; border-subtitle-color: $text-muted;
        border-subtitle-align: left; background: $background;
    }
    #bottom:focus-within { border: round $accent; }
    #log-view, #logs, #detail-view, #diff-view, #help-view { height: 1fr; }
    #logs { padding: 0 1; }
    #log-search {
        display: none; height: 1; min-height: 1; padding: 0 1;
        border: none; border-left: solid $accent; background: $panel;
    }
    .searching-logs #log-search { display: block; }
    #connections-view, #history-view, #diagnostics-view, #learning-view { height: 1fr; }
    .wide #connections-view, .wide #learning-view,
    .wide #diagnostics-view, .wide #help-view { layout: horizontal; }
    .wide #connection-details, .wide #learning-details,
    .wide #diagnostic-results, .wide #help-details {
        width: 38%; height: 1fr; max-height: 100%;
        border-top: none; border-left: solid $panel;
    }
    .wide #connection-details:focus, .wide #learning-details:focus,
    .wide #diagnostic-results:focus, .wide #help-details:focus {
        border-left: solid $accent;
    }
    .wide .pane-heading { display: block; }
    .wide #diagnostic-targets { height: 1fr; }
    #details-small, #draft-diff { height: auto; padding: 1 2; max-width: 116; }
    #help-content { height: auto; padding: 0 1; }
    #key-help { height: 1; padding: 0 1; color: $foreground; background: $panel; }
    """
    BINDINGS = [
        Binding("a", "add_service", "新增"),
        Binding("e", "edit_selected", "编辑", show=False),
        Binding("d", "delete_selected", "删除"),
        Binding("space", "toggle_selected", "勾选"),
        Binding("ctrl+a", "select_all", "全选", show=False),
        Binding("ctrl+d", "clear_selection", "清空勾选", show=False),
        Binding("plus", "enable_selected", "启用所选项", show=False),
        Binding("minus", "disable_selected", "停用所选项", show=False),
        Binding("g", "add_group", "新增代理入口", show=False),
        Binding("left", "collapse_group", "折叠分组", show=False),
        Binding("right", "expand_group", "展开分组", show=False),
        Binding("ctrl+s", "save_config", "保存配置"),
        Binding("f5", "toggle_running", "启动 / 停止"),
        Binding("f6", "apply_runtime", "重试运行配置", show=False),
        Binding("r", "reload_config", "重载"),
        Binding("v", "toggle_log_mode", "原始日志", show=False),
        Binding("f", "toggle_log_filter", "筛选日志"),
        Binding("w", "toggle_log_errors", "仅看错误", show=False),
        Binding("z", "toggle_log_pause", "暂停日志", show=False),
        Binding("ctrl+e", "export_logs", "导出日志", show=False),
        *(Binding(panel.binding_keys, panel.action, panel.label,
                  show=not panel.secondary) for panel in PANEL_SPECS),
        Binding("ctrl+t", "cancel_diagnostics", "取消诊断", show=False),
        Binding("o", "edit_routes", "路由规则", show=False),
        Binding("ctrl+l", "toggle_learning", "切换草稿自学习", show=False),
        Binding("s", "adopt_learned", "纳入学习规则", show=False),
        Binding("u", "undo_draft", "撤销草稿", show=False),
        Binding("ctrl+y", "redo_draft", "重做草稿", show=False),
        Binding("slash", "search_logs", "搜索日志", show=False),
        Binding("j", "next_row", "下移", show=False),
        Binding("k", "previous_row", "上移", show=False),
        Binding("escape", "back", "返回", show=False),
        Binding("tab,shift+tab", "switch_area", "切换区域", priority=True, show=False),
        Binding("q", "request_quit", "退出"),
        Binding("ctrl+c", "request_quit", "退出", show=False, priority=True),
    ]

    def __init__(self, path: str | Path, manager: RelayManager | None = None,
                 *, log_sink=None):
        super().__init__()
        self.register_theme(THEME)
        self.theme = THEME.name
        self.store = ConfigStore(path, history_limit=DISK_HISTORY_LIMIT)
        self.manager = manager if manager is not None else RelayManager(log_sink=log_sink)
        self.manager.capture_details = True
        self._log_sink = log_sink
        self._sink_status = None
        self.busy = False
        self.error = ""
        self._rows: list[MainRow] = []
        self._row_keys = {}
        self._views = {}
        self._groups = {}
        self._running_services = {}
        self._service_views = ()
        self._group_views = ()
        self._view_inputs = None
        self._learning_inputs = ()
        self._learning_counts = {}
        self._config_version = 0
        self._rendered_collapsed = None
        self._active = 0
        self._summary_prefix = ""
        self._learning_summary = ""
        self._status_key = None
        self._static_values = {}
        self._details_key = None
        self._diff_key = None
        self._cells = {}
        self._collapsed: set[str] = set()
        self.editing_group = False
        self.editing_routes = False
        self._diagnostic_worker = None
        self._diagnostic_generation = 0
        self._log_query = ""
        self._group_return_row = None
        self._service_return_row = None
        self._log_key = None
        self._log_sequence = 0
        self.filter_selected = False
        self.errors_only = False
        self.raw_logs = False
        self._help_return: str | None = None
        self._paused_logs = None
        self._exporting = False
        self._feedback = Text()
        self._feedback_timer = None
        self.rates = RateSampler()
        self._refresh_timer = None
        self._terminating = False
        self._quit_pending = False
        self._layout_key = None
        self._column_widths = None
        self._runtime_target = self.manager.running
        self._runtime_request = None
        self._runtime_worker = None
        self._runtime_working = False
        self._runtime_seen_config = None
        self._runtime_error = ""
        self._rendered_running = None
        self._initial_load = True

    def compose(self) -> ComposeResult:
        with Horizontal(id="masthead"):
            yield Static("KIRI / 编辑中", id="title", markup=False)
            yield KeyboardToggle(
                "Kiri · F5",
                "on" if self._runtime_target else "off", id="runtime-switch")
            yield Static("", id="save-state", markup=False)
        yield Static("", id="summary", markup=False)
        yield Static("", id="notice", markup=False)
        with Horizontal(id="workspace"):
            yield MainTable(
                id="services", cursor_type="row", zebra_stripes=False,
                cursor_foreground_priority="css", cursor_background_priority="css")
            yield GroupEditor(self.store, id="group-form")
            yield RoutesEditor(self.store, id="routes-form")
        with ContentSwitcher(initial="log-view", id="bottom"):
            with Vertical(id="log-view"):
                yield Input(placeholder="搜索日志 · Enter 查看结果 · Esc 清空并关闭",
                            id="log-search")
                yield ActivityLog(id="logs", max_lines=LOG_BUFFER_LIMIT, min_width=0,
                                  wrap=True, markup=False)
            yield ConnectionsPanel(id="connections-view")
            yield HistoryPanel(id="history-view")
            yield DiagnosticsPanel(id="diagnostics-view")
            yield LearnPanel(id="learning-view")
            with VerticalScroll(id="detail-view"):
                yield Static("", id="details-small", markup=False)
            with VerticalScroll(id="diff-view"):
                yield Static("", id="draft-diff", markup=False)
            yield MorePanel(id="help-view")
        yield Static("", id="key-help", markup=False)

    async def on_mount(self):
        table = self.query_one("#services", DataTable)
        table.border_title = "代理入口 / 精确规则"
        for (label, key), width in zip(self.COLUMNS, (3, 18, 8, 6, 20, 4)):
            table.add_column(label, key=key, width=width)
        self._refresh_timer = self.set_interval(0.5, self._tick)
        await self._load()
        self._initial_load = False
        table.focus()

    def on_resize(self, event: Resize):
        self._update_layout(size=event.size)

    def _update_layout(self, *, size=None):
        if not self.is_running or not self.query("#workspace"):
            return
        size = self.size if size is None else size
        key = (size, len(self._rows), self._editing_inline)
        if key == self._layout_key:
            return
        self._layout_key = key
        self.set_class(size.width < 112, "narrow")
        self.set_class(size.width >= 160, "wide")
        self._refresh_summary()
        self.query_one("#workspace").styles.height = (
            "1fr" if self._editing_inline else
            max(6, min(len(self._rows) + 3, max(6, (size.height - 12) // 2))))
        self.call_after_refresh(self._fit_columns)
        self.call_after_refresh(self._refresh_logs)

    def _fit_columns(self):
        table = self.query_one("#services", DataTable)
        if not table.columns:
            return
        available = table.scrollable_content_region.width
        flexible = max(2, available - 33)
        name_width = max(1, flexible * 3 // 5)
        widths = (3, name_width, 8, 6, flexible - name_width, 4)
        if widths == self._column_widths:
            return
        self._column_widths = widths
        selected = self.selected_row
        table.clear(columns=True)
        for (label, key), width in zip(self.COLUMNS, widths):
            table.add_column(label, key=key, width=width)
        self._rows = []
        self._cells.clear()
        self._row_keys.clear()
        self._rendered_collapsed = None
        self.refresh_view(select=selected)

    async def _load(self):
        self._set_busy(True)
        try:
            await asyncio.to_thread(self.store.load)
            self.store.validate()
            self.error = ""
        except (ValueError, OSError) as exc:
            self._show_error(str(exc))
        finally:
            self._finish_operation()

    def _set_busy(self, value):
        self.busy = value
        self._status_key = None
        if self.is_running:
            if value:
                self._update_static(
                    "save-state", Text("处理中…", style=THEME.accent))
            self._refresh_help()

    def _refresh_help(self):
        context = self._interaction_context
        row = self.selected_row
        record = (self.query_one(LearnPanel).selected
                  if context.area == FocusArea.LEARNING else None)
        can_learn = False
        if context.area == FocusArea.LEARNING and context.editable:
            _, _, error = self._learning_context(
                self._learning_owner(row), require_running=False)
            can_learn = not error
        hint = key_hint_text(footer_hint(
            context, has_row=row is not None,
            member_group=(self.editing_group
                          and not self.query_one(GroupEditor).listener_group),
            paused=self._paused_logs is not None, raw_logs=self.raw_logs,
            learning_rule=record.rule is not None if record is not None else None,
            can_learn=can_learn,
            proxy_entry=self._listener_group_for_row(row) is not None))
        hint.no_wrap = True
        hint.overflow = "ellipsis"
        self._update_static("key-help", hint)

    def on_descendant_focus(self):
        if self.is_running and self.query("#key-help"):
            if self._editing_form and self._feedback_timer is not None:
                self._clear_feedback()
            self._refresh_save_state()
            self._refresh_help()

    def _update_static(self, widget_id, value):
        if self._static_values.get(widget_id) != value:
            self.query_one(f"#{widget_id}", Static).update(value)
            self._static_values[widget_id] = value

    def _finish_operation(self):
        self._set_busy(False)
        self.refresh_view()
        if self._terminating:
            self.exit(0)
        elif self._quit_pending:
            self._quit_pending = False
            self.action_request_quit()

    def _show_error(self, message):
        self.error = message
        self.manager.log("ERROR", message)
        if self.is_running:
            self._refresh_notice()

    def _refresh_notice(self):
        errors = "\n".join(dict.fromkeys(
            message for message in (self.error, self._runtime_error) if message))
        notice = Text(errors, style=THEME.error)
        if self._feedback:
            if errors:
                notice.append("\n")
            notice.append_text(self._feedback)
        self.set_class(bool(errors), "has-error")
        self.set_class(bool(self._feedback), "has-feedback")
        self._update_static("notice", notice)

    def _show_feedback(self, message, *, error=False):
        self._feedback = Text(message, style=THEME.error if error else THEME.accent)
        if self._feedback_timer is not None:
            self._feedback_timer.stop()
        self._feedback_timer = None if error else self.set_timer(5, self._clear_feedback)
        self._refresh_notice()
        self._refresh_help()

    def _clear_feedback(self):
        if self._feedback_timer is not None:
            self._feedback_timer.stop()
        self._feedback = Text()
        self._feedback_timer = None
        self._refresh_notice()
        self._refresh_help()

    @property
    def selected_row(self) -> MainRow | None:
        table = self.query_one("#services", DataTable)
        return self._rows[table.cursor_row] if 0 <= table.cursor_row < len(self._rows) else None

    @property
    def selected(self):
        row = self.selected_row
        return row.name if row else None

    def refresh_view(self, select=None, *, snapshots=None):
        if not self.is_running:
            return
        table = self.query_one("#services", DataTable)
        selected = select if select is not None else self.selected_row
        if isinstance(selected, str):
            selected = MainRow("service", selected)
        draft = self.store.snapshot
        desired = draft.config if draft is not None else None
        if desired != self._runtime_seen_config:
            self._runtime_seen_config = desired
            if (self.manager.running and desired == self.manager.config
                    and not self._runtime_working):
                if self.error == self._runtime_error:
                    self.error = ""
                self._runtime_error = ""
            if self._runtime_target and not self._initial_load:
                if desired is None:
                    if self._runtime_request and self._runtime_request[0] == "apply":
                        self._runtime_request = None
                elif desired != self.manager.config or self._runtime_working:
                    self._queue_runtime("apply", desired)
        snapshots = self.manager.snapshot() if snapshots is None else snapshots
        config = self.manager.config
        running = self.manager.running
        running_changed = running != self._rendered_running
        previous = self._view_inputs
        config_changed = (
            previous is None or draft is not previous[0]
            or config is not previous[1])
        stats_changed = previous is None or snapshots != previous[2]
        learning = (self.manager.learning_snapshot()
                    if (draft and draft.listener_groups) or config.groups else ())
        learning_changed = learning != self._learning_inputs
        if learning_changed:
            counts = {}
            for record in learning:
                if record.rule is not None:
                    continue
                index = (0 if record.status in ("等待验证", "验证中") else
                         1 if record.status == "观察中" else
                         2 if record.status == "TCP失败" else
                         3 if record.status == "冷却中" else None)
                if index is not None:
                    counts.setdefault(record.service, [0, 0, 0, 0])[index] += 1
            self._learning_counts = {
                name: tuple(values) for name, values in counts.items()}
        if config_changed:
            self._running_services = {service.name: service for service in config.services}
            self._service_views = service_views(draft, config, snapshots)
            self._group_views = group_views(draft, config, snapshots, learning=learning)
            self._config_version += 1
        else:
            if stats_changed:
                self._service_views, self._group_views = update_stats(
                    self._service_views, self._group_views, snapshots)
            if learning_changed:
                self._group_views = group_views(draft, config, snapshots, learning=learning)
        if config_changed or learning_changed or running_changed:
            counts = (
                f"{len(self._group_views)} 组 · "
                + (f"运行 {len(config.services)} 个入口" if running else
                   f"已选 {len(draft.enabled) if draft else 0} 个入口"))
            if (draft and draft.listener_groups) or config.groups:
                manual = sum(len(group.services) for group in self._group_views)
                learned = sum(len(group.learned) for group in self._group_views)
                counts += f" · 已存规则 {manual}"
                if learned:
                    counts += f" · 临时规则 {learned}"
            candidates = sum(sum(values) for values in self._learning_counts.values())
            self._learning_summary = f" · 学习候选 {candidates}" if candidates else ""
            self._summary_prefix = f"{self.store.path.name} · {counts}"
            self._rendered_running = running
        if config_changed or stats_changed or learning_changed:
            self._views = {view.name: view for view in self._service_views}
            self._groups = {view.name: view for view in self._group_views}
            self._collapsed.intersection_update(self._groups)
            self._view_inputs = (draft, config, dict(snapshots))
            self._learning_inputs = learning
            self._active = sum(snapshot.active for snapshot in snapshots.values())
        collapsed = frozenset(self._collapsed)
        rebuild_rows = (config_changed or learning_changed
                        or collapsed != self._rendered_collapsed)
        if rebuild_rows or stats_changed:
            rows = self._rows
            if rebuild_rows:
                rows = list(main_rows(
                    self._service_views, self._group_views, collapsed))
            with self.batch_update():
                self._refresh_table(
                    table, rows, selected, select is not None,
                    statistics_only=not rebuild_rows)
            self._rendered_collapsed = collapsed
        elif select is not None:
            self._select_row(table, selected, rows_changed=False)
        self._refresh_summary()
        phase = ("停止中" if self._runtime_working and not self._runtime_target else
                 "启动中" if self._runtime_working and not running else
                 "运行中" if running else "编辑中")
        title = Text("KIRI", style=f"bold {THEME.accent}",
                     no_wrap=True, overflow="ellipsis")
        title.append(f" / {phase}", style=THEME.success if running else THEME.secondary)
        self._update_static("title", title)
        choice = self.query_one("#runtime-switch", KeyboardChoice)
        value = "on" if self._runtime_target else "off"
        if choice.value != value:
            choice.value = value
            choice.refresh(layout=True)
        self._refresh_save_state()
        self._refresh_help()
        self._refresh_details()
        self._refresh_diff()
        self._refresh_logs()
        self._refresh_connections()
        self._refresh_learning()
        self._update_layout()

    def _refresh_summary(self):
        up, down = self.rates.total
        traffic = Text(
            f"连接 {self._active} · ↑ {format_bytes(up)}/s  ↓ {format_bytes(down)}/s"
            f"{self._learning_summary}", style=THEME.variables["text-muted"])
        summary = Text(self._summary_prefix, no_wrap=True, overflow="ellipsis")
        if self.size.width < 112:
            summary.append("\n")
        else:
            width = max(1, self.size.width - 4)
            summary.truncate(max(0, width - traffic.cell_len - 2), overflow="ellipsis")
            summary.append(" " * max(2, width - summary.cell_len - traffic.cell_len))
        summary.append_text(traffic)
        self._update_static("summary", summary)

    def _refresh_save_state(self):
        draft = self.store.snapshot
        config = self.manager.config
        running = self.manager.running
        desired = draft.config if draft is not None else None
        editing = self._editing_form
        learned = sum(record.enabled for group in self._group_views
                      for record in group.learned)
        status_key = (
            self._config_version, self.busy, self.error, self._runtime_error,
            running, self._runtime_working, self._runtime_target, editing, learned)
        if status_key != self._status_key:
            status, color = ("已保存", THEME.success)
            if self.busy:
                status, color = "处理中…", THEME.accent
            elif not self.store.loaded or draft and draft.config is None:
                status, color = "配置待修复", THEME.error
            elif editing:
                status, color = "正在编辑 · Enter 保存", THEME.warning
            elif self.error or self._runtime_error:
                status, color = (
                    "未保存" if draft and draft.dirty else "已保存", THEME.error)
            elif draft and draft.dirty:
                status, color = "未保存 · Ctrl+S", THEME.warning
            elif learned:
                status, color = f"临时规则 {learned} · Ctrl+S 保存", THEME.warning
            if running and desired != config:
                status += (" · 同步中" if self._runtime_working and self._runtime_target else
                           " · 运行配置待更新 · F6")
                if color != THEME.error:
                    color = THEME.warning
            self._update_static("save-state", Text(status, style=color))
            self._refresh_notice()
            self._status_key = status_key

    def _select_row(self, table, selected, *, rows_changed):
        rows = self._rows
        if selected is not None and selected not in rows:
            if selected.kind in ("route", "learned"):
                selected = MainRow("group", selected.group) if selected.group else None
            else:
                selected = next(
                    (row for row in rows
                     if (row.kind, row.name) == (selected.kind, selected.name)),
                    MainRow("group", selected.group)
                    if rows_changed and selected.group else None)
        if selected in rows or rows_changed:
            index = (rows.index(selected) if selected in rows
                     else min(table.cursor_row, max(0, len(rows) - 1)))
            table.move_cursor(row=index, animate=False)

    def _listener_group_for_row(self, row):
        if row is None:
            return None
        name = row.name if row.kind == "group" else row.group
        group = self._groups.get(name)
        return group if group is not None and group.selected is not None else None

    def _row_route(self, row):
        group = self._listener_group_for_row(row)
        if group is None:
            return None
        if row.kind == "route":
            return next((route for route in group.services if route.name == row.name), None)
        record = self._row_learned(row)
        return record.rule if record is not None else None

    def _row_learned(self, row):
        group = self._listener_group_for_row(row)
        if group is None or row.kind != "learned":
            return None
        return next((record for record in group.learned
                     if record.rule is not None and record.rule.name == row.name), None)

    def _route_state(self, group, route):
        if not self.manager.running:
            return "未运行" if route.enabled else "停用"
        actual = self._running_services.get(group.name)
        saved = next((item for item in actual.routes if item.name == route.name), None
                     ) if actual is not None else None
        if not group.listening:
            return "待启用" if group.selected and route.enabled else "停用"
        if saved != route:
            return "待修改"
        return "运行" if route.enabled else "停用"

    def _refresh_table(self, table, rows, selected, select_requested, *,
                       statistics_only=False):
        rows_changed = rows != self._rows
        previous_index = table.cursor_row
        if rows_changed:
            table.clear()
            self._cells.clear()
            self._row_keys.clear()
            self._rows = rows
            used_names = set()
            for row in rows:
                # 组及重复成员使用 DataTable 的匿名键，避免与任意服务名冲突。
                key = row.name if row.kind == "service" and row.name not in used_names else None
                if row.kind == "service":
                    used_names.add(row.name)
                self._row_keys[row] = table.add_row(*("",) * len(self.COLUMNS), key=key)
            table.move_cursor(
                row=min(previous_index, max(0, len(rows) - 1)), animate=False)
        if rows_changed or select_requested:
            self._select_row(table, selected, rows_changed=rows_changed)
        for index, row in enumerate(rows):
            prefix = ""
            if row.group is not None:
                last = index + 1 == len(rows) or rows[index + 1].group != row.group
                prefix = "  └─ " if last else "  ├─ "
            if statistics_only:
                if row.kind == "group":
                    active = self._groups[row.name].active
                elif row.kind in ("route", "learned"):
                    active = "—"
                else:
                    snapshot = self._views[row.name].stats
                    active = snapshot.active if snapshot else 0
                cells = {"active": str(active)}
            elif row.kind == "group":
                group = self._groups[row.name]
                marker = "▸" if row.name in self._collapsed else "▾"
                learning_counts = self._learning_counts.get(row.name)
                if group.selected is None:
                    target = (f"已选 {group.enabled}/{group.total} · "
                              f"运行 {group.running}/{group.total}")
                elif learning_counts:
                    target = (f"学习 {'开' if group.learn else '关'} · "
                              f"候选 {sum(learning_counts)}")
                else:
                    target = (f"学习 {'开' if group.learn else '关'} · "
                              f"规则 {group.enabled}/{group.total}")
                cells = {
                    "name": Text(f"{marker} {row.name}", style=f"bold {THEME.accent}",
                                 overflow="ellipsis", no_wrap=True),
                    "enabled": selection_text(
                        group.selected if group.selected is not None else
                        True if group.total and group.enabled == group.total else
                        None if group.enabled else False),
                    "state": state_text(
                        "未运行" if not self.manager.running
                        and group.state not in ("配置错误", "配置不可用") else group.state),
                    "port": str(group.listen_port) if group.listen_port is not None else "—",
                    "target": Text(
                        target, overflow="ellipsis", no_wrap=True),
                    "active": str(group.active),
                }
            elif row.kind in ("route", "learned"):
                group = self._groups[row.group]
                route = self._row_route(row)
                record = self._row_learned(row)
                enabled = record.enabled if record is not None else route.enabled
                state = state_text(
                    record.status if record is not None else self._route_state(group, route))
                cells = {
                    "name": Text(
                        prefix + format_endpoint(route.match_host or "—", route.target_port),
                        style=state.style, overflow="ellipsis", no_wrap=True),
                    "enabled": selection_text(enabled),
                    "state": state,
                    "port": str(group.listen_port) if group.listen_port is not None else "—",
                    "target": Text(
                        format_endpoint(route.target_host or "—", route.target_port),
                        overflow="ellipsis", no_wrap=True),
                    "active": "—",
                }
            else:
                view = self._views[row.name]
                section, snapshot = view.section, view.stats
                target = format_endpoint(
                    str(section.get("target_host", "—")), section.get("target_port", "—"))
                if isinstance(section.get("routes"), (list, tuple)):
                    target = f"{len(section['routes'])} 条精确规则"
                state = state_text(
                    "未运行" if not self.manager.running and view.state != "配置错误"
                    else view.state)
                cells = {
                    "name": Text(prefix + row.name, style=state.style,
                                 overflow="ellipsis", no_wrap=True),
                    "enabled": selection_text(view.enabled),
                    "state": state,
                    "port": str(section.get("listen_port", "—")),
                    "target": Text(target, overflow="ellipsis", no_wrap=True),
                    "active": str(snapshot.active if snapshot else 0),
                }
            for key, value in cells.items():
                if self._cells.get((row, key)) != value:
                    table.update_cell(self._row_keys[row], key, value)
                    self._cells[row, key] = value
        if not statistics_only:
            subtitle = Text("" if rows else "暂无代理入口 · a 新增")
            if table.border_subtitle != subtitle:
                table.border_subtitle = subtitle

    def _refresh_details(self):
        if (self._editing_inline
                or self.query_one("#bottom", ContentSwitcher).current != "detail-view"):
            self._details_key = None
            return
        row = self.selected_row
        name = row.name if row else None
        group = self._groups.get(name) if row and row.kind == "group" else None
        owner = self._listener_group_for_row(row)
        if row is not None and row.kind in ("route", "learned"):
            route = self._row_route(row)
            record = self._row_learned(row)
            actual = self._running_services.get(row.group)
            key = (row, owner, route, record, actual)
            if key == self._details_key:
                return
            self._details_key = key
            state = record.status if record is not None else self._route_state(owner, route)
            text = (
                f"{'临时规则' if record is not None else '精确规则'}  "
                f"{format_endpoint(route.match_host or '—', route.target_port)}\n"
                f"所属入口  {row.group}\n"
                f"SOCKS5  {format_endpoint(LISTEN_HOST, owner.listen_port)}\n"
                f"状态  {state}\n"
                f"勾选  {'启用' if (record.enabled if record else route.enabled) else '停用'}\n"
                f"目标上游  {format_endpoint(route.target_host, route.target_port)}\n"
                f"模式  {route.mode}\n间隔  {route.gap_ms} ms\n"
                f"DPI 去同步  {route.desync}\n"
                + ("备用主机  " + " → ".join(route.fallback_hosts) + "\n"
                   if route.fallback_hosts else "")
                + (f"\n候选 IP  {record.peer_host}\n失败次数  {record.failures}\n"
                   f"{record.detail}\n\n临时规则已生效；Ctrl+S 保存到这个代理入口。"
                   if record is not None else
                   "\n有效草稿在运行中自动同步。"))
            self.query_one("#details-small", Static).update(detail_text(text))
            return
        view = self._views.get(name)
        actual = self._running_services.get(name) if group is None else None
        if group is not None and group.selected is not None:
            rate_up, rate_down = self.rates.services.get(group.name, (0, 0))
        elif group is not None:
            rate_up = sum(self.rates.services.get(member, (0, 0))[0]
                          for member in group.members)
            rate_down = sum(self.rates.services.get(member, (0, 0))[1]
                            for member in group.members)
        else:
            rate_up, rate_down = self.rates.services.get(name, (0, 0))
        key = (row, group or view, actual, rate_up, rate_down)
        if key == self._details_key:
            return
        self._details_key = key
        if group is not None and group.selected is not None:
            text = (
                f"代理入口  {name}\n"
                f"草稿状态  {group.state if self.manager.running else '编辑中'}\n"
                f"入口勾选  {'启用' if group.selected else '停用'}\n"
                f"实际监听  {'运行' if group.listening else '未运行'}\n"
                f"SOCKS5  {format_endpoint(LISTEN_HOST, group.listen_port)}\n"
                f"TLS 自学习  {'开启' if group.learn else '关闭'}\n"
                f"规则启用  {group.enabled}/{group.total}\n"
                f"连接  {group.active}\n"
                f"速率 ↑ {format_bytes(rate_up)}/s  ↓ {format_bytes(rate_down)}/s\n\n"
                "客户端使用这个 SOCKS5 端口；验证通过的学习规则自动生效，Ctrl+S 保存。")
        elif group is not None:
            text = (
                f"分组  {name}\n"
                f"草稿状态  {group.state}\n"
                f"启用  {group.enabled}/{group.total}\n"
                f"实际运行  {group.running}/{group.total}\n"
                f"连接  {group.active}\n"
                f"速率 ↑ {format_bytes(rate_up)}/s\n"
                f"速率 ↓ {format_bytes(rate_down)}/s\n\n"
                "成员\n" + "\n".join(f"  {member}" for member in group.members))
        elif view is None:
            text = "暂无代理入口\n\n按 a 新增入口，填写用途与代理端口。"
        else:
            section, snapshot = view.section, view.stats
            protocol = section.get("protocol", "tcp")
            actual_target = (
                f"{sum(route.enabled for route in actual.routes)} 条启用规则"
                if actual and (actual.routes or not actual.target_host) else
                format_endpoint(actual.target_host, actual.target_port) if actual else "—")
            match_line = (f"精确匹配  {section.get('match_host', '—')}\n"
                          if protocol == "socks5" else "")
            if section.get("routes"):
                match_line = f"精确规则  {len(section['routes'])} 条 · o 编辑规则\n"
            routed = "routes" in section
            draft_target = ("按精确规则选择" if routed else format_endpoint(
                str(section.get("target_host", "—")), section.get("target_port", "—")))
            strategy = ("转发策略  按规则设置 · o 查看和编辑\n" if routed else
                        f"模式  {section.get('mode', 'auto')}\n"
                        f"间隔  {section.get('gap_ms', DEFAULT_GAP_MS)} ms\n"
                        f"DPI 去同步  {section.get('desync', 'none')}\n")
            fallback_line = (
                "候选上游  " + " → ".join(section["fallback_hosts"]) + "\n"
                if not routed and section.get("fallback_hosts") else "")
            text = (
                f"服务  {name}\n"
                f"所属分组  {'、'.join(view.groups) if view.groups else '未分组'}\n"
                f"草稿状态  {view.state if self.manager.running else '编辑中'}\n"
                f"实际状态  {'运行' if view.running else '未运行'}\n"
                f"实际入口  {format_endpoint(LISTEN_HOST, actual.listen_port) if actual else '未监听'}\n"
                f"实际上游  {actual_target}\n\n"
                f"入站协议  {str(protocol).upper()}\n"
                f"{match_line}"
                f"草稿入口  {format_endpoint(LISTEN_HOST, section.get('listen_port', '—'))}\n"
                f"草稿上游  {draft_target}\n"
                f"{fallback_line}"
                f"{strategy}"
                f"连接  {snapshot.active if snapshot else 0}\n"
                f"累计接入  {snapshot.accepted if snapshot else 0}\n\n"
                f"已转发 ↑ {format_bytes(snapshot.bytes_up if snapshot else 0)}\n"
                f"已转发 ↓ {format_bytes(snapshot.bytes_down if snapshot else 0)}\n"
                f"速率 ↑ {format_bytes(rate_up)}/s\n"
                f"速率 ↓ {format_bytes(rate_down)}/s\n\n"
                f"最近错误\n{snapshot.last_error if snapshot and snapshot.last_error else '无'}")
        self.query_one("#details-small", Static).update(detail_text(text))

    def _refresh_diff(self):
        if (self._editing_inline
                or self.query_one("#bottom", ContentSwitcher).current != "diff-view"):
            return
        draft, config = self.store.snapshot, self.manager.config
        error = draft.error if draft else self.store.error
        learned = self._learning_to_save()
        previous = self._diff_key
        if (previous is not None and previous[0] is draft
                and previous[1] is config and previous[2:] == (
                    error, self.manager.running, self._runtime_error, learned)):
            return
        self._diff_key = (draft, config, error, self.manager.running,
                          self._runtime_error, learned)
        text = Text()
        if error:
            text.append(f"配置待修复：{error}\n\n", style=THEME.error)
        if draft is None:
            text.append("修复配置文件后按 r 重载。")
        else:
            diff = self.store.diff()
            if diff:
                text.append("未保存的草稿差异 · Ctrl+S 仅保存\n\n",
                            style=THEME.warning)
                for line in diff.splitlines(keepends=True):
                    style = (THEME.success if line.startswith("+") else
                             THEME.error if line.startswith("-") else
                             THEME.accent if line.startswith("@") else "")
                    text.append(line, style=style)
            elif draft.config is None or error:
                text.append("没有文本差异。")
            elif self.manager.running and draft.config != config:
                text.append("没有文本差异。\n运行配置待更新，按 F6 重试；F5 停止。",
                            style=THEME.warning)
            elif not self.manager.running:
                text.append("没有文本差异，配置已保存。\n当前编辑中；F5 启动。",
                            style=THEME.success)
            else:
                text.append("没有文本差异，配置已同步。", style=THEME.success)
            if learned:
                text.append("\n\n待保存的学习规则 · Ctrl+S 保存\n", style=THEME.warning)
                for name, rules in learned.items():
                    for rule in rules:
                        text.append(
                            f"  {name}  {format_endpoint(rule.match_host, rule.target_port)}"
                            f" → {rule.target_host}\n", style=THEME.success)
        self.query_one("#draft-diff", Static).update(text)

    def _refresh_logs(self):
        if not self.is_running:
            return
        self._refresh_panel_label()
        log = self.query_one("#logs", RichLog)
        if (self._editing_inline
                or self.query_one("#bottom", ContentSwitcher).current != "log-view"
                or log.scrollable_content_region.width <= 0):
            return
        only_selected = self.filter_selected
        selected = self._selected_services() if only_selected else ()
        key = (only_selected, self.selected_row if only_selected else None,
               selected, self.errors_only, self._log_query, self.raw_logs)
        events = self.manager.logs if self._paused_logs is None else self._paused_logs
        follow = log.is_vertical_scroll_end
        if key != self._log_key or (
                events and (self._log_sequence < events[0].sequence - 1
                            or self._log_sequence > events[-1].sequence)):
            log.clear()
            self._log_sequence = 0
            self._log_key = key
            follow = True
        if not events or self._log_sequence == events[-1].sequence:
            return
        members = frozenset(selected) if only_selected else None
        pending = []
        for event in reversed(events):
            if event.sequence <= self._log_sequence:
                break
            pending.append(event)
        with self.batch_update():
            for event in reversed(pending):
                if not self._matches_log(event, members):
                    continue
                error = event.level == "ERROR"
                color = THEME.error if error else THEME.foreground
                if self.raw_logs:
                    line = Text(f"{event.timestamp} ", style=THEME.variables["text-muted"])
                    line.append(event.level, style=(
                        THEME.error if error else THEME.accent))
                    line.append(f" [{event.service or 'kiri'}] ", style=THEME.secondary)
                    line.append(event.message, style=color)
                else:
                    line = Text(f"{event.timestamp.partition('.')[0]} ",
                                style=THEME.variables["text-muted"])
                    line.append("! " if error else "· ",
                                style=THEME.error if error else THEME.accent)
                    line.append(f"{event.service or 'kiri'}  ", style=THEME.secondary)
                    line.append(event.summary or event.message, style=color)
                log.write(line, scroll_end=False)
            if follow:
                log.scroll_end(animate=False, x_axis=False)
        self._log_sequence = events[-1].sequence

    def _refresh_panel_label(self):
        current = self.query_one("#bottom", ContentSwitcher).current
        spec = PANEL_BY_ID[current]
        navigation = Text(no_wrap=True, overflow="ellipsis")
        for panel, key, label in self.PANELS:
            if navigation:
                navigation.append(" ")
            active = panel == current or panel == "help-view" and spec.secondary
            if active:
                navigation.append(
                    f" {key} {label} ", style=f"bold {THEME.background} on {THEME.accent}")
            else:
                navigation.append(f" {key} ", style=f"bold {THEME.secondary}")
                navigation.append(f"{label} ", style=THEME.variables["text-muted"])
        bottom = self.query_one("#bottom", ContentSwitcher)
        if spec.secondary:
            navigation.append(f" › {spec.label}", style=f"bold {THEME.accent}")
        if bottom.border_title != navigation.markup:
            bottom.border_title = navigation
        row = self.selected_row
        scope = "全部服务"
        if self.filter_selected:
            scope = (
                f"分组 {row.group}" if row and row.kind in ("route", "learned") else
                f"{'分组' if row and row.kind == 'group' else '服务'} "
                f"{row.name if row else '—'}")
        if current == "learning-view":
            panel = self.query_one(LearnPanel)
            owner = panel.service_name
            subtitle = f"{owner or '—'}"
            if panel.listen_port is not None:
                subtitle += f" · SOCKS5 {format_endpoint(LISTEN_HOST, panel.listen_port)}"
            subtitle += " · 自动学习"
            counts = self._learning_counts.get(owner)
            if counts:
                subtitle += f" · {format_learning_counts(counts)}"
        elif current == "log-view":
            level = "仅错误" if self.errors_only else "全部级别"
            log = self.query_one("#logs", RichLog)
            playback = ("已暂停" if self._paused_logs is not None else
                        "历史 · End 最新" if log.max_scroll_y and
                        not log.is_vertical_scroll_end else "实时")
            mode = "原始" if self.raw_logs else "简洁"
            subtitle = f"{mode} · f {scope} · w {level} · {playback}"
            if self._log_query:
                subtitle += f" · 搜索：{self._log_query}"
        else:
            subtitle = {
                "connections-view": f"{scope} · 当前及最近 200 条",
                "history-view": "恢复到草稿",
                "diagnostics-view": "运行配置 · 精确目标",
                "diff-view": "已保存 → 当前草稿",
                "detail-view": f"{row.name if row else '—'}",
                "help-view": "操作菜单 · 当前项说明",
            }.get(current, "")
        label = Text(subtitle, no_wrap=True, overflow="ellipsis")
        if bottom.border_subtitle != label.markup:
            bottom.border_subtitle = label

    def _selected_services(self) -> tuple[str, ...]:
        row = self.selected_row
        if row is None:
            return ()
        if row.kind == "group":
            group = self._groups.get(row.name)
            return ((row.name,) if group.selected is not None else group.members
                    ) if group else ()
        if row.kind in ("route", "learned"):
            return (row.group,)
        return (row.name,)

    def _tick(self):
        if not self.is_running:
            return
        snapshots = self.manager.snapshot()
        self.rates.sample(snapshots, (self.manager.bytes_up, self.manager.bytes_down))
        self.refresh_view(snapshots=snapshots)
        if self._log_sink is not None:
            status = (getattr(self._log_sink, "error", ""),
                      getattr(self._log_sink, "dropped", 0))
            if status != self._sink_status:
                self._sink_status = status
                if status[0] or status[1]:
                    self._show_feedback(
                        status[0] or f"日志队列繁忙，跳过 {status[1]} 条文件记录",
                        error=True)

    @on(DataTable.RowHighlighted, "#services")
    def row_changed(self):
        if self.is_running:
            self._refresh_help()
            self._refresh_details()
            self._refresh_logs()
            self._refresh_connections()
            self._refresh_learning()
            self._refresh_more()

    @on(DataTable.RowSelected, "#services")
    def row_selected(self):
        self.action_edit_selected()

    @property
    def _editing_inline(self):
        return self.editing_group or self.editing_routes

    @property
    def _editing_form(self):
        return (self.editing_group
                or self.editing_routes and self.query_one(RoutesEditor).editing_route
                or any(isinstance(screen, ServiceEditor) for screen in self.screen_stack))

    @property
    def _interaction_context(self) -> InteractionContext:
        if not self.is_running or not self.query("#services"):
            return InteractionContext()
        panel = self.query_one("#bottom", ContentSwitcher).current or "log-view"
        focused = self.focused
        if len(self.screen_stack) != 1:
            area = FocusArea.MODAL
        elif self.editing_group:
            area = FocusArea.GROUP_FORM
        elif self.editing_routes:
            area = (FocusArea.ROUTE_FORM if self.query_one(RoutesEditor).editing_route
                    else FocusArea.ROUTE_LIST)
        elif focused is None:
            area = FocusArea.NONE
        elif isinstance(focused, Input):
            area = FocusArea.SEARCH if focused.id == "log-search" else FocusArea.TEXT
        else:
            identifiers = {node.id for node in focused.ancestors_with_self}
            spec = PANEL_BY_ID[panel]
            area = (
                FocusArea.MAIN if "services" in identifiers else
                FocusArea.RUNTIME if "runtime-switch" in identifiers else
                FocusArea.LOGS if "logs" in identifiers else
                FocusArea.LEARNING if "learning-table" in identifiers else
                FocusArea.DETAILS if spec.details_id and spec.details_id in identifiers else
                FocusArea.PANEL)
        return InteractionContext(area, panel, self.store.loaded, self.busy)

    def check_action(self, action, parameters):
        return self._interaction_context.allows(action)

    def _main_view_active(self):
        return (self.is_running and len(self.screen_stack) == 1
                and not self._editing_inline)

    def action_toggle_log_mode(self):
        if self._interaction_context.log_actions:
            self.raw_logs = not self.raw_logs
            self._refresh_logs()
            self._refresh_help()

    def action_toggle_log_filter(self):
        if self._interaction_context.allows("toggle_log_filter"):
            self.filter_selected = not self.filter_selected
            self._refresh_logs()
            self._refresh_connections()

    def _matches_log(self, event, members):
        return ((self.raw_logs or not event.detail or event.level == "ERROR")
                and (not self.errors_only or event.level == "ERROR")
                and (members is None or event.service in members)
                and (not self._log_query
                     or self._log_query.casefold() in
                     f"{event} {event.summary}".casefold()))

    def action_toggle_log_errors(self):
        if self._interaction_context.log_actions:
            self.errors_only = not self.errors_only
            self._refresh_logs()

    def action_toggle_log_pause(self):
        if self._interaction_context.log_actions:
            self._paused_logs = (
                tuple(self.manager.logs) if self._paused_logs is None else None)
            self._refresh_logs()
            self._refresh_help()

    def action_export_logs(self):
        if not self._interaction_context.log_actions or self._exporting:
            return
        members = frozenset(self._selected_services()) if self.filter_selected else None
        events = self.manager.logs if self._paused_logs is None else self._paused_logs
        selected = tuple(event for event in events if self._matches_log(event, members))
        if not selected:
            self._show_feedback("当前筛选没有可导出的日志")
            return
        self._exporting = True
        self.run_worker(self._export_logs(selected), group="logs")

    def _write_log_export(self, events):
        directory = self.store.path.parent / "logs"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=directory,
                    prefix=datetime.now().strftime("kiri-%Y%m%d-%H%M%S-"),
                    suffix=".log", delete=False) as stream:
                path = Path(stream.name)
                stream.write("\n".join(str(event) for event in events) + "\n")
            return path
        except BaseException:
            if path is not None:
                with suppress(OSError):
                    path.unlink()
            raise

    async def _export_logs(self, events):
        try:
            path = await asyncio.to_thread(self._write_log_export, events)
        except (OSError, UnicodeError) as exc:
            message = f"日志导出失败：{exc}"
            self.manager.log("ERROR", message)
            self._show_feedback(message, error=True)
            self._refresh_logs()
        else:
            self._show_feedback(f"已导出 {len(events)} 条日志：logs/{path.name}")
        finally:
            self._exporting = False

    def _show_panel(self, panel_id: str, focus_id: str | None = None):
        if self._main_view_active():
            if panel_id != "help-view":
                self._help_return = None
            self.query_one("#bottom", ContentSwitcher).current = panel_id
            self._refresh_more()
            target = focus_id or PANEL_BY_ID[panel_id].focus_id
            self.query_one(f"#{target}").focus()
            self._refresh_panel_label()
            self._refresh_details()
            self._refresh_diff()
            self._refresh_connections()
            self._refresh_learning()
            self._refresh_help()
            self.call_after_refresh(self._refresh_logs)

    def action_show_logs(self):
        self._show_panel("log-view")

    def action_show_details(self):
        self._show_panel("detail-view")

    def action_show_diff(self):
        self._show_panel("diff-view")

    def action_show_help(self):
        if not self._interaction_context.allows("show_help"):
            return
        if self._return_from_help():
            return
        panel_id = self.query_one("#bottom", ContentSwitcher).current
        self._help_return = panel_id
        self._show_panel("help-view")

    def _menu_actions(self):
        context = InteractionContext(
            FocusArea.MAIN, loaded=self.store.loaded, busy=self.busy)
        row = self.selected_row
        group = self._listener_group_for_row(row)
        view = self._views.get(row.name) if row is not None else None
        socks = (group is not None or row is not None and row.kind == "service"
                 and view is not None and view.section.get("protocol", "tcp") == "socks5")
        commands = []
        for command in MENU_ACTIONS:
            reason = ""
            if not context.allows(command.action):
                reason = ("正在处理配置" if self.busy else
                          "配置无法读取" if not self.store.loaded else "当前不可用")
            elif command.action == "edit_routes" and not socks:
                reason = "仅适用于 SOCKS5 入口"
            elif command.action == "add_service" and row is None:
                reason = "先新增代理入口"
            elif command.action == "show_diagnostics" and not self.manager.running:
                reason = "先按 F5 启动"
            label = command.label
            if command.action == "add_service":
                label = ("添加精确规则" if group is not None or row is None
                         else "新增独立服务")
            commands.append(replace(command, label=label, reason=reason))
        return tuple(commands)

    def _refresh_more(self):
        if (not self._main_view_active()
                or self.query_one("#bottom", ContentSwitcher).current != "help-view"):
            return
        row = self.selected_row
        context = (
            f"当前：{row.group + ' / ' if row.group else ''}{row.name}"
            if row is not None else "暂无代理入口 · 选择“新增代理入口”")
        if not self.store.loaded:
            context = "配置无法读取 · 可查看历史或重新读取文件"
        self.query_one(MorePanel).set_actions(self._menu_actions(), context)

    @on(MorePanel.Requested)
    async def _more_requested(self, event):
        event.stop()
        if not self._main_view_active():
            return
        command = next(
            (item for item in self._menu_actions()
             if item.action == event.command.action), None)
        if command is None:
            return
        if command.reason:
            self._show_feedback(command.reason, error=True)
            self._refresh_more()
            return
        self._return_from_help()
        # 菜单动作按主列表作用域执行，需在派发前同步聚焦。
        self.screen.set_focus(self.query_one("#services", DataTable))
        await self.run_action(command.action)

    def _return_from_help(self):
        if self.query_one("#bottom", ContentSwitcher).current != "help-view":
            return False
        self._show_panel(self._help_return or "log-view", "services")
        return True

    def action_show_connections(self):
        self._show_panel("connections-view")

    def _refresh_connections(self):
        if (not self._main_view_active()
                or self.query_one("#bottom", ContentSwitcher).current != "connections-view"):
            return
        records = self.manager.connections_snapshot()
        if self.filter_selected:
            members = frozenset(self._selected_services())
            records = tuple(record for record in records if record.service in members)
        self.query_one(ConnectionsPanel).update_records(records)

    def _learning_context(self, name, *, require_running):
        row = self.selected_row
        listener = self.store.loaded and self.store.is_listener_group(name)
        section = (
            self.store.data.get("groups", {}).get(name) if listener else
            self.store.data.get(name)
            if self.store.loaded and name in self.store.names else None)
        actual = next((service for service in self.manager.config.services
                       if service.name == name), None)
        if self._learning_owner(row) != name or name is None:
            error = "所选入口已切换；学习面板跟随当前 SOCKS5 入口。"
        elif section is None:
            error = ("配置无法读取；仍运行入口的学习记录仅供查看。"
                     if not self.store.loaded else
                     "入口已删除或重命名；仍运行入口的学习记录仅供查看。")
        elif not listener and section.get("protocol", "tcp") != "socks5":
            error = "自学习仅适用于 SOCKS5 服务。"
        elif self.store.snapshot is not None and self.store.snapshot.config is None:
            error = f"配置待修复：{self.store.snapshot.error}"
        elif actual is not None and section.get("listen_port") != actual.listen_port:
            error = "代理端口已修改；等待运行配置同步后再操作学习规则。"
        elif require_running and name not in self.store.enabled:
            error = "入口在草稿中已取消勾选；不可切换临时规则。"
        elif require_running and (
                not self.manager.running or actual is None or actual.protocol != "socks5"):
            error = "入口尚未运行；勾选所需入口后按 F5 启动。"
        else:
            error = ""
        return section, actual, error

    def _learning_owner(self, row):
        group = self._listener_group_for_row(row)
        if group is not None:
            return group.name
        return row.name if row is not None and row.kind == "service" else None

    def _current_learning_record(self, owner, selected, *, require_running=False):
        _, _, error = self._learning_context(owner, require_running=require_running)
        if error:
            raise ValueError(error)
        record = next(
            (record for record in self.manager.learning_snapshot(owner)
             if selected is not None
             and (record.host, record.port) == (selected.host, selected.port)), None)
        if record is None or record.rule is None:
            raise ValueError(
                "请选择仍有效的已验证临时规则；观察、等待和失败记录只能查看，不能启停或纳入草稿")
        if record != selected:
            raise ValueError("学习记录已变化；请确认刷新后的记录再操作")
        return record

    def action_show_learning(self):
        if self._interaction_context.allows("show_learning"):
            self._show_panel("learning-view")

    def _refresh_learning(self, *, service_name=None):
        if (not self._main_view_active()
                or self.query_one("#bottom", ContentSwitcher).current != "learning-view"):
            return
        panel = self.query_one(LearnPanel)
        name = (service_name if service_name is not None
                else self._learning_owner(self.selected_row))
        if name is None:
            panel.update_learning(
                None, (), draft_enabled=None,
                context_error=(
                    "配置无法读取；修复配置文件后按 r 重载。"
                    if not self.store.loaded else
                    "请在主列表选择 SOCKS5 入口，学习记录会自动跟随。"))
            self._refresh_panel_label()
            return
        section, actual, error = self._learning_context(name, require_running=False)
        draft_enabled = (bool(section.get("learn", False))
                         if section is not None and not error else None)
        records = (self.manager.learning_snapshot(name)
                   if not error or (self.manager.running and actual is not None
                                    and actual.protocol == "socks5") else ())
        if not error and (not self.manager.running or actual is None):
            error = "入口未运行；当前可编辑配置，F5 启动后开始观察 TLS 请求。"
        stats = self.manager.snapshot().get(name)
        panel.update_learning(
            name, records,
            draft_enabled=draft_enabled,
            running_enabled=(actual.learn if self.manager.running and actual is not None
                             and actual.protocol == "socks5"
                             else None),
            context_error=error,
            listen_port=(actual.listen_port if actual is not None else
                         section.get("listen_port") if section is not None else None),
            accepted=stats.accepted if stats is not None else 0,
            group=(any(group.name == name for group in self.manager.config.groups)
                   or self.store.loaded and self.store.is_listener_group(name)))
        self._refresh_panel_label()

    def action_toggle_learning(self):
        if not self._can_edit():
            return
        row = self.selected_row
        name = self._learning_owner(row)
        if (self.query_one("#bottom", ContentSwitcher).current == "learning-view"
                and self.focused is not self.query_one("#services", DataTable)):
            name = self.query_one(LearnPanel).service_name
        section, _, error = self._learning_context(name, require_running=False)
        if error:
            self._show_feedback(error, error=True)
            return
        try:
            enabled = not section.get("learn", False)
            if self.store.is_listener_group(name):
                self.store.set_group_learning(name, enabled)
            else:
                self.store.set_learning(name, enabled)
        except ValueError as exc:
            self._show_feedback(str(exc), error=True)
            return
        self.error = ""
        self.refresh_view()
        self._show_feedback(
            f"草稿自学习已{'开启' if enabled else '关闭'} · Ctrl+S 保存")

    @on(LearnPanel.SelectionChanged)
    def _learning_selection_changed(self, event):
        event.stop()
        self._refresh_help()

    @on(LearnPanel.Requested)
    def _learning_requested(self, event):
        event.stop()
        if (not self._can_edit()
                or self.query_one("#bottom", ContentSwitcher).current != "learning-view"):
            return
        if self.query_one(LearnPanel).service_name != event.service:
            self._show_feedback("所选服务已切换；已忽略旧学习面板的操作", error=True)
            return
        _, _, error = self._learning_context(
            event.service, require_running=event.action == "toggle")
        if error:
            self._refresh_learning()
            self._show_feedback(error, error=True)
            return
        try:
            if event.action == "adopt_all":
                routes = self.manager.learned_routes(event.service, enabled_only=True)
                if not routes:
                    self._show_feedback("暂无启用的已验证规则可纳入草稿")
                    return
                count = self.store.adopt_routes(event.service, tuple(routes))
            else:
                record = self._current_learning_record(
                    event.service, event.snapshot, require_running=event.action == "toggle")
                if event.action == "toggle":
                    enabled = self.manager.toggle_learned_route(
                        event.service, record.host, record.port)
                    self._refresh_learning()
                    self._show_feedback(
                        f"临时规则已{'启用' if enabled else '停用'}；仅影响后续连接")
                    return
                if event.action != "adopt":
                    return
                count = self.store.adopt_routes(
                    event.service, (replace(record.rule, enabled=record.enabled),))
        except (ValueError, KeyError) as exc:
            self._refresh_learning()
            self._show_feedback(f"学习规则操作失败：{exc}", error=True)
            return
        self.error = ""
        self.refresh_view()
        self._show_feedback(f"已纳入 {count} 条学习规则到草稿 · Ctrl+S 保存")

    def action_adopt_learned(self):
        row = self._focused_row()
        if row is not None and row.kind == "learned":
            self._adopt_learned_row(row)

    def _adopt_learned_row(self, row, *, edit=False):
        try:
            record = self._current_learning_record(row.group, self._row_learned(row))
            count = self.store.adopt_routes(
                row.group, (replace(record.rule, enabled=record.enabled),))
        except ValueError as exc:
            self.refresh_view()
            self._show_feedback(str(exc), error=True)
            return
        routes = self.store.snapshot.listener_groups[row.group].services
        adopted = next((route for route in routes
                        if (route.match_host, route.target_port) == (record.host, record.port)), None)
        selected = MainRow("route", adopted.name, row.group) if adopted is not None else row
        self.refresh_view(select=selected)
        self._show_feedback(f"已纳入 {count} 条学习规则到草稿 · Ctrl+S 保存")
        if edit and adopted is not None:
            self._open_routes(row.group, key=adopted.name)

    def action_show_diagnostics(self):
        if not self._main_view_active():
            return
        if not self.manager.running or not self._runtime_target:
            self._show_feedback("入口未运行；F5 启动后可选择目标进行诊断")
            return
        row = self.selected_row
        if row is not None and row.kind == "learned":
            self._show_feedback("Ctrl+S 保存当前学习规则后可进行诊断")
            return
        name = self._learning_owner(row)
        service = self._running_services.get(name)
        if service is None:
            self._show_feedback("请先选择一个正在运行的服务")
            return
        panel = self.query_one(DiagnosticsPanel)
        if not panel.running:
            if row.kind == "route" and not any(
                    route.name == row.name and route.enabled for route in service.routes):
                self._show_feedback("当前目标尚未同步到运行配置或已停用；F6 重试")
                return
            panel.set_service(
                service, route_name=row.name if row.kind == "route" else None,
                group=any(group.name == service.name for group in self.manager.config.groups))
        self._show_panel("diagnostics-view")

    @on(DiagnosticsPanel.Requested)
    def _diagnostic_requested(self, event):
        event.stop()
        if (self.busy or not self._main_view_active()
                or not self.manager.running or not self._runtime_target):
            return
        panel = self.query_one(DiagnosticsPanel)
        if panel.running:
            return
        panel.running = True
        panel.query_one("#diagnostic-results").focus()
        self._diagnostic_generation += 1
        name = event.route.name if event.route is not None else event.service.name
        panel.show_report(f"正在诊断 {event.service.name} / {name}…\nCtrl+T 可取消")
        self._diagnostic_worker = self.run_worker(
            partial(self._diagnose, event.service, event.route, self._diagnostic_generation),
            group="diagnostics",
            exit_on_error=False)

    @on(Worker.StateChanged)
    def _diagnostic_state(self, event):
        if (event.worker is not self._diagnostic_worker
                or event.state not in (
                    WorkerState.CANCELLED, WorkerState.ERROR, WorkerState.SUCCESS)):
            return
        panel = self.query_one(DiagnosticsPanel)
        panel.running = False
        self._diagnostic_worker = None
        if event.state == WorkerState.CANCELLED:
            panel.show_report("诊断已取消；运行服务和配置草稿继续保留。")
        elif event.state == WorkerState.ERROR:
            panel.show_report(f"诊断未完成：{event.worker.error}")

    async def _diagnose(self, service, route, generation):
        from kiri_diagnostics import diagnose

        panel = self.query_one(DiagnosticsPanel)
        try:
            current = next((item for item in self.manager.config.services
                            if item.name == service.name), None)
            if (current != service
                    or (route is not None
                        and (not route.enabled or route not in current.routes))):
                panel.set_service(
                    current, group=any(group.name == service.name
                                       for group in self.manager.config.groups))
                panel.show_report(
                    "运行配置已变化，本次未发起诊断。\n"
                    + ("已刷新目标；请确认后按 Enter 重新诊断。"
                       if current is not None else
                       "该服务已停止；请选择正在运行的服务后按 t。"))
                return
            report = await diagnose(service, route)
        except asyncio.CancelledError:
            if generation == self._diagnostic_generation:
                panel.show_report("诊断已取消；运行服务和配置草稿继续保留。")
            raise
        except (ValueError, OSError) as exc:
            if generation == self._diagnostic_generation:
                panel.show_report(f"诊断未完成：{exc}")
        else:
            if generation == self._diagnostic_generation:
                current = next((item for item in self.manager.config.services
                                if item.name == service.name), None)
                panel.show_report(
                    f"{report}\n\n诊断期间运行配置已变化，请按新配置重新诊断。"
                    if current != service else report)
        finally:
            if generation == self._diagnostic_generation:
                panel.running = False

    def action_cancel_diagnostics(self):
        if self._main_view_active():
            self._cancel_diagnostics()

    def _cancel_diagnostics(self):
        if self._diagnostic_worker is not None:
            self._diagnostic_generation += 1
            self._diagnostic_worker.cancel()
            self._diagnostic_worker = None
            panel = self.query_one(DiagnosticsPanel)
            panel.running = False
            panel.show_report("诊断已取消；运行服务和配置草稿继续保留。")

    def action_search_logs(self):
        if self._main_view_active():
            self._show_panel("log-view", "log-search")
            self.add_class("searching-logs")
            self.query_one("#log-search", Input).focus()

    @on(Input.Changed, "#log-search")
    def _search_changed(self, event):
        event.stop()
        self._log_query = event.value
        self._refresh_logs()

    @on(Input.Submitted, "#log-search")
    def _search_submitted(self, event):
        event.stop()
        self.query_one("#logs", RichLog).focus()

    def action_undo_draft(self):
        self._change_draft_history("undo")

    def action_redo_draft(self):
        self._change_draft_history("redo")

    def _change_draft_history(self, action):
        if self._can_edit():
            changed = getattr(self.store, action)()
            self.error = ""
            self.refresh_view()
            self._show_feedback(
                ("已撤销草稿修改" if action == "undo" else "已重做草稿修改")
                if changed else "没有可撤销或重做的修改")

    def action_show_history(self):
        if not self.busy and self._main_view_active():
            try:
                entries = self.store.history()
            except (OSError, ValueError) as exc:
                self._show_feedback(f"无法读取配置历史：{exc}", error=True)
                return
            self.query_one(HistoryPanel).set_entries(entries)
            self._show_panel("history-view")

    @on(HistoryPanel.RestoreRequested)
    def _restore_history(self, event):
        event.stop()
        if not self.busy and self._main_view_active():
            self._set_busy(True)
            self.run_worker(self._restore_config(event.path), group="config")

    async def _restore_config(self, path):
        restored = False
        try:
            await asyncio.to_thread(self.store.restore_history, path)
        except (OSError, ValueError) as exc:
            self._show_feedback(f"配置历史恢复失败：{exc}", error=True)
        else:
            self.error = ""
            restored = True
        finally:
            self._finish_operation()
        if restored:
            self.action_show_diff()
            self._show_feedback("历史版本已载入草稿 · Ctrl+S 保存")

    def action_edit_routes(self):
        row = self._focused_row()
        if row is None:
            return
        group = self._listener_group_for_row(row)
        if group is not None:
            if row.kind == "learned":
                self._adopt_learned_row(row, edit=True)
            else:
                self._open_routes(group.name)
                if row.kind == "route":
                    options = self.query_one("#routes-list", OptionList)
                    options.highlighted = options.get_option_index(row.name)
            return
        if row.kind != "service" or row.name not in self.store.names:
            return
        if self.store.data[row.name].get("protocol", "tcp") != "socks5":
            self._show_feedback("精确规则用于 SOCKS5 服务；请先将协议设为 socks5")
            return
        self._open_routes(row.name)

    def _open_routes(self, owner, *, key=None, add=False):
        self.editing_routes = True
        self.add_class("editing-routes")
        editor = self.query_one(RoutesEditor)
        editor.edit(owner, key=key, add=add)
        self._refresh_help()
        self._update_layout()

    @on(RoutesEditor.Changed)
    def _routes_changed(self, event):
        event.stop()
        self.error = ""
        self.refresh_view(select=self._routes_selection(event))

    @on(RoutesEditor.SaveRequested)
    def _routes_save_requested(self, event):
        event.stop()
        self.action_save_config()

    def _routes_selection(self, event):
        if not self.store.loaded or not self.store.is_listener_group(event.owner):
            return None
        if event.key is not None and event.key in self.store.groups.get(event.owner, ()):
            self._collapsed.discard(event.owner)
            return MainRow("route", event.key, event.owner)
        return MainRow("group", event.owner)

    @on(RoutesEditor.Closed)
    def _routes_closed(self, event):
        event.stop()
        self.editing_routes = False
        self.remove_class("editing-routes")
        self.refresh_view(select=self._routes_selection(event))
        self.query_one("#services", DataTable).focus()
        self.call_after_refresh(self._refresh_logs)

    def action_back(self):
        if self._main_view_active():
            context = self._interaction_context
            if self._return_from_help():
                return
            if (context.area in {FocusArea.SEARCH, FocusArea.LOGS}
                    and self.has_class("searching-logs")):
                field = self.query_one("#log-search", Input)
                field.value = ""
                self._log_query = ""
                self.remove_class("searching-logs")
                self._refresh_logs()
            if context.area == FocusArea.MAIN and self._feedback:
                self._clear_feedback()
                return
            self.query_one("#services", DataTable).focus()

    def action_switch_area(self):
        if self._main_view_active():
            context = self._interaction_context
            target = (PANEL_BY_ID[context.panel_id].focus_id
                      if context.area == FocusArea.MAIN else "services")
            self.query_one(f"#{target}").focus()

    def action_next_row(self):
        if self._list_focused():
            self.query_one("#services", DataTable).action_cursor_down()

    def action_previous_row(self):
        if self._list_focused():
            self.query_one("#services", DataTable).action_cursor_up()

    def _can_edit(self):
        return self._interaction_context.editable

    def _list_focused(self):
        context = self._interaction_context
        return context.editable and context.area == FocusArea.MAIN

    def _focused_row(self) -> MainRow | None:
        return self.selected_row if self._list_focused() else None

    def _edited(self, name):
        select = (MainRow("service", name, self._service_return_row.group)
                  if name is not None and self._service_return_row else name)
        self.refresh_view(select=select)
        self.query_one("#services", DataTable).focus()
        if name is not None:
            self.action_save_config()

    def action_add_service(self):
        if self._list_focused():
            if self.selected_row is None:
                self._edit_group(None)
                return
            group = self._listener_group_for_row(self.selected_row)
            if group is not None:
                self._open_routes(group.name, add=True)
                return
            self._service_return_row = None
            self.push_screen(ServiceEditor(self.store), self._edited)

    def action_edit_selected(self):
        row = self._focused_row()
        if row is None:
            return
        if row.kind == "group" and row.name in self.store.groups:
            self._edit_group(row.name)
        elif row.kind == "route":
            self._open_routes(row.group, key=row.name)
        elif row.kind == "learned":
            self._adopt_learned_row(row, edit=True)
        elif row.kind == "service" and row.name in self.store.names:
            self._service_return_row = row
            self.push_screen(ServiceEditor(self.store, row.name), self._edited)

    def action_delete_selected(self):
        row = self._focused_row()
        if row is None:
            return
        if row.kind == "learned":
            self._show_feedback("临时规则按 Space 停用；Ctrl+S 保存后可删除，Enter 可编辑")
            return
        previous = self.store.text
        label = row.name
        try:
            if row.kind == "group" and row.name in self.store.groups:
                self.store.delete_group(row.name)
            elif row.kind == "route":
                route = self._row_route(row)
                if route is not None:
                    label = format_endpoint(route.match_host or "—", route.target_port)
                self.store.delete_route(row.group, row.name)
            elif row.kind == "service" and row.name in self.store.names:
                self.store.delete_service(row.name)
        except ValueError as exc:
            self._show_error(str(exc))
            return
        self.refresh_view()
        if self.store.text != previous:
            self._show_feedback(f"已删除 {label} · u 撤销")

    def action_toggle_selected(self):
        self._set_enabled(None)

    def _set_enabled(self, enabled: bool | None):
        row = self._focused_row()
        if row is None:
            return
        try:
            if row.kind == "group" and row.name in self.store.groups:
                if enabled is None:
                    self.store.toggle_group(row.name)
                else:
                    self.store.set_group_enabled(row.name, enabled)
            elif row.kind == "route":
                route = self._row_route(row)
                if route is not None and (enabled is None or route.enabled != enabled):
                    self.store.toggle_route(row.group, row.name)
            elif row.kind == "learned":
                record = self._current_learning_record(
                    row.group, self._row_learned(row), require_running=True)
                if enabled is None or record.enabled != enabled:
                    self.manager.toggle_learned_route(row.group, record.host, record.port)
            elif row.kind == "service" and row.name in self.store.names:
                if enabled is None or enabled != (row.name in self.store.enabled):
                    self.store.toggle_service(row.name)
        except ValueError as exc:
            self._show_error(str(exc))
        else:
            self.error = ""
        self.refresh_view()

    def action_enable_selected(self):
        self._set_enabled(True)

    def action_disable_selected(self):
        self._set_enabled(False)

    def _select_all(self, enabled):
        if self._list_focused():
            self.store.set_all_enabled(enabled)
            self.error = ""
            self.refresh_view()

    def action_select_all(self):
        self._select_all(True)

    def action_clear_selection(self):
        self._select_all(False)

    def action_collapse_group(self):
        row = self._focused_row()
        if row is None:
            return
        if row.kind == "group":
            self._collapsed.add(row.name)
            self.refresh_view()
        elif row.group is not None:
            self.refresh_view(select=MainRow("group", row.group))

    def action_expand_group(self):
        row = self._focused_row()
        if row is not None and row.kind == "group":
            if row.name in self._collapsed:
                self._collapsed.remove(row.name)
                self.refresh_view()
            else:
                child = next((item for item in self._rows if item.group == row.name), None)
                if child is not None:
                    self.refresh_view(select=child)

    def action_add_group(self):
        if self._list_focused():
            self._edit_group(None)

    def _edit_group(self, name: str | None):
        self._group_return_row = self.selected_row
        self.editing_group = True
        self.set_class(True, "editing-group")
        self.query_one("#group-form", GroupEditor).edit(name)
        self._refresh_help()
        self._update_layout()

    @on(GroupEditor.Submitted)
    def _group_edited(self, event: GroupEditor.Submitted):
        event.stop()
        if not self.editing_group or not self.is_running:
            return
        old_name = self.query_one("#group-form", GroupEditor).old_name
        if event.name is not None and old_name in self._collapsed:
            self._collapsed.discard(old_name)
            self._collapsed.add(event.name)
        self.editing_group = False
        self.set_class(False, "editing-group")
        self.refresh_view(select=MainRow("group", event.name)
                          if event.name is not None else self._group_return_row)
        self.query_one("#services", DataTable).focus()
        self.call_after_refresh(self._refresh_logs)
        if event.name is not None:
            self.action_save_config()

    def action_save_config(self):
        if (self.busy or not self.store.loaded or not self.is_running
                or len(self.screen_stack) != 1 or self.editing_group
                or self.editing_routes and self.query_one(RoutesEditor).editing_route):
            return
        self._set_busy(True)
        self.run_worker(self._save_config(), group="config")

    async def _save_config(self):
        try:
            learned = await self._persist_config()
            self.error = self._runtime_error
            if self.store.history_error:
                self._show_feedback(self.store.history_error, error=True)
            else:
                self._show_feedback(
                    f"已保存 {self.store.path.name}"
                    + (f" · 新增 {learned} 条学习规则" if learned else ""))
        except (ValueError, OSError) as exc:
            self._show_error(str(exc))
        finally:
            self._finish_operation()

    async def _persist_config(self) -> int:
        learned = self._collect_learning()
        await asyncio.to_thread(self.store.save)
        if self.store.history_error:
            self.manager.log("ERROR", self.store.history_error)
        return learned

    def _collect_learning(self):
        routes = self._learning_to_save()
        return self.store.adopt_learning(routes) if routes else 0

    def _learning_to_save(self):
        """只接纳仍属于同一运行入口、同一端口的已启用验证结果。"""
        draft = self.store.snapshot
        if (not self.manager.running or not self._runtime_target
                or draft is None or draft.config is None):
            return {}
        running = {service.name: service for service in self.manager.config.services}
        routes = {}
        for name in draft.listener_groups:
            desired, actual = draft.services.get(name), running.get(name)
            if (desired is None or actual is None
                    or not desired.learn or not actual.learn
                    or replace(actual, routes=desired.routes) != desired):
                continue
            reserved = {(rule.match_host, rule.target_port) for rule in desired.routes}
            learned = tuple(record.rule for record in self.manager.learning_snapshot(name)
                            if record.service == name and record.enabled
                            and record.rule is not None
                            and (record.host, record.port) not in reserved)
            if learned:
                routes[name] = learned
        return routes

    def action_toggle_running(self):
        self._set_running(not self._runtime_target)

    @on(KeyboardChoice.Changed, "#runtime-switch")
    def _running_changed(self, event):
        event.stop()
        self._set_running(event.value == "on")

    def _set_running(self, enabled):
        if not self.is_running or len(self.screen_stack) != 1:
            return
        if enabled == self._runtime_target:
            self.refresh_view()
            return
        if not enabled:
            self._runtime_target = False
            self._cancel_diagnostics()
            self._queue_runtime("stop")
        else:
            if self.busy:
                self._show_feedback("正在处理配置；完成后可启动，停止运行不受影响")
                self.refresh_view()
                return
            try:
                config = self.store.validate()
            except ValueError as exc:
                self._show_error(str(exc))
                self.refresh_view()
                return
            if (self.editing_group or self.editing_routes
                    and self.query_one(RoutesEditor).editing_route):
                self._show_feedback(
                    "启动使用已确认的配置；当前表单尚未保存，Enter 保存后生效")
            self._runtime_target = True
            self._queue_runtime("apply", config)
        self.refresh_view()

    def action_apply_runtime(self):
        if not self.is_running or len(self.screen_stack) != 1:
            return
        if not self.manager.running or not self._runtime_target:
            self._show_feedback("当前未运行；F5 启动，F6 仅重试运行配置")
            return
        if self.busy:
            return
        try:
            config = self.store.validate()
        except ValueError as exc:
            self._show_error(str(exc))
            self.refresh_view()
            return
        self._queue_runtime("apply", config)
        self.refresh_view()

    def _queue_runtime(self, command, config=None):
        self._runtime_request = (command, config)
        if not self._runtime_working:
            self._runtime_working = True
            self._runtime_worker = self.run_worker(
                self._sync_runtime, group="runtime", exit_on_error=False)

    async def _sync_runtime(self):
        try:
            while self._runtime_request is not None:
                command, config = self._runtime_request
                self._runtime_request = None
                if command == "apply" and not self._runtime_target:
                    continue
                try:
                    if command == "stop":
                        self._cancel_diagnostics()
                        await self.manager.stop()
                    else:
                        await self.manager.apply(config)
                except (ValueError, OSError) as exc:
                    self._runtime_error = (
                        f"{'停止' if command == 'stop' else '应用'}失败：{exc}")
                    self._show_error(self._runtime_error)
                    if self._runtime_request is None:
                        self._runtime_target = self.manager.running
                else:
                    if self.error == self._runtime_error:
                        self.error = ""
                    self._runtime_error = ""
                self.refresh_view()
        finally:
            self._runtime_worker = None
            self._runtime_working = False
            self.refresh_view()

    def action_reload_config(self):
        if not self._interaction_context.allows("reload_config"):
            return
        if self.store.dirty:
            self.push_screen(ChoiceDialog(
                "重新载入", "放弃当前草稿并重新读取配置文件？",
                [("cancel", "取消"), ("discard", "放弃并载入")]),
                self._reload_choice)
        else:
            self._begin_reload()

    def _reload_choice(self, choice):
        if choice == "discard":
            self._begin_reload()

    def _begin_reload(self):
        self._set_busy(True)
        self.run_worker(self._load(), group="config")

    def action_request_quit(self):
        if self.busy:
            self._quit_pending = True
            return
        if isinstance(self.screen, (ServiceEditor, ChoiceDialog)):
            self.screen.action_cancel()
            return
        if self.editing_group:
            self.query_one("#group-form", GroupEditor).action_cancel()
            return
        if self.editing_routes:
            self.query_one(RoutesEditor).action_cancel()
            return
        if len(self.screen_stack) != 1:
            return
        pending = sum(len(rules) for rules in self._learning_to_save().values())
        if self.store.dirty or pending:
            self.push_screen(ChoiceDialog(
                "退出 Kiri",
                (f"有 {pending} 条学习规则尚未保存。" if pending else "配置有未保存修改。")
                + "退出将停止全部转发连接。",
                [("cancel", "取消"), ("discard", "丢弃并退出"), ("save", "保存并退出")]),
                self._quit_choice)
        else:
            self.exit(0)

    def _quit_choice(self, choice):
        if choice == "discard":
            self.exit(0)
        elif choice == "save":
            self._set_busy(True)
            self.run_worker(self._save_and_exit(), group="config")

    async def _save_and_exit(self):
        try:
            await self._persist_config()
        except (ValueError, OSError) as exc:
            self._show_error(str(exc))
        else:
            self.exit(0)
        finally:
            self._set_busy(False)
            if self._terminating:
                self.exit(0)

    def request_terminate(self):
        self._terminating = True
        if not self.busy:
            self.exit(0)

    async def on_unmount(self):
        self._runtime_target = False
        self._runtime_request = None
        if self._runtime_worker is not None:
            self._runtime_worker.cancel()
        self._cancel_diagnostics()
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
        if self._feedback_timer is not None:
            self._feedback_timer.stop()
        await self.manager.shutdown()


async def run_tui(path: str | Path, *, log_sink=None) -> int:
    app = KiriApp(path, log_sink=log_sink)
    loop = asyncio.get_running_loop()
    installed = False
    try:
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal.SIGTERM, app.request_terminate)
            installed = True
        return await app.run_async(mouse=False) or 0
    finally:
        await app.manager.shutdown()
        if installed:
            loop.remove_signal_handler(signal.SIGTERM)
