"""Offline registered-tool contract audit. Print Markdown; never call a tool or a model."""
from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
import re
import runpy
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "app/zhuniao2"
BUNDLED = {
    "gemini-compat", "org.zhuniao.context-detail", "org.zhuniao.daily",
    "org.zhuniao.image-generation", "org.zhuniao.initial-setup", "org.zhuniao.reply-polish",
    "org.zhuniao.subagent", "org.zhuniao.voice",
}
RESERVED = {"_", "_raw", "context", "execution_context", "approval", "approved",
            "allowed_tools", "actor", "where_key"}


def check_spec(spec, tools):
    tools.validate_spec(spec)
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", spec.name)
    assert spec.description.strip() and not inspect.iscoroutinefunction(spec.handler)
    signature = inspect.signature(spec.handler)
    params = {p.name: p for p in spec.params}
    assert not RESERVED.intersection(params)
    schema = json.loads(json.dumps(spec.schema(), allow_nan=False))["function"]
    assert schema["name"] == spec.name
    wire = schema["parameters"]
    assert wire["properties"].keys() == params.keys()
    assert wire.get("required", []) == [p.name for p in spec.params if p.required]
    for p in spec.params:
        assert p.type in tools.TYPES, p.name
        assert not p.allow_empty or (p.required and p.type == "string" and p.default is None)
        if p.enum:
            assert list(p.enum) == wire["properties"][p.name]["enum"]
    # Mirror dispatcher injection for minimum and full argument sets. Never run handlers.
    variadic = any(p.kind == p.VAR_KEYWORD for p in signature.parameters.values())
    for full in (False, True):
        args = {k: p.default for k, p in params.items() if full or p.required or p.default is not None}
        accepted = tools._filter_kwargs(spec.handler, args, signature=signature)
        assert args.keys() == accepted.keys(), args.keys() - accepted.keys()
        for field in ("where_key", "who"):
            if field not in params and (variadic or field in signature.parameters):
                accepted[field] = "fixture"
        signature.bind(**accepted)
    return variadic


def audit():
    from zhuniao import chat_windows, db, execution, plugins, tool_catalog, tools
    db.init_schema()
    base = tools.tool_snapshot()
    manifests = sorted((ROOT / "plugins").glob("*/plugin.json"))
    assert {p.parent.name for p in manifests} == BUNDLED, "review bundled plugins"
    for path in manifests:
        m = plugins.Manifest.load(path.parent)
        assert m and m.id == path.parent.name and m.entry == "main.py"
        for file in (path, path.parent / m.entry):
            assert file.resolve() == file and file.is_file(), file.name
        handle = plugins._load_one(m)
        assert not handle.error, m.id
    snapshot = tools.tool_snapshot()
    dynamic = {"chat_inbox", tool_catalog.LOAD}
    assert not dynamic.intersection(snapshot)
    # Model guidance recommends LoRA. Existing local jobs can still omit styles.
    image_args = snapshot["generate_image"].schema()["function"]["parameters"]
    assert "loras" not in image_args["required"] and image_args["properties"]["loras"]["type"] == "array"
    variadic = {}
    for name, spec in snapshot.items():
        try:
            variadic[name] = check_spec(spec, tools)
        except Exception as exc:
            raise AssertionError(f"{name}: {exc}") from exc
    assert set(tools.names()) == set(snapshot)
    assert tools.count() == len(snapshot)
    assert {n for names in tools.by_scope().values() for n in names} == set(snapshot)
    ctx = execution.service_context("fixture", "group:7")
    schemas = tools.openai_tool_specs(context=ctx, include_danger=True)
    visible = {n for n, spec in snapshot.items() if ctx.permits(spec)}
    assert {s["function"]["name"] for s in schemas} == visible
    display = tools.model_view({n: snapshot[n] for n in visible})
    aliases = visible - display.keys()
    schemas = [s for s in schemas if s["function"]["name"] in display]
    assert "recent_chat" in visible
    schemas.append(chat_windows.schema())
    menu = tool_catalog.menu(schemas, set())
    core = {s["function"]["name"] for s in menu.schemas}
    groups = tool_catalog.parse_directory(menu.prefix[1]["content"])
    short = {name: hint for items in groups.values() for name, hint in items.items()}
    assert sum(map(len, groups.values())) == len(short)
    assert all(tool_catalog.catalog_group(n) == g for g, items in groups.items() for n in items)
    assert len(core) == len(menu.schemas) and tool_catalog.LOAD in core
    assert not core.intersection(short) and set(short) == menu.deferred
    assert core | set(short) == set(display) | dynamic
    opened = set()
    assert menu.expand(sorted(short), opened, ctx)[0] and opened == set(short)
    full = tool_catalog.menu(schemas, opened)
    assert not full.deferred and full.prefix == menu.prefix
    expanded = {s["function"]["name"]: s for s in full.schemas}
    assert len(expanded) == len(schemas) + 1
    assert all(expanded[s["function"]["name"]] == s for s in schemas)
    db.meta_set("person_migration_done_v1", "1")
    retired = snapshot.keys() - tools.tool_snapshot().keys()
    assert retired == {"note_person", "read_impressions", "forget_promise", "impression_study_add"}
    print("# 竹鸟 2.6 工具逐项清单\n")
    print(f"合成新库：内置 {len(base)}，插件 {len(snapshot)-len(base)}，主过程入口 2；"
          f"人物旧账停用后减少 {len(retired)}。本次配置直接展示 {len(core)}（含两个入口），"
          f"折叠 {len(short)}，策略未展示 {len(snapshot)-len(visible)}。折叠目录分为 {len(groups)} 个用途组。"
          f"另有 {len(aliases)} 个旧名仅作兼容，不重复展示。\n")
    print("逐项校验签名及声明、模拟最少/完整传参绑定，并校验目录展开前后的定义一致性。"
          "星号表示处理器接收可变关键字，绑定不能证明其内部消费了全部字段。"
          "风险列沿用 danger 元数据，不代表其他工具没有副作用。非真实外部调用验收。\n")
    print("|工具|实现模块/插件|展示|声明必填字段|风险标记|用途组|")
    print("|---|---|---|---|---|---|")
    for name, spec in sorted(snapshot.items()):
        module = inspect.getmodule(spec.handler)
        provider = module.__name__.split(".")[-1] if name in base else spec.source
        mode = "常驻" if name in core else "折叠" if name in short else "策略未展示"
        if name in aliases:
            mode = "兼容旧名"
        if name in retired:
            mode += "·旧账停用后移除"
        required = ", ".join(p.name for p in spec.params if p.required) or "—"
        print(f"|{name}|{provider}{'＊' if variadic[name] else ''}|{mode}|{required}|{'是' if spec.danger else '—'}|{tool_catalog.catalog_group(name)}|")
    print(f"|chat_inbox|chat_windows + brain|随原生 recent_chat 与收件箱|action|—|{tool_catalog.catalog_group('chat_inbox')}|")
    print(f"|load_tools|tool_catalog + brain|折叠目录时|names|—|{tool_catalog.catalog_group('load_tools')}|")


def main():
    if not (sys.flags.isolated and sys.dont_write_bytecode and __debug__):
        raise SystemExit("Use python -I -B -X utf8 scripts/audit-tools.py")
    runner = Path(__file__).with_name("check-development.py")
    isolate = runpy.run_path(str(runner if runner.exists() else runner.with_name("check-task-delivery.py")))["isolate"]
    with tempfile.TemporaryDirectory(prefix="zb-tool-audit-") as tmp:
        isolate(Path(tmp).resolve())
        sys.path.insert(0, str(PACKAGE))
        try:
            audit()
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()
