"""主窗口内的操作菜单、连接、诊断、学习及配置历史面板。"""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import DataTable, OptionList, Static
from textual.widgets.option_list import Option

from kiri_core import LISTEN_HOST, format_endpoint
from kiri_interaction import MenuAction
from kiri_view import format_bytes
from kiri_widgets import THEME, detail_text, key_hint_text, selection_text, state_text


def _cell(value):
    return Text(str(value), no_wrap=True, overflow="ellipsis")


def _data_table(widget_id: str) -> DataTable:
    return DataTable(
        id=widget_id, cursor_type="row", zebra_stripes=True,
        cursor_foreground_priority="css", cursor_background_priority="css")


class _Panel(Vertical):
    """共用表格主题与自适应列宽。"""

    STRETCH_COLUMN: int | None = None

    DEFAULT_CSS = """
    _Panel { height: 1fr; background: $background; color: $foreground; }
    _Panel DataTable {
        background: $background; color: $foreground;
        border: none;
        scrollbar-color: $secondary; scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent; scrollbar-background: $background;
    }
    _Panel DataTable:focus {
        background-tint: transparent;
    }
    _Panel DataTable > .datatable--header,
    _Panel DataTable:focus > .datatable--header {
        background: $background; background-tint: transparent;
        color: $secondary; text-style: bold;
    }
    _Panel DataTable > .datatable--odd-row { background: $background; }
    _Panel DataTable > .datatable--even-row { background: $surface; }
    _Panel DataTable > .datatable--cursor {
        background: $panel; color: $foreground; text-style: none;
    }
    _Panel DataTable:focus > .datatable--cursor {
        background: $accent; color: $background; text-style: bold;
    }
    _Panel VerticalScroll {
        background: $background; color: $foreground;
        border: none; border-top: solid $panel;
        border-title-color: $text-muted;
        scrollbar-color: $secondary; scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent; scrollbar-background: $background;
    }
    _Panel VerticalScroll:focus {
        border-top: solid $accent; border-title-color: $accent;
    }
    _Panel Static { height: auto; padding: 0 1; }
    _Panel .pane-heading {
        display: none; height: 1; color: $secondary; text-style: bold;
    }
    """

    def on_resize(self):
        if self.STRETCH_COLUMN is not None:
            self.call_after_refresh(self._fit_columns)

    def _fit_columns(self):
        index = self.STRETCH_COLUMN
        if index is None:
            return
        table = self.query_one(DataTable)
        columns = table.ordered_columns
        available = table.scrollable_content_region.width
        if not columns or available <= 0:
            return
        width = max(1, available - 2 * table.cell_padding - sum(
            column.get_render_width(table) for position, column in enumerate(columns)
            if position != index))
        if columns[index].width == width:
            return
        rows = [(row.key.value, table.get_row(row.key)) for row in table.ordered_rows]
        cursor = table.cursor_coordinate
        with self.app.batch_update():
            table.clear(columns=True)
            for position, column in enumerate(columns):
                table.add_column(
                    column.label, key=column.key.value,
                    width=width if position == index else column.width)
            for key, cells in rows:
                table.add_row(*cells, key=key)
            table.move_cursor(row=cursor.row, column=cursor.column, animate=False)


class MorePanel(_Panel):
    """把次要操作放入可直接执行的键盘菜单。"""

    class Requested(Message):
        def __init__(self, command: MenuAction):
            super().__init__()
            self.command = command

    DEFAULT_CSS = """
    MorePanel #more-actions {
        height: 1fr; min-height: 3; padding: 0 1;
        border: none; background: $background;
    }
    MorePanel OptionList > .option-list--option-highlighted {
        background: $panel; color: $foreground; text-style: bold;
    }
    MorePanel #help-details { height: 4; max-height: 45%; min-height: 2; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._commands: dict[str, MenuAction] = {}
        self._context_label = ""
        self._state = None

    def compose(self) -> ComposeResult:
        yield OptionList(id="more-actions", markup=False, compact=True)
        with VerticalScroll(id="help-details", can_focus=False):
            yield Static("操作说明", classes="pane-heading")
            yield Static("", id="help-content", markup=False)

    def on_mount(self):
        self.query_one("#help-details").border_title = "操作说明"

    def set_actions(self, commands, context):
        commands = tuple(commands)
        state = (commands, context)
        if state == self._state:
            return
        self._state = state
        self._commands = {command.action: command for command in commands}
        self._context_label = context
        options = self.query_one(OptionList)
        selected = (options.get_option_at_index(options.highlighted).id
                    if options.highlighted is not None else None)
        options.clear_options()
        entries = []
        for command in self._commands.values():
            prompt = Text(command.label, style=THEME.foreground)
            if command.reason:
                prompt.append(f" · {command.reason}", style=THEME.variables["text-muted"])
            entries.append(Option(
                prompt, id=command.action, disabled=bool(command.reason)))
        options.add_options(entries)
        options.highlighted = next(
            (index for index, entry in enumerate(entries)
             if entry.id == selected and not entry.disabled),
            next((index for index, entry in enumerate(entries) if not entry.disabled), None))
        self.query_one("#help-details", VerticalScroll).scroll_home(animate=False)
        self._show_description()

    @on(OptionList.OptionHighlighted, "#more-actions")
    def highlighted(self, event):
        event.stop()
        self._show_description()

    def _show_description(self):
        options = self.query_one(OptionList)
        command = (
            self._commands.get(options.get_option_at_index(options.highlighted).id)
            if options.highlighted is not None else None)
        description = command.description if command is not None else "暂无可用操作"
        text = key_hint_text(f"{self._context_label}\n{description}")
        text.stylize(f"bold {THEME.accent}", 0, len(self._context_label))
        self.query_one("#help-content", Static).update(text)

    @on(OptionList.OptionSelected, "#more-actions")
    def selected(self, event):
        event.stop()
        self.action_request(event.option.id)

    def action_request(self, action):
        command = self._commands.get(action)
        if command is None:
            return
        if command.reason:
            self.query_one("#help-content", Static).update(key_hint_text(
                f"{self._context_label}\n{command.reason}。\n{command.description}"))
        else:
            self.post_message(self.Requested(command))


class ConnectionsPanel(_Panel):
    STRETCH_COLUMN = 3

    DEFAULT_CSS = """
    ConnectionsPanel DataTable { height: 1fr; min-height: 2; }
    ConnectionsPanel VerticalScroll { height: 6; max-height: 50%; min-height: 2; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._records = ()
        self._key = None

    def compose(self) -> ComposeResult:
        yield _data_table("connection-table")
        with VerticalScroll(id="connection-details"):
            yield Static("连接详情", classes="pane-heading")
            yield Static("暂无连接", id="connection-detail", markup=False)

    def on_mount(self):
        self.query_one("#connection-details").border_title = "连接详情"
        table = self.query_one(DataTable)
        for label, width in (("编号", 5), ("服务", 12), ("阶段", 10),
                             ("实际上游", 22), ("↑ / ↓", 18)):
            table.add_column(label, width=width)

    def update_records(self, records):
        records = tuple(records)
        key = (records, int(time.monotonic()))
        if key == self._key:
            return
        self._key = key
        table = self.query_one(DataTable)
        selected = (self._records[table.cursor_row].number
                    if 0 <= table.cursor_row < len(self._records) else None)
        if records != self._records:
            self._records = records
            table.clear()
            for record in records:
                table.add_row(
                    str(record.number), _cell(record.service),
                    state_text(record.result if record.finished_at is not None else record.phase),
                    _cell(record.target),
                    _cell(f"{format_bytes(record.bytes_up)} / "
                          f"{format_bytes(record.bytes_down)}"),
                    key=str(record.number))
            index = next((index for index, record in enumerate(records)
                          if record.number == selected), 0)
            table.move_cursor(row=index, animate=False)
        self._show_selected()
        self.call_after_refresh(self._fit_columns)

    @on(DataTable.RowHighlighted, "#connection-table")
    def highlighted(self, event):
        event.stop()
        self._show_selected()

    @on(DataTable.RowSelected, "#connection-table")
    def show_details(self, event):
        event.stop()
        self.query_one("#connection-details").focus()

    def _show_selected(self):
        index = self.query_one(DataTable).cursor_row
        text = "暂无连接；这里只显示 TCP 与业务字节观察结果。"
        if 0 <= index < len(self._records):
            record = self._records[index]
            elapsed = (record.finished_at or time.monotonic()) - record.started_at
            connect = "—" if record.connect_ms is None else f"{record.connect_ms:.1f} ms"
            first = "未收到" if record.first_byte_ms is None else f"{record.first_byte_ms:.1f} ms"
            text = (
                f"#{record.number} · {record.service} · "
                f"{record.phase} / {record.result or '进行中'} · {max(0, elapsed):.1f}s\n"
                f"请求 {record.requested or '—'} → {record.target or '—'}\n"
                f"规则 {record.route or '直通 / 默认'} · TCP 建连 {connect}\n"
                f"首个上游业务数据 {first} · "
                f"↑ {record.bytes_up} B  ↓ {record.bytes_down} B")
        self.query_one("#connection-detail", Static).update(detail_text(text))


class HistoryPanel(_Panel):
    STRETCH_COLUMN = 1

    class RestoreRequested(Message):
        def __init__(self, path):
            super().__init__()
            self.path = path

    DEFAULT_CSS = """
    HistoryPanel DataTable { height: 1fr; }
    HistoryPanel #history-note {
        height: 2; border-top: solid $panel; color: $text-muted;
    }
    HistoryPanel.empty DataTable { height: 1; }
    HistoryPanel.empty #history-note {
        height: 1fr; border: none; content-align: center middle;
    }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._paths = ()

    def compose(self) -> ComposeResult:
        yield _data_table("history-table")
        yield Static(
            "历史版本先载入草稿，检查差异后保存。", id="history-note", markup=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        table.add_column("备份时间", width=16)
        table.add_column("配置历史文件", width=30)

    def set_entries(self, paths):
        paths = tuple(paths)
        table = self.query_one(DataTable)
        table.clear()
        self._paths = paths
        for path in self._paths:
            try:
                stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M:%S")
            except OSError:
                stamp = "文件不可读"
            table.add_row(stamp, _cell(path.name))
        self.set_class(not paths, "empty")
        self.query_one("#history-note", Static).update(
            "历史版本先载入草稿，检查差异后保存。" if paths else
            "暂无历史版本\n保存配置时，自动保留此前版本。")
        self.call_after_refresh(self._fit_columns)

    @on(DataTable.RowSelected, "#history-table")
    def selected(self, event):
        event.stop()
        if 0 <= event.cursor_row < len(self._paths):
            self.post_message(self.RestoreRequested(self._paths[event.cursor_row]))


class DiagnosticsPanel(_Panel):
    STRETCH_COLUMN = 1
    BINDINGS = [Binding("enter", "select_target", show=False)]

    def action_select_target(self):
        self.query_one("#diagnostic-targets").focus()

    class Requested(Message):
        def __init__(self, service, route):
            super().__init__()
            self.service, self.route = service, route

    DEFAULT_CSS = """
    DiagnosticsPanel DataTable { height: 4; min-height: 3; }
    DiagnosticsPanel VerticalScroll { height: 1fr; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._service = None
        self._routes = ()
        self._group = False
        self.running = False

    def compose(self) -> ComposeResult:
        yield _data_table("diagnostic-targets")
        with VerticalScroll(id="diagnostic-results"):
            yield Static("诊断结果", classes="pane-heading")
            yield Static(
                "选择目标后按 Enter 开始主动网络诊断。结果不直接判定封禁原因。",
                id="diagnostic-report", markup=False)

    def on_mount(self):
        self.query_one("#diagnostic-results").border_title = "诊断结果"
        self._set_columns()

    def _set_columns(self):
        table = self.query_one(DataTable)
        table.clear(columns=True)
        for name, width in (("端口", 6) if self._group else ("规则", 14),
                            ("精确域名", 26), ("主上游", 26)):
            table.add_column(name, width=width)

    def set_service(self, service, route_name=None, *, group=False):
        self._service = service
        self._routes = ()
        if service is not None:
            self._routes = (tuple(route for route in service.routes if route.enabled)
                            if service.routes else (None,) if service.target_host else ())
        table = self.query_one(DataTable)
        if self._group != group:
            self._group = group
            self._set_columns()
        else:
            table.clear()
        for route in self._routes:
            target = route if route is not None else service
            table.add_row(
                _cell(target.target_port if group else
                      route.name if route is not None else service.name),
                _cell(target.match_host or target.target_host),
                _cell(format_endpoint(target.target_host, target.target_port)))
        if route_name is not None:
            index = next((index for index, route in enumerate(self._routes)
                          if route is not None and route.name == route_name), 0)
            table.move_cursor(row=index, animate=False)
        table.border_subtitle = "Enter 开始；Ctrl+T 取消当前诊断"
        if not self._routes:
            self.show_report(
                "服务已停止；请选择正在运行的服务后按 t。"
                if service is None else "暂无可诊断的启用规则；o 打开规则编辑。")
        self.call_after_refresh(self._fit_columns)

    def show_report(self, value):
        text = detail_text(value)
        for result in getattr(value, "results", ()):
            prefix = f"{result.label}："
            offset = text.plain.find(prefix)
            if offset >= 0:
                start = offset + len(prefix)
                color = (THEME.success if result.status == "成功" else
                         THEME.variables["text-muted"] if result.status == "跳过" else
                         THEME.error)
                text.stylize(f"bold {color}", start, start + len(result.status))
        self.query_one("#diagnostic-report", Static).update(text)

    @on(DataTable.RowSelected, "#diagnostic-targets")
    def selected(self, event):
        event.stop()
        if not self.running and 0 <= event.cursor_row < len(self._routes):
            self.post_message(self.Requested(
                self._service, self._routes[event.cursor_row]))


class LearnPanel(_Panel):
    """展示学习记录并请求操作；配置及运行规则由主应用核对后更新。"""

    STRETCH_COLUMN = 1

    class SelectionChanged(Message):
        pass

    class Requested(Message):
        def __init__(self, action, service, snapshot=None):
            super().__init__()
            self.action = action
            self.service = service
            self.snapshot = snapshot

    BINDINGS = [
        Binding("space", "toggle_rule", "启停临时规则", show=False),
        Binding("s", "adopt_rule", "纳入草稿", show=False),
        Binding("a", "adopt_all", "导入启用规则", show=False),
    ]
    DEFAULT_CSS = """
    LearnPanel #learning-table { height: 1fr; min-height: 2; }
    LearnPanel #learning-details { height: 40%; max-height: 6; min-height: 1; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.service_name = None
        self._records = ()
        self._render_context = None
        self._context_error = ""
        self._draft_enabled = False
        self._running_enabled = None
        self._group_owned = False
        self._detail_selection = None
        self.listen_port = None
        self._accepted = 0

    def compose(self) -> ComposeResult:
        yield _data_table("learning-table")
        with VerticalScroll(id="learning-details"):
            yield Static("学习详情", classes="pane-heading")
            yield Static("", id="learning-detail", markup=False)

    def on_mount(self):
        self.query_one("#learning-details").border_title = "学习详情"
        table = self.query_one(DataTable)
        for label, width in (("选", 3), ("目标 / 端口", 38),
                             ("状态", 8), ("证据", 4)):
            table.add_column(label, width=width)
        self._show_selected()

    @property
    def selected(self):
        index = self.query_one(DataTable).cursor_row
        return self._records[index] if 0 <= index < len(self._records) else None

    def update_learning(self, service, records, *, draft_enabled=False,
                        running_enabled=None, context_error="", group=False,
                        listen_port=None, accepted=0):
        records = tuple(record for record in records if record.service == service)
        context = (service, draft_enabled, running_enabled, context_error, group,
                   listen_port, accepted)
        if records == self._records and context == self._render_context:
            return
        selected = self.selected
        selected_key = ((selected.host, selected.port)
                        if selected is not None and service == self.service_name else None)
        self.service_name = service
        self._draft_enabled = draft_enabled
        self._running_enabled = running_enabled
        self._context_error = context_error
        self._group_owned = group
        self.listen_port = listen_port
        self._accepted = accepted
        table = self.query_one(DataTable)
        if records != self._records or service != (self._render_context or (None,))[0]:
            self._records = records
            table.clear()
            for record in records:
                table.add_row(
                    selection_text(record.enabled) if record.rule is not None else _cell("—"),
                    _cell(format_endpoint(record.host, record.port)),
                    state_text(record.status), str(record.failures))
            index = next((index for index, record in enumerate(records)
                          if (record.host, record.port) == selected_key), 0)
            table.move_cursor(row=index, animate=False)
        self._render_context = context
        table.border_subtitle = (
            f"SOCKS5 {format_endpoint(LISTEN_HOST, listen_port)} · 累计连接 {accepted}"
            if listen_port is not None else "")
        self._show_selected()
        self.call_after_refresh(self._fit_columns)

    @on(DataTable.RowHighlighted, "#learning-table")
    def highlighted(self, event):
        event.stop()
        self._show_selected()
        self.post_message(self.SelectionChanged())

    @on(DataTable.RowSelected, "#learning-table")
    def show_details(self, event):
        event.stop()
        self.query_one("#learning-details").focus()

    def _show_selected(self):
        draft = ("不可用" if self._draft_enabled is None else
                 "开启" if self._draft_enabled else "关闭")
        running = ("未运行" if self._running_enabled is None
                   else "开启" if self._running_enabled else "关闭")
        record = self.selected
        # 最小终端里详情可能只有一行，先展示当前事实及等待/失败原因。
        lines = []
        if record is None:
            if self._context_error:
                lines.append(self._context_error)
            elif not self._running_enabled:
                lines.append("自学习已关闭；入口继续按已有规则转发。")
            elif self._accepted:
                lines.append(f"已接入 {self._accepted} 条代理连接，暂未发现需要验证的 TLS 目标。")
            elif self.listen_port is not None:
                lines.append(
                    "等待代理请求；将客户端 SOCKS5 代理设为 "
                    f"{format_endpoint(LISTEN_HOST, self.listen_port)}。")
            else:
                lines.append("暂未收到合格 TLS 证据。")
        else:
            lines.append(record.detail or "暂无补充信息")
            if self._context_error:
                lines.append(self._context_error)
        status = (
            f"自学习 {draft} · 未运行" if self._running_enabled is None else
            f"自学习 {running} · 配置不可用" if self._draft_enabled is None else
            f"自学习 {running}" if self._draft_enabled == self._running_enabled else
            f"自学习 {running} · 设置为{draft}，等待同步")
        lines.append(
            f"{'代理入口' if self._group_owned else '服务'} {self.service_name or '—'} · "
            + status)
        if record is not None:
            lines.extend((
                f"{format_endpoint(record.host, record.port)} · "
                f"{record.status} · TLS 失败证据 {record.failures} 次",
                f"候选 IP {record.peer_host or '—'} · 已验证 IP "
                f"{record.rule.target_host if record.rule is not None else '—'}"))
        self.query_one("#learning-detail", Static).update(detail_text("\n".join(lines)))
        key = (self.service_name, record.host, record.port) if record is not None else (
            self.service_name, None, None)
        if key != self._detail_selection:
            self._detail_selection = key
            self.query_one("#learning-details", VerticalScroll).scroll_home(animate=False)

    def check_action(self, action, parameters):
        if action in {"toggle_rule", "adopt_rule", "adopt_all"}:
            return self.app.focused is self.query_one(DataTable)
        return True

    def _request(self, action):
        if (self.service_name is not None
                and self.app.focused is self.query_one(DataTable)):
            self.post_message(self.Requested(
                action, self.service_name, self.selected))

    def action_toggle_rule(self):
        self._request("toggle")

    def action_adopt_rule(self):
        self._request("adopt")

    def action_adopt_all(self):
        self._request("adopt_all")
