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

from kiri_core import format_endpoint
from kiri_interaction import MENU_ACTIONS, MenuAction
from kiri_view import format_bytes
from kiri_widgets import THEME, key_hint_text, selection_text


def _cell(value):
    return Text(str(value), no_wrap=True, overflow="ellipsis")


class _Panel(Vertical):
    """共用表格配色与侧边焦点线，不占用详情的内容高度。"""

    DEFAULT_CSS = """
    _Panel { height: 1fr; background: $background; color: $foreground; }
    _Panel DataTable {
        background: $background; color: $foreground;
        border: none; border-left: solid $secondary;
        scrollbar-color: $secondary; scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent; scrollbar-background: $background;
    }
    _Panel DataTable:focus {
        border-left: solid $accent; background-tint: transparent;
    }
    _Panel DataTable > .datatable--header,
    _Panel DataTable:focus > .datatable--header {
        background: $background; background-tint: transparent;
        color: $secondary; text-style: bold;
    }
    _Panel DataTable > .datatable--odd-row { background: $background; }
    _Panel DataTable > .datatable--even-row { background: $surface; }
    _Panel DataTable > .datatable--cursor,
    _Panel DataTable:focus > .datatable--cursor {
        background: $accent; color: $background; text-style: bold;
    }
    _Panel VerticalScroll {
        background: $background; color: $foreground;
        border: none; border-left: solid $secondary;
        scrollbar-color: $secondary; scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent; scrollbar-background: $background;
    }
    _Panel VerticalScroll:focus { border-left: solid $accent; }
    _Panel Static { height: auto; padding: 0 1; }
    """


class MorePanel(_Panel):
    """把次要操作放入可直接执行的键盘菜单。"""

    class Requested(Message):
        def __init__(self, command: MenuAction):
            super().__init__()
            self.command = command

    BINDINGS = [
        *(Binding(command.key.lower(), f"request('{command.action}')", show=False)
          for command in MENU_ACTIONS),
        Binding("j", "next_action", show=False),
        Binding("k", "previous_action", show=False),
    ]
    DEFAULT_CSS = """
    MorePanel OptionList {
        height: 1fr; min-height: 3; padding: 0 1;
        border: none; border-left: solid $secondary; background: $background;
    }
    MorePanel OptionList:focus { border-left: solid $accent; }
    MorePanel OptionList > .option-list--option-highlighted {
        background: $panel; color: $foreground; text-style: bold;
    }
    MorePanel #help-details { height: 4; max-height: 45%; min-height: 2; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._commands: dict[str, MenuAction] = {}
        self._context_label = ""

    def compose(self) -> ComposeResult:
        yield OptionList(id="more-actions", markup=False, compact=True)
        with VerticalScroll(id="help-details"):
            yield Static("", id="help-content", markup=False)

    def set_actions(self, commands, context):
        self._commands = {command.action: command for command in commands}
        self._context_label = context
        options = self.query_one(OptionList)
        options.clear_options()
        entries = []
        for command in self._commands.values():
            prompt = Text(f"{command.key:<8}", style=THEME.secondary)
            prompt.append(command.label, style=THEME.foreground)
            if command.reason:
                prompt.append(f" · {command.reason}", style=THEME.variables["text-muted"])
            entries.append(Option(
                prompt, id=command.action, disabled=bool(command.reason)))
        options.add_options(entries)
        options.highlighted = next(
            (index for index, entry in enumerate(entries) if not entry.disabled), None)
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
        self.query_one("#help-content", Static).update(key_hint_text(
            f"{self._context_label}\n{description}"))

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

    def action_next_action(self):
        self.query_one(OptionList).action_cursor_down()

    def action_previous_action(self):
        self.query_one(OptionList).action_cursor_up()


class ConnectionsPanel(_Panel):
    DEFAULT_CSS = """
    ConnectionsPanel DataTable { height: 1fr; min-height: 2; }
    ConnectionsPanel VerticalScroll { height: 6; max-height: 50%; min-height: 2; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._records = ()
        self._key = None

    def compose(self) -> ComposeResult:
        yield DataTable(
            id="connection-table", cursor_type="row", zebra_stripes=True,
            cursor_foreground_priority="css", cursor_background_priority="css")
        with VerticalScroll(id="connection-details"):
            yield Static("暂无连接", id="connection-detail", markup=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        for label, width in (("编号", 5), ("服务", 12), ("阶段", 10),
                             ("实际上游", 22), ("↑ / ↓", 14)):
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
                    _cell(record.result if record.finished_at is not None else record.phase),
                    _cell(record.target),
                    _cell(f"{format_bytes(record.bytes_up)} / "
                          f"{format_bytes(record.bytes_down)}"),
                    key=str(record.number))
            index = next((index for index, record in enumerate(records)
                          if record.number == selected), 0)
            table.move_cursor(row=index, animate=False)
        self._show_selected()

    @on(DataTable.RowHighlighted, "#connection-table")
    def highlighted(self, event):
        event.stop()
        self._show_selected()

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
        self.query_one("#connection-detail", Static).update(text)


class HistoryPanel(_Panel):
    class RestoreRequested(Message):
        def __init__(self, path):
            super().__init__()
            self.path = path

    DEFAULT_CSS = """
    HistoryPanel DataTable { height: 1fr; }
    HistoryPanel Static { color: $text-muted; }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._paths = ()

    def compose(self) -> ComposeResult:
        yield DataTable(
            id="history-table", cursor_type="row", zebra_stripes=True,
            cursor_foreground_priority="css", cursor_background_priority="css")
        yield Static(
            "Enter 恢复到草稿 · 运行中自动同步 · p 差异 · Ctrl+S 保存 · Esc 返回",
            markup=False)

    def on_mount(self):
        self.query_one(DataTable).add_columns("备份时间", "配置历史文件")

    def set_entries(self, paths):
        table = self.query_one(DataTable)
        table.clear()
        self._paths = tuple(paths)
        for path in self._paths:
            try:
                stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M:%S")
            except OSError:
                stamp = "文件不可读"
            table.add_row(stamp, _cell(path.name))
        table.border_subtitle = "" if paths else "尚无历史；成功保存后保留此前版本"

    @on(DataTable.RowSelected, "#history-table")
    def selected(self, event):
        event.stop()
        if 0 <= event.cursor_row < len(self._paths):
            self.post_message(self.RestoreRequested(self._paths[event.cursor_row]))


class DiagnosticsPanel(_Panel):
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
        yield DataTable(
            id="diagnostic-targets", cursor_type="row", zebra_stripes=True,
            cursor_foreground_priority="css", cursor_background_priority="css")
        with VerticalScroll(id="diagnostic-results"):
            yield Static(
                "选择目标后按 Enter 开始主动网络诊断。结果不直接判定封禁原因。",
                id="diagnostic-report", markup=False)

    def on_mount(self):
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

    def show_report(self, value):
        self.query_one("#diagnostic-report", Static).update(str(value))

    @on(DataTable.RowSelected, "#diagnostic-targets")
    def selected(self, event):
        event.stop()
        if not self.running and 0 <= event.cursor_row < len(self._routes):
            self.post_message(self.Requested(
                self._service, self._routes[event.cursor_row]))


class LearnPanel(_Panel):
    """展示学习记录并请求操作；配置及运行规则由主应用核对后更新。"""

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

    def compose(self) -> ComposeResult:
        yield DataTable(
            id="learning-table", cursor_type="row", zebra_stripes=True,
            cursor_foreground_priority="css", cursor_background_priority="css")
        with VerticalScroll(id="learning-details"):
            yield Static("", id="learning-detail", markup=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        for label, width in (("选", 3), ("域名 / 端口", 38),
                             ("状态", 8), ("失败", 4)):
            table.add_column(label, width=width)
        self._show_selected()

    @property
    def selected(self):
        index = self.query_one(DataTable).cursor_row
        return self._records[index] if 0 <= index < len(self._records) else None

    def update_learning(self, service, records, *, draft_enabled=False,
                        running_enabled=None, context_error="", group=False):
        records = tuple(record for record in records if record.service == service)
        context = (service, draft_enabled, running_enabled, context_error, group)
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
        table = self.query_one(DataTable)
        if records != self._records or service != (self._render_context or (None,))[0]:
            self._records = records
            table.clear()
            for record in records:
                table.add_row(
                    selection_text(record.enabled) if record.rule is not None else _cell("—"),
                    _cell(format_endpoint(record.host, record.port)),
                    _cell(record.status), str(record.failures))
            index = next((index for index, record in enumerate(records)
                          if (record.host, record.port) == selected_key), 0)
            table.move_cursor(row=index, animate=False)
        self._render_context = context
        table.border_subtitle = "" if records else "暂未收到合格 TLS 证据"
        self._show_selected()

    @on(DataTable.RowHighlighted, "#learning-table")
    def highlighted(self, event):
        event.stop()
        self._show_selected()
        self.post_message(self.SelectionChanged())

    def _show_selected(self):
        draft = ("不可用" if self._draft_enabled is None else
                 "开启" if self._draft_enabled else "关闭")
        running = ("未运行" if self._running_enabled is None
                   else "开启" if self._running_enabled else "关闭")
        record = self.selected
        # 最小终端里详情可能只有一行，先展示当前事实及等待/失败原因。
        lines = []
        if record is None:
            lines.append(self._context_error or "暂未收到合格 TLS 证据。")
        else:
            lines.append(record.detail or "暂无补充信息")
            if self._context_error:
                lines.append(self._context_error)
        lines.append(
            f"{'分组' if self._group_owned else '服务'} {self.service_name or '—'} · "
            f"草稿学习 {draft} · 运行学习 {running}")
        if record is not None:
            lines.extend((
                f"{format_endpoint(record.host, record.port)} · "
                f"{record.status} · 失败 {record.failures} 次",
                f"候选 IP {record.peer_host or '—'} · 已验证 IP "
                f"{record.rule.target_host if record.rule is not None else '—'}"))
        self.query_one("#learning-detail", Static).update("\n".join(lines))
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
