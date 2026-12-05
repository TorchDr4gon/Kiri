"""表单提交后的字段定位与错误恢复；独立 App，不启动代理或网络。"""

import asyncio
from unittest.mock import patch

import pytest
from textual.app import App
from textual.widgets import Input

from kiri_forms import GroupEditor
from kiri_widgets import KeyboardChoice

from .helpers import make_store
from .test_kiri_routes_editor import EMPTY, RULE, SERVICE, RoutesApp, ServiceApp, tab_to


SINGLE = SERVICE + 'match_host = "api.example.test"\n'
GROUP = (
    'enable = ["uu"]\n[groups.uu]\nlisten_port = 18443\nlearn = true\n'
    '[[groups.uu.services]]\nmatch_host = "api.example.test"\n'
    'target_host = "192.0.2.20"\ntarget_port = 8443\nmode = "http"\ngap_ms = 3\n'
)


class GroupApp(App):
    def __init__(self, store, name=None):
        super().__init__()
        self.editor = GroupEditor(store)
        self.group_name = name

    def compose(self):
        yield self.editor

    def on_mount(self):
        self.editor.edit(self.group_name)


def form_values(editor):
    return {field.id: field.value
            for field in editor.query("Input, KeyboardChoice")}


def assert_visible(app, field):
    region = app.screen.find_widget(field).visible_region
    assert region.width > 0 and region.height > 0
    assert region.intersection(app.screen.region) == region
    assert field.content_region.width > 0 and field.content_region.height > 0


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
@pytest.mark.parametrize("kind", ["service", "group", "route"])
def test_semantic_error_focuses_and_marks_field_without_losing_input(tmp_path, kind, size):
    async def check():
        store = make_store(tmp_path, source=EMPTY)
        if kind == "service":
            app = ServiceApp(store)
            field_id, invalid, error_id = "field-name", "enable", "form-error"
        elif kind == "group":
            app = GroupApp(store)
            field_id, invalid, error_id = "group-listen_port", "65536", "group-error"
        else:
            app = RoutesApp(store)
            field_id, invalid, error_id = "route-match_host", "*.example.com", "routes-error"
        async with app.run_test(size=size) as pilot:
            if kind == "service":
                editor = app.screen
            else:
                editor = app.editor
            if kind == "group":
                editor.query_one("#group-name", Input).value = "new"
            elif kind == "route":
                await pilot.press("a")
                for key, value in {
                    "name": "new", "target_host": "192.0.2.1", "target_port": "443",
                }.items():
                    editor.query_one(f"#route-{key}", Input).value = value
            field = editor.query_one(f"#{field_id}", Input)
            field.value = invalid
            await pilot.pause()
            last = list(editor.query("Input, KeyboardChoice"))[-1]
            await tab_to(pilot, last)
            values = form_values(editor)
            draft = store.text
            source = store.path.read_bytes()
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.focused is field
            assert field.has_class("-invalid")
            assert editor.has_class("invalid")
            assert editor.query_one(f"#{error_id}").content
            assert_visible(app, field)
            assert form_values(editor) == values
            assert store.text == draft
            assert store.path.read_bytes() == source
            await pilot.press("tab", "shift+tab", "home", "left")
            assert app.focused is field
            assert field.has_class("-invalid")
            assert editor.query_one(f"#{error_id}").content
            repaired = {"service": "repaired", "group": "18444",
                        "route": "api.example.test"}[kind]
            await pilot.press("ctrl+shift+a", *repaired)
            assert not field.has_class("-invalid")
            assert not editor.has_class("invalid")
            assert not editor.query_one(f"#{error_id}").content
            assert store.text == draft
            assert form_values(editor) == dict(values, **{field.id: repaired})
            await pilot.press("ctrl+s")
            assert store.text != draft
            assert store.path.read_bytes() == source

    asyncio.run(check())


async def assert_failed_submit(pilot, editor, field, store, error_id, fragment):
    last = list(editor.query("Input, KeyboardChoice"))[-1]
    await tab_to(pilot, last)
    values = form_values(editor)
    draft = store.text
    source = store.path.read_bytes()
    await pilot.press("ctrl+s")
    await pilot.pause()
    assert pilot.app.focused is field
    assert field.has_class("-invalid")
    assert fragment in str(editor.query_one(error_id).content)
    assert_visible(pilot.app, field)
    assert form_values(editor) == values
    assert store.text == draft
    assert store.path.read_bytes() == source


@pytest.mark.parametrize(("key", "invalid", "fragment"), [
    ("name", "", "名称不能为空"),
    ("name", "verbose", "名称不能为空"),
    ("name", "taken", "已存在"),
    ("name", "uu", "与监听分组同名"),
    ("listen_port", "", "缺少字段"),
    ("listen_port", "0", "1–65535"),
    ("listen_port", "65536", "1–65535"),
    ("target_port", "-", "必须为整数"),
    ("target_port", "65536", "1–65535"),
    ("target_host", "two words", "不含空白"),
    ("match_host", "*.example.test", "非空精确域名"),
    ("match_host", "192.0.2.2", "不能使用 IP"),
    ("gap_ms", "-1", "非负整数"),
    ("mode", "broken", "auto、tls、http 或 raw"),
    ("protocol", "broken", "tcp 或 socks5"),
    ("desync", "broken", '"none" 或 "oob"'),
    ("fallback_hosts", "two words", "合法主机名"),
    ("fallback_hosts", "192.0.2.10", "不能重复主目标"),
])
def test_service_validation_maps_only_the_reported_field(tmp_path, key, invalid, fragment):
    async def check():
        source = (
            SINGLE + '[taken]\nlisten_port = 18444\n'
            '[groups.uu]\nlisten_port = 18445\n'
        )
        store = make_store(tmp_path, source=source)
        app = ServiceApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen
            field = editor.query_one(f"#field-{key}")
            field.value = invalid
            await pilot.pause()
            await assert_failed_submit(
                pilot, editor, field, store, "#form-error", fragment)

    asyncio.run(check())


@pytest.mark.parametrize(("key", "invalid", "fragment"), [
    ("name", "", "名称不能为空"),
    ("name", "groups", "保留字段同名"),
    ("name", "proxy", "与根服务或保留字段同名"),
    ("name", "taken", "已存在"),
    ("listen_port", "0", "1–65535"),
    ("listen_port", "65536", "1–65535"),
    ("listen_port", "18443", "冲突"),
    ("listen_port", "18445", "冲突"),
])
def test_group_name_and_port_validation_focuses_relevant_field(
        tmp_path, key, invalid, fragment):
    async def check():
        store = make_store(
            tmp_path, source=EMPTY + '[groups.taken]\nlisten_port = 18445\n')
        app = GroupApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.editor
            editor.query_one("#group-name", Input).value = "new"
            editor.query_one("#group-listen_port", Input).value = "18446"
            field = editor.query_one(f"#group-{key}", Input)
            field.value = invalid
            await pilot.pause()
            await assert_failed_submit(
                pilot, editor, field, store, "#group-error", fragment)

    asyncio.run(check())


@pytest.mark.parametrize("anonymous", [False, True], ids=["named", "group"])
@pytest.mark.parametrize(("key", "invalid", "fragment"), [
    ("match_host", "*.example.test", "非空精确域名"),
    ("match_host", "192.0.2.2", "不能使用 IP"),
    ("target_host", "", "非空主机名"),
    ("target_host", "two words", "不含空白"),
    ("target_port", "0", "1–65535"),
    ("target_port", "65536", "1–65535"),
    ("gap_ms", "-1", "非负整数"),
    ("mode", "broken", "auto、tls、http 或 raw"),
    ("desync", "broken", '"none" 或 "oob"'),
    ("fallback_hosts", "two words", "合法主机名"),
    ("fallback_hosts", "192.0.2.20", "不能重复主目标"),
])
def test_route_schema_errors_focus_exact_field_for_named_and_anonymous_services(
        tmp_path, anonymous, key, invalid, fragment):
    async def check():
        store = make_store(tmp_path, source=GROUP if anonymous else SERVICE + RULE)
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.editor
            editor.edit("uu" if anonymous else "proxy",
                        "api.example.test:8443" if anonymous else "first")
            field = editor.query_one(f"#route-{key}")
            field.value = invalid
            await pilot.pause()
            await assert_failed_submit(
                pilot, editor, field, store, "#routes-error", fragment)
            if anonymous:
                assert not editor.query_one("#route-name", Input).has_class("-invalid")

    asyncio.run(check())


def test_unknown_service_fields_focus_the_explicit_recovery_choice(tmp_path):
    async def check():
        store = make_store(tmp_path, source=SINGLE + 'unknown = "keep until confirmed"\n')
        app = ServiceApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen
            choice = editor.query_one("#field-drop-unknown", KeyboardChoice)
            await assert_failed_submit(
                pilot, editor, choice, store, "#form-error", "未知字段")
            assert choice.value == "n"
            await pilot.press("home", "n")
            assert editor.has_class("invalid")
            assert choice.has_class("-invalid")
            await pilot.press("right")
            assert not editor.has_class("invalid")
            assert not choice.has_class("-invalid")
            assert not editor.query_one("#form-error").content
            assert "unknown" in store.data["proxy"]
            await pilot.press("ctrl+s")
            assert "unknown" not in store.data["proxy"]
            assert store.dirty
            assert b"unknown" in store.path.read_bytes()

    asyncio.run(check())


@pytest.mark.parametrize("kind", ["service", "group", "route"])
def test_empty_form_has_no_error_until_submission(tmp_path, kind):
    async def check():
        store = make_store(tmp_path, source=EMPTY)
        app = {"service": lambda: ServiceApp(store, name=None),
               "group": lambda: GroupApp(store),
               "route": lambda: RoutesApp(store)}[kind]()
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen if kind == "service" else app.editor
            if kind == "route":
                await pilot.press("a")
            await pilot.press("tab", "shift+tab")
            assert not editor.has_class("invalid")
            assert not list(editor.query(".-invalid"))
            assert store.text == EMPTY

    asyncio.run(check())


@pytest.mark.parametrize("anonymous", [False, True], ids=["named", "group"])
def test_other_route_errors_do_not_mislabel_current_form(tmp_path, anonymous):
    async def check():
        sibling = (
            '\n[[groups.uu.services]]\nmatch_host = "other.example.test"\n'
            'target_host = "192.0.2.30"\nmode = "broken"\n'
        ) if anonymous else (
            '\n[[proxy.routes]]\nname = "other"\nmatch_host = "other.example.test"\n'
            'target_host = "192.0.2.30"\ntarget_port = 443\nmode = "broken"\n'
        )
        store = make_store(tmp_path, source=(GROUP if anonymous else SERVICE + RULE) + sibling)
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.editor
            editor.edit("uu" if anonymous else "proxy",
                        "api.example.test:8443" if anonymous else "first")
            last = editor.query_one("#route-fallback_hosts", Input)
            await tab_to(pilot, last)
            before = form_values(editor)
            draft = store.text
            await pilot.press("ctrl+s")
            assert editor.has_class("invalid")
            assert "mode" in str(editor.query_one("#routes-error").content)
            assert app.focused is last
            assert not list(editor.query(".-invalid"))
            assert form_values(editor) == before
            assert store.text == draft

    asyncio.run(check())


@pytest.mark.parametrize("anonymous", [False, True], ids=["named", "group"])
def test_duplicate_route_identity_focuses_match_host(tmp_path, anonymous):
    async def check():
        store = make_store(tmp_path, source=GROUP if anonymous else SERVICE + RULE)
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.editor
            editor.edit("uu" if anonymous else "proxy", add=True)
            for key, value in {
                "name": "second", "match_host": "API.Example.Test.",
                "target_host": "192.0.2.21", "target_port": "8443",
            }.items():
                editor.query_one(f"#route-{key}", Input).value = value
            await pilot.pause()
            await assert_failed_submit(
                pilot, editor, editor.query_one("#route-match_host", Input),
                store, "#routes-error", "精确匹配冲突")

    asyncio.run(check())


@pytest.mark.parametrize("name", ["", "first"])
def test_empty_or_duplicate_named_route_focuses_name(tmp_path, name):
    async def check():
        store = make_store(tmp_path, source=SERVICE + RULE)
        app = RoutesApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.editor
            editor.edit("proxy", add=True)
            for key, value in {
                "name": name, "match_host": "other.example.test",
                "target_host": "192.0.2.30", "target_port": "443",
            }.items():
                editor.query_one(f"#route-{key}", Input).value = value
            await pilot.pause()
            await assert_failed_submit(
                pilot, editor, editor.query_one("#route-name", Input),
                store, "#routes-error", "非空名称" if not name else "已存在")

    asyncio.run(check())


@pytest.mark.parametrize("source", [EMPTY, SINGLE + "learn = true\n"])
def test_protocol_constraint_focuses_protocol_instead_of_uneditable_setting(
        tmp_path, source):
    async def check():
        store = make_store(tmp_path, source=source)
        app = ServiceApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen
            field = editor.query_one("#field-protocol", KeyboardChoice)
            field.value = "tcp"
            await assert_failed_submit(
                pilot, editor, field, store, "#form-error", 'protocol = "socks5"')
            await pilot.press("right")
            assert field.value == "socks5"
            assert not editor.has_class("invalid")
            assert not field.has_class("-invalid")

    asyncio.run(check())


def test_multiple_missing_fields_focus_first_in_visual_order(tmp_path):
    async def check():
        store = make_store(tmp_path, source=EMPTY)
        app = ServiceApp(store, name=None)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen
            editor.query_one("#field-name", Input).value = "new"
            editor.query_one("#field-enabled", KeyboardChoice).value = "y"
            await pilot.pause()
            await assert_failed_submit(
                pilot, editor, editor.query_one("#field-listen_port", Input),
                store, "#form-error", "缺少字段")
            assert not editor.query_one("#field-target_host", Input).has_class("-invalid")

    asyncio.run(check())


@pytest.mark.parametrize("kind", ["listener", "legacy", "named", "anonymous"])
@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_builtin_tab_chain_stays_in_form_and_skips_hidden_or_disabled(
        tmp_path, kind, size):
    async def check():
        source = (GROUP if kind in ("listener", "anonymous") else
                  SINGLE + '[groups]\nlegacy = ["proxy"]\n' if kind == "legacy" else
                  SERVICE + RULE)
        store = make_store(tmp_path, source=source)
        app = (GroupApp(store, "uu" if kind == "listener" else "legacy")
               if kind in ("listener", "legacy") else RoutesApp(store))
        async with app.run_test(size=size) as pilot:
            editor = app.editor
            await app.mount(Input(id="outside-form"))
            if kind == "listener":
                editor.query_one("#group-learn").disabled = True
                editor.query_one("#group-listen_port").display = False
                ids = ["group-name", "group-enabled"]
            elif kind == "legacy":
                ids = ["group-name", "group-members"]
            else:
                editor.edit("uu" if kind == "anonymous" else "proxy",
                            "api.example.test:8443" if kind == "anonymous" else "first")
                editor.query_one("#route-mode").disabled = True
                editor.query_one("#route-gap_ms").display = False
                ids = ([] if kind == "anonymous" else ["route-name"]) + [
                    "route-match_host", "route-target_host", "route-target_port",
                    "route-desync", "route-enabled", "route-fallback_hosts",
                ]
            await pilot.pause()
            assert app.focused.id == ids[0]
            for expected in [*ids[1:], ids[0]]:
                await pilot.press("tab")
                assert app.focused.id == expected
            for expected in [*reversed(ids[1:]), ids[0]]:
                await pilot.press("shift+tab")
                assert app.focused.id == expected
            assert not editor.has_class("invalid")
            assert store.text == source

    asyncio.run(check())


def test_unknown_save_error_keeps_focus_and_input_without_guessing_field(tmp_path):
    async def check():
        store = make_store(tmp_path, source=SINGLE)
        app = ServiceApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.screen
            field = editor.query_one("#field-fallback_hosts", Input)
            await tab_to(pilot, field)
            before = form_values(editor)
            draft = store.text
            with patch.object(store, "set_service", side_effect=ValueError(
                    "无法保存：target_port 的旧配置已失效，请重新载入")):
                await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.focused is field
            assert_visible(app, field)
            assert editor.has_class("invalid")
            assert not list(editor.query(".-invalid"))
            assert "请重新载入" in str(editor.query_one("#form-error").content)
            assert form_values(editor) == before
            assert store.text == draft

    asyncio.run(check())
