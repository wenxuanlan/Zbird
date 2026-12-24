"""Synthetic private tasks. No external model, network, or live files."""
from dataclasses import replace
from pathlib import Path

import pytest

from zhuniao import config, db, execution, message_provenance as mp, qq, task_scene, tasks, work_runs
from zhuniao.tools import call_tool, tool_snapshot

WHERE = "private:203"
GOAL = "制作附件 report.md 并发送到本私聊"


@pytest.fixture
def case(zb_db, monkeypatch):
    root = zb_db / "workspace"
    (root / "files").mkdir(parents=True)
    config.set_config(config.get_config().with_overrides(workspace_dir=str(root)))
    ctx = execution.ExecutionContext("203", WHERE, tool_snapshot(), execution.ContinuousBudget(seconds=None))
    sent = []
    def gateway(action, **kw):
        sent.append((action, kw["user_id"], kw["name"], Path(kw["file"]).read_bytes()))
        return dict(ok=True, status="confirmed")
    monkeypatch.setattr(qq, "call_sync", gateway)
    return ctx, root / "files" / "report.md", sent


def cred(mid="m1"):
    return mp.Credential((WHERE, "203", "请汇总 2 和 3，发回 report.md", "甲", False, False, 1, mid))


def start(ctx, mid="m1", **kw):
    with mp.bind(cred(mid)):
        return call_tool("start_task", dict(goal=GOAL, next_step="汇总", **kw), context=ctx)


def contract(ctx, mid="m1"):
    out = start(ctx, mid, delivery_file="report.md", delivery_contains="合计：5")
    assert out["ok"], out
    tid = out["payload"]["tid"]
    run = work_runs.by_tid(tid)
    work_runs.update(run["id"], status="running")
    return tid, replace(ctx, id=run["id"])


def verify(ctx, tid):
    return call_tool("verify_task", dict(tid=tid, status="verified", evidence="已写好并发送"), context=ctx)


def finish(ctx, tid):
    return call_tool("finish_task", dict(tid=tid, result="已交付"), context=ctx)


def send(ctx, name="report.md"):
    return call_tool("send_file", {"name": name}, context=ctx)


def test_claim_without_file_never_closes_task(case):
    ctx, path, sent = case
    tid, worker = contract(ctx)
    assert not finish(worker, tid)["ok"]
    verification = verify(worker, tid)
    assert not finish(worker, tid)["ok"], "模型自述不能代替报告和网关回执"
    assert not verification["ok"]
    assert not tasks.finish(tid, "手动完成")["ok"]
    assert tasks.get(tid)["status"] == tasks.OPEN and not path.exists() and not sent


def test_only_exact_verified_content_to_original_target(case):
    ctx, path, sent = case
    tid, worker = contract(ctx)
    path.write_text("合计：4", encoding="utf8")
    assert not verify(worker, tid)["ok"]
    path.write_text("合计：5", encoding="utf8")
    assert verify(worker, tid)["ok"]
    assert not finish(worker, tid)["ok"]
    assert not send(replace(worker, where_key="group:51"))["ok"]
    assert not send(worker, "wrong.md")["ok"]
    path.write_text("合计：5（修改）", encoding="utf8")
    assert not send(worker)["ok"] and not sent
    assert verify(worker, tid)["ok"]
    assert send(worker)["ok"]
    assert not send(worker)["emitted"]
    assert sent == [("upload_private_file", 203, "report.md", path.read_bytes())]
    assert finish(worker, tid)["ok"]
    tid2, other = contract(ctx, "m2")
    assert verify(other, tid2)["ok"]
    assert not finish(other, tid2)["ok"]


def test_local_only_preserves_existing_semantics(case):
    ctx, _, sent = case
    with mp.bind(cred()):
        out = call_tool("start_task", dict(goal="只在本地整理资料", next_step="整理"), context=ctx)
    tid = out["payload"]["tid"]
    assert verify(ctx, tid)["ok"] and finish(ctx, tid)["ok"] and not sent


def ready(case):
    ctx, path, sent = case
    tid, worker = contract(ctx)
    path.write_text("合计：5", encoding="utf8")
    assert verify(worker, tid)["ok"]
    return tid, worker


def review(tid, action, decision):
    from zhuniao.service import zb
    return zb.task_scene_action(tid, "delivery-review",
                                dict(action_id=action, decision=decision, note="人工核查测试记录"))


@pytest.mark.parametrize("decision", ["sent", "not_sent"])
def test_ambiguous_upload_requires_independent_review_and_permission(case, monkeypatch, decision):
    from fastapi import HTTPException
    tid, worker = ready(case)
    gateway = qq.call_sync
    sent = case[2]
    def timeout(*a, **kw):
        gateway(*a, **kw)
        raise TimeoutError()
    monkeypatch.setattr(qq, "call_sync", timeout)
    assert send(worker)["status"] == "unknown"
    assert work_runs.get(worker.id)["status"] == "unknown"
    action = task_scene.load(tid)["delivery"]["receipt"]["action_id"]
    work_runs.recover()
    assert not send(worker)["ok"] and not finish(worker, tid)["ok"]
    with pytest.raises(ValueError):
        task_scene.control(tid, "resume", confirm_unknown=True, note="继续")
    with pytest.raises(HTTPException):
        review(tid, "stale", "sent")
    with pytest.raises(HTTPException):
        review(tid, action, "allow_retry")
    assert review(tid, action, "unknown")["status"] == "unknown"
    assert review(tid, action, decision)["ok"]
    if decision == "not_sent":
        with pytest.raises(ValueError):
            task_scene.control(tid, "resume")
        assert review(tid, action, "allow_retry")["status"] == "pending"
    assert len(sent) == 1 and work_runs.get(worker.id)["status"] == "paused"
    task_scene.control(tid, "resume")
    work_runs.update(worker.id, status="running")
    assert not finish(worker, tid)["ok"]
    monkeypatch.setattr(qq, "call_sync", gateway)
    assert verify(worker, tid)["ok"]
    assert send(worker)["emitted"] == (decision == "not_sent")
    assert finish(worker, tid)["ok"]
    assert len(sent) == (2 if decision == "not_sent" else 1)
    d = task_scene.load(tid)["delivery"]
    assert d["status"] == ("confirmed" if decision == "not_sent" else "manual_sent")
    if decision == "not_sent":
        assert d["receipt"]["action_id"] != action == d["previous_attempt"]["action_id"]


def test_receipt_survives_local_ledger_failure_and_restart(case, monkeypatch):
    from zhuniao import advisor
    tid, worker = ready(case)
    def fail(*a, **kw):
        raise OSError("offline ledger")
    monkeypatch.setattr(advisor, "record_outgoing", fail)
    result = send(worker)
    assert result["emitted"] and "记账异常" in result["text"]
    assert work_runs.recover() == 1
    assert not send(worker)["emitted"] and len(case[2]) == 1
    task_scene.control(tid, "resume", confirm_unknown=True, note="已核对")
    work_runs.update(worker.id, status="running")
    assert verify(worker, tid)["ok"] and finish(worker, tid)["ok"]
    assert task_scene.load(tid)["delivery"]["receipt"]["status"] == "confirmed"


def test_lost_settlement_is_reviewable_without_replay(case, monkeypatch):
    from zhuniao import task_delivery
    tid, worker = ready(case)
    monkeypatch.setattr(task_delivery, "_settle", lambda *a: (_ for _ in ()).throw(OSError()))
    assert send(worker)["status"] == "unknown"
    work_runs.recover()
    action = task_scene.load(tid)["delivery"]["receipt"]["action_id"]
    assert not send(worker)["ok"] and len(case[2]) == 1
    assert review(tid, action, "sent")["ok"]
    assert not send(worker)["emitted"] and len(case[2]) == 1


def test_delivery_revised_only_by_new_original_request(case):
    ctx, path, sent = case
    tid, worker = ready(case)
    assert send(worker)["emitted"]
    task_scene.control(tid, "pause")
    work_runs.update(worker.id, status="paused")
    def change(c, mid, goal):
        with mp.bind(mp.Credential((c.where_key, c.actor, goal, "用户", c.where_key != WHERE, False, 2, mid))):
            return call_tool("revise_delivery", dict(tid=tid, goal=goal, delivery_file="report.md",
                                                     delivery_contains=goal), context=c)["ok"]
    assert not change(replace(ctx, where_key="group:51"), "m2", "群要求")
    assert not change(ctx, "m1", "原消息")
    assert change(ctx, "m2", "合计：7")
    assert task_scene.load(tid)["delivery"]["revision"] == 2
    assert not finish(ctx, tid)["ok"]
    task_scene.control(tid, "resume")
    work_runs.update(worker.id, status="running")
    assert not verify(worker, tid)["ok"] and not send(worker)["ok"]
    path.write_text("合计：7", encoding="utf8")
    assert verify(worker, tid)["ok"] and send(worker)["emitted"]
    assert finish(worker, tid)["ok"]
    assert [s[3].decode() for s in sent] == ["合计：5", "合计：7"]


def test_revoke_pause_cancel_and_resume_wait(case):
    tid, worker = ready(case)
    assert not send(replace(worker, permission_check=lambda name: name != "send_file"))["ok"]
    task_scene.wait(tid, "time", 1)
    task_scene.control(tid, "pause")
    task_scene.poll_waits()
    assert work_runs.get(worker.id)["status"] == "paused"
    task_scene.control(tid, "resume")
    task_scene.poll_waits()
    assert work_runs.get(worker.id)["status"] == "queued"
    task_scene.control(tid, "cancel")
    assert work_runs.recover() == 0
    assert not send(worker)["ok"] and not case[2]
    with pytest.raises(ValueError):
        task_scene.control(tid, "resume")


def test_wait_for_new_private_supplement_not_group_or_old_message(case):
    ctx, _, sent = case
    tid, worker = ready(case)
    task_scene.wait(tid, "message", "补充标题")
    for _ in range(3):
        task_scene.poll_waits()
    for where, mid, success in [("group:51", "m2", False), (WHERE, "m1", False), (WHERE, "m3", True)]:
        with mp.bind(mp.Credential((where, "203", "标题叫汇总", "甲", where != WHERE, False, 2, mid))):
            result = call_tool("resume_task", dict(tid=tid), context=replace(ctx, where_key=where))
        assert result["ok"] == success
        assert work_runs.get(worker.id)["status"] == ("queued" if success else "waiting")
    assert "标题叫汇总" in task_scene.load(tid)["wait"]["reason"]
    assert not sent


def test_mismatched_receipt_cannot_finish(case):
    tid, worker = ready(case)
    assert send(worker)["emitted"]
    saved = task_scene.load(tid)
    for field in ("tid", "target", "sha256", "revision", "run_id", "message_id", "action_id"):
        with db.tx() as conn:
            scene = task_scene.load(tid, conn)
            scene["delivery"] = {**saved["delivery"], "receipt": {**saved["delivery"]["receipt"], field: "other"}}
            task_scene.save(tid, scene, conn)
        assert not finish(worker, tid)["ok"], field


def test_same_source_does_not_create_second_job_by_rephrasing(case):
    ctx = case[0]
    tid, worker = ready(case)
    with mp.bind(cred()):
        got = call_tool("start_task", dict(goal=GOAL, next_step="重新汇总数据",
                                          delivery_file="report.md", delivery_contains="合计：5"), context=ctx)
    assert got["payload"]["tid"] == tid and len(work_runs.list_runs()) == 1
    assert send(worker)["emitted"] and finish(worker, tid)["ok"]


def test_registered_only_never_converted_to_management_upload(case, monkeypatch):
    from zhuniao import persona
    ctx = case[0]
    monkeypatch.setattr(persona, "master_uid", lambda: ctx.actor)
    tid = start(ctx, self_continue=False, delivery_file="report.md")["payload"]["tid"]
    with pytest.raises((ValueError, PermissionError)):
        task_scene.control(tid, "resume")
    assert work_runs.by_tid(tid) is None
    with mp.bind(cred("m2")):
        assert call_tool("resume_task", dict(tid=tid), context=ctx)["ok"]
    assert work_runs.by_tid(tid)["source_where"] == WHERE


def test_no_autonomous_spin_without_progress_or_permission(case):
    import asyncio
    from types import SimpleNamespace
    from zhuniao import brain
    from test_unified_work_runtime import _runtime
    ctx = case[0]
    tid = start(ctx, delivery_file="report.md")["payload"]["tid"]
    run_id = work_runs.by_tid(tid)["id"]
    fake, rt = _runtime()
    calls = []
    def think(prompt, **kw):
        assert tid in prompt and "send_file" not in prompt
        calls.append(kw["work_brief"]())
        return brain.Thought(text="我已经做好了")
    fake.main_runtime.think = think
    fake.context = SimpleNamespace(permission=lambda *a: ctx.narrow(set(ctx.grants) - {"send_file"}))
    async def run():
        rt._owner_loop = asyncio.get_running_loop()
        await rt._work_tick()
        assert not calls and work_runs.get(run_id)["status"] == "paused"
        fake.context.permission = lambda *a: ctx
        task_scene.control(tid, "resume")
        for _ in range(6):
            await rt._work_tick()
        assert len(calls) == 3 and "send_file" in calls[0]
        assert work_runs.get(run_id)["status"] == "paused"
    asyncio.run(run())
    assert tasks.get(tid)["status"] == tasks.OPEN and not case[2]


def test_chat_and_alternate_tool_cannot_duplicate_bound_file(case, monkeypatch):
    ctx, path, sent = case
    tid, worker = ready(case)
    def transport(action, **params):
        sent.append(action)
        return {"ok": True, "status": "confirmed"}
    monkeypatch.setattr(qq, "call_sync", transport)
    with mp.bind(cred()):
        assert not call_tool("send_file", {"name": "report.md", "where": ctx.where_key}, context=ctx)["ok"]
    assert not call_tool("owner_push", {"path": str(path), "where": "group:51"}, context=worker)["ok"]
    assert not sent
    assert verify(worker, tid)["ok"] and send(worker)["emitted"]
    assert finish(worker, tid)["ok"]
    with mp.bind(cred()):
        assert not call_tool("send_file", {"name": str(path), "where": ctx.where_key}, context=ctx)["emitted"]
    assert sent == ["upload_private_file"]
    # Other requests retain existing direct-send semantics.
    with mp.bind(cred("m5")):
        assert not send(ctx)["ok"]
        assert call_tool("send_file", {"name": "report.md", "where": ctx.where_key}, context=ctx)["emitted"]


def test_job_and_time_wait_and_recovery(case, monkeypatch):
    from zhuniao import host_commands
    tid = start(case[0], delivery_file="report.md")["payload"]["tid"]
    run = work_runs.by_tid(tid)
    assert work_runs.recover() == 0
    assert work_runs.next_pending()["id"] == run["id"]
    job = dict(status="running", cleaned=False)
    def status(jid, **kw):
        assert kw == {"actor": "203", "where_key": WHERE}
        return {"ok": True, "payload": job}
    monkeypatch.setattr(host_commands, "status", status)
    task_scene.wait(tid, "job", "0123456789abcdef")
    task_scene.poll_waits()
    assert not work_runs.next_pending()
    job.update(status=host_commands.EXITCODE, exit_code=0)
    task_scene.poll_waits()
    assert not work_runs.next_pending()
    job.update(cleaned=True)
    task_scene.poll_waits()
    assert work_runs.next_pending()["tid"] == tid and not finish(case[0], tid)["ok"]
    monkeypatch.setattr(task_scene, "now_ms", lambda: 10000)
    task_scene.wait(tid, "time", 10001)
    task_scene.poll_waits()
    assert not work_runs.next_pending()
    monkeypatch.setattr(task_scene, "now_ms", lambda: 10001)
    task_scene.poll_waits()
    assert work_runs.next_pending()["tid"] == tid and not case[2]


def test_same_file_race_uses_one_claim_and_snapshot(case, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    tid, worker = ready(case)
    entered, proceed = Event(), Event()
    gateway = qq.call_sync
    def at_gateway(*a, **kw):
        entered.set()
        assert proceed.wait(5)
        return gateway(*a, **kw)
    monkeypatch.setattr(qq, "call_sync", at_gateway)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(send, worker)
        try:
            assert entered.wait(5)
            case[1].write_text("late edit", encoding="utf8")
            assert not send(worker)["emitted"]
            assert not finish(worker, tid)["ok"]
        finally:
            proceed.set()
        assert first.result()["emitted"]
    assert case[2] == [("upload_private_file", 203, "report.md", "合计：5".encode())]
    assert finish(worker, tid)["ok"]


def test_explicit_rejection_and_stale_review(case, monkeypatch):
    from fastapi import HTTPException
    tid, worker = ready(case)
    monkeypatch.setattr(qq, "call_sync", lambda *a, **kw: qq._receipt({"status": "failed", "retcode": 1}))
    assert send(worker)["status"] == "not_sent"
    assert work_runs.get(worker.id)["status"] == "paused"
    action = task_scene.load(tid)["delivery"]["receipt"]["action_id"]
    with pytest.raises(ValueError):
        task_scene.control(tid, "resume")
    assert review(tid, action, "allow_retry")["ok"]
    with pytest.raises(HTTPException):
        review(tid, action, "allow_retry")
    assert not send(worker)["emitted"] and not case[2]


def test_original_counterexample_and_held_cancel(case, monkeypatch):
    ctx, _, sent = case
    assert not start(ctx)["ok"] and work_runs.list_runs() == []
    tid, worker = ready(case)
    monkeypatch.setattr(qq, "call_sync", lambda *a, **kw: None)
    assert send(worker)["status"] == "unknown"
    task_scene.control(tid, "cancel")
    assert task_scene.load(tid)["delivery"]["status"] == "unknown"
    assert not send(worker)["emitted"] and not sent
    assert tasks.get(tid)["status"] == tasks.GIVE_UP


def test_revision_replay_does_not_reactivate_paused_or_unqueued_task(case):
    ctx = case[0]
    tid = start(ctx, self_continue=False, delivery_file="report.md")["payload"]["tid"]
    def change(mid):
        with mp.bind(cred(mid)):
            return call_tool("revise_delivery", dict(tid=tid, goal="核对新数字",
                                                    delivery_file=f"{mid}.md"), context=ctx)["ok"]
    assert change("m2") and not work_runs.by_tid(tid)
    assert change("m3") and not change("m2")
    assert start(ctx, "m2", delivery_file="m2.md")["payload"]["tid"] == tid
    assert not work_runs.next_pending()
    with mp.bind(cred("m4")):
        assert call_tool("resume_task", {"tid": tid}, context=ctx)["ok"]
    work_runs.update(work_runs.by_tid(tid)["id"], status="paused")
    assert change("m5")
    assert work_runs.by_tid(tid)["status"] == "paused"
    assert task_scene.load(tid)["delivery"]["revision"] == 4
    assert not case[2]


def test_unknown_receipt_cannot_be_reconciled_after_mismatch(case, monkeypatch):
    from fastapi import HTTPException
    tid, worker = ready(case)
    monkeypatch.setattr(qq, "call_sync", lambda *a, **kw: None)
    assert send(worker)["status"] == "unknown"
    with db.tx() as conn:
        scene = task_scene.load(tid, conn)
        rec = scene["delivery"]["receipt"]
        rec["revision"] += 1
        task_scene.save(tid, scene, conn)
    with pytest.raises(HTTPException):
        review(tid, rec["action_id"], "not_sent")
    assert work_runs.get(worker.id)["status"] == "unknown"


def test_task_page_and_api_share_persisted_facts(case):
    import json
    from zhuniao import task_dashboard, model_usage
    from zhuniao.service import zb
    tid, worker = ready(case)
    with execution.bind(worker):
        model_usage.finish("", {"prompt_tokens": 65, "completion_tokens": 13}, True, 101)
    assert send(worker)["emitted"]
    api = zb.task_scene_one(tid)["task"]
    dashboard = task_dashboard.tables()["tasks"][0]
    assert api["usage"] == dashboard["usage"] == json.loads(db.meta_get("task_usage:" + tid))
    assert api["usage"]["work"]["input"] == 65
    assert api["delivery"] == dashboard["delivery"]
    assert api["delivery"]["status"] == "confirmed" and api["delivery"]["target"] == WHERE


def test_cancelled_after_acceptance_keeps_receipt_not_done(case):
    tid, worker = ready(case)
    assert send(worker)["emitted"]
    task_scene.control(tid, "cancel")
    assert not tasks.finish(tid, "旧页面手动收尾")["ok"]
    assert tasks.get(tid)["status"] == tasks.GIVE_UP
    assert not send(worker)["emitted"] and len(case[2]) == 1
    assert task_scene.load(tid)["delivery"]["status"] == "confirmed"


def test_restart_in_gateway_gap_keeps_action_until_manual_review(case, monkeypatch):
    tid, worker = ready(case)
    def crash(*a, **kw):
        raise SystemExit("synthetic crash")
    monkeypatch.setattr(qq, "call_sync", crash)
    with pytest.raises(SystemExit):
        send(worker)
    assert task_scene.load(tid)["delivery"]["status"] == "sending"
    assert work_runs.recover() == 1
    assert not work_runs.next_pending() and not send(worker)["ok"]
    with pytest.raises(ValueError):
        task_scene.control(tid, "resume", confirm_unknown=True, note="误点")
    action = task_scene.load(tid)["delivery"]["receipt"]["action_id"]
    assert review(tid, action, "unknown")["status"] == "unknown"
    assert review(tid, action, "sent")["status"] == "manual_sent"
    assert work_runs.get(worker.id)["status"] == "paused" and not case[2]
