"""主界面的面板与菜单定义、键盘作用域和上下文提示。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class PanelSpec:
    id: str
    key: str
    label: str
    focus_id: str
    action: str
    aliases: tuple[str, ...] = ()
    secondary: bool = False
    details_id: str = ""
    hint: str = ""

    @property
    def binding_keys(self) -> str:
        return ",".join((
            "question_mark" if self.key == "?" else self.key, *self.aliases))


PANELS = (
    PanelSpec("log-view", "1", "日志", "logs", "show_logs", ("l",)),
    PanelSpec("learning-view", "2", "学习", "learning-table", "show_learning",
              ("b",), details_id="learning-details"),
    PanelSpec("connections-view", "3", "连接", "connection-table",
              "show_connections", ("c",), details_id="connection-details",
              hint="↑↓ 选择  Tab 查看详情  f 范围  Esc 返回"),
    PanelSpec("detail-view", "4", "详情", "detail-view", "show_details", ("i",)),
    PanelSpec("help-view", "?", "更多", "more-actions", "show_help",
              details_id="help-details",
              hint="↑↓ 选择操作  Enter 执行  Tab 查看说明  Esc / ? 返回"),
    PanelSpec("diff-view", "p", "差异", "diff-view", "show_diff", secondary=True),
    PanelSpec("diagnostics-view", "t", "诊断", "diagnostic-targets",
              "show_diagnostics", secondary=True, details_id="diagnostic-results",
              hint="↑↓ 选择  Enter 诊断  Ctrl+T 取消  Esc 返回"),
    PanelSpec("history-view", "h", "历史", "history-table", "show_history",
              secondary=True,
              hint="↑↓ 选择  Enter 恢复草稿  p 差异  u 撤销  Esc 返回"),
)
PANEL_BY_ID = {panel.id: panel for panel in PANELS}
NAVIGATION = tuple(
    (panel.id, panel.key, panel.label) for panel in PANELS if not panel.secondary)


@dataclass(frozen=True, slots=True)
class MenuAction:
    action: str
    key: str
    label: str
    description: str
    focus_main: bool = True
    reason: str = ""


MENU_ACTIONS = (
    MenuAction("add_group", "g", "新增分组",
               "建立共用一个 SOCKS5 端口的分组。可以先留空，再开启自学习。"),
    MenuAction("add_service", "a", "新增服务",
               "在当前端口分组中新增精确规则；未选择端口分组时新建独立服务。"),
    MenuAction("edit_selected", "e", "编辑当前项",
               "编辑所选分组、服务或规则。Enter 切换字段，Ctrl+S 保存并返回。"),
    MenuAction("edit_routes", "o", "管理精确规则",
               "进入当前 SOCKS5 入口的规则列表，批量查看、增加或调整规则。"),
    MenuAction("toggle_learning", "Ctrl+L", "切换入口自学习",
               "切换当前 SOCKS5 入口的学习开关。运行中立即生效，Ctrl+S 保存到文件。"),
    MenuAction("show_diff", "p", "查看配置差异",
               "比较文件与当前草稿。Space、删除和撤销等列表操作先更新草稿。",
               focus_main=False),
    MenuAction("show_diagnostics", "t", "打开主动诊断",
               "查看目标后按 Enter 才开始网络诊断；Ctrl+T 取消正在进行的诊断。",
               focus_main=False),
    MenuAction("show_history", "h", "恢复配置历史",
               "选择历史版本后按 Enter 载入草稿，检查差异后用 Ctrl+S 保存。",
               focus_main=False),
    MenuAction("undo_draft", "u", "撤销配置修改",
               "撤销最近一次草稿修改；运行中同步更新转发，Ctrl+S 保存文件。"),
    MenuAction("redo_draft", "Ctrl+Y", "重做配置修改",
               "恢复刚撤销的草稿修改，Ctrl+S 保存文件。"),
    MenuAction("save_config", "Ctrl+S", "保存配置文件",
               "校验并保存当前配置。保存不启动 Kiri；F5 独立控制运行开关。"),
    MenuAction("reload_config", "r", "重新读取配置文件",
               "从磁盘重载。有未保存的草稿时，先选择继续编辑或放弃草稿。"),
    MenuAction("delete_selected", "d", "删除当前项",
               "删除所选项；删除分组会同时删除组内规则，运行中会关闭该入口连接。"
               "删除后可用 u 撤销配置。"),
    MenuAction("request_quit", "q", "退出 Kiri",
               "退出会停止全部转发；有未保存配置时，可选择保存、丢弃或继续使用。",
               focus_main=False),
)


class FocusArea(StrEnum):
    NONE = "none"
    MAIN = "main"
    RUNTIME = "runtime"
    LOGS = "logs"
    SEARCH = "search"
    LEARNING = "learning"
    PANEL = "panel"
    DETAILS = "details"
    GROUP_FORM = "group-form"
    ROUTE_LIST = "route-list"
    ROUTE_FORM = "route-form"
    TEXT = "text"
    MODAL = "modal"


_EDIT_AREAS = {
    FocusArea.MAIN, FocusArea.LOGS, FocusArea.LEARNING,
    FocusArea.PANEL, FocusArea.DETAILS,
}
_MAIN_AREAS = _EDIT_AREAS | {FocusArea.RUNTIME, FocusArea.SEARCH}
_LIST_ACTIONS = {
    "add_service", "edit_selected", "delete_selected", "toggle_selected",
    "select_all", "clear_selection", "enable_selected", "disable_selected",
    "add_group", "collapse_group", "expand_group", "next_row",
    "previous_row", "adopt_learned", "edit_routes",
}
_LOG_ACTIONS = {
    "toggle_log_mode", "toggle_log_errors", "toggle_log_pause", "export_logs",
}
_NAVIGATION_ACTIONS = {panel.action for panel in PANELS} | {"search_logs"}


@dataclass(frozen=True, slots=True)
class InteractionContext:
    area: FocusArea = FocusArea.NONE
    panel_id: str = "log-view"
    loaded: bool = False
    busy: bool = False

    @property
    def main_view(self) -> bool:
        return self.area in _MAIN_AREAS

    @property
    def editable(self) -> bool:
        return self.loaded and not self.busy and self.area in _EDIT_AREAS

    @property
    def log_actions(self) -> bool:
        return self.panel_id == "log-view" and self.area in {
            FocusArea.MAIN, FocusArea.LOGS,
        }

    def allows(self, action: str) -> bool:
        if action == "edit_routes" and self.panel_id == "help-view":
            return self.editable
        if action in _LIST_ACTIONS:
            return self.editable and self.area == FocusArea.MAIN
        if action in _LOG_ACTIONS:
            return self.log_actions
        if action in _NAVIGATION_ACTIONS:
            return self.main_view and self.area != FocusArea.SEARCH
        if action in {"undo_draft", "redo_draft", "toggle_learning"}:
            return self.editable
        if action == "toggle_log_filter":
            return (self.panel_id in {"log-view", "connections-view"}
                    and self.area in _EDIT_AREAS)
        if action == "reload_config":
            return self.main_view and not self.busy and self.area in _EDIT_AREAS
        return True


def footer_hint(
    context: InteractionContext, *, row_kind: str = "", has_row: bool = False,
    member_group: bool = False, paused: bool = False, raw_logs: bool = False,
    searching: bool = False, learning_rule: bool | None = None,
    can_learn: bool = False, notice: bool = False,
) -> str:
    area = context.area
    if area == FocusArea.RUNTIME:
        return "Space 切换  F5 启停  Tab 切换区域  Ctrl+S 保存"
    if context.busy:
        return "正在处理配置…  F5 停止运行  q / Ctrl+C 完成后退出"
    if area == FocusArea.GROUP_FORM:
        return (
            "↑↓ 移动  Space 勾选  Enter/Tab 下一项  Ctrl+S 保存  Esc 返回"
            if member_group else
            "Enter/Tab 下一项  Space 选择  Ctrl+S 保存  Esc 返回")
    if area == FocusArea.ROUTE_FORM:
        return "Enter/Tab 下一项  Space 选择  Ctrl+S 保存  Esc 返回"
    if area == FocusArea.ROUTE_LIST:
        return "↑↓ 选择  Space 勾选  a 新增  e 编辑  d 删除  Ctrl+S 保存  Esc 返回"
    if area == FocusArea.SEARCH:
        return "输入关键词实时筛选  Enter 查看结果  Esc 清空并关闭"
    if area == FocusArea.LOGS:
        pause = "继续" if paused else "暂停"
        mode = "简洁" if raw_logs else "原始"
        back = "清除搜索" if searching else "返回"
        return (
            f"↑↓ 滚动  Space {pause}  / 搜索  f 范围  w 错误  "
            f"v {mode}  Ctrl+E 导出  Esc {back}")
    if area == FocusArea.DETAILS:
        if context.panel_id == "help-view":
            return "↑↓ / PgUp / PgDn 滚动  Shift+Tab 操作列表  Esc / ? 返回"
        return "↑↓ / PgUp / PgDn 滚动  Tab 切换区域  Esc 返回所属列表"
    if area == FocusArea.LEARNING:
        if not can_learn:
            return "Tab 查看说明  Esc 返回"
        if learning_rule is None:
            return "Ctrl+L 学习开关  Tab 查看说明  Esc 返回"
        if not learning_rule:
            return "候选只读 · Tab 查看原因  Ctrl+L 学习开关  Esc 返回"
        return "Space 启停  s 纳入草稿  Ctrl+L 学习开关  Tab 详情  Esc 返回"
    if area == FocusArea.MAIN:
        if not context.loaded:
            return "配置无法读取  h 历史恢复  r 重载  q 退出"
        if notice:
            return "Esc 关闭提示  Space 勾选  ? 操作  F5 启停  Ctrl+S 保存"
        if not has_row:
            return "g 新建分组  a 新增服务  F5 启停  Ctrl+S 保存  ? 更多"
        enter = "展开/收起" if row_kind == "group" else "编辑"
        return (
            f"Space 勾选  Enter {enter}  e 编辑  ? 操作  "
            "F5 启停  Ctrl+S 保存")
    panel = PANEL_BY_ID.get(context.panel_id)
    return (panel.hint if panel and panel.hint else
            "↑↓ / PgUp / PgDn 滚动  1 日志  ? 更多  Esc 返回")
