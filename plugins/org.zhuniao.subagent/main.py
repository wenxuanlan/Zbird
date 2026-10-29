"""org.zhuniao.subagent — 子智能体（竹鸟 2.0 预装官方插件）。

她自己的 LLM 就有能力跟子代理对话：这个插件把这件事变成她手上的几个工具。
后台分身的规矩：
- spawn 立即返回：只登记任务、建存档、起后台线程，结论不等在工具调用里；
- 运行中可以追问：message_subagent 进 FIFO，当前线程在本轮工具边界后取走；空闲
  分身直接开新线程续接同一份存档；
- stop_subagent 独立停止：只发停止信号，不 cancel 共享 parent budget；线程真没停
  就如实显示 stopping，不假 clean；
- 干净上下文——仅显式任务和背景，不自动继承聊天、人格或私人记忆；
- 只读工具白名单——默认研究三项，不改记忆、不外发、不操作手机、不递归派生或委派 DSH；
- 显式执行型——调用方明确传 tools 点名工作区文件工具时，分身可以在父已授予、此刻
  仍放行的范围里改工作目录文件；tools 只收非空字符串数组，名单里任何一项父此刻没有
  （研究项也算）就整次拒绝，不静默少给；不新增批准、不换批准来源、不扩工具表
  （权限面只有 execution.DELEGATED_TOOLS 一处，改它等于改权限）；
- 结论进存档，完成后由 Loop 的内部回执回合交给主脑（不外发、不重放）。

持久事实（状态/结论/会话）只写在 meta 表 subagent_conversation:<jid> 与 jobs/tasks 表；
本进程的活动线程、FIFO、停止信号、待投递通知在 zhuniao.subagent_runtime 里，重启不重跑。

想给分身换脑子（比如换便宜模型、限更少的工具）：改这个文件，界面上点重载。
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import time
import uuid
from dataclasses import replace
from typing import Any, Callable

from zhuniao import execution, subagent_runtime
from zhuniao.textutil import truncate

log = logging.getLogger(__name__)

# 默认拒绝新工具；不能用 where_key="" 代替权限控制（工具可显式指定收件人）。
# 网页查询保留既有缓存写入；不允许改人格记忆、外发、手机操作或再次委派。
# read_corpus / recall_memory 会 mark_used 改记忆计数，不能当作纯读取放行。
# 研究型分身只拿这三项；执行型必须在调用时显式点名，且上限仍是 execution.DELEGATED_TOOLS。
_READ_ONLY_TOOLS = execution.CHILD_TOOLS

# 存档里的 system 一律不采信；每次续聊由这里重建这一条，brain 也会在 memory_scope
# 为 none 时强制重建，两处文字保持一致。
_FIXED_SYSTEM = "完成委派任务，只使用授予的工具；不访问私人记忆，不外发，不再次委派。"
_META_PREFIX = "subagent_conversation:"
_JID_RE = re.compile(r"\Asa[0-9a-f]{32}\Z")

# 对外状态只用这七个；旧存档里的中文状态在读的时候归一，不迁库。
_STATUS_ALIASES = {
    "在干": "running", "干完了": "done", "算了": "stopped", "interrupted": "stopped",
    "queued": "queued", "running": "running", "stopping": "stopping",
    "stopped": "stopped", "done": "done", "error": "error", "unknown": "unknown",
}
_LIVE_STATUSES = frozenset({"queued", "running", "stopping"})
# jobs/tasks 沿用既有状态词：不新增状态机，只把后台状态映射回去。
_JOB_STATUS = {"done": "干完了", "stopped": "算了", "error": "error", "unknown": "unknown"}

#: 插件换代后旧实例的新动作统一这句：不假执行、不假完成。
_STALE = "这个插件已重载，当前代际不再接受新动作；已派出的分身状态未知，需核实。"


def _now_ms() -> int:
    return int(time.time() * 1000)


_INJECT_SEQ = itertools.count(1)


def _injected(job) -> list[dict[str, Any]]:
    """运行中补问：在工具边界从 FIFO 取走；source 唯一，且不触发记忆召回。"""

    return [{"role": "user", "content": text,
             "source": {"where_key": "", "event_id": f"subagent:{job.jid}:{next(_INJECT_SEQ)}"},
             "transient_memory": ""}
            for text in subagent_runtime.drain(job.jid)]


def _tool_names(raw) -> frozenset[str] | None:
    """tools 只收非空字符串数组：不传(None)=研究三项；空数组、字符串、其它类型返回 None（整次拒绝）。"""

    if raw is None:
        return frozenset(_READ_ONLY_TOOLS)
    if not isinstance(raw, list) or not raw:
        return None
    names = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None
        names.add(item.strip())
    return frozenset(names)


def _check_tools(parent, names: frozenset[str]) -> dict[str, Any] | None:
    """整次校验：超出权限面、或父上下文此刻不放行，都拒绝；绝不静默少给一个当成放宽。"""

    outside = sorted(names - execution.DELEGATED_TOOLS)
    if outside:
        return {"ok": False,
                "text": "分身不能用这些工具：" + "、".join(outside)
                        + "。允许范围只有研究三项与工作区文件工具（read_file、write_file、edit_file 等）。",
                "payload": None}
    blocked = sorted(n for n in names
                     if n not in parent.grants or not parent.permits(parent.grants[n]))
    if blocked:
        return {"ok": False, "text": "父上下文没有授予这些工具：" + "、".join(blocked) + "。",
                "error_code": "execution_capability_denied", "payload": None}
    return None


def _archive_tools(meta: dict[str, Any]) -> frozenset[str] | None:
    """从存档恢复工具范围：缺字段按老研究三项；损坏、重复或超出权限面返回 None。"""

    if "tools" not in meta:
        return frozenset(_READ_ONLY_TOOLS)
    raw = meta.get("tools")
    if not isinstance(raw, list) or not raw or any(not isinstance(n, str) or not n for n in raw):
        return None
    names = frozenset(raw)
    if len(names) != len(raw) or not names <= execution.DELEGATED_TOOLS:
        return None
    return names


def _not_found() -> dict[str, Any]:
    # 跨 owner/session 与格式不对一律同一句，不泄露别处是否真的存在。
    return {"ok": False, "text": "没有这个子会话，或它不属于当前委托人和会话。", "payload": None}


def _jid(raw: Any) -> str:
    jid = str(raw or "").strip()
    return jid if _JID_RE.match(jid) else ""


def _status(meta: dict[str, Any] | None) -> str:
    raw = str((meta or {}).get("status") or "").strip()
    return _STATUS_ALIASES.get(raw, "unknown")


def _meta_load(jid: str) -> tuple[dict[str, Any] | None, str]:
    from zhuniao import db

    raw = db.meta_get(_META_PREFIX + jid, "")
    if not raw:
        return None, ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None, ""
    return (data, raw) if isinstance(data, dict) else (None, "")


def _meta_save(jid: str, meta: dict[str, Any], old_raw: str, writer=None) -> str:
    """写存档。old_raw 非空时必须一字不差（version CAS），返回写入原文，失败返回空串。

    writer 非空时在调用方事务里执行，提交/回滚由调用方决定。
    """

    from zhuniao import db

    value = json.dumps(meta, ensure_ascii=False)
    now = _now_ms()
    key = _META_PREFIX + jid
    if old_raw:
        sql = "UPDATE meta SET value=?, updated_ms=? WHERE key=? AND value=?"
        params = (value, now, key, old_raw)
    else:
        sql = "INSERT INTO meta(key, value, updated_ms) VALUES(?,?,?) ON CONFLICT(key) DO NOTHING"
        params = (key, value, now)
    written = writer.execute(sql, params).rowcount if writer is not None else db.run_affected(sql, params)
    return value if written == 1 else ""


def _update(jid: str, mutate, *, writer=None) -> dict[str, Any] | None:
    """合并式更新：读最新原文、只改要改的字段、CAS 写；抢不到重读重试。

    单 jid 只有一个存档：停止标志、结论、会话必须合并在最新版本上，不能拿旧基线
    无条件覆盖别的进程/线程刚写的内容。
    """

    for _attempt in range(4):
        meta, raw = _meta_load(jid)
        if meta is None:
            return None
        nxt = mutate(dict(meta))
        if nxt is None:
            return None
        nxt["version"] = int(meta.get("version") or 0) + 1
        nxt["updated_ms"] = _now_ms()
        if _meta_save(jid, nxt, raw, writer=writer):
            return nxt
    return None


def _mark_status(jid: str, status: str, reason: str = "", *, only_live: bool = False,
                 writer=None) -> bool:
    """合并式改状态：终态不被降级覆盖；only_live 时只改还在跑的存档。"""

    def mutate(meta: dict[str, Any]) -> dict[str, Any] | None:
        current = _status(meta)
        if only_live and current not in _LIVE_STATUSES:
            return None
        if current in ('stopped', 'done', 'error', 'unknown'):
            return None
        meta["status"] = status
        meta["reason"] = str(reason or "")
        return meta

    return _update(jid, mutate, writer=writer) is not None


def _clean_conversation(raw: Any) -> list[dict[str, Any]]:
    """只收 user/assistant/tool 三类；存档里的 system 一律丢弃，由调用方重建。"""

    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": str(item.get("content") or "")}
            calls = item.get("tool_calls")
            if isinstance(calls, list) and calls:
                entry["tool_calls"] = calls
            out.append(entry)
        elif role == "tool":
            out.append({k: item[k] for k in ("role", "tool_call_id", "name", "content") if k in item})
        elif role == "user":
            out.append({"role": "user", "content": str(item.get("content") or "")})
    return out


def _resumable(raw: Any) -> list[dict[str, Any]] | None:
    """有工具调用却没有回执的尾巴不完整，不能安全续聊，返回 None。"""

    conversation = _clean_conversation(raw)
    if not conversation:
        return None
    from zhuniao import free_activity

    if len(free_activity.trim_incomplete(conversation)) != len(conversation):
        return None
    return conversation


def _parent_spec(parent, name: str):
    """入口授权：父上下文当前必须仍持有同名 spec（撤销/换版本即拒），防直接调 handler 绕过 guard。"""

    if parent is None or parent.depth != 0:
        return None
    spec = parent.grants.get(name)
    if spec is None or spec.name != name or not parent.permits(spec):
        return None
    return spec


def _rounds(parent, 轮数上限) -> int | None:
    """连续自主引擎按 deadline/cancel 停，不再吃固定轮数上限；普通聊天保留旧的 8..20。"""

    if isinstance(parent.budget, execution.ContinuousBudget):
        return None
    return max(1, min(int(轮数上限 or 8), 20))


def _background(child: execution.ExecutionContext) -> execution.ExecutionContext:
    """后台轮沿用父上下文（含共享预算）：不加新配额，父预算真被取消时如实报错。"""

    return child


def create(ctx, think: Callable[..., Any] | None = None):  # noqa: ANN001
    """入口。think 参数是测试注入口（生产走默认的 brain.think）。"""

    instance = Subagent(ctx, think)
    try:
        instance.reconcile()
    except Exception:  # noqa: BLE001 - 旧存档修复失败不能拖垮插件装载
        log.exception("子代理旧存档修复失败")
    return instance


class Subagent:
    def __init__(self, ctx, think: Callable[..., Any] | None = None) -> None:
        self.ctx = ctx
        self._think = think

    # ---------------------------------------------------------------- 工具
    def spawn_subagent(
        self,
        任务: str,
        背景: str = "",
        轮数上限: int = 8,
        tid: str = "",
        tools: list[str] | None = None,
    ) -> dict[str, Any]:
        """登记任务、起后台线程，立即返回 jid；结论等内部回执，不在这里等。"""

        task = str(任务 or "").strip()
        if not task:
            return {"ok": False, "text": "总得告诉分身要干什么吧。把任务写具体点：做什么、在哪找、要什么结果。", "payload": None}
        parent = execution.current()
        if _parent_spec(parent, "spawn_subagent") is None:
            return {"ok": False, "text": "分身需要父执行上下文授权。", "error_code": "execution_capability_denied"}
        names = _tool_names(tools)
        if names is None:
            return {"ok": False, "text": "tools 格式不对：给非空的工具名字符串数组，或不传（默认研究三项）。", "payload": None}
        executing = bool(names - _READ_ONLY_TOOLS)
        if tools is not None:
            # 显式名单研究/执行都整次校验：父此刻没有的工具直接拒绝，不交给 child 静默丢弃。
            refused = _check_tools(parent, names)
            if refused is not None:
                return refused
        try:
            # 研究型仍走 child()：默认语义一字不变（父没授的研究工具自然拿不到）。
            child = parent.delegated_child(names) if executing else parent.child(names)
        except execution.BudgetExceeded:
            return {"ok": False, "text": "分身深度或共享预算不足。", "error_code": "execution_budget_exhausted"}
        except PermissionError:
            return {"ok": False, "text": "分身工具授权已失效（撤销、到期或身份不符），没有派出。", "error_code": "execution_capability_denied"}
        if not self._active():
            return {"ok": False, "text": _STALE, "error_code": "plugin_generation_closed"}
        if not subagent_runtime.accepting():
            return {"ok": False, "text": "后台执行器没有启动（宿主未绑定），分身不能派出。",
                    "error_code": "runtime_unavailable"}
        child = replace(child, permission_check=lambda name: self._active() and
                        name in parent.grants and parent.permits(parent.grants[name]))
        rounds = _rounds(parent, 轮数上限)
        brief = f"{背景}\n\n{task}".strip() if str(背景 or "").strip() else task

        jid = f"sa{uuid.uuid4().hex}"
        from zhuniao import tasks

        registered = tasks.delegate(task, jid, tid=str(tid or "").strip(),
                                    where_key=parent.where_key, who=parent.actor)
        if not registered.get("ok"):
            return {"ok": False, "text": registered.get("为什么", "任务登记失败"), "payload": registered}
        tid = registered["tid"]
        meta: dict[str, Any] = {
            "owner": parent.actor,
            "where": parent.where_key,
            "tid": tid,
            "jid": jid,
            "task": task,
            "version": 0,
            "round": 0,
            "run_token": uuid.uuid4().hex,
            "conversation": [],
            "result": "",
            "status": "queued",
            "reason": "",
            "tool_count": 0,
            "tools": sorted(child.grants),  # 记实际到手名单：默认研究被父收窄时续聊不会自拒
        }
        raw = _meta_save(jid, meta, "")
        if not raw:
            # jid 是随机的，撞上只可能是存档坏了；不派出没有存档的分身。
            self._close_quietly(jid, "算了", "子会话存档登记冲突")
            return {"ok": False, "text": "子会话存档登记冲突，没有派出分身。", "payload": {"tid": tid, "jid": jid}}

        item = dict(kind="spawn", text=brief, parent=parent, child=child, rounds=rounds,
                    run_token=meta['run_token'], started=time.monotonic())
        outcome = subagent_runtime.submit(jid, self._worker, item)
        if outcome != "started":
            status = "error" if outcome == "failed" else "unknown"
            self._mark_quietly(jid, status, "后台线程没有启动，分身没有派出")
            self._close_quietly(jid, "error" if outcome == "failed" else "unknown",
                                "后台线程没有启动，分身没有派出")
            return {"ok": False, "text": "后台执行器没有接住这个分身，没有派出；需人工核实。",
                    "payload": {"tid": tid, "jid": jid}}
        summary = (
            f"已派出{'执行型' if executing else '只读'}分身：子会话 {jid}（任务 #{tid}）。"
            "它在后台跑，结论出来会作为内部回执交给你，不用在这里等、也不要重复派。"
            "要追问用 message_subagent（运行中会排队，空闲会续接同一份存档）；要停用 stop_subagent；"
            "要看最新结论用 read_subagent。"
        )
        return {"ok": True, "text": summary, "payload": {
            "tid": tid, "jid": jid, "status": "queued", "轮数": rounds,
            "类型": "执行" if executing else "研究", "工具": sorted(child.grants)}}

    def message_subagent(self, jid: str, message: str, 轮数上限: int = 8) -> dict[str, Any]:
        """接着问同一个分身：运行中进 FIFO，空闲开新线程续接同一份存档。"""

        text = str(message or "").strip()
        if not text:
            return {"ok": False, "text": "要给分身说点什么。", "payload": None}
        parent = execution.current()
        if _parent_spec(parent, "message_subagent") is None:
            return {"ok": False, "text": "续聊分身需要父执行上下文授权。", "error_code": "execution_capability_denied"}
        key = _jid(jid)
        if not key:
            return _not_found()
        if not self._active():
            return {"ok": False, "text": _STALE, "error_code": "plugin_generation_closed"}
        meta, _raw = _meta_load(key)
        if meta is None or meta.get("owner") != parent.actor or meta.get("where") != parent.where_key:
            return _not_found()
        tid = str(meta.get("tid") or "")
        status = _status(meta)
        payload = {"tid": tid, "jid": key, "status": status}
        if status == "stopping":
            return {"ok": False, "text": "这个子会话正在停止，不会再接新任务。", "payload": payload}
        if status in ("stopped", "unknown"):
            return {"ok": False, "text": "这个子会话已停止或状态未知，不能续聊；需人工核实后重新委派。",
                    "payload": payload}
        names = _archive_tools(meta)
        if names is None:
            return {"ok": False, "text": "子会话存档里的工具范围不可信（损坏或超出权限面），不能续聊；需人工核实。", "payload": payload}
        refused = _check_tools(parent, names)  # 存档名单研究/执行一律严格复核：撤销即拒，不缩不给
        if refused is not None:
            return {**refused, "payload": payload}
        conversation = None
        if status not in ("running", "queued"):
            # 空闲续接要完整会话尾巴；运行中/刚派出还没开跑（queued）的补问由线程接着会话跑。
            conversation = _resumable(meta.get("conversation"))
            if conversation is None:
                return {"ok": False, "text": "子会话存档不完整（有工具调用没有回执），不能安全续聊；需人工核实。", "payload": payload}
        executing = bool(names - _READ_ONLY_TOOLS)
        try:
            child = parent.delegated_child(names) if executing else parent.child(names)
        except execution.BudgetExceeded:
            return {"ok": False, "text": "分身深度或共享预算不足。", "error_code": "execution_budget_exhausted", "payload": payload}
        except PermissionError:
            return {"ok": False, "text": "分身当初的工具授权已失效（撤销、到期或身份不符），不能续聊；需重新委派。",
                    "error_code": "execution_capability_denied", "payload": payload}
        child = replace(child, permission_check=lambda name: self._active() and
                        name in parent.grants and parent.permits(parent.grants[name]))
        rounds = _rounds(parent, 轮数上限)
        item = dict(kind="message", text=text, parent=parent, child=child, rounds=rounds,
                    started=time.monotonic())
        live = subagent_runtime.live(key)
        if live is None and status in ("running", "queued"):
            # 读取期间线程可能刚完成，重新确认持久状态，不误伤正常结算。
            fresh, _ = _meta_load(key)
            if fresh is not None and _status(fresh) in ('done', 'error'):
                return self.message_subagent(key, text, 轮数上限)
            # 旧进程残留：标 unknown，不拿半截会话重跑。
            self._mark_quietly(key, "unknown", "没有对应的后台线程，执行状态未知，需核实")
            self._close_quietly(key, "unknown", "执行状态未知，需核实")
            return {"ok": False, "text": "这个子会话的执行线程已经不在了，状态未知；需人工核实后重新委派。",
                    "payload": {**payload, "status": "unknown"}}
        outcome = subagent_runtime.enqueue(key, item)
        if outcome == "stopping":
            return {"ok": False, "text": "这个子会话正在停止，不会再接新任务。", "payload": payload}
        if outcome == "queued":
            return {"ok": True, "text": (
                f"已加入子会话 {key} 的排队（任务 #{tid}）：它当前这轮跑完、到工具边界时会处理，"
                "结论仍然走内部回执。不要重复发同一句。"), "payload": {**payload, "status": "queued"}}
        # 没有 live 线程：按空闲续接开新线程；本轮 CAS 抢不到就整轮不跑，绝不覆盖别人。
        # 在runtime收件锁内CAS预留queued，stop/read和并发续聊不会看见旧done。
        pending_token = uuid.uuid4().hex
        prepared = {}

        def prepare():
            latest, raw = _meta_load(key)
            if (latest is None or _status(latest) not in ('done', 'error') or
                    latest.get('owner') != parent.actor or latest.get('where') != parent.where_key or
                    _resumable(latest.get('conversation')) is None):
                return False
            nxt = {**latest, 'status': 'queued', 'run_token': pending_token,
                   'version': int(latest.get('version') or 0) + 1, 'updated_ms': _now_ms()}
            saved = _meta_save(key, nxt, raw)
            prepared.update(meta=nxt, raw=saved)
            if saved:
                item['run_token'] = pending_token
            return bool(saved)

        outcome = subagent_runtime.submit(key, self._worker, item, prepare=prepare)
        if outcome not in ('started', 'queued'):
            if prepared.get('raw'):
                from zhuniao import mirror_projection, tasks
                failed = {**prepared['meta'], 'status': 'error', 'reason': 'thread_start_failed',
                          'version': prepared['meta']['version'] + 1}
                with mirror_projection.write_scope() as writer:
                    if _meta_save(key, failed, prepared['raw'], writer=writer):
                        tasks.close_delegate(key, 'error', '后台线程启动失败，这一问没有执行', 0, 0.0, _batch=writer)
            return {"ok": False, "text": "后台执行器没有接住这一轮；需人工核实。", "payload": payload}
        return {"ok": True, "text": (
            f"已让子会话 {key}（任务 #{tid}）在后台续接这一问，结论走内部回执；不要在这里等。"),
            "payload": {**payload, "status": "running"}}

    def read_subagent(self, jid: str) -> dict[str, Any]:
        """只看最新结论与状态，不把分身的完整对话塞进审计。"""

        parent = execution.current()
        if _parent_spec(parent, "read_subagent") is None:
            return {"ok": False, "text": "读取分身结论需要父执行上下文授权。", "error_code": "execution_capability_denied"}
        key = _jid(jid)
        if not key:
            return _not_found()
        meta, _raw = _meta_load(key)
        if meta is None or meta.get("owner") != parent.actor or meta.get("where") != parent.where_key:
            return _not_found()
        tid = str(meta.get("tid") or "")
        status = _status(meta)
        reason = truncate(str(meta.get("reason") or ""), 300)
        result = truncate(str(meta.get("result") or ""), 2000)
        text = f"子会话 {key}（任务 #{tid}）状态：{status}。\n最新结论：{result or '（还没有结论）'}"
        if reason:
            text += f"\n备注：{reason}"
        return {"ok": True, "text": text, "payload": {"tid": tid, "jid": key, "status": status,
                                                     "结论": result, "reason": reason}}

    def stop_subagent(self, jid: str) -> dict[str, Any]:
        """停止一个分身：只发停止信号；线程真没停就如实报 stopping，不假 clean。"""

        parent = execution.current()
        if _parent_spec(parent, "stop_subagent") is None:
            return {"ok": False, "text": "停止分身需要父执行上下文授权。", "error_code": "execution_capability_denied"}
        key = _jid(jid)
        if not key:
            return _not_found()
        meta, _raw = _meta_load(key)
        if meta is None or meta.get("owner") != parent.actor or meta.get("where") != parent.where_key:
            return _not_found()
        tid = str(meta.get("tid") or "")
        status = _status(meta)
        payload = {"tid": tid, "jid": key, "status": status}
        # 先看真实线程：刚提交、存档还没 CAS 到 running 的窗口里也必须能停；
        # 线程真没停就如实报 stopping，不假 clean。
        live, dropped = subagent_runtime.request_stop(key)
        if live == "stopping":
            if not _mark_status(key, "stopping", "已请求停止，等待后台线程收手", only_live=True):
                # 停止信号已经发出；存档被并发改写时如实说明，最终状态以回执为准。
                return {"ok": True, "text": "停止信号已发出；存档被其它进程并发改写，"
                                            "最终状态以内部回执为准，需人工核实。",
                        "payload": {**payload, "status": "stopping", "丢弃补问": dropped}}
            text = "已请求停止；后台线程收手后状态会变成 stopped。停止前已产生的副作用以工具回执为准。"
            if dropped:
                text += f" 有 {dropped} 条排队补问没有执行。"
            return {"ok": True, "text": text, "payload": {**payload, "status": "stopping", "丢弃补问": dropped}}
        if status == 'unknown':
            return {'ok': False, 'text': '执行状态未知，停止不能代替核实历史副作用。', 'payload': payload}
        if status in ("stopped", "done", "error"):
            return {"ok": False, "text": f"这个子会话已经结束（{status}），不需要停止。", "payload": payload}
        # 没有 live 线程：可能是空闲、也可能是旧进程残留；直接标 stopped，不假装跑过。
        reason = "已按要求停止；没有后台线程在跑"
        if not _mark_status(key, "stopped", reason):
            return {"ok": False, "text": "子会话存档被其它进程改写，停止状态没有落库；需人工核实。", "payload": payload}
        self._close_quietly(key, "算了", "已按要求停止，没有给出结论")
        return {"ok": True, "text": "已停止这个子会话；没有后台线程在跑，任务已记为未完成。",
                "payload": {**payload, "status": "stopped"}}

    # ---------------------------------------------------------------- 后台
    def _worker(self, job, item: dict[str, Any]) -> None:
        """后台线程的一轮。异常兜底成 unknown：绝不让看板以为还在干。"""

        try:
            self._round(job, item)
        except BaseException:  # noqa: BLE001 - 线程不能静默死掉
            log.exception("子代理后台线程一轮异常（%s）", job.jid)
            meta, raw = _meta_load(job.jid)
            if (meta is not None and _status(meta) in _LIVE_STATUSES
                    and item.get('run_token') and meta.get('run_token') == item['run_token']):
                self._finish(job, item, meta, raw, "unknown",
                             "后台线程异常退出，执行状态未知，需核实",
                             _clean_conversation(meta.get("conversation")), 0, 0,
                             item.get("started") or time.monotonic(), reason="后台线程异常退出")
            raise

    def _round(self, job, item: dict[str, Any]) -> None:
        jid = job.jid
        parent = item.get("parent")
        child = item.get("child")
        text = str(item.get("text") or "")
        rounds = item.get("rounds")
        started = item.get("started") or time.monotonic()
        if child is None or parent is None:
            return
        # FIFO末尾补问只能继承自己前一轮；spawn/idle已在提交时预留。
        if not item.get('run_token'):
            latest, old = _meta_load(jid)
            if (latest is None or not item.get('previous_token') or
                    latest.get('run_token') != item['previous_token'] or
                    latest.get('owner') != parent.actor or latest.get('where') != parent.where_key or
                    _status(latest) not in ('done', 'error')):
                self._notify_failure(jid, parent, '前轮所有权已失效，补问未执行', 'archive_conflict')
                return
            token = uuid.uuid4().hex
            pending = {**latest, 'run_token': token, 'status': 'queued',
                       'version': int(latest.get('version') or 0) + 1, 'updated_ms': _now_ms()}
            if not _meta_save(jid, pending, old):
                self._notify_failure(jid, parent, '补问预留冲突，未执行', 'archive_conflict')
                return
            item['run_token'] = token
        if not self._active():
            meta, raw = _meta_load(jid)
            if (meta is not None and meta.get('run_token') == item['run_token'] and
                    meta.get('owner') == parent.actor and meta.get('where') == parent.where_key and
                    _status(meta) in ('queued', 'stopping')):
                self._finish(job, item, meta, raw, 'unknown', '插件已重载，本轮没有执行',
                             [], 0, 0, started, reason='plugin_generation_closed')
            else:
                self._notify_failure(jid, parent, '旧轮所有权失效，未改存档', 'archive_conflict')
            return
        meta = raw = None
        for _attempt in range(3):
            meta, raw = _meta_load(jid)
            if meta is None:
                self._notify_failure(jid, parent, "存档不可读，本轮没有执行", "archive_unreadable")
                return
            if (meta.get('run_token') != item['run_token'] or meta.get('owner') != parent.actor or
                    meta.get('where') != parent.where_key):
                self._notify_failure(jid, parent, '提交轮次所有权已失效', 'archive_conflict')
                return
            status = _status(meta)
            if status == 'running':
                self._notify_failure(jid, parent, '另一轮仍持有存档，拒绝接管', 'archive_conflict')
                return
            if status in ("stopping", "stopped", "unknown") or (status == "done" and item.get("kind") == "spawn"):
                if status == "stopping":
                    # 线程还没开跑就被停：把 stopping 收尾成 stopped，不留下永远停着的假状态。
                    self._finish(job, item, meta, raw, "stopped", "已按要求停止，本轮没有执行",
                                 _clean_conversation(meta.get("conversation")), 0, 0, started,
                                 reason="stopped_before_round")
                else:
                    self._notify_failure(jid, parent, f"状态是 {status}，本轮没有执行", "not_started")
                return
            nxt = dict(meta)
            nxt["status"] = "running"
            nxt["run_token"] = item['run_token']
            nxt["reason"] = ""
            nxt["round"] = int(meta.get("round") or 0) + 1
            nxt["version"] = int(meta.get("version") or 0) + 1
            nxt["updated_ms"] = _now_ms()
            saved = _meta_save(jid, nxt, raw)
            if saved:
                meta, raw = nxt, saved
                break
        else:
            self._notify_failure(jid, parent, "存档写入冲突，本轮没有执行", "archive_conflict")
            return
        conversation = _clean_conversation(meta.get("conversation"))
        messages = [{"role": "system", "content": _FIXED_SYSTEM}]
        messages.extend(conversation)
        messages.append({"role": "user", "content": text})
        try:
            thought = self._call_think(text, child=child, rounds=rounds, messages=messages, job=job, run_token=item['run_token'])
        except BaseException as exc:
            if not isinstance(exc, Exception):
                # 线程被取消：留下 unknown，绝不冒充成功；审计失败不能顶掉取消。
                self._finish(job, item, meta, raw, "unknown", "执行被中断，状态未知，需核实",
                             [], 0, 0, started, reason="执行被中断")
                raise
            self._finish(job, item, meta, raw, "error", f"分身出错了（{type(exc).__name__}）",
                         [], 0, 0, started, reason="think_exception")
            return
        result = str(thought.text or "").strip()
        calls = list(getattr(thought, "calls", None) or ())
        tool_count = len(calls)
        actual_rounds = getattr(thought, "rounds", 0)
        if type(actual_rounds) is not int or actual_rounds < 0:
            actual_rounds = 0
        next_conversation = _clean_conversation(getattr(thought, "conversation", None))
        if not next_conversation:
            # 没有会话的 think（测试/降级）只记显式问与答，不编造工具历史。
            next_conversation = list(conversation) + [{"role": "user", "content": text}]
            if result:
                next_conversation.append({"role": "assistant", "content": result})
        requested = job.stop.is_set()
        if not self._active():
            status = "unknown"
            note = "插件已重载，执行状态未知，需核实"
        elif bool(getattr(thought, "stopped", False)) or requested:
            status = "stopped"
            note = "分身已按要求停止" if requested else "分身执行被中断"
        elif getattr(thought, "error", None):
            status = "error"
            note = "分身未完成"
            result = f"分身未完成：{thought.error}"
        elif not result or getattr(thought, "reasoned_only", False):
            status = "error"
            note = "分身只想了没给出文字结论" if getattr(thought, "reasoned_only", False) else "分身没给出结论"
            result = f"（{note}；它调了 {tool_count} 次工具）"
        else:
            status = "done"
            note = ""
        if status in ("stopped", "unknown") and tool_count:
            note += f"；停止前已调用 {tool_count} 次工具，在途副作用以工具回执为准"
        self._finish(job, item, meta, raw, status, result, next_conversation,
                     actual_rounds, tool_count, started, reason=note)

    def _call_think(self, text: str, *, child, rounds: int | None, messages: list[dict[str, Any]],
                    job, run_token: str) -> Any:
        from zhuniao import brain

        allowed = frozenset(child.grants)

        def checkpoint(_name: str) -> None:
            child.budget.check()
            current, _ = _meta_load(job.jid)
            if current is None or current.get('run_token') != run_token:
                raise brain.ThinkStopped('子会话所有权已失效')
            if job.stop.is_set():
                raise brain.ThinkStopped("子代理已请求停止")
            if not self._active():
                raise brain.ThinkStopped("插件代际已关闭")
            if not all(child.permits(spec) for spec in child.grants.values()):
                raise brain.ThinkStopped('父工具权限已撤销')

        kwargs: dict[str, Any] = dict(
            where_key="", uid="", purpose="子智能体", max_rounds=rounds,
            tool_filter=lambda name: name in allowed, context=child,
            return_conversation=True, checkpoint=checkpoint, messages=messages,
            shared_context=False, memory_block="",
            next_step_messages=lambda: _injected(job),
            conversation_checkpoint=lambda convo: self._save_conversation(job.jid, convo, run_token),
        )
        if self._think is not None:
            return self._think(text, **kwargs)
        return brain.think(text, **kwargs)

    def _save_conversation(self, jid: str, conversation: list[dict[str, Any]], run_token: str) -> None:
        """工具边界的完整会话落库：合并最新存档，只动 conversation，不覆盖停止标志。"""

        clean = _clean_conversation(conversation)
        if not clean:
            return
        saved = _update(jid, lambda meta: {**meta, "conversation": clean}
                        if meta.get('run_token') == run_token and _status(meta) in _LIVE_STATUSES else None)
        if saved is None:
            raise RuntimeError('子代理会话保存冲突，禁止继续新动作')

    def _finish(self, job, item: dict[str, Any], meta: dict[str, Any], raw: str, status: str,
                result: str, conversation: list[dict[str, Any]], rounds: int, tool_count: int,
                started: float, *, reason: str = "") -> bool:
        """存档 CAS 与 jobs/tasks 回执同一事务；抢不到就整笔不写，绝不覆盖。"""

        from zhuniao import mirror_projection, tasks

        jid = job.jid
        if status == "done" and not self._active():
            status, reason = "unknown", "插件已重载，完成状态未知，需核实"
        seconds = round(time.monotonic() - started, 1) if started else 0.0
        stored = False
        for _attempt in range(4):
            # 会话可能被 conversation_checkpoint 推进过：以最新存档为基线合并，
            # 不能拿本轮开跑时的旧原文无条件覆盖别人刚写的字段。
            meta_latest, raw_latest = _meta_load(jid)
            if meta_latest is None:
                break
            token = meta.get('run_token')
            if (meta_latest.get('run_token') != token or
                    meta_latest.get('round') != meta.get('round') or
                    meta_latest.get('owner') != meta.get('owner') or
                    meta_latest.get('where') != meta.get('where')):
                break
            if status == 'done' and (_status(meta_latest) == 'stopping' or job.stop.is_set()):
                status = 'stopped'
                reason = reason or '已请求停止'
            if not conversation:
                conversation = _clean_conversation(meta_latest.get('conversation'))
            nxt = dict(meta_latest)
            nxt["status"] = status
            nxt["result"] = str(result or "")
            nxt["conversation"] = list(conversation or [])
            nxt["round"] = int(meta_latest.get("round") or 0)
            nxt["tool_count"] = int(tool_count or 0)
            nxt["reason"] = str(reason or "")
            nxt["version"] = int(meta_latest.get("version") or 0) + 1
            nxt["updated_ms"] = _now_ms()
            with mirror_projection.write_scope() as writer:
                if not _meta_save(jid, nxt, raw_latest, writer=writer):
                    continue
                tasks.close_delegate(jid, _JOB_STATUS[status], nxt["result"],
                                     int(rounds or 0), seconds, _batch=writer)
                stored = True
            break
        if not stored:
            self._notify_failure(jid, item.get("parent"), "存档写入冲突，结论没有落库，任务状态未动；需人工核实",
                                 "archive_conflict")
            return False
        subagent_runtime.notify(dict(
            jid=jid, tid=str(nxt.get("tid") or ""), owner=str(nxt.get("owner") or ""),
            where=str(nxt.get("where") or ""), status=status,
            result=truncate(nxt["result"], 2000), version=nxt["version"],
            round=nxt["round"], tool_count=nxt["tool_count"], reason=nxt["reason"],
            parent=item.get("parent"), active=self._active, task=str(nxt.get("task") or "")))
        return True

    def _notify_failure(self, jid: str, parent, text: str, reason: str) -> None:
        """本轮没跑/没落库：固定 reason 记进回执，不无声吞掉。"""

        meta, _raw = _meta_load(jid)
        meta = meta or {}
        status = _status(meta) if meta else "unknown"
        if status not in ("stopped", "error", "unknown"):
            status = "unknown"
        subagent_runtime.notify(dict(
            jid=jid, tid=str(meta.get("tid") or ""), owner=str(meta.get("owner") or ""),
            where=str(meta.get("where") or ""), status=status, result=text,
            version=int(meta.get("version") or 0), round=int(meta.get("round") or 0),
            tool_count=int(meta.get("tool_count") or 0), reason=reason,
            parent=parent, active=self._active, task=str(meta.get("task") or "")))

    # ---------------------------------------------------------------- 内部
    def _active(self) -> bool:
        state = getattr(self.ctx, "state", None) if self.ctx is not None else None
        return state is None or state == "ACTIVE"

    def _close_quietly(self, jid: str, status: str, result: str) -> None:
        from zhuniao import tasks

        try:
            tasks.close_delegate(jid, status, result, 0, 0.0)
        except Exception:  # noqa: BLE001 - 收尾失败不能顶掉正在返回的结果
            log.exception("子代理收尾失败（%s）", jid)

    def _mark_quietly(self, jid: str, status: str, reason: str) -> None:
        try:
            _mark_status(jid, status, reason)
        except Exception:  # noqa: BLE001
            log.exception("子代理状态落库失败（%s）", jid)

    def reconcile(self) -> None:
        """插件装载时一次：只修旧进程残留的 live 存档，不碰本进程仍 live 的线程。"""

        from zhuniao import db, mirror_projection, tasks

        prefix = _META_PREFIX
        rows = db.rows("SELECT key, value FROM meta WHERE key LIKE ?", (prefix + "%",))
        for row in rows:
            key = str(row.get("key") or "")
            if not key.startswith(prefix):
                continue
            jid = key[len(prefix):]
            if not _JID_RE.match(jid) or subagent_runtime.live(jid) is not None:
                continue
            try:
                meta = json.loads(row.get("value") or "")
            except (TypeError, ValueError):
                continue  # 损坏：看板会标 unknown，不去猜
            if not isinstance(meta, dict) or _status(meta) not in _LIVE_STATUSES:
                continue
            reason = "进程重启后没有对应的后台线程，执行状态未知，需核实"
            with mirror_projection.write_scope() as writer:
                if not _mark_status(jid, "unknown", reason, only_live=True, writer=writer):
                    continue
                tasks.close_delegate(jid, "unknown", reason, 0, 0.0, _batch=writer)

    # ---------------------------------------------------------------- 登记
    def get_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "名字": "spawn_subagent",
                "说明": "登记任务并在后台派出分身，立即返回 jid；结论出来会作为内部回执交给你。默认研究型只读，不能下载、命令、外发或改文件。要它改工作目录里的文件，必须显式传 tools 点名工作区文件工具（父上下文已授权才有效）。已有start_task任务时必须传tid复用；回执不等于原始目标完成，核验后再finish_task。要追问同一个分身用message_subagent，不要重复派。",
                "参数": [
                    {"名字": "任务", "type": "string", "说明": "要分身干的事，写具体", "必填": True},
                    {"名字": "背景", "type": "string", "说明": "分身不知道的当前聊天前情（可选）"},
                    {"名字": "轮数上限", "type": "int", "说明": "最多几轮工具调用，默认 8"},
                    {"名字": "tid", "type": "string", "说明": "已有任务编号；必须属于当前委托人和会话，空则自动登记"},
                    {"名字": "tools", "type": "array", "说明": "可选：非空字符串数组，只给这些工具；不传才默认研究三项（current_time、web_search、web_read），空数组或字符串不合法。名单里任何一项父上下文此刻没有（含研究项）都整次拒绝，不静默缩。要改文件须显式写 read_file、write_file、edit_file 等，且父必须有授权。"},
                ],
                "处理": self.spawn_subagent,
                "分栏": "帮手",
            },
            {
                "名字": "message_subagent",
                "说明": "接着问同一个分身：它正在跑就排队（本轮跑完、到工具边界时处理），空闲就后台续接同一份会话存档，结论仍走内部回执。工具范围按存档重建，撤销或过期即拒绝续聊。回执仍不等于原始目标完成。只用于追问，不要用它重复建任务；跨委托人或跨会话一律拒绝。",
                "参数": [
                    {"名字": "jid", "type": "string", "说明": "spawn_subagent 返回的子会话编号（sa 开头的 34 位）", "必填": True},
                    {"名字": "message", "type": "string", "说明": "要追问的内容，写具体", "必填": True},
                    {"名字": "轮数上限", "type": "int", "说明": "这一轮最多几轮工具调用，默认 8", "default": 8},
                ],
                "处理": self.message_subagent,
                "分栏": "帮手",
            },
            {
                "名字": "read_subagent",
                "说明": "只读查看某个子会话的最新结论和状态（结论最多 2000 字），不返回完整对话。跨委托人或跨会话一律视为不存在。",
                "参数": [
                    {"名字": "jid", "type": "string", "说明": "spawn_subagent 返回的子会话编号（sa 开头的 34 位）", "必填": True},
                ],
                "处理": self.read_subagent,
                "分栏": "帮手",
            },
            {
                "名字": "stop_subagent",
                "说明": "停止一个还没结束的子会话：只发停止信号，不假装已经停干净；后台线程没停时状态会先显示 stopping。停止前已产生的副作用以工具回执为准。",
                "参数": [
                    {"名字": "jid", "type": "string", "说明": "spawn_subagent 返回的子会话编号（sa 开头的 34 位）", "必填": True},
                ],
                "处理": self.stop_subagent,
                "分栏": "帮手",
            },
        ]
