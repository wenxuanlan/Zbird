"""手机动作兼容入口：走真实注册与分派，设备、计时及审计全部离线。"""

import base64
import shlex
from dataclasses import replace
from types import SimpleNamespace

import pytest

from zhuniao import execution, tools, work_runs
from zhuniao.tools import system


IME = "com.android.adbkeyboard/.AdbIME"
ORIGINAL = "example.input/.Keyboard"


@pytest.fixture
def device(zb_root, monkeypatch):
    fake = SimpleNamespace(commands=[], events=[], ime=IME, fail=None, enabled=True)

    def run(args, timeout=30):
        fake.commands.append(args)
        if args == ["devices", "-l"]:
            return 0, "fixture device"
        if args == ["shell", "ime", "list", "-s"]:
            return 0, fake.ime
        if args[:3] == ["shell", "settings", "get"]:
            return 0, ORIGINAL + "\r\n"
        if args == ["shell", "pm", "list", "packages", "-e"]:
            return 0, "package:example.notes\n"
        if args[1] == fake.fail:
            return 1, "TimeoutExpired: fixture"
        if args[1] in ("input", "monkey", "am", "settings"):
            return 0, ""
        pytest.fail(f"未预期的设备命令：{args}")

    monkeypatch.setattr(system, "get_config", lambda: {"phone_enabled": fake.enabled})
    monkeypatch.setattr(system, "_adb_run", run)
    monkeypatch.setattr(system, "_adb_bytes", lambda *a, **kw: pytest.fail("不应读取设备"))
    monkeypatch.setattr(system, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(work_runs, "get", lambda _: None)
    monkeypatch.setattr(tools, "_event", lambda kind, **kw: fake.events.append((kind, kw["tool"])))
    monkeypatch.setattr(tools, "log_call", lambda *a, **kw: None)
    return fake


def invoke(name="phone_control", *, ctx=None, **args):
    if ctx is None:
        grants = {k: v for k, v in tools.TOOLS.items() if k.startswith("phone_")}
        ctx = execution.ExecutionContext("fixture", "", grants)
    return tools.call_tool(name, args, context=ctx)


def test_legacy_text_submits_chinese_once_and_restores_ime(device):
    content = "中文 mixed 文本"
    result = invoke(action="text", text=content)
    assert result["ok"] and "未确认" in result["text"]
    assert device.commands == [
        ["devices", "-l"],
        ["shell", "ime", "list", "-s"],
        ["shell", "settings", "get", "secure", "default_input_method"],
        ["shell", "settings", "put", "secure", "default_input_method", IME],
        ["shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg",
         base64.b64encode(content.encode()).decode()],
        ["shell", "settings", "put", "secure", "default_input_method", ORIGINAL],
    ]
    assert device.events == [("tool_start", "phone_control"), ("tool_result", "phone_control")]


def test_chinese_without_ime_never_falls_back_to_ascii(device):
    device.ime = ORIGINAL
    result = invoke(action="text", text="合成内容")
    assert not result["ok"] and "ADBKeyboard" in result["text"]
    assert device.commands == [["devices", "-l"], ["shell", "ime", "list", "-s"]]


def test_ascii_is_one_literal_input_not_an_extra_shell_action(device):
    assert invoke(action="text", text="one & two's")["ok"]
    commands = [c for c in device.commands if c[:2] == ["shell", "input"]]
    assert len(commands) == 1
    assert shlex.split(" ".join(commands[0][1:])) == ["input", "text", "one%s&%stwo's"]


@pytest.mark.parametrize("args", [
    {"action": "tap"}, {"action": "tap", "x": 0}, {"action": "tap", "y": 0},
    {"action": "tap", "x": False, "y": 10},
    {"action": "swipe", "x": 0, "y": 8, "x2": 0},
    {"action": "swipe", "y": 8, "x2": 0, "y2": 0},
    {"action": "text"}, {"action": "key"}, {"action": "key", "text": " "},
    {"action": "key", "text": "4 66"}, {"action": "open"}, {"action": "open", "text": " "},
    {"action": "open", "text": "example.notes extra"},
    {"action": "phone_text", "text": "不转发任意名字"},
])
def test_incomplete_or_invalid_action_never_touches_device(device, args):
    assert not invoke(**args)["ok"]
    assert device.commands == []


@pytest.mark.parametrize("args, command", [
    ({"action": "tap", "x": 0, "y": "0"}, ["input", "tap", "0", "0"]),
    ({"action": "tap", "x": 12.0, "y": 0}, ["input", "tap", "12", "0"]),
    ({"action": "swipe", "x": 0, "y": 9, "x2": "4", "y2": 0},
     ["input", "swipe", "0", "9", "4", "0", "300"]),
    ({"action": "key", "text": " ENTER "}, ["input", "keyevent", "66"]),
    ({"action": "key", "text": "82"}, ["input", "keyevent", "82"]),
    ({"action": "key", "text": 66}, ["input", "keyevent", "66"]),
    ({"action": "key", "text": "KEYCODE_MENU"}, ["input", "keyevent", "KEYCODE_MENU"]),
    ({"action": "home"}, ["input", "keyevent", "3"]),
    ({"action": "back"}, ["input", "keyevent", "4"]),
    ({"action": "open", "text": "Notes"},
     ["monkey", "-p", "example.notes", "-c", "android.intent.category.LAUNCHER", "1"]),
])
def test_legacy_actions_preserve_valid_input_and_check_device_once(device, args, command):
    assert invoke(**args)["ok"]
    assert device.commands.count(["devices", "-l"]) == 1
    assert [c for c in device.commands if c[1] in ("input", "monkey")] == [["shell", *command]]


def test_standalone_tools_keep_duration_and_restricted_key_set(device):
    assert not invoke("phone_key", key="82")["ok"]
    assert invoke("phone_swipe", ms=740)["ok"]
    assert device.commands[-1] == ["shell", "input", "swipe", "540", "1600", "540", "600", "740"]
    assert tools.TOOLS["phone_control"].danger


@pytest.mark.parametrize("args", [
    {"action": "text", "text": "abc"}, {"action": "open", "text": "example.notes"},
    {"action": "key", "text": "82"}, {"action": "back"}, {"action": "home"},
    {"action": "swipe", "x": 0, "y": 1, "x2": 2, "y2": 3},
])
def test_delegating_only_control_does_not_grant_other_actions(device, args):
    ctx = execution.ExecutionContext("fixture", "", tools.TOOLS).child(["phone_control"])
    assert not invoke(ctx=ctx, **args)["ok"]
    assert device.commands == []
    assert invoke(ctx=ctx, action="tap", x=0, y=10)["ok"]


def test_compatibility_entry_does_not_supply_its_own_authority(device):
    assert not system.phone_control("text", text="示例")["ok"]
    ctx = execution.ExecutionContext("fixture", "", tools.TOOLS).child(["phone_key"])
    with execution.bind(ctx):
        assert not system.phone_control("key", text="82")["ok"]
    assert device.commands == []


@pytest.mark.parametrize("change", ["revoked", "stale", "replacement"])
def test_target_needs_live_builtin_authorization(device, monkeypatch, change):
    ctx = execution.ExecutionContext("fixture", "group:7", tools.TOOLS)
    if change == "revoked":
        ctx = replace(ctx, permission_check=lambda name: name != "phone_text")
    else:
        other = replace(tools.TOOLS["phone_text"], handler=lambda **kw: pytest.fail("同名替代"))
        monkeypatch.setitem(tools.TOOLS, "phone_text", other)
        if change == "replacement":
            ctx = replace(ctx, grants=tools.TOOLS)
    assert not invoke(ctx=ctx, action="text", text="fixture")["ok"]
    assert device.commands == []


def test_disabled_device_blocks_actions_before_adb(device):
    device.enabled = False
    assert not invoke(action="tap", x=0, y=0)["ok"]
    assert not invoke("phone_key", key="home")["ok"]
    assert device.commands == []


@pytest.mark.parametrize("args, command", [
    ({"action": "text", "text": "中文"}, "am"),
    ({"action": "text", "text": "abc"}, "input"),
    ({"action": "tap", "x": 1, "y": 2}, "input"),
    ({"action": "key", "text": "enter"}, "input"),
    ({"action": "swipe", "x": 1, "y": 2, "x2": 3, "y2": 4}, "input"),
    ({"action": "open", "text": "example.notes"}, "monkey"),
])
def test_timeout_is_unknown_not_an_invitation_to_repeat(device, args, command):
    device.fail = command
    result = invoke(**args)
    assert not result["ok"] and result.get("status") == "unknown"
    assert "勿自动重试" in result["text"]
    assert len([c for c in device.commands if c[1] in ("input", "monkey", "am")]) == 1
    if command == "am":
        assert device.commands[-1] == ["shell", "settings", "put", "secure", "default_input_method", ORIGINAL]
