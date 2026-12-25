"""Single-file private commitments. Only the bound work run can spend a submission."""
from __future__ import annotations

import hashlib
import re
import uuid

from . import db, execution, file_url, task_scene, tasks, work_grants, work_runs
from .mirror_projection import write_scope
from .textutil import now_ms

ACCEPTED = ("confirmed", "manual_sent")
HELD = ("sending", "unknown", "not_sent")


def _account():
    from .qq_file_attachments import receiving_account
    return receiving_account()


def check_account(delivery):
    if "account" in delivery and delivery["account"] != _account():
        raise PermissionError("原私聊接收账号已变化，请核对交付约定。")


def check_source(task, delivery, ctx):
    check_account(delivery)
    if (task["who"] != ctx.actor or task["where_key"] != ctx.where_key
            or delivery["target"] != ctx.where_key or ctx.where_key != "private:" + ctx.actor):
        raise ValueError("须由原委托人在原私聊办理。")


def contract(ctx, message_id, name, contains, revision=1):
    if not file_url.valid_name(name) or name.startswith(".zb-trash"):
        raise ValueError("delivery_file 请填文件名，不带目录。")
    if ctx.where_key != "private:" + ctx.actor or not ctx.actor.isdecimal() or not message_id:
        raise ValueError("文件交付需要原 QQ 私聊的真实来信。")
    return dict(file=name, target=ctx.where_key, message_id=message_id, revision=revision, account=_account(),
                original_file=name, original_message_id=message_id,
                contains=task_scene.text(contains, "delivery_contains", limit=500),
                status="pending", updated_ms=now_ms())


def registered(ctx, message_id, name):
    """A replay of the same private request+file must not buy another upload.

    This also covers a saved task not yet queued, and a replay after revision.
    """
    return db.one("""
        SELECT t.tid, t.status FROM tasks t JOIN meta m ON m.key=? || t.tid
         WHERE t.who=? AND t.where_key=? AND json_valid(m.value)
           AND json_extract(m.value,'$.delivery.message_id')=?
           AND json_extract(m.value,'$.delivery.file')=? COLLATE NOCASE
        UNION ALL
        SELECT t.tid, t.status FROM tasks t JOIN task_steps s ON t.tid=s.tid
         WHERE t.who=? AND t.where_key=? AND s.tool='delivery_revision' AND json_valid(s.args)
           AND json_extract(s.args,'$.message_id')=? AND json_extract(s.args,'$.file')=? COLLATE NOCASE
         LIMIT 1""", (task_scene.PREFIX, ctx.actor, ctx.where_key, message_id, name,
                      ctx.actor, ctx.where_key, message_id, name))


def direct_conflict(path):
    """Keep a second file tool or the accepting turn from spending the same commitment."""
    from .paths import get_paths
    ctx = execution.current()
    if ctx is None or path.resolve().parent != (get_paths().workspace_dir / "files").resolve():
        return False
    if run := bound(ctx):
        if task_scene.load(run["tid"])["delivery"]["file"].casefold() == path.name.casefold():
            return True
    # Don't turn an independent chat into a worker. A later, separate direct
    # request is unaffected once this commitment is closed.
    try:
        source, mid = execution.trusted_chat_owner()
    except PermissionError:
        source, mid = None, ""
    if source and registered(source, mid, path.name):
        return True
    # files/ 是共享的；换一条输入不能绕过同一份文件尚未解除的交付约定。
    return bool(db.one("""
        SELECT 1 FROM tasks t JOIN meta m ON m.key=? || t.tid
         WHERE t.status=? AND json_valid(m.value)
           AND json_extract(m.value,'$.delivery.file')=? COLLATE NOCASE LIMIT 1""",
        (task_scene.PREFIX, tasks.OPEN, path.name)))


def needs_clarification(ctx, goal):
    # Ask about an omitted argument on old, explicit hand-off goals. Never derive
    # a recipient or create an obligation from text (including the inbound chat).
    return (ctx.where_key.startswith("private:")
            and re.search(r"发送到本私聊|发回|发给|回传|发送给|交付给", goal)
            and re.search(r"文件|附件|报告|\.\w{1,8}\b", goal))


def _artifact(d, ctx):
    from .tools import TOOLS, workspace
    if not ctx.permits(TOOLS["read_file"]):
        raise PermissionError("请在原任务中核对文件和当前读取权限。")
    try:
        with work_grants.operation(ctx.file_policy), workspace._LOCK:
            _, path, _ = workspace._target("files/" + d["file"])
            data = workspace._read_bounded(path)
    except workspace._Bad as exc:
        raise ValueError("请核对工作区 files/ 下的约定文件：" + exc.text) from exc
    if not data or (d["contains"] and d["contains"].encode("utf8") not in data):
        raise ValueError("文件为空或缺少约定内容，请修正后重新核验。")
    return data, hashlib.sha256(data).hexdigest()


def inspect(tid, d):
    """Prove only the agreed facts (not semantic correctness of arbitrary prose)."""
    if d["status"] in ACCEPTED:
        if not fulfilled(tid, d):
            raise ValueError("文件与提交记录不匹配，请核对原动作。")
        return d["receipt"]["sha256"]
    if d["status"] in HELD:
        raise ValueError("上次提交仍待核对或授权。")
    ctx = execution.current()
    if not ctx:
        raise ValueError("请由原任务读取并核验交付文件。")
    task = tasks.require_owned(tid, ctx)
    if task["where_key"] != d["target"] or d["target"] != "private:" + task["who"]:
        raise ValueError("交付目标与原任务来源不符")
    return _artifact(d, ctx)[1]


def _matches(tid, d, run):
    receipt = d.get("receipt") or {}
    return (receipt.get("status") == d["status"]
            and receipt.get("tid") == tid and receipt.get("action_id")
            and receipt["action_id"] == d.get("submitted_action_id")
            and run and run.get("origin") == "chat" and run["id"] == receipt.get("run_id")
            and run["tid"] == tid and run["session_id"] == "task:" + tid
            and receipt.get("account") == d.get("account")
            and run["source_where"] == d["target"] == "private:" + run["owner"]
            and re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("sha256")))
            and receipt["sha256"] == d.get("submitted_sha256")
            and all(receipt.get(k) == d[k] for k in ("revision", "target", "file", "message_id")))


def fulfilled(tid, d):
    return d["status"] in ACCEPTED and _matches(tid, d, task_scene.latest_run(tid))


def bound(ctx):
    if ctx is None:
        return None
    run = work_runs.get(ctx.id)
    if run and run.get("origin") == "chat" and task_scene.load(run["tid"]).get("delivery"):
        return run
    return None


def check_run(scene, ctx):
    """Check today's capabilities, not the names saved by an old process."""
    from .tools import TOOLS
    d = scene["delivery"]
    check_account(d)
    if d["status"] in HELD:
        raise PermissionError("上次文件提交待核对或补发许可")
    if ctx.where_key != d["target"] or ctx.where_key != "private:" + ctx.actor:
        raise PermissionError("交付目标与原任务来源不符")
    required = ["verify_task", "finish_task"]
    if d["status"] not in ACCEPTED:
        required.extend(["read_file", "send_file"])
    for name in required:
        if not ctx.permits(TOOLS[name]):
            raise PermissionError(f"缺少 {name} 权限，恢复权限后再续办")


def record_progress(tid, before):
    """Count unchanged segments, never treat a new timestamp or self-report as progress."""
    def facts(scene):
        return (scene["checkpoint"], scene["delivery"]["revision"],
                scene["delivery"]["status"], scene["verification"].get("sha256"))

    with work_runs.CHAT_LOCK, db.tx() as conn:
        scene = task_scene.load(tid, conn)
        idle = scene.get("idle_turns", 0) + 1 if facts(scene) == facts(before) else 0
        scene["idle_turns"] = idle
        task_scene.save(tid, scene, conn)
        return idle


def _claim(ctx, run, d, digest):
    """Commit an attempt before calling the gateway. Never hold a DB lock over I/O."""
    tid = run["tid"]
    with work_runs.CHAT_LOCK, db.tx() as conn:
        task = task_scene._open(tid, conn)
        fresh = work_runs.get(run["id"])
        scene = task_scene.load(tid, conn)
        check = scene["verification"]
        check_source(task, d, ctx)
        if (not task_scene.matches_run(task, scene, fresh) or fresh["origin"] != "chat"
                or fresh["id"] != ctx.id or fresh["status"] != "running" or not task["self_continue"]
                or tasks.principal_access(task, ctx, conn) is False):
            raise ValueError("只能由正在执行的原私聊任务提交。")
        if (scene["delivery"] != d or d["status"] != "pending" or check["status"] != "verified"
                or check.get("revision") != d["revision"] or check.get("sha256") != digest):
            raise ValueError("文件或约定未通过最新核验，先用 verify_task 核验。")
        receipt = dict(tid=tid, run_id=ctx.id, action_id=uuid.uuid4().hex, sha256=digest,
                       target=d["target"], file=d["file"], revision=d["revision"], account=d.get("account"),
                       message_id=d["message_id"], status="sending", started_ms=now_ms())
        scene["delivery"].update(status="sending", receipt=receipt, submitted_action_id=receipt["action_id"],
                                 submitted_sha256=digest, updated_ms=now_ms())
        task_scene.save(tid, scene, conn)
        return receipt


def _settle(receipt, status):
    tid = receipt["tid"]
    with work_runs.CHAT_LOCK, db.tx() as conn:
        scene = task_scene.load(tid, conn)
        d = scene["delivery"]
        if d["receipt"] != receipt:
            raise ValueError("提交记录已变化")
        d["receipt"].update(status=status, ended_ms=now_ms())
        d.update(status=status, updated_ms=now_ms())
        task_scene.save(tid, scene, conn)
        run = work_runs.get(receipt["run_id"])
        if status != "confirmed" and run["status"] == "running":
            task_scene._write_run(conn, run, "unknown" if status == "unknown" else "paused",
                                  "文件提交结果未知，请核对" if status == "unknown" else "文件未提交，等待明确补发许可")


def submit(run, name, where, *, remote=False):
    from . import qq
    from .tools import TOOLS, media
    ctx = execution.current()
    d = task_scene.load(run["tid"])["delivery"]
    if remote or name not in (d["file"], "files/" + d["file"]) or where != d["target"] or ctx.where_key != where:
        return dict(ok=False, text="本任务约定将 files/ 下的指定文件发回原私聊，请核对任务现场。")
    if d["status"] in ACCEPTED:
        if not fulfilled(run["tid"], d):
            return dict(ok=False, text="提交记录不匹配，待核对。")
        return dict(ok=True, emitted=False, text="该版本已有提交确认，未重复发送。可核对结果并收尾。")
    if d["status"] in HELD:
        return dict(ok=False, text="已保留上次提交记录，等待核对或补发许可。")
    staged = None
    try:
        check_account(d)
        data, digest = _artifact(d, ctx)
        # Gateway can read asynchronously. Stage the exact verified bytes in
        # the same bounded slots as URL uploads; do not reopen a mutable path.
        with work_grants.operation(ctx.file_policy):
            staged = file_url._reserve(media._tool_dir("send-file"))
            with staged.open("xb") as out:
                out.write(data)
        ctx.budget.check()
        if not ctx.permits(TOOLS["send_file"]) or not ctx.permits(TOOLS["read_file"]):
            raise PermissionError("读取或发送权限已失效。")
        receipt = _claim(ctx, run, d, digest)
    except (ValueError, execution.BudgetExceeded, file_url.DownloadError, OSError) as exc:
        if staged:
            file_url.discard(staged)
        if isinstance(exc, execution.BudgetExceeded):
            raise
        return dict(ok=False, text=str(exc) if isinstance(exc, (ValueError, PermissionError)) else "文件暂存失败，未提交。")
    try:
        _, error = media._send_once(qq.call_sync, "upload_private_file", detailed=True,
                                    file=str(staged), name=d["file"], user_id=int(ctx.actor))
        status = ("confirmed" if error is None else
                  "not_sent" if error.get("status") in ("blocked", "not_sent", "rejected") else "unknown")
    except Exception:
        status = "unknown"
    try:
        _settle(receipt, status)
    except Exception:
        # The durable 'sending' claim still prevents a second submission.
        status = "unknown"
        work_runs.update(run["id"], status="unknown", last_error="提交回执未能落盘，待核对")
    if status == "unknown":
        return dict(ok=False, status="unknown", error_code="qq_result_unknown", text="提交结果待核对，未重发。")
    if status == "not_sent":
        return dict(ok=False, status=status, text="网关未接受，等待明确补发许可。")
    warning = media._record_sent(where, f"[文件] {d['file']}", mark=False)
    return dict(ok=True, emitted=True, status=status, text=f"网关已接受文件提交：{d['file']}" + warning)


def reconcile(tid, *, action_id, decision, note):
    """Manual management entry only. Neither a decision nor a resume sends a file."""
    note = task_scene.text(note, "note", required=True)
    with work_runs.CHAT_LOCK, write_scope() as conn:
        task = task_scene._open(tid, conn)
        scene = task_scene.load(tid, conn)
        d = scene.get("delivery") or {}
        receipt = d.get("receipt") or {}
        run = task_scene.latest_run(tid)
        if (not action_id or action_id != receipt.get("action_id") or not _matches(tid, d, run)
                or run["owner"] != task["who"] or d["target"] != task["where_key"]
                or run["status"] not in ("paused", "unknown")):
            raise ValueError("该提交已变更或运行尚未停稳，请刷新。")
        if d["status"] in ("unknown", "sending") and decision in ("sent", "not_sent", "unknown"):
            status = "manual_sent" if decision == "sent" else decision
            receipt.update(status=status, reconciled_ms=now_ms())
            d.update(status=status, updated_ms=now_ms())
        elif d["status"] == "not_sent" and decision == "allow_retry":
            d.update(status="pending", updated_ms=now_ms())
            d["previous_attempt"] = d.pop("receipt")
            d.pop("submitted_action_id", None)
            d.pop("submitted_sha256", None)
        else:
            raise ValueError("只能核对未知提交，或在确认未发后单独许可补发。")
        scene["verification"] = dict(status="unknown", source="manual", evidence="人工核对后需重新验证", updated_ms=now_ms())
        task_scene.save(tid, scene, conn)
        tasks.add_step(tid, "delivery_review", action_id, f"{decision}：{note}", _batch=conn)
        if decision in ("sent", "allow_retry"):
            task_scene._write_run(conn, run, "paused", "核对已记录，等待明确续办")
    return dict(ok=True, status=d["status"])


def revise(tid, file, contains, goal):
    ctx, mid = execution.trusted_chat_owner()
    tasks.require_owned(tid, ctx)
    goal = task_scene.text(goal, "goal", required=True, limit=2000)
    with work_runs.CHAT_LOCK, write_scope() as conn:
        task = task_scene._open(tid, conn)
        scene = task_scene.load(tid, conn)
        old = scene.get("delivery")
        run = task_scene.latest_run(tid)
        if not old:
            raise ValueError("须由原委托人在原私聊修改。")
        check_source(task, old, ctx)
        if old["status"] in HELD or (run and run["status"] not in ("paused", "queued", "waiting")):
            raise ValueError("请先核对上次提交或等执行暂停。")
        if (mid == old["message_id"] or (run and mid == run["message_id"])
                or conn.execute("SELECT 1 FROM task_steps WHERE tid=? AND tool='delivery_revision' "
                                "AND json_valid(args) AND json_extract(args,'$.message_id')=?", (tid, mid)).fetchone()):
            raise ValueError("请根据新的来信修改。")
        scene["delivery"] = contract(ctx, mid, file, contains, old["revision"] + 1)
        if registered(ctx, mid, file):
            raise ValueError("本条来信的文件已有对应任务。")
        scene["delivery"].update(original_file=old.get("original_file", old["file"]),
                                 original_message_id=old.get("original_message_id", old["message_id"]))
        scene.pop("idle_turns", None)
        scene["wait"] = None
        scene["checkpoint"] = dict(next_step="按新约定制作并核验文件", note="", blocked_reason="")
        task_scene.save(tid, scene, conn)
        prior = {k: old[k] for k in ("revision", "file", "target", "message_id", "status")}
        if old.get("receipt"):
            prior.update({k: old["receipt"][k] for k in ("action_id", "sha256", "run_id")})
        tasks.add_step(tid, "delivery_revision", prior, f"替代第 {old['revision']} 版：{task['goal']}", _batch=conn)
        conn.execute("UPDATE tasks SET goal=? WHERE tid=?", (goal, tid))
        tasks.advance(tid, next_step=scene["checkpoint"]["next_step"], _batch=conn)
        if run:
            run["goal"] = goal
            status = "paused" if run["status"] == "paused" or not task["self_continue"] else "queued"
            task_scene._write_run(conn, run, status, "约定已更新，等待明确续办" if status == "paused" else "")
    return dict(ok=True, text="已更新文件交付约定，新版本需重新核验。")
