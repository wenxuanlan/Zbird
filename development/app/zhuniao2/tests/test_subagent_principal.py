"""分身归属：临时库、真实后台线程、合成工具和替身推理，不启动宿主。"""
import importlib.util
import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from zhuniao import db, execution, subagent_runtime, tasks


PREFIX = "subagent_conversation:"


def _load():
    path = Path(__file__).resolve().parents[3] / "plugins/org.zhuniao.subagent/main.py"
    spec = importlib.util.spec_from_file_location("subagent_principal", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _call(parent, method, *args, **kwargs):
    with execution.bind(parent):
        return method(*args, **kwargs)


@pytest.fixture
def rig(zb_db, monkeypatch):
    subagent_runtime.reset()
    loop = SimpleNamespace(call_soon_threadsafe=lambda wake: wake())
    host = subagent_runtime.bind_host(loop, lambda: None)
    threads, calls = [], []
    start = threading.Thread.start

    def track(thread):
        if thread.name.startswith("zb-subagent-"):
            threads.append(thread)
        return start(thread)

    def wait():
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()

    def think(text, **kw):
        calls.append((text, kw["context"]))
        return SimpleNamespace(text="答：" + text, rounds=1)

    monkeypatch.setattr(threading.Thread, "start", track)
    plugin = _load().create(None, think=think)
    grants = {tool["名字"]: SimpleNamespace(name=tool["名字"]) for tool in plugin.get_tools()}
    grants["probe"] = SimpleNamespace(name="probe")
    origin = execution.ExecutionContext("source-a", "group:a", grants)
    main = replace(origin, main_owner=object(), main_decision=True, approval_source="open:tool-policy")
    other = replace(main, actor="source-b", where_key="private:b", id="next-input")
    try:
        yield SimpleNamespace(plugin=plugin, origin=origin, main=main, other=other,
                              wait=wait, calls=calls, notice=lambda: subagent_runtime.take_notice(host))
    finally:
        wait()
        subagent_runtime.reset()


def _spawn(rig, parent):
    result = _call(parent, rig.plugin.spawn_subagent, "原任务", tools=["probe"])
    assert result["ok"], result
    rig.wait()
    return result["payload"]["jid"]


def _denied(plugin, parent, jid):
    missing = _call(parent, plugin.read_subagent, "sa" + "0" * 32)
    assert not missing["ok"] and missing["payload"] is None
    assert _call(parent, plugin.read_subagent, jid) == missing
    assert _call(parent, plugin.message_subagent, jid, "越界") == missing
    assert _call(parent, plugin.stop_subagent, jid) == missing


def test_idle_followup_keeps_original_task_and_uses_current_grants(rig):
    p = rig.plugin
    jid = _spawn(rig, rig.main)
    first = rig.notice()
    read = _call(rig.other, p.read_subagent, jid)
    assert read["ok"] and read["payload"]["结论"] == "答：原任务"
    revoked = replace(rig.other, permission_check=lambda n: n != "probe")
    assert _call(revoked, p.message_subagent, jid, "不可执行")["error_code"] == "execution_capability_denied"
    local = replace(rig.other, actor="local", where_key="", budget=execution.Budget())
    assert _call(local, p.message_subagent, jid, "再问")["ok"]
    rig.wait()
    assert [text for text, _ in rig.calls] == ["原任务", "再问"]
    child = rig.calls[-1][1]
    assert child.budget is local.budget and set(child.grants) == {"probe"}
    assert child.main_owner is None and child.parent_id == local.id
    meta = json.loads(db.meta_get(PREFIX + jid))
    assert (meta["owner"], meta["where"], meta["task"], meta["round"]) == ("source-a", "group:a", "原任务", 2)
    assert "main_owner" not in meta and "main_decision" not in meta
    task = tasks.get(meta["tid"])
    assert (task["who"], task["where_key"], task["goal"]) == ("source-a", "group:a", "原任务")
    assert db.scalar("SELECT COUNT(*) FROM jobs") == 1
    second = rig.notice()
    assert first["parent"] is rig.main and second["parent"] is local
    assert (second["jid"], second["owner"], second["where"], second["task"]) == (jid, "source-a", "group:a", "原任务")
    assert second["version"] > first["version"] and rig.notice() is None


def test_identical_source_is_not_authority_for_other_main_or_sibling(rig):
    p = rig.plugin
    jid = _spawn(rig, rig.main)
    child = rig.main.delegated_child(rig.main.grants)
    sibling = rig.main.delegated_child(rig.main.grants)
    for outsider in (replace(rig.main, main_owner=object()), rig.origin, child):
        _denied(p, outsider, jid)
    nested = _spawn(rig, child)
    assert _call(child.narrow(child.grants), p.read_subagent, nested)["ok"]
    for outsider in (rig.main, sibling, rig.origin):
        _denied(p, outsider, nested)
    assert len(rig.calls) == 2


def test_explicit_redelegation_cannot_take_over_another_mains_task(rig):
    p = rig.plugin
    jid = _spawn(rig, rig.main)
    tid = _call(rig.main, p.read_subagent, jid)["payload"]["tid"]
    assert not _call(replace(rig.main, main_owner=object()), p.spawn_subagent, "接管", tid=tid)["ok"]
    assert tasks.get(tid)["engine"] == "subagent:" + jid
    again = _call(rig.other, p.spawn_subagent, "明确再委派", tid=tid)
    assert again["ok"] and again["payload"]["tid"] == tid
    rig.wait()
    assert tasks.get(tid)["where_key"] == "group:a"


def test_rebinding_host_does_not_activate_previous_hosts_notice(rig):
    _spawn(rig, rig.main)
    loop = SimpleNamespace(call_soon_threadsafe=lambda wake: wake())
    replacement = subagent_runtime.bind_host(loop, lambda: None)
    notice = subagent_runtime.take_notice(replacement)
    assert notice is None or not notice["active"]()


def test_binding_visible_at_first_archive_publication_and_reload(rig, monkeypatch):
    module = _load()
    rig.plugin = module.create(None, think=lambda *a, **kw: SimpleNamespace(text="完成"))
    save = module._meta_save
    observed = []

    def publish(jid, meta, old_raw, writer=None):
        raw = save(jid, meta, old_raw, writer)
        if not old_raw:
            observed.append(_call(rig.other, rig.plugin.read_subagent, jid))
        return raw

    monkeypatch.setattr(module, "_meta_save", publish)
    jid = _spawn(rig, rig.main)
    assert observed[0]["ok"] and observed[0]["payload"]["status"] == "queued"
    assert _call(rig.other, _load().create(None).read_subagent, jid)["ok"]
    # 模拟进程仅恢复持久层；不能凭相同地址降级认领。
    monkeypatch.setattr(subagent_runtime, "_subagent_bindings", {})
    restarted = _load().create(None, think=lambda *a, **kw: pytest.fail("不得自动重跑"))
    _denied(restarted, rig.origin, jid)
    _denied(restarted, replace(rig.main, main_owner=object()), jid)


def test_stop_without_worker_does_not_certify_interrupted_execution(rig):
    jid = _spawn(rig, rig.main)
    meta = json.loads(db.meta_get(PREFIX + jid))
    db.meta_set(PREFIX + jid, json.dumps(dict(meta, status="running")))
    result = _call(rig.other, rig.plugin.stop_subagent, jid)
    assert not result["ok"] and result["payload"]["status"] == "unknown"
    assert _call(rig.main, rig.plugin.read_subagent, jid)["payload"]["status"] == "unknown"
    assert db.scalar("SELECT status FROM jobs WHERE jid=?", (jid,)) == "unknown"


def test_tail_followup_from_another_input_runs_once(rig, monkeypatch):
    p = rig.plugin
    start = threading.Thread.start

    def on_start(thread):
        if thread.name.startswith("zb-subagent-"):
            jid = db.scalar("SELECT jid FROM jobs")
            _denied(p, replace(rig.main, main_owner=object()), jid)
            assert _call(rig.other, p.message_subagent, jid, "队尾")["ok"]
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", on_start)
    jid = _spawn(rig, rig.main)
    assert [text for text, _ in rig.calls] == ["原任务", "队尾"]
    assert _call(rig.main, p.read_subagent, jid)["payload"]["结论"] == "答：队尾"
    assert rig.notice()["parent"] is rig.main
    assert rig.notice()["parent"] is rig.other
    assert rig.notice() is None


def test_cross_source_stop_in_idle_restart_window(rig, monkeypatch):
    p = rig.plugin
    jid = _spawn(rig, rig.main)
    start = threading.Thread.start

    def on_start(thread):
        if thread.name.startswith("zb-subagent-"):
            view = _call(rig.other, p.read_subagent, jid)
            assert view["ok"] and view["payload"]["status"] == "queued"
            assert _call(rig.other, p.stop_subagent, jid)["payload"]["status"] == "stopping"
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", on_start)
    assert _call(rig.main, p.message_subagent, jid, "不要执行")["ok"]
    rig.wait()
    assert _call(rig.other, p.read_subagent, jid)["payload"]["status"] == "stopped"
    assert len(rig.calls) == 1
    rig.main.budget.check()


def test_stale_worker_cannot_send_another_runs_task_or_consume_its_notice(rig):
    def replaced(text, **kw):
        jid = db.scalar("SELECT jid FROM jobs")
        meta = json.loads(db.meta_get(PREFIX + jid))
        meta.update(owner="elsewhere", task="其他任务", run_token="other-run", version=42)
        db.meta_set(PREFIX + jid, json.dumps(meta))
        return SimpleNamespace(text="旧结果")

    rig.plugin = _load().create(None, think=replaced)
    jid = _spawn(rig, rig.main)
    assert rig.notice() is None
    assert subagent_runtime.notify(dict(jid=jid, version=42))
    assert db.scalar("SELECT status FROM jobs WHERE jid=?", (jid,)) == tasks.OPEN
    _denied(rig.plugin, rig.main, jid)


def test_legacy_exact_scope_only_and_no_implicit_tool_expansion(rig):
    jid = "sa" + "a" * 32
    old = dict(jid=jid, owner="source-a", where="group:a", tid="old", task="旧任务",
               status="干完了", conversation=[dict(role="user", content="旧问")], result="旧答")
    db.meta_set(PREFIX + jid, json.dumps(old))
    p = rig.plugin
    _denied(p, rig.other, jid)
    _denied(p, rig.main.delegated_child(rig.main.grants), jid)
    assert _call(rig.origin, p.read_subagent, jid)["payload"]["结论"] == "旧答"
    assert not _call(rig.origin, p.message_subagent, jid, "无名单")["ok"]
    assert not rig.calls
    db.meta_set(PREFIX + jid, json.dumps(dict(old, tools=["probe"])))
    assert _call(rig.origin, p.message_subagent, jid, "有名单")["ok"]
    rig.wait()
    assert len(rig.calls) == 1 and set(rig.calls[0][1].grants) == {"probe"}
    _denied(p, rig.other, jid)
