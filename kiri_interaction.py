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
              hint="↑↓ 选择  Enter 详情  f 范围  Esc 回主列表"),
    PanelSpec("detail-view", "4", "详情", "detail-view", "show_details", ("i",),
              hint="↑↓ / PgUp / PgDn 滚动  Tab 切换区域  Esc 回主列表"),
    PanelSpec("help-view", "?", "操作", "more-actions", "show_help",
              hint="↑↓ 选择  Enter 执行  Esc 回主列表"),
    PanelSpec("diff-view", "p", "差异", "diff-view", "show_diff", secondary=True,
              hint="↑↓ / PgUp / PgDn 滚动  Ctrl+S 保存  Esc 回主列表"),
    PanelSpec("diagnostics-view", "t", "诊断", "diagnostic-targets",
              "show_diagnostics", secondary=True, details_id="diagnostic-results",
              hint="↑↓ 选择  Enter 诊断  Ctrl+T 取消  Esc 回主列表"),
    PanelSpec("history-view", "h", "历史", "history-table", "show_history",
              secondary=True,
              hint="↑↓ 选择  Enter 恢复草稿  Esc 回主列表"),
)
PANEL_BY_ID = {panel.id: panel for panel in PANELS}
NAVIGATION = tuple(
    (panel.id, panel.key, panel.label) for panel in PANELS if not panel.secondary)


@dataclass(frozen=True, slots=True)
class MenuAction:
    action: str
    label: str
    description: str
    reason: str = ""


MENU_ACTIONS = (
    MenuAction("add_group", "新增代理入口",
               "填写用途和本地代理端口。规则可以留空，开启自学习后自动观察该端口。"),
    MenuAction("add_service", "添加精确规则",
               "为当前代理入口添加域名、目标端口及上游。只影响这个入口。"),
    MenuAction("edit_routes", "管理精确规则",
               "进入当前 SOCKS5 入口的规则列表，批量查看、增加或调整规则。"),
    MenuAction("show_diff", "查看配置差异",
               "比较文件与当前草稿。Space、删除和撤销等列表操作先更新草稿。"),
    MenuAction("show_diagnostics", "主动诊断",
               "查看目标后按 Enter 才开始网络诊断；Ctrl+T 取消正在进行的诊断。"),
    MenuAction("show_history", "恢复配置历史",
               "选择历史版本后按 Enter 载入草稿，检查差异后用 Ctrl+S 保存。"),
    MenuAction("undo_draft", "撤销配置修改",
               "撤销最近一次草稿修改；运行中同步更新转发，Ctrl+S 保存文件。"),
    MenuAction("redo_draft", "重做配置修改",
               "恢复刚撤销的草稿修改，Ctrl+S 保存文件。"),
    MenuAction("reload_config", "重新读取配置文件",
               "从磁盘重载。有未保存的草稿时，先选择继续编辑或放弃草稿。"),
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
        if action == "switch_area":
            return self.main_view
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
    context: InteractionContext, *, has_row: bool = False,
    member_group: bool = False, paused: bool = False, raw_logs: bool = False,
    learning_rule: bool | None = None,
    can_learn: bool = False, proxy_entry: bool = False,
) -> str:
    area = context.area
    if area == FocusArea.RUNTIME:
        return "Space 切换  F5 启停  Tab 切换区域  Ctrl+S 保存"
    if context.busy:
        return "正在处理配置…  F5 停止运行  q / Ctrl+C 完成后退出"
    if area == FocusArea.GROUP_FORM:
        return (
            "↑↓ 移动  Space 勾选  Tab 字段  Enter 保存并返回  Esc 取消"
            if member_group else
            "Tab 字段  Space 选择  Enter 保存并返回  Esc 取消")
    if area == FocusArea.ROUTE_FORM:
        return "Tab 字段  Space 选择  Enter 保存并返回  Esc 取消"
    if area == FocusArea.ROUTE_LIST:
        return "↑↓ 选择  Enter 编辑  Space 启停  a 新增  d 删除  Esc 回主列表"
    if area == FocusArea.SEARCH:
        return "输入关键词实时筛选  Enter 查看结果  Esc 清空并回主列表"
    if area == FocusArea.LOGS:
        pause = "继续" if paused else "暂停"
        mode = "简洁" if raw_logs else "原始"
        return (
            f"↑↓ 滚动  End 最新  Space {pause}  / 搜索  "
            f"v {mode}  Ctrl+E 导出  Esc 回主列表")
    if area == FocusArea.DETAILS:
        return ("↑↓ / PgUp / PgDn 滚动  Enter 选择目标  Esc 回主列表"
                if context.panel_id == "diagnostics-view" else
                "↑↓ / PgUp / PgDn 滚动  Tab 切换区域  Esc 回主列表")
    if area == FocusArea.LEARNING:
        if not can_learn:
            return "Tab 切换区域  Esc 回主列表"
        if learning_rule is None:
            return "Ctrl+L 学习开关  Tab 切换区域  Esc 回主列表"
        if not learning_rule:
            return "候选只读 · Enter 查看原因  Ctrl+L 学习开关  Esc 返回"
        return ("Space 启停  Enter 详情  Ctrl+S 保存规则  Esc 回主列表"
                if proxy_entry else
                "Space 启停  s 纳入草稿  Enter 详情  Esc 回主列表")
    if area == FocusArea.MAIN:
        if not context.loaded:
            return "配置无法读取  h 历史恢复  r 重载  q 退出"
        if not has_row:
            return "a 新增代理入口  ? 操作  F5 启停  Ctrl+S 保存"
        return ("Space 启停  Enter 编辑  ←→ 展开  a 加规则  d 删除  ? 操作"
                if proxy_entry else
                "Space 启停  Enter 编辑  ←→ 展开  a 新增  d 删除  ? 操作")
    panel = PANEL_BY_ID.get(context.panel_id)
    return (panel.hint if panel and panel.hint else
            "↑↓ / PgUp / PgDn 滚动  Tab 切换区域  Esc 回主列表")
