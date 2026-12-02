"""离线管理器与键盘操作辅助代码；不创建网络监听。"""

import time

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.widgets import ContentSwitcher, DataTable, Input, OptionList, RichLog

from kiri_config import Config, ConfigStore
from kiri_core import RelayManager
from kiri_forms import ChoiceDialog, GroupEditor, ServiceEditor
from kiri_tui import KiriApp
from kiri_widgets import KeyboardChoice
from kiri_view import MainRow


class ChoiceApp(App):
    """单个键盘选项控件的测试容器，记录变更及提交消息。"""

    def __init__(self, options, value=None):
        super().__init__()
        self.choice = KeyboardChoice(
            options, options[0][0] if value is None else value, id="choice")
        self.changes = []
        self.submitted = []

    def compose(self) -> ComposeResult:
        yield self.choice

    def on_mount(self):
        self.choice.focus()

    @on(KeyboardChoice.Changed, "#choice")
    def choice_changed(self, event):
        event.stop()
        self.changes.append((event.control, event.value))

    @on(KeyboardChoice.Submitted)
    def choice_submitted(self, event):
        event.stop()
        self.submitted.append(self.choice.value)


class OfflineManager(RelayManager):
    """只记录提交和保存配置；任何测试都不会创建监听或连接目标服务。"""

    def __init__(self):
        super().__init__()
        self.applied = []
        self.observed = {}
        self.stopped = 0

    async def apply(self, config, store=None):
        assert store is None, "TUI 运行配置与保存操作必须分离"
        if not self.running:
            self.started_at = time.monotonic()
        self.config = config
        self.running = True
        self.applied.append(config)

    async def stop(self):
        self.running = False
        self.config = Config(())
        self.stopped += 1

    def snapshot(self):
        return dict(self.observed)


def make_app(config_dir, *, names=("service1", "service2", "service3"),
             groups=None, enabled=()):
    store = ConfigStore(config_dir / "groups.toml")
    store.load()
    for index, name in enumerate(names):
        store.set_service(None, name, {
            "listen_port": 8443 + index, "target_host": "127.0.0.1",
            "target_port": 443, "mode": "raw", "gap_ms": 0,
        }, name in enabled)
    for name, members in (groups or {}).items():
        store.set_group(None, name, members)
    store.save()
    return KiriApp(store.path, OfflineManager())


def table(app):
    return app.query_one("#services", DataTable)


def cell(app, row, column):
    value = table(app).get_cell(app._row_keys[row], column)
    return (value.plain if column in ("state", "enabled") and isinstance(value, Text)
            else value)


def text(app, selector):
    return str(app.query_one(selector).content)


def panel_metadata(app):
    """读取当前面板边框副标题中的元数据。"""
    subtitle = app.query_one("#bottom", ContentSwitcher).border_subtitle
    return subtitle.plain if isinstance(subtitle, Text) else str(subtitle or "")


def visible_text(app, widget):
    """从最终合成画面读取控件区域，包含边框并保留真实裁切。"""
    if isinstance(widget, str):
        widget = app.query_one(widget)
    region = widget.region.intersection(app.screen.region)
    strips = app.screen._compositor.render_strips()
    return "\n".join(
        strip.crop(region.x, region.right).text.rstrip()
        for strip in strips[region.y:region.bottom])


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def cancel_form(app, pilot, *, key="escape", dirty=True):
    """有输入修改时仅在确认放弃对话框内按 d，防止误删主列表行。"""
    draft = app.store.text
    depth = len(app.screen_stack)
    await pilot.press(key)
    if dirty:
        assert isinstance(app.screen, ChoiceDialog)
        assert len(app.screen_stack) == depth + 1
        assert set(dict(app.screen.choices)) == {"cancel", "discard"}
        options = app.screen.query_one("#dialog-choices", OptionList)
        assert app.focused is options
        assert options.get_option_at_index(options.highlighted).id == "cancel"
        assert app.store.text == draft
        await pilot.press("d")
    else:
        assert not isinstance(app.screen, ChoiceDialog)
    await pilot.pause()
    assert app.store.text == draft


async def choose(app, pilot, kind, name, group=None):
    """通过键盘到达具有完整行身份的目标，区分重叠成员与同名组。"""
    assert len(app.screen_stack) == 1
    assert not app.editing_group
    target = MainRow(kind, name, group)
    assert target in app._rows
    for _ in range(4):
        if app.focused is table(app):
            break
        await pilot.press("escape")
    assert app.focused is table(app)
    distance = app._rows.index(target) - table(app).cursor_row
    if distance:
        await pilot.press(*(["down" if distance > 0 else "up"] * abs(distance)))
    assert app.selected_row == target
    assert app.selected == name
    return target


async def toggle_member(pilot, checklist, name, *, key="space"):
    index = checklist.names.index(name)
    remaining = len(checklist.names) - index - 1
    if index <= remaining:
        await pilot.press("home", *(["down"] * index))
    else:
        await pilot.press("end", *(["up"] * remaining))
    assert checklist.highlighted == index
    await pilot.press(key)


async def fill_input(pilot, field, value):
    assert pilot.app.focused is field
    keys = tuple(value) if value else ("backspace",)
    await pilot.press("ctrl+shift+a", *keys)
    assert field.value == value


async def fill_group_form(app, pilot, name, members, *, submit="ctrl+s",
                          advance="tab"):
    assert app.editing_group
    assert len(app.screen_stack) == 1
    assert not app.query_one(GroupEditor).listener_group
    await fill_input(pilot, app.query_one("#group-name", Input), name)
    await pilot.press(advance)
    field = app.query_one("#group-members", OptionList)
    assert app.focused is field
    assert field.region.height > 0
    assert field.region.bottom <= app.size.height
    await pilot.press("ctrl+d")
    for member in members:
        await toggle_member(pilot, field, member)
    assert isinstance(field.names, tuple)
    assert isinstance(field.selected, tuple)
    assert set(field.selected) == set(members)
    assert len(field.selected) == len(members)
    if submit is not None:
        await pilot.press(submit)
    await settle(app, pilot)


async def fill_listener_group_form(app, pilot, name, port=18443, *,
                                   learn=True, enabled=False, submit="ctrl+s",
                                   advance="tab"):
    assert app.editing_group
    assert len(app.screen_stack) == 1
    assert app.query_one(GroupEditor).listener_group
    await fill_input(pilot, app.query_one("#group-name", Input), name)
    await pilot.press(advance)
    await fill_input(pilot, app.query_one("#group-listen_port", Input), str(port))
    await pilot.press(advance)
    await select_choice(
        pilot, app.query_one("#group-learn", KeyboardChoice), "y" if learn else "n")
    await pilot.press(advance)
    await select_choice(
        pilot, app.query_one("#group-enabled", KeyboardChoice), "y" if enabled else "n")
    if submit is not None:
        await pilot.press(submit)
    await settle(app, pilot)


async def log_text(app, pilot):
    await pilot.pause()
    return "\n".join(line.text for line in app.query_one("#logs", RichLog).lines)


async def select_choice(pilot, field, value):
    assert pilot.app.focused is field
    tokens = tuple(token for token, _ in field.options)
    await pilot.press("home", *(["right"] * tokens.index(value)))
    assert field.value == value


async def fill_editor(app, pilot, name="one", *, enabled=False, port=8443,
                      mode="auto", submit="ctrl+s", drop_unknown=None,
                      protocol="tcp", match_host="", desync="none",
                      advance="tab", fallback_hosts=""):
    assert isinstance(app.screen, ServiceEditor)
    fields = {
        "name": name, "listen_port": str(port),
        "target_host": "example.com", "target_port": "443", "mode": mode,
        "gap_ms": "2", "protocol": protocol, "match_host": match_host,
        "desync": desync,
        "enabled": "y" if enabled else "n",
    }
    if drop_unknown is not None:
        fields["drop-unknown"] = "y" if drop_unknown else "n"
    fields["fallback_hosts"] = fallback_hosts
    for index, (key, value) in enumerate(fields.items()):
        if key in ("mode", "protocol", "desync", "enabled", "drop-unknown"):
            field = app.screen.query_one(f"#field-{key}", KeyboardChoice)
            await select_choice(pilot, field, value)
        else:
            await fill_input(
                pilot, app.screen.query_one(f"#field-{key}", Input), value)
        if index < len(fields) - 1:
            await pilot.press(advance)
    if submit is not None:
        await pilot.press(submit)
    await settle(app, pilot)
