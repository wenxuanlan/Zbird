"""合成来源、临时工作区、真实任务工具；网关只记录测试调用。"""
from dataclasses import replace

import pytest

from zhuniao import config, execution, message_provenance as mp, qq, task_scene, tasks, work_runs
from zhuniao.tools import call_tool, tool_snapshot


def decision(owner, actor="203", where="private:203"):
    source = execution.InputSource(actor, where)
    return execution.main_input(source, tool_snapshot(), execution.Budget()).for_decision(owner)


def incoming(mid, uid="203", text="核对样本"):
    return mp.issue_qq(dict(where="private:" + uid, uid=uid, text=text, 名字="测试",
                            是群=False, at_me=False, ts_ms=10, message_id=mid))


def call(ctx, name, /, **args):
    return call_tool(name, args, context=ctx)


def start(ctx, **options):
    return call(ctx, "start_task", goal="核对合成样本", next_step="读入样本", **options)


@pytest.fixture
def files(zb_db, monkeypatch):
    root = zb_db / "workspace"
    (root / "files").mkdir(parents=True)
    (root / "files/sample.txt").write_text("样本合计 5", encoding="utf8")
    config.set_config(config.get_config().with_overrides(workspace_dir=str(root)))
    monkeypatch.setitem(qq.ONLINE, "qq号", "801")
    sent = []

    def gateway(action, **kw):
        sent.append((action, kw.get("user_id"), kw.get("name")))
        return dict(ok=True, status="confirmed")

    monkeypatch.setattr(qq, "call_sync", gateway)
    return sent


def test_same_principal_preserves_request_and_can_finish_without_chat(files):
    owner = object()
    original = decision(owner)
    with mp.bind(incoming("q1")):
        tid = start(original, self_continue=False)["payload"]["tid"]
    other = decision(owner, "204", "group:52")
    assert call(other, "checkpoint_task", tid=tid, next_step="核对", blocked_reason="仅供本任务")["ok"]
    local = decision(owner, "timer", "")
    assert tid in call(local, "my_tasks")["text"]
    assert "仅供本任务" in call(local, "task_progress", tid=tid, detail=True)["text"]
    assert "203 / private:203" in call(local, "task_progress", tid=tid)["text"]
    assert call(local, "advance_task", tid=tid, note="核对完毕")["ok"]
    assert call(local, "verify_task", tid=tid, status="verified", evidence="2+3=5")["ok"]
    assert call(other, "finish_task", tid=tid, result="5")["ok"]
    assert task_scene.load(tid)["source_message_id"] == "q1"
    assert tasks.get(tid)["who"] == "203" and not files and not work_runs.list_runs()


def test_addressless_registration_does_not_manufacture_chat_or_delivery(files):
    owner = object()
    local = decision(owner, "timer", "")
    out = start(local)
    assert out["ok"] and not out["payload"].get("queued")
    tid = out["payload"]["tid"]
    assert tasks.get(tid)["where_key"] == "" and not tasks.get(tid)["self_continue"]
    assert call(decision(owner), "advance_task", tid=tid, note="继续本地核对")["ok"]
    with mp.bind(incoming("q2")):
        assert not start(local, delivery_file="sample.txt")["ok"]
        assert not call(decision(owner), "resume_task", tid=tid)["ok"]
    assert not work_runs.list_runs() and not files


@pytest.mark.parametrize("kind", ["other", "child", "unbound", "restart"])
def test_same_address_cannot_claim_list_or_replay(files, monkeypatch, kind):
    owner = object()
    ctx = decision(owner)
    with mp.bind(incoming("request")):
        tid = start(ctx, delivery_file="sample.txt")["payload"]["tid"]
    if kind == "restart":
        monkeypatch.setattr(execution, "_PRINCIPALS", {})
    stranger = {"child": ctx.delegated_child(["start_task", "my_tasks", "task_progress", "advance_task"]), "other": decision(object()),
                "unbound": ctx.for_decision(owner, independent=True), "restart": ctx}[kind]
    assert tid not in call(stranger, "my_tasks")["text"]
    for detail in (False, True):
        assert not call(stranger, "task_progress", tid=tid, detail=detail)["ok"]
    assert not call(stranger, "advance_task", tid=tid, note="冒领")["ok"]
    with mp.bind(incoming("request")):
        replay = start(stranger, delivery_file="sample.txt")
        assert not replay["ok"] and tid not in str(replay)
    with execution.bind(stranger):
        assert not tasks.delegate("冒领", "unrelated", tid=tid, who="203", where_key="private:203")["ok"]
    assert len(work_runs.list_runs()) == 1 and not tasks.steps_of(tid) and not files


def test_existing_run_resumes_without_replacing_its_source(files):
    owner = object()
    with mp.bind(incoming("q3")):
        payload = start(decision(owner))["payload"]
    tid, rid = payload["tid"], payload["run_id"]
    task_scene.control(tid, "pause")
    assert call(decision(owner, "timer", ""), "resume_task", tid=tid)["ok"]
    run, = work_runs.list_runs()
    assert (run["id"], run["owner"], run["source_where"], run["message_id"]) == (rid, "203", "private:203", "q3")
    assert run["status"] == "queued" and not files


def test_redelegate_by_principal_not_requester(files):
    owner = object()
    with execution.bind(decision(owner)):
        tid = tasks.create("合成工作", who="203", where_key="private:203")["tid"]
    with execution.bind(decision(owner, "timer", "")):
        assert tasks.delegate("核对样本", "sample-job", tid=tid, who="timer")["ok"]
    task = tasks.get(tid)
    assert (task["who"], task["where_key"], task["engine"]) == ("203", "private:203", "subagent:sample-job")


def test_running_delegate_only_has_its_own_task(files):
    owner = object()
    origin = decision(owner)
    with mp.bind(incoming("r1")):
        payload = start(origin)["payload"]
    other = start(origin, self_continue=False)["payload"]["tid"]
    tid, rid = payload["tid"], payload["run_id"]
    worker = replace(origin.for_decision(owner, independent=True), id=rid)
    assert not call(worker, "advance_task", tid=tid, note="尚未启动")["ok"]
    work_runs.update(rid, status="running")
    assert call(worker, "advance_task", tid=tid, note="正在核对")["ok"]
    reader = worker.delegated_child(["task_progress"])
    assert call(reader, "task_progress", tid=tid, detail=True)["ok"]
    assert not call(reader, "task_progress", tid=other, detail=True)["ok"]
    assert not call(worker, "advance_task", tid=other, note="越界")["ok"]
    assert not call(replace(worker, where_key="group:51"), "advance_task", tid=tid, note="错源")["ok"]
    assert not tasks.steps_of(other) and not files


def test_child_registration_is_not_inherited_or_upgraded_to_full_chat_worker(files):
    parent = decision(object())
    names = {"start_task", "my_tasks", "advance_task", "resume_task"}
    child, sibling = parent.delegated_child(names), parent.delegated_child(names)
    tid = start(child, self_continue=False)["payload"]["tid"]
    assert call(child.narrow(names), "advance_task", tid=tid, note="仅本次委派")["ok"]
    for other in (sibling, parent, decision(object())):
        assert tid not in call(other, "my_tasks")["text"]
        assert not call(other, "advance_task", tid=tid, note="越界")["ok"]
    with mp.bind(incoming("new")):
        assert not call(child, "resume_task", tid=tid)["ok"]
        assert not start(child)["ok"]
    assert not work_runs.list_runs() and not files


def test_legacy_run_cannot_be_restart_authorized_by_main_identity(files):
    origin = decision(object())
    tid = tasks.create("旧任务", who=origin.actor, where_key=origin.where_key)["tid"]
    run = work_runs.enqueue_chat(tid, origin, "legacy")
    task_scene.control(tid, "pause")
    assert not call(origin, "resume_task", tid=tid)["ok"]
    assert work_runs.get(run["id"])["status"] == "paused"
    with mp.bind(incoming("resume")):
        assert call(origin, "resume_task", tid=tid)["ok"]
    assert work_runs.get(run["id"])["status"] == "queued" and not files


def test_no_new_delivery_worker_from_different_request_or_stale_account(files, monkeypatch):
    owner = object()
    ctx = decision(owner)
    with mp.bind(incoming("registration")):
        tid = start(ctx, self_continue=False, delivery_file="sample.txt")["payload"]["tid"]
    with mp.bind(incoming("unrelated", "204")):
        assert not call(decision(owner, "204", "private:204"), "resume_task", tid=tid)["ok"]
    monkeypatch.setitem(qq.ONLINE, "qq号", "802")
    with mp.bind(incoming("resume")):
        assert not call(ctx, "resume_task", tid=tid)["ok"]
    assert not work_runs.list_runs()
    monkeypatch.setitem(qq.ONLINE, "qq号", "801")
    with mp.bind(incoming("resume")):
        assert call(ctx, "resume_task", tid=tid)["ok"]
    assert work_runs.by_tid(tid)["message_id"] == "registration" and not files


def test_cross_input_verification_neither_redirects_nor_spends_delivery(files):
    owner = object()
    original = decision(owner)
    with mp.bind(incoming("file")):
        data = start(original, delivery_file="sample.txt", delivery_contains="合计 5")["payload"]
    tid, rid = data["tid"], data["run_id"]
    later = decision(owner, "204", "private:204")
    assert call(later, "verify_task", tid=tid, status="verified", evidence="见样本")["ok"]
    assert not call(later, "finish_task", tid=tid, result="完成")["ok"]
    assert not call(later, "send_file", where="private:204", name="sample.txt")["ok"]
    with mp.bind(incoming("changed", "204")):
        assert not call(later, "revise_delivery", tid=tid, goal="改交付", delivery_file="new.txt")["ok"]
    assert not files
    work_runs.update(rid, status="running")
    worker = replace(original.for_decision(owner, independent=True), id=rid)
    assert call(worker, "task_progress", tid=tid, detail=True)["ok"]
    assert not call(worker, "send_file", where="private:204", name="sample.txt")["ok"]
    assert call(worker, "send_file", name="sample.txt")["emitted"]
    assert call(later, "finish_task", tid=tid, result="已核对提交")["ok"]
    assert files == [("upload_private_file", 203, "sample.txt")]


def test_direct_send_cannot_bypass_another_inputs_open_contract(files):
    owner = object()
    with mp.bind(incoming("file")):
        assert start(decision(owner), delivery_file="sample.txt")["ok"]
    later = decision(owner, "204", "private:204")
    assert not call(later, "send_file", where="private:204", name="sample.txt")["ok"]
    assert not files


def test_bound_run_and_supplement_require_original_account_and_message(files, monkeypatch):
    owner = object()
    origin = decision(owner)
    with mp.bind(incoming("file")):
        data = start(origin, delivery_file="sample.txt")["payload"]
    tid, rid = data["tid"], data["run_id"]
    task_scene.wait(tid, "message", "请补标题")
    with mp.bind(incoming("another", "204")):
        assert not call(decision(owner, "204", "private:204"), "resume_task", tid=tid)["ok"]
    monkeypatch.setitem(qq.ONLINE, "qq号", "802")
    with mp.bind(incoming("supplement")):
        assert not call(origin, "resume_task", tid=tid)["ok"]
    assert work_runs.get(rid)["status"] == "waiting"
    monkeypatch.setitem(qq.ONLINE, "qq号", "801")
    with mp.bind(incoming("supplement", text="样本汇总")):
        assert call(origin, "resume_task", tid=tid)["ok"]
    assert task_scene.load(tid)["wait"]["reason"] == "样本汇总"
    work_runs.update(rid, status="running")
    worker = replace(origin.for_decision(owner, independent=True), id=rid)
    assert call(worker, "verify_task", tid=tid, status="verified", evidence="见样本")["ok"]
    monkeypatch.setitem(qq.ONLINE, "qq号", "802")
    assert not call(worker, "send_file", name="sample.txt")["ok"]
    assert not files
