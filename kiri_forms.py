"""配置确认对话框、服务编辑及主界面内嵌分组、路由表单。"""

from __future__ import annotations

from collections.abc import Mapping

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from kiri_config import (
    DEFAULT_GAP_MS, DESYNC_MODES, MODES, PROTOCOLS, ROUTE_FIELDS, SERVICE_FIELDS,
    ConfigStore, group_service_key,
)
from kiri_core import LISTEN_HOST, format_endpoint
from kiri_widgets import KeyboardChoice, MemberChecklist, key_hint_text, selection_text


def _format_fallback_hosts(hosts):
    if isinstance(hosts, (list, tuple)):
        return ", ".join(str(host) for host in hosts)
    return str(hosts or "")


def _parse_fallback_hosts(value):
    return [host.strip() for host in value.split(",") if host.strip()]


def _field_values(fields):
    return {field.id: field.selected if isinstance(field, MemberChecklist)
            else field.value for field in fields}


def _cancel_form(form, fields, cancel):
    """按当前字段与初值比较，确认期间保留表单、错误和 Screen 原焦点。"""
    if _field_values(fields) == form._initial_values:
        cancel()
        return

    def chosen(choice):
        if choice == "discard":
            cancel()

    form.app.push_screen(ChoiceDialog(
        "放弃本次编辑？", "本次输入尚未提交，是否放弃？",
        [("cancel", "继续编辑"), ("discard", "放弃本次编辑")]), chosen)


def _clear_form_error(form, selector):
    form._error_values = None
    form.remove_class("invalid")
    for field in form.query("Input, KeyboardChoice, MemberChecklist"):
        field.remove_class("-invalid")
    form.query_one(selector, Static).update("")


def _show_form_error(form, selector, error, fields, field=None):
    _clear_form_error(form, selector)
    form._error_values = _field_values(fields)
    form.add_class("invalid")
    form.query_one(selector, Static).update(str(error))
    if field is not None:
        field.add_class("-invalid")
        field.focus(scroll_visible=False)
    focused = field if field is not None else form.app.focused
    if focused is not None and focused.id in form._error_values:
        form.call_after_refresh(focused.scroll_visible, animate=False, immediate=True)


def _validation_field(error, fields, labels):
    """只匹配当前配置段的校验路径，不能把其它规则的错误指向当前字段。"""
    message = str(error)
    for key, field in fields.items():
        if (message == f"{key} 必须为整数"
                or any(message.startswith(f"[{label}].{key} ") for label in labels)):
            return field
    for label in labels:
        missing = f"[{label}] 缺少字段: "
        if message.startswith(missing):
            keys = message.removeprefix(missing).split(", ")
            return next((field for key, field in fields.items() if key in keys), None)
        if message.startswith(f"[{label}] 未知字段: "):
            return fields.get("drop-unknown")
    return None


class ChoiceDialog(ModalScreen[str]):
    BINDINGS = [
        Binding("s", "choose('save')", "保存", show=False),
        Binding("d", "choose('discard')", "放弃", show=False),
        Binding("escape,c,ctrl+c", "cancel", "取消", show=False),
    ]
    DEFAULT_CSS = """
    ChoiceDialog { align: center middle; background: $background 70%; }
    ChoiceDialog > Vertical {
        width: 64; max-width: 95%; height: auto; max-height: 90%;
        padding: 1 2; border: solid $accent; background: $surface;
    }
    ChoiceDialog .dialog-title { color: $accent; text-style: bold; margin-bottom: 1; }
    ChoiceDialog OptionList {
        height: auto; max-height: 8; margin-top: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $background;
    }
    ChoiceDialog OptionList:focus { border-left: solid $accent; }
    ChoiceDialog .dialog-keys { height: auto; margin-top: 1; color: $text-muted; }
    """

    def __init__(self, title, message, choices):
        super().__init__()
        self.dialog_title = title
        self.message = message
        self.choices = choices

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self.dialog_title, classes="dialog-title")
            yield Static(self.message, markup=False)
            yield OptionList(
                *(Option(label, id=key) for key, label in self.choices),
                id="dialog-choices", markup=False, compact=True)
            keys = {"save": "s", "discard": "d", "cancel": "Esc/c"}
            yield Static(key_hint_text(
                "↑↓ 选择 · Enter 确认\n"
                + "  ".join(f"{keys[key]} {label}" for key, label in self.choices)),
                         classes="dialog-keys", markup=False)

    def on_mount(self):
        options = self.query_one("#dialog-choices", OptionList)
        if "cancel" in dict(self.choices):
            options.highlighted = options.get_option_index("cancel")
        options.focus()

    @on(OptionList.OptionSelected, "#dialog-choices")
    def option_selected(self, event):
        event.stop()
        self.action_choose(event.option.id)

    def action_choose(self, choice: str):
        if choice in dict(self.choices):
            self.dismiss(choice)

    def action_cancel(self):
        self.dismiss("cancel")


class ServiceEditor(ModalScreen[str | None]):
    BINDINGS = [
        Binding("ctrl+s", "submit", "保存配置", priority=True, show=False),
        Binding("escape,ctrl+c", "cancel", "取消", priority=True, show=False),
        Binding("tab", "switch_field(1)", "下个字段", priority=True, show=False),
        Binding("shift+tab", "switch_field(-1)", "上个字段", priority=True, show=False),
    ]
    DEFAULT_CSS = """
    ServiceEditor { align: center middle; background: $background 70%; }
    ServiceEditor > Vertical {
        width: 66; max-width: 95%; height: 95%;
        padding: 1 2; border: solid $accent; background: $surface;
    }
    ServiceEditor #form-title { height: 1; color: $accent; text-style: bold; }
    ServiceEditor #form-fields { height: 1fr; }
    ServiceEditor Label { margin-top: 0; color: $text-muted; }
    ServiceEditor Input {
        height: 1; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $background;
    }
    ServiceEditor Input:focus {
        border: none; border-left: solid $accent; background: $panel;
    }
    ServiceEditor Input.-invalid, ServiceEditor Input.-invalid:focus {
        border: none; border-left: solid $error;
    }
    ServiceEditor KeyboardChoice.-invalid,
    ServiceEditor KeyboardChoice.-invalid:focus { border-left: solid $error; }
    ServiceEditor #form-error { display: none; color: $error; height: auto; max-height: 3; }
    ServiceEditor.invalid #form-error { display: block; }
    ServiceEditor .form-note { color: $text-muted; height: auto; margin-top: 1; }
    """

    def __init__(self, store: ConfigStore, name: str | None = None):
        super().__init__()
        self.store = store
        self.old_name = name
        self.values = store.data.get(name, {}) if name else {}
        self.unknown = set(self.values) - set(SERVICE_FIELDS)
        self._error_values: dict[str, str] | None = None
        self._initial_values = {}

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("编辑服务" if self.old_name else "新增服务", id="form-title")
            with VerticalScroll(id="form-fields", can_focus=False):
                for key, label in (
                    ("name", "服务名称"),
                    ("listen_port", f"本地端口 · 固定监听 {LISTEN_HOST}"),
                    ("target_host", "目标主机 · 域名或 IP，多规则入口可留空"),
                    ("target_port", "目标端口 · 多规则入口可留空"),
                ):
                    yield Label(label)
                    value = self.old_name or "" if key == "name" else self.values.get(key, "")
                    yield Input(str(value), id=f"field-{key}",
                                type="integer" if key.endswith("port") else "text",
                                validate_on=())
                yield Label("首段分块模式")
                yield KeyboardChoice(
                    [(value, value) for value in MODES],
                    self.values.get("mode", "auto"), id="field-mode")
                yield Label("写入间隔 · 毫秒，0 表示不额外等待")
                yield Input(str(self.values.get("gap_ms", DEFAULT_GAP_MS)),
                            type="integer", id="field-gap_ms", validate_on=())
                yield Label("入站协议")
                yield KeyboardChoice(
                    [(value, value.upper()) for value in PROTOCOLS],
                    self.values.get("protocol", "tcp"), id="field-protocol")
                yield Label("SOCKS5 单规则精确域名 · 多规则或 tcp 留空")
                yield Input(str(self.values.get("match_host") or ""),
                            id="field-match_host", validate_on=())
                yield Label("DPI 去同步 · OOB 为实验性 TCP urgent")
                yield KeyboardChoice(
                    [(value, "关闭" if value == "none" else "OOB")
                     for value in DESYNC_MODES],
                    self.values.get("desync", "none"), id="field-desync")
                yield Label("配置中选用该服务 · F5 独立启停")
                yield KeyboardChoice(
                    (("n", "停用"), ("y", "启用")),
                    "y" if self.old_name in self.store.enabled else "n",
                    id="field-enabled")
                if self.unknown:
                    yield Label("未知字段：" + ", ".join(sorted(self.unknown)))
                    yield KeyboardChoice(
                        (("n", "保留"), ("y", "删除")),
                        "n", id="field-drop-unknown")
                yield Label("备用目标主机 · 逗号分隔，主目标连接失败后按序尝试")
                yield Input(_format_fallback_hosts(self.values.get("fallback_hosts", ())),
                            id="field-fallback_hosts", validate_on=())
            yield Static("", id="form-error", markup=False)
            yield Static(key_hint_text(
                "Tab / Enter 下个字段 · Shift+Tab 上个字段 · ←→ / Space 选择\n"
                "Ctrl+S 提交并保存 · Esc / Ctrl+C 取消 · F5 独立启停\n"
                "运行中提交的有效草稿自动同步。\n"
                "新建 SOCKS5 时三项目标字段全空可先建入口，再按 o 添加规则。"),
                classes="form-note", markup=False)

    def on_mount(self):
        self._initial_values = _field_values(self.query("Input, KeyboardChoice"))
        self.query_one("#field-name", Input).focus()

    def action_switch_field(self, direction=1):
        move = self.focus_next if direction > 0 else self.focus_previous
        move("#form-fields Input, #form-fields KeyboardChoice")

    @on(Input.Changed)
    @on(KeyboardChoice.Changed)
    def field_changed(self, event):
        event.stop()
        if (self._error_values is None
                or self._error_values.get(event.control.id) == event.control.value):
            return
        _clear_form_error(self, "#form-error")

    @on(Input.Submitted)
    @on(KeyboardChoice.Submitted)
    def input_submitted(self, event):
        event.stop()
        self.action_switch_field()

    def action_submit(self):
        controls = {field.id.removeprefix("field-"): field
                    for field in self.query("Input, KeyboardChoice")}
        fields = {key: field.value.strip() for key, field in controls.items()}
        name = fields["name"]
        values = {}
        try:
            for key in ("listen_port", "target_port", "gap_ms"):
                if fields[key]:
                    try:
                        values[key] = int(fields[key])
                    except ValueError:
                        raise ValueError(f"{key} 必须为整数") from None
            if fields["target_host"]:
                values["target_host"] = fields["target_host"]
            values["mode"] = fields["mode"]
            values["protocol"] = fields["protocol"].lower()
            values["desync"] = fields["desync"].lower()
            values["fallback_hosts"] = _parse_fallback_hosts(fields["fallback_hosts"])
            if (self.old_name is None and values["protocol"] == "socks5"
                    and not any(fields[key]
                                for key in ("target_host", "target_port", "match_host"))):
                values["routes"] = []
            if ("routes" not in self.values and "routes" not in values
                    and (fields["match_host"] or values["protocol"] == "socks5")):
                values["match_host"] = fields["match_host"]
            self.store.set_service(
                self.old_name, name, values,
                fields["enabled"] == "y",
                drop_unknown=bool(self.unknown)
                and fields["drop-unknown"] == "y")
        except ValueError as exc:
            field = _validation_field(exc, controls, (name,))
            if str(exc).startswith("服务名称"):
                field = controls["name"]
            elif str(exc).startswith((
                    f'[{name}].routes 仅适用于 protocol = "socks5"',
                    f'[{name}].learn = true 仅适用于 protocol = "socks5"')):
                field = controls["protocol"]
            _show_form_error(self, "#form-error", exc, controls.values(), field)
            return
        self.dismiss(name)

    def action_cancel(self):
        _cancel_form(self, self.query("Input, KeyboardChoice"),
                     lambda: self.dismiss(None))


class GroupEditor(Vertical):
    """分组表单嵌入主界面，输入期间不切换 Screen。"""

    class Submitted(Message):
        def __init__(self, name: str | None):
            super().__init__()
            self.name = name

    BINDINGS = [
        Binding("ctrl+s", "submit", "保存配置", priority=True, show=False),
        Binding("escape,ctrl+c", "cancel", "取消", priority=True, show=False),
        Binding("tab", "switch_field(1)", "下个字段", priority=True, show=False),
        Binding("shift+tab", "switch_field(-1)", "上个字段", priority=True, show=False),
    ]
    DEFAULT_CSS = """
    GroupEditor {
        height: 1fr; padding: 0 1; border: solid $accent; background: $surface;
    }
    GroupEditor #group-form-title { height: 1; color: $accent; text-style: bold; }
    GroupEditor #group-fields { height: 1fr; }
    GroupEditor Label { height: auto; color: $text-muted; }
    GroupEditor Input { height: 3; border: solid $panel; background: $background; }
    GroupEditor Input:focus { border: solid $accent; background: $panel; }
    GroupEditor Input.-invalid, GroupEditor Input.-invalid:focus { border: solid $error; }
    GroupEditor #group-listener-fields { height: 1fr; }
    GroupEditor #group-legacy-fields { height: 1fr; }
    GroupEditor.listener-group #group-legacy-fields,
    GroupEditor.legacy-group #group-listener-fields { display: none; }
    GroupEditor.listener-group Input {
        height: 1; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel;
    }
    GroupEditor.listener-group Input:focus {
        border: none; border-left: solid $accent;
    }
    GroupEditor.listener-group Input.-invalid,
    GroupEditor.listener-group Input.-invalid:focus {
        border: none; border-left: solid $error;
    }
    GroupEditor MemberChecklist {
        height: 1fr; min-height: 3; padding: 0 1; border: none;
        border-left: solid $panel;
        background: $background;
    }
    GroupEditor MemberChecklist:focus { border: none; border-left: solid $accent; }
    GroupEditor KeyboardChoice.-invalid,
    GroupEditor KeyboardChoice.-invalid:focus,
    GroupEditor MemberChecklist.-invalid,
    GroupEditor MemberChecklist.-invalid:focus { border-left: solid $error; }
    GroupEditor MemberChecklist:focus > .option-list--option-highlighted,
    GroupEditor MemberChecklist > .option-list--option-highlighted {
        background: $panel; color: $text; text-style: bold;
    }
    GroupEditor #group-error { display: none; color: $error; height: auto; max-height: 3; }
    GroupEditor.invalid #group-error { display: block; }
    GroupEditor.invalid MemberChecklist { min-height: 2; }
    GroupEditor.invalid #group-available-services { display: none; }
    GroupEditor .group-note { color: $text-muted; height: auto; }
    """

    def __init__(self, store: ConfigStore, **kwargs):
        super().__init__(**kwargs)
        self.store = store
        self.old_name = None
        self.listener_group = True
        self._error_values = None
        self._initial_values = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="group-form-title", markup=False)
        with Vertical(id="group-fields"):
            yield Label("分组名称")
            yield Input(id="group-name", validate_on=())
            with VerticalScroll(id="group-listener-fields", can_focus=False):
                yield Label("SOCKS5 本地端口 · 组内服务共享，空组也可监听")
                yield Input(id="group-listen_port", type="integer", validate_on=())
                yield Label("TLS 自学习 · 验证通过后用于后续连接")
                yield KeyboardChoice(
                    (("n", "关闭"), ("y", "启用")), "y", id="group-learn")
                yield Label("配置中选用分组入口 · F5 独立启停")
                yield KeyboardChoice(
                    (("n", "停用"), ("y", "启用")), "n", id="group-enabled")
            with Vertical(id="group-legacy-fields"):
                yield Label("分组成员 · ↑↓ 移动，Space 勾选")
                yield MemberChecklist(id="group-members")
                yield Static("", id="group-available-services",
                             classes="group-note", markup=False)
        yield Static("", id="group-error", markup=False)

    def edit(self, name: str | None):
        self.old_name = name
        self.listener_group = name is None or self.store.is_listener_group(name)
        self.set_class(self.listener_group, "listener-group")
        self.set_class(not self.listener_group, "legacy-group")
        _clear_form_error(self, "#group-error")
        self.query_one("#group-form-title", Static).update(
            "编辑分组" if name is not None else "新增分组")
        self.query_one("#group-name", Input).value = name or ""
        if self.listener_group:
            groups = self.store.data.get("groups", {})
            values = groups.get(name, {}) if isinstance(groups, Mapping) else {}
            self.query_one("#group-listen_port", Input).value = str(
                values.get("listen_port", ""))
            self.query_one("#group-learn", KeyboardChoice).value = (
                "y" if values.get("learn", name is None) else "n")
            self.query_one("#group-enabled", KeyboardChoice).value = (
                "y" if name in self.store.enabled else "n")
            for field in self.query("#group-listener-fields KeyboardChoice"):
                field.refresh(layout=True)
        else:
            self.query_one("#group-members", MemberChecklist).configure(
                self.store.names, self.store.groups.get(name, ()))
        self._initial_values = _field_values(self._fields())
        self.query_one("#group-name", Input).focus()

    def action_switch_field(self, direction=1):
        move = self.screen.focus_next if direction > 0 else self.screen.focus_previous
        move("GroupEditor Input, GroupEditor KeyboardChoice, GroupEditor MemberChecklist")

    def _fields(self):
        name = self.query_one("#group-name", Input)
        return ([name, *self.query("#group-listener-fields Input, "
                                  "#group-listener-fields KeyboardChoice")]
                if self.listener_group else
                [name, self.query_one("#group-members", MemberChecklist)])

    @on(MemberChecklist.Changed)
    def members_changed(self, event):
        event.stop()
        self._refresh_members_summary()
        self._clear_error_if_changed()

    @on(Input.Changed)
    @on(KeyboardChoice.Changed)
    def field_changed(self, event):
        event.stop()
        self._clear_error_if_changed()

    def _clear_error_if_changed(self):
        if self._error_values is None:
            return
        current = _field_values(self._fields())
        if current == self._error_values:
            return
        _clear_form_error(self, "#group-error")

    def _refresh_members_summary(self):
        members = self.query_one("#group-members", MemberChecklist)
        self.query_one("#group-available-services", Static).update(
            key_hint_text(f"已选 {len(members.selected)} 个 · Ctrl+A 全选 / Ctrl+D 清空"))

    @on(Input.Submitted)
    @on(MemberChecklist.Submitted)
    @on(KeyboardChoice.Submitted)
    def input_submitted(self, event):
        event.stop()
        self.action_switch_field()

    def action_submit(self):
        controls = {field.id.removeprefix("group-"): field for field in self._fields()}
        name = controls["name"].value.strip()
        try:
            if self.listener_group:
                port = self.query_one("#group-listen_port", Input)
                try:
                    listen_port = int(port.value.strip())
                except ValueError:
                    raise ValueError("listen_port 必须为整数") from None
                self.store.set_listener_group(
                    self.old_name, name, listen_port,
                    learn=self.query_one("#group-learn", KeyboardChoice).value == "y",
                    enabled=self.query_one("#group-enabled", KeyboardChoice).value == "y")
            else:
                members = self.query_one("#group-members", MemberChecklist).selected
                self.store.set_group(self.old_name, name, members)
        except ValueError as exc:
            message = str(exc)
            field = _validation_field(exc, controls, (f"groups.{name}",))
            if message in {
                "[groups] 中的分组名称不能为空",
                "监听分组名称不能为空，也不能为 enable、verbose 或 groups",
                f"分组 {name!r} 已存在",
                f"监听分组 {name!r} 不能与根服务或保留字段同名",
            }:
                field = controls["name"]
            elif message.startswith(f"监听分组 {name!r} 的 listen_port 与"):
                field = controls.get("listen_port")
            elif not self.listener_group and message.startswith(f"[groups].{name} "):
                field = controls["members"]
            _show_form_error(self, "#group-error", exc, controls.values(), field)
            return
        self.post_message(self.Submitted(name))

    def action_cancel(self):
        _cancel_form(self, self._fields(),
                     lambda: self.post_message(self.Submitted(None)))


class RoutesEditor(Vertical):
    """组内子服务和根服务具名路由的内嵌编辑器；提交后请求主应用保存。"""

    class SaveRequested(Message):
        """请求外层保存全部草稿；表单自身不写磁盘。"""

    class Closed(Message):
        def __init__(self, owner: str | None, key: str | None):
            super().__init__()
            self.owner, self.key = owner, key

    class Changed(Message):
        def __init__(self, owner: str | None, key: str | None):
            super().__init__()
            self.owner, self.key = owner, key

    BINDINGS = [
        Binding("a", "add_route", "新增规则", show=False),
        Binding("e", "edit_route", "编辑规则", show=False),
        Binding("d", "delete_route", "删除规则", show=False),
        Binding("space", "toggle_route", "勾选规则", show=False),
        Binding("tab", "next_field", "下个字段", priority=True, show=False),
        Binding("shift+tab", "previous_field", "上个字段", priority=True, show=False),
        Binding("ctrl+s", "submit", "保存配置", priority=True, show=False),
        Binding("escape,ctrl+c", "cancel", "返回", priority=True, show=False),
    ]
    DEFAULT_CSS = """
    RoutesEditor {
        height: 1fr; min-height: 5; padding: 0 1;
        border: solid $accent; background: $surface;
    }
    RoutesEditor #routes-title { height: 1; color: $accent; text-style: bold; }
    RoutesEditor #routes-list-pane { height: 1fr; }
    RoutesEditor #routes-list {
        height: 1fr; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $background;
    }
    RoutesEditor #routes-list:focus { border-left: solid $accent; }
    RoutesEditor #routes-list > .option-list--option-highlighted,
    RoutesEditor #routes-list:focus > .option-list--option-highlighted {
        background: $panel; color: $text; text-style: bold;
    }
    RoutesEditor #route-fields { display: none; height: 1fr; min-height: 1; }
    RoutesEditor.editing-route #routes-list-pane { display: none; }
    RoutesEditor.editing-route #route-fields { display: block; }
    RoutesEditor.listener-group #route-name-label,
    RoutesEditor.listener-group #route-name { display: none; }
    RoutesEditor Label { height: 1; margin: 0; color: $text-muted; }
    RoutesEditor Input {
        height: 1; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $background;
    }
    RoutesEditor Input:focus {
        border: none; border-left: solid $accent; background: $panel;
    }
    RoutesEditor Input.-invalid, RoutesEditor Input.-invalid:focus {
        border: none; border-left: solid $error;
    }
    RoutesEditor KeyboardChoice.-invalid,
    RoutesEditor KeyboardChoice.-invalid:focus { border-left: solid $error; }
    RoutesEditor #routes-error { display: none; color: $error; height: auto; max-height: 3; }
    RoutesEditor.invalid #routes-error { display: block; }
    RoutesEditor #routes-help { height: auto; color: $text-muted; }
    """

    def __init__(self, store: ConfigStore, **kwargs):
        super().__init__(**kwargs)
        self.store = store
        self.owner: str | None = None
        self.listener_group = False
        self.editing_key: str | None = None
        self.editing_route = False
        self.direct = False
        self._error_values: dict[str, str] | None = None
        self._initial_values = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="routes-title", markup=False)
        with Vertical(id="routes-list-pane"):
            yield OptionList(id="routes-list", markup=False, compact=True)
        with VerticalScroll(id="route-fields", can_focus=False):
            for key, label in (
                ("name", "规则名称"),
                ("match_host", "精确匹配域名"),
                ("target_host", "目标主机 · 域名或 IP"),
                ("target_port", "目标端口"),
            ):
                yield Label(label, id=f"route-{key}-label")
                yield Input(id=f"route-{key}",
                            type="integer" if key == "target_port" else "text",
                            validate_on=())
            yield Label("首段分块模式")
            yield KeyboardChoice(
                [(value, value) for value in MODES], "auto", id="route-mode")
            yield Label("写入间隔 · 毫秒")
            yield Input(str(DEFAULT_GAP_MS), type="integer", id="route-gap_ms",
                        validate_on=())
            yield Label("DPI 去同步 · OOB 为实验性 TCP urgent")
            yield KeyboardChoice(
                [(value, "关闭" if value == "none" else "OOB")
                 for value in DESYNC_MODES], "none", id="route-desync")
            yield Label("启用该规则")
            yield KeyboardChoice(
                (("n", "停用"), ("y", "启用")), "y", id="route-enabled")
            yield Label("备用目标主机 · 逗号分隔，主目标连接失败后按序尝试")
            yield Input(id="route-fallback_hosts", validate_on=())
        yield Static("", id="routes-error", markup=False)
        yield Static("", id="routes-help", markup=False)

    def edit(self, owner, key=None, *, add=False, direct=False):
        self.owner = owner
        self.direct = direct
        self.listener_group = self.store.is_listener_group(owner)
        self.set_class(self.listener_group, "listener-group")
        self._show_list(select=key)
        if add:
            self._edit_route(None)
        elif key is not None and key in self._routes():
            self._edit_route(key)

    def _routes(self):
        if self.listener_group:
            groups = self.store.data.get("groups", {})
            section = groups.get(self.owner, {})
            routes = section.get("services", ()) if isinstance(section, Mapping) else ()
            if not isinstance(routes, (list, tuple)):
                return {}
            return {group_service_key(route, index): route
                    for index, route in enumerate(routes) if isinstance(route, Mapping)}
        service = self.store.data.get(self.owner, {})
        if (isinstance(service, Mapping) and "routes" not in service
                and "match_host" in service):
            legacy = {key: value for key, value in service.items() if key in ROUTE_FIELDS}
            return {"default": dict(legacy, name="default")}
        routes = service.get("routes", ()) if isinstance(service, Mapping) else ()
        if not isinstance(routes, (list, tuple)):
            return {}
        return {route["name"]: route for route in routes
                if isinstance(route, Mapping) and isinstance(route.get("name"), str)}

    def _selected_key(self):
        options = self.query_one("#routes-list", OptionList)
        index = options.highlighted
        return options.get_option_at_index(index).id if index is not None else None

    def _show_list(self, select=None, *, index=None):
        options = self.query_one("#routes-list", OptionList)
        previous_index = options.highlighted or 0
        selected = select if select is not None else self._selected_key()
        self.editing_route = False
        self.editing_key = None
        self.remove_class("editing-route")
        self._clear_error()
        routes = self._routes()
        prompts = []
        for key, section in routes.items():
            section = section if isinstance(section, Mapping) else {}
            prompt = selection_text(section.get("enabled", True) is not False)
            port = section.get("target_port", 443 if self.listener_group else "—")
            if self.listener_group:
                target = key if not key.startswith("@") else format_endpoint(
                    section.get("match_host") or "—", port)
            else:
                target = f"{key} · {section.get('match_host', '—')}"
            prompt.append(f" {target} → " + format_endpoint(
                section.get("target_host", "—"), port))
            prompts.append(Option(prompt, id=key))
        options.clear_options()
        options.add_options(prompts or [Option("暂无规则 · a 新增规则", disabled=True)])
        if not routes:
            options.highlighted = None
        elif index is not None:
            options.highlighted = index
        elif selected in routes:
            options.highlighted = options.get_option_index(selected)
        else:
            options.highlighted = previous_index
        self.query_one("#routes-title", Static).update(
            f"分组 {self.owner} · 子服务" if self.listener_group else
            f"服务 {self.owner} · 路由规则")
        self.query_one("#routes-help", Static).update(
            key_hint_text("↑↓ 选择 · a 新增 · e/Enter 编辑 · d 删除 · Space 勾选\n"
                          "Esc 返回主列表 · Ctrl+S 仅保存 · F5 启停；运行中自动同步"))
        options.focus()

    def check_action(self, action, parameters):
        if action in {"add_route", "edit_route", "delete_route", "toggle_route"}:
            return self._list_focused()
        return True

    def _list_focused(self):
        return (self.owner is not None and not self.editing_route
                and self.app.focused is self.query_one("#routes-list", OptionList))

    def _edit_route(self, key):
        section = self._routes().get(key, {}) if key is not None else {}
        section = section if isinstance(section, Mapping) else {}
        fields = {
            "name": key or "",
            "match_host": section.get("match_host", ""),
            "target_host": section.get("target_host", ""),
            "target_port": section.get("target_port", 443 if self.listener_group else ""),
            "mode": section.get("mode", "auto"),
            "gap_ms": section.get("gap_ms", DEFAULT_GAP_MS),
            "desync": section.get("desync", "none"),
            "enabled": "n" if section.get("enabled", True) is False else "y",
            "fallback_hosts": _format_fallback_hosts(section.get("fallback_hosts", ())),
        }
        self.editing_key = key
        self.editing_route = True
        self._clear_error()
        self.add_class("editing-route")
        for field_key, value in fields.items():
            field = self.query_one(f"#route-{field_key}")
            field.value = str(value)
            if isinstance(field, KeyboardChoice):
                field.refresh(layout=True)
        self._initial_values = _field_values(self._form_fields())
        self.query_one("#routes-title", Static).update(
            f"{'编辑' if key is not None else '新增'}"
            + (f"组内服务 · {self.owner}" if self.listener_group else
               f"规则 · {self.owner}"))
        self.query_one("#routes-help", Static).update(
            key_hint_text(
                "Tab/Enter 下个字段 · Shift+Tab 上个字段 · ←→/Space 选择\n"
                "Ctrl+S 提交并保存 · Esc/Ctrl+C 取消并返回"
                + ("主列表" if self.direct else "规则列表")))
        self.query_one(
            "#route-match_host" if self.listener_group else "#route-name", Input).focus()

    def action_add_route(self):
        if self._list_focused():
            self._edit_route(None)

    def action_edit_route(self):
        if self._list_focused() and (key := self._selected_key()) is not None:
            self._edit_route(key)

    @on(OptionList.OptionSelected, "#routes-list")
    def route_selected(self, event):
        event.stop()
        self.action_edit_route()

    def _changed(self, previous, key=None):
        if self.store.text != previous:
            self.post_message(self.Changed(
                self.owner, key if key is not None else self._selected_key()))

    def action_delete_route(self):
        if not self._list_focused() or (key := self._selected_key()) is None:
            return
        index = self.query_one("#routes-list", OptionList).highlighted
        previous = self.store.text
        try:
            self.store.delete_route(self.owner, key)
        except ValueError as exc:
            self._show_error(exc)
            return
        # 删除后选择原位置的后继；@index 可能复用，不能用旧 key 追踪对象。
        self._show_list(index=index)
        self._changed(previous)

    def action_toggle_route(self):
        if not self._list_focused() or (key := self._selected_key()) is None:
            return
        previous = self.store.text
        try:
            self.store.toggle_route(self.owner, key)
        except ValueError as exc:
            self._show_error(exc)
            return
        self._show_list(select=key)
        self._changed(previous)

    def _move_field(self, direction):
        if not self.editing_route:
            self.query_one("#routes-list", OptionList).focus()
            return
        move = self.screen.focus_next if direction > 0 else self.screen.focus_previous
        move("#route-fields Input, #route-fields KeyboardChoice")

    def _form_fields(self):
        return [field for field in
                self.query_one("#route-fields").query("Input, KeyboardChoice")
                if not self.listener_group or field.id != "route-name"]

    def action_next_field(self):
        self._move_field(1)

    def action_previous_field(self):
        self._move_field(-1)

    @on(Input.Submitted)
    @on(KeyboardChoice.Submitted)
    def input_submitted(self, event):
        event.stop()
        self.action_next_field()

    @on(Input.Changed, "#route-fields Input")
    @on(KeyboardChoice.Changed, "#route-fields KeyboardChoice")
    def field_changed(self, event):
        event.stop()
        if (self._error_values is not None
                and self._error_values.get(event.control.id) != event.control.value):
            self._clear_error()

    def _clear_error(self):
        _clear_form_error(self, "#routes-error")

    def _validation_labels(self, name):
        if self.listener_group:
            section = self.store.data.get("groups", {}).get(self.owner, {})
            if not isinstance(section, Mapping):
                return ()
            routes = section.get("services", ())
            if not isinstance(routes, (list, tuple)):
                return ()
            keys = [group_service_key(route, index) if isinstance(route, Mapping) else None
                    for index, route in enumerate(routes)]
            prefix = f"groups.{self.owner}.services"
        else:
            section = self.store.data.get(self.owner, {})
            if not isinstance(section, Mapping):
                return ()
            routes = section.get("routes", [section] if "match_host" in section else ())
            if not isinstance(routes, (list, tuple)):
                return ()
            keys = [route.get("name", "default") if isinstance(route, Mapping) else None
                    for route in routes]
            prefix = f"{self.owner}.routes"
        index = (keys.index(self.editing_key)
                 if self.editing_key is not None and self.editing_key in keys else len(keys))
        return (f"{prefix}[{index}]",) if self.listener_group else (
            f"{prefix}[{index}]", f"{prefix}.{name}")

    def _show_error(self, error, values=None):
        controls = {field.id.removeprefix("route-"): field
                    for field in self._form_fields()} if self.editing_route else {}
        field = None
        if controls:
            name = self.query_one("#route-name", Input).value.strip()
            field = _validation_field(error, controls, self._validation_labels(name))
            if str(error) == f"服务 [{self.owner}] 的路由 {name!r} 已存在":
                field = controls.get("name")
            if values is not None:
                identity = group_service_key(values)
                prefix = (f"[groups.{self.owner}].services 精确匹配冲突: "
                          if self.listener_group else
                          f"[{self.owner}].routes 启用规则精确匹配冲突: ")
                if str(error) == prefix + identity:
                    field = controls["match_host"]
        _show_form_error(self, "#routes-error", error, controls.values(), field)

    def action_submit(self):
        if not self.editing_route:
            if self._list_focused():
                self.post_message(self.SaveRequested())
            return
        fields = {
            field.id.removeprefix("route-"): field.value.strip()
            for field in self.query_one("#route-fields").query("Input, KeyboardChoice")}
        values = {
            "mode": fields["mode"],
            "desync": fields["desync"],
            "fallback_hosts": _parse_fallback_hosts(fields["fallback_hosts"]),
        }
        existing = self._routes().get(self.editing_key, {})
        for key in ("match_host", "target_host"):
            if fields[key] or key in existing:
                values[key] = fields[key]
        previous = self.store.text
        try:
            for key in ("target_port", "gap_ms"):
                if fields[key]:
                    try:
                        values[key] = int(fields[key])
                    except ValueError:
                        raise ValueError(f"{key} 必须为整数") from None
                elif key in existing:
                    values[key] = ""
            if self.listener_group:
                key = self.store.set_group_service(
                    self.owner, self.editing_key, values,
                    enabled=fields["enabled"] == "y")
            else:
                key = fields["name"]
                self.store.set_route(
                    self.owner, self.editing_key, key, values,
                    enabled=fields["enabled"] == "y")
        except ValueError as exc:
            self._show_error(exc, values)
            return
        self._changed(previous, key)
        self._finish_edit(key)
        self.post_message(self.SaveRequested())

    def _finish_edit(self, key):
        if self.direct:
            self.editing_route = False
            self.editing_key = None
            self.remove_class("editing-route")
            self.post_message(self.Closed(self.owner, key))
        else:
            self._show_list(select=key)

    def action_cancel(self):
        if self.editing_route:
            _cancel_form(self, self._form_fields(),
                         lambda: self._finish_edit(self.editing_key))
        else:
            self.post_message(self.Closed(self.owner, self._selected_key()))
