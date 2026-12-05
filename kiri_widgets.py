"""TUI 共用主题、状态文本及纯键盘选择控件。"""

from __future__ import annotations

import re

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal
from textual.events import Key
from textual.message import Message
from textual.theme import Theme
from textual.widgets import Label, OptionList, Static
from textual.widgets.option_list import Option


_MUTED = "#b8bacb"

THEME = Theme(
    name="kiri", primary="#8be9fd", secondary="#bd93f9", accent="#8be9fd",
    success="#50fa7b", warning="#f1fa8c", error="#ff5555",
    foreground="#f8f8f2", background="#282a36", surface="#282a36",
    panel="#44475a", dark=True, text_alpha=1.0,
    variables={"text-muted": _MUTED},
)

_KEY_NAMES = (
    r"F(?:1[0-2]|[1-9])|Tab|Esc(?:ape)?|Enter|Space|Home|End|"
    r"PageUp|PageDown|Backspace|Delete|Insert|Left|Right|Up|Down"
)
_KEY_HINT = re.compile(
    rf"(?<![A-Za-z0-9_+])(?:(?:(?:Ctrl|Alt|Shift)\+)+"
    rf"(?:{_KEY_NAMES}|[A-Za-z0-9])|{_KEY_NAMES})(?![A-Za-z0-9_+])"
    r"|[←↑→↓]+|方向键",
    re.IGNORECASE,
)


def key_hint_text(text: str) -> Text:
    """保留提示原文，仅给键位加色，不解析 Rich markup。"""
    result = Text(text)
    for match in _KEY_HINT.finditer(text):
        color = (THEME.secondary if match.group().lower().startswith(
            ("ctrl+", "alt+", "shift+", "f")) else THEME.accent)
        result.stylize(f"bold {color}", *match.span())
    return result


def detail_text(value) -> Text:
    """保留详情原文，用标题和标签区分信息层级。"""
    result = Text()
    for index, line in enumerate(str(value).splitlines(keepends=True)):
        if index == 0:
            result.append(line, style=f"bold {THEME.accent}")
            continue
        label, separator, content = line.partition("  ")
        if separator and label and len(label) <= 12:
            result.append(label, style=_MUTED)
            result.append(separator + content)
        else:
            result.append(line)
    return result


def state_text(value: str) -> Text:
    color = (THEME.error if any(word in value for word in ("错误", "失败", "异常")) else
             THEME.warning if value.startswith(("待", "等待", "新增", "部分")) or value in (
                 "观察中", "验证中") else
             THEME.success if value in ("运行", "全部启用", "已启用", "双向结束") else _MUTED)
    return Text(value, style=color)


def selection_text(value: bool | None) -> Text:
    marker, color = (
        ("-", THEME.warning) if value is None else
        ("x", THEME.success) if value else (" ", _MUTED))
    return Text(f"[{marker}]", style=color)


class FormField(Horizontal):
    """对齐字段标签与原生输入控件，补充说明交给表单提示区。"""

    DEFAULT_CSS = """
    FormField { height: auto; min-height: 1; }
    FormField > Label { width: 14; height: 1; color: $text-muted; }
    FormField > Input, FormField > KeyboardChoice { width: 1fr; min-width: 0; }
    FormField > Input {
        height: 1; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $background;
    }
    FormField > Input:focus {
        border: none; border-left: solid $accent; background: $panel;
    }
    FormField > Input.-invalid, FormField > Input.-invalid:focus,
    FormField > KeyboardChoice.-invalid,
    FormField > KeyboardChoice.-invalid:focus {
        border: none; border-left: solid $error;
    }
    """

    def __init__(self, label, control, hint="", **kwargs):
        self.hint = hint
        super().__init__(Label(label, id=f"{control.id}-label"), control, **kwargs)


class FieldHelp(Static):
    DEFAULT_CSS = """
    FieldHelp {
        height: 3; padding: 0 1; border-top: solid $panel; color: $text-muted;
    }
    """


class KeyboardChoice(Static, can_focus=True):
    """Tab 聚焦，方向键或首字母选择；文本字段使用 Input。"""

    class Changed(Message):
        def __init__(self, choice: KeyboardChoice):
            super().__init__()
            self.choice = choice
            self.value = choice.value

        @property
        def control(self) -> KeyboardChoice:
            return self.choice

    class Submitted(Message):
        pass

    BINDINGS = [
        Binding("left,up", "previous", show=False),
        Binding("right,down,space", "next", show=False),
        Binding("home", "first", show=False),
        Binding("end", "last", show=False),
        Binding("enter", "submit", show=False),
    ]
    DEFAULT_CSS = """
    KeyboardChoice {
        height: auto; min-height: 1; padding: 0 1;
        border: none; border-left: solid $panel; background: $background;
    }
    KeyboardChoice:focus { border-left: solid $accent; background: $panel; }
    """

    def __init__(self, options, value, **kwargs):
        super().__init__(markup=False, **kwargs)
        self.options = tuple(options)
        self._option_values = tuple(value for value, _ in self.options)
        self.value = str(value)

    def render(self) -> Text:
        text = Text()
        if self.value not in self._option_values:
            text.append(f"[?] {self.value}  ", style=THEME.warning)
        for index, (value, label) in enumerate(self.options):
            if index:
                text.append("   ")
            text.append_text(selection_text(value == self.value))
            text.append(f" {label}", style=(
                f"bold {THEME.foreground}" if value == self.value else _MUTED))
        return text

    def _choose(self, value):
        if value == self.value:
            return
        self.value = value
        self.refresh(layout=True)
        self.post_message(self.Changed(self))

    def _step(self, direction):
        values = self._option_values
        index = values.index(self.value) if self.value in values else (
            -1 if direction > 0 else 0)
        self._choose(values[(index + direction) % len(values)])

    def action_next(self):
        self._step(1)

    def action_previous(self):
        self._step(-1)

    def action_first(self):
        self._choose(self._option_values[0])

    def action_last(self):
        self._choose(self._option_values[-1])

    def action_submit(self):
        self.post_message(self.Submitted())

    def on_key(self, event: Key):
        if event.character and not event.character.isspace():
            prefix = event.character.lower()
            matches = [value for value in self._option_values if value.startswith(prefix)]
            if len(matches) == 1:
                self._choose(matches[0])
                event.prevent_default()
                event.stop()


class KeyboardToggle(KeyboardChoice, inherit_bindings=False):
    """用单个勾选项显示开关，Space 切换。"""

    BINDINGS = [Binding("space", "next", show=False)]

    def __init__(self, label, value="off", **kwargs):
        super().__init__((("off", "停止"), ("on", "运行")), value, **kwargs)
        self.label = label

    def render(self) -> Text:
        text = selection_text(self.value == "on")
        text.append(f" {self.label}", style=f"bold {THEME.foreground}")
        return text


class MemberChecklist(OptionList):
    """复用 OptionList 的键盘导航，按原成员顺序提交勾选结果。"""

    class Changed(Message):
        pass

    class Submitted(Message):
        pass

    BINDINGS = [
        Binding("space", "toggle", show=False),
        Binding("ctrl+a", "select_all", show=False),
        Binding("ctrl+d", "clear", show=False),
    ]
    DEFAULT_CSS = """
    MemberChecklist { border: solid $panel; background: $background; }
    MemberChecklist:focus { border: solid $accent; }
    MemberChecklist > .option-list--option-highlighted,
    MemberChecklist:focus > .option-list--option-highlighted {
        background: $panel; color: $text; text-style: bold;
    }
    """

    def __init__(self, **kwargs):
        super().__init__(markup=False, compact=True, **kwargs)
        self.names: tuple[str, ...] = ()
        self._selected: dict[str, None] = {}
        self._missing: set[str] = set()

    @property
    def selected(self) -> tuple[str, ...]:
        return tuple(self._selected)

    def _prompt(self, name):
        text = selection_text(name in self._selected)
        text.append(f" {name}", style=THEME.foreground)
        if name in self._missing:
            text.append(" · 服务不存在", style=THEME.error)
        return text

    def configure(self, names, selected):
        names = tuple(names)
        self._selected = dict.fromkeys(selected)
        self.names = tuple(dict.fromkeys((*names, *self._selected)))
        self._missing = set(self.names) - set(names)
        self.clear_options()
        self.add_options(
            [Option(self._prompt(name), id=name) for name in self.names]
            or [Option("暂无服务；Esc 返回后按 a 新增服务", disabled=True)])
        self.highlighted = 0 if self.names else None
        self.post_message(self.Changed())

    def _set_selection(self, selected: dict[str, None]):
        changed = self._selected.keys() ^ selected.keys()
        self._selected = selected
        if not changed:
            return
        with self.app.batch_update():
            for name in changed:
                self.replace_option_prompt_at_index(
                    self.get_option_index(name), self._prompt(name))
        self.post_message(self.Changed())

    def action_toggle(self):
        index = self.highlighted
        if index is None or not 0 <= index < len(self.names):
            return
        name = self.names[index]
        if name in self._selected:
            del self._selected[name]
        else:
            self._selected[name] = None
        self.replace_option_prompt_at_index(index, self._prompt(name))
        self.post_message(self.Changed())

    def action_select_all(self):
        selected = {name: None for name in self._selected if name not in self._missing}
        for name in self.names:
            if name not in self._missing:
                selected[name] = None
        self._set_selection(selected)

    def action_clear(self):
        self._set_selection({})

    def action_select(self):
        self.post_message(self.Submitted())
