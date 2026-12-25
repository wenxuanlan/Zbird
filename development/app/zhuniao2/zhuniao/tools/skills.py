"""技能的同一入口：方法按需展开，执行沿用本轮工具、检查点和回执。"""

import json
from contextlib import contextmanager
from contextvars import ContextVar

from .. import execution
from ..textutil import truncate
from . import Param, TOOLS, register
from .observations import _page, _require


def _receipt(row):
    fields = ("skill_id", "revision", "state", "selected_revision", "verification",
              "available", "missing", "script_version")
    return {key: row[key] for key in fields if key in row}


def _status(row):
    text = f"{row['skill_id']} v{row['revision']} {row['state']} {row['verification']}"
    if row["selected_revision"]:
        text += f" 已验证版={row['selected_revision']}"
    if row["missing"]:
        text += " 缺依赖=" + truncate("、".join(row["missing"]), 120)
    return text


def _find(page):
    lines = [f"找到 {page['total']} 项个人技能。read 查详情，history 查版本。"]
    for row in page["items"]:
        lines.append(f"{_status(row)}：{truncate(row['title'], 100)} · {truncate(row['purpose'], 200)}")
    if page["next_offset"] is not None:
        lines.append(f"保持 query，续读 offset={page['next_offset']}")
    meta = {**page, "items": [_receipt(row) for row in page["items"]]}
    return {"ok": True, "text": "\n".join(lines), "payload": meta}


_GUIDE = """【个人技能｜按需查阅】
经验记下这一次的经过，技能留给下一次。先 find 搜场景，read 看具体版本；有更好的办法就修订。没有必要把一次见闻写成技能。
save 新建用 expected_revision=0，record 填 title、purpose、scene，method 写做法与适用条件。experience_ids 列已有经验编号，可用 inspect_memory 查原记录；guide_name 引用规范方法，用 read_method 按需读。技能不改变原资料。更新在 record 里写 skill_id 和改动字段，expected_revision 填当前版本。
观察用 script_path + samples；通用执行用 workflow 数组，两者分开。workflow 依次执行，每步 id 唯一。工具参数可填常量或 {"$ref":"input.字段"}、{"$ref":"前步id.payload.字段"}。只引用已走过的步骤；前步 text 为工具回执。可用 current_time、list_directory、glob_files、search_files、read_file、write_file、list_image_models、generate_image、send_image、send_message；工具按当前权限运行。读文件的 payload.lines 是这一页，truncated 为真还有后文。
绘图前用 list_image_models 选模型与兼容的 LoRA。下面的 record 将本次生成的图片直接发到本次选择的地址：
{"title":"画贺图并发图","purpose":"给选定的人制作贺图","workflow":[{"id":"draw","tool":"generate_image","args":{"prompt":{"$ref":"input.prompt"},"image_model":{"$ref":"input.model"},"loras":{"$ref":"input.loras"}}},{"id":"post","tool":"send_image","args":{"where":{"$ref":"input.where"},"path":{"$ref":"draw.payload.path"}}}]}
收件地址只用 {"$ref":"input.where"}，在这次 inputs 里填具体的 group:群号、private:QQ号或本机私密对话 local:desktop。桌面私密附件原件不能直接外发。选择 run 就会实际执行全部连续动作。
先 test：给 record 加 trial，例如 {"input":{"where":"private:123","prompt":"竹林","model":"anima","loras":["sample"]},"mock":{"draw":{"ok":true,"payload":{"path":"a.png"}},"post":{"ok":true,"emitted":true}}}，只模拟，不真实操作。试跑不是实发凭据。
判断和分支：{"id":"diff","if":{"left":{"$ref":"a.payload.sha256"},"equals":{"$ref":"b.payload.sha256"}},"then":"end","else":"judge"} 只向后跳，end 结束。{"id":"judge","ask":"报告写什么？","data":{"$ref":"b.payload.lines"}} 会停下来交给你；用 resume 传 answer 对象，后续可引用 {"$ref":"judge.content"}；试跑填 trial.answers.judge。
run 填 skill_id、revision、inputs、request_id。相同动作重查用同一个 request_id，新的执行另取编号。runs 看当前执行主体的记录；status 传 run_id 看进度；waiting 时 resume 填 run_id、当前 step、这次继续的新 request_id、answer。取消等待用 cancel。已发送的步骤不会撤回；结果未知时先核对，不重跑。"""

# 仅由主会话在分发已授权的 skills 时绑定，模型参数不能提供执行器。
_host = ContextVar("skill_host", default=None)
_step = ContextVar("skill_step", default=None)


def is_step(spec):
    """子步骤沿用技能的审计范围：记动作、耗时和成败，不展开参数与材料。"""
    return spec is not None and _step.get() is spec


@contextmanager
def bind_host(dispatch, checkpoint):
    token = _host.set((dispatch, checkpoint))
    try:
        yield
    finally:
        _host.reset(token)


def _run(action, ctx, *, offset, page_version, **params):
    from .. import skill_runs
    from ..outbound_gate import current_operation
    from . import call_spec

    if offset and action not in ("status", "runs"):
        raise ValueError("续读请用 status 或 runs，执行不分页。")
    delegate, checkpoint = _host.get() or (call_spec, None)

    def dispatch(spec, args, *, context):
        token = _step.set(spec)
        try:
            return delegate(spec, args, context=context)
        finally:
            _step.reset(token)

    def check():
        ctx.budget.check()
        token = current_operation()
        if token is not None:
            token.gate.check(token)
        if not ctx.permits(SPEC) or TOOLS.get("skills") is not SPEC:
            raise ValueError("本次技能调用权限已变。")
        if checkpoint is not None:
            checkpoint()

    try:
        result = skill_runs.execute(action, ctx=ctx, dispatch=dispatch, check=check, **params)
    except PermissionError:
        return {"ok": False, "text": "工作区已变更或缺少当前工具权限，未启动动作。",
                "error_code": "execution_capability_denied"}
    if action in ("status", "runs"):
        return _page(action, result, dict(result), offset, page_version)
    state = result["status"]
    note = f"运行 {result['run_id']} · {state} · 步骤 {result.get('step') or '—'}。"
    if result.get("replayed"):
        note += "本次只返回记录，没有重复执行。"
    if result.get("emitted"):
        note += "这次运行中有内容已发送。"
    if state == "waiting":
        note += "查看问题和材料后，用 resume 传当前 step 和 answer，或用 cancel 结束。"
    elif state == "unknown":
        note += "结果未知，先核对，不重跑。"
    # 执行回执即使过长也不能靠再次调用来翻页。
    detail = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    text = note + "\n" + truncate(detail, 2750, "…用 status 和 run_id 查完整记录。")
    out = {"ok": state not in ("failed", "unknown"), "text": text, "payload": result,
           "emitted": result.get("just_emitted") is True}
    if result.get("error_code") in execution.UNKNOWN_CODES:
        out.update(ok=False, error_code=result["error_code"], status="unknown")
    return out


@register(
    "skills", "技能：复用文字方法或执行流程。\n"
    "经验记这次的经过，技能给下次用。先 find 查找、read 读具体版本。"
    '用 {"action":"guide"} 看编写、分支、绘画发送示例；test 模拟，run 实际执行，可能外发。',
    [
        Param("action", "string", "find 搜索，read 详情，history 历史，guide 教程，save 保存，test 模拟，"
              "run 执行，resume 回答判断点，cancel 结束等待，runs 查列表，status 查一次运行。",
              required=True, enum=("find", "read", "save", "test", "history", "guide",
                                   "run", "resume", "cancel", "status", "runs")),
        Param("query", "string", "find 按关键词查找，留空列全部。"),
        Param("skill_id", "string", "read、history、run 的技能编号；runs 可按此筛选。"),
        Param("revision", "int", "run 指定技能版本；read 省略读最新版。"),
        Param("record", "object", "save/test：title、purpose，选填 scene、method、experience_ids、guide_name、"
              "inputs、outputs、dependencies。workflow 步骤与 trial 模拟用 guide 看示例；观察取数另用 "
              "script_path 和 samples:[{text,expected}]。修改写 skill_id 和改动字段；state=disabled/active "
              "停用或恢复；restore_revision 另存旧版。"),
        Param("expected_revision", "int", "save 新建填 0，修订填读到的最新版本；test 可填草稿基于的版本。"),
        Param("inputs", "object", "run 本次输入；发送填 where 为本次选定的具体地址。"),
        Param("request_id", "string", "run、resume 每次新动作给新编号；重查同一次动作沿用原编号。"),
        Param("run_id", "string", "status、resume、cancel 指定运行。"),
        Param("step", "string", "resume 填当前等待的判断点 id。"),
        Param("answer", "object", "resume 给当前判断点的结果，按方法约定填写。"),
        Param("offset", "int", "按回执的下一位置续读。"),
        Param("page_version", "string", "续读明细填上页内容版本。"),
    ],
    scope="记忆",
)
def skills(action: str, query: str = "", skill_id: str = "", revision: int | None = None,
           record: dict | None = None, expected_revision: int | None = None,
           offset: int = 0, page_version: str = "", inputs: dict | None = None,
           request_id: str = "", run_id: str = "", step: str = "", answer: dict | None = None) -> dict:
    from .. import skills as store
    from . import workspace

    try:
        ctx = execution.current()
        if ctx is None:
            raise ValueError("缺少执行上下文。")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset 请填非负整数。")
        if action == "guide":
            return {"ok": True, "text": _GUIDE}
        if action in ("run", "resume", "cancel", "status", "runs"):
            return _run(action, ctx, skill_id=skill_id, revision=revision, run_id=run_id,
                        request_id=request_id, inputs=inputs, step=step, answer=answer,
                        offset=offset, page_version=page_version)
        if action == "find":
            return _find(store.find_skill(query, limit=5, offset=offset))
        if action == "read":
            row = store.read_skill(skill_id, revision)
            if row is None:
                raise ValueError("没有这项技能或版本。")
            return _page(action, row, _receipt(row), offset, page_version)
        if action == "history":
            rows = store.history(skill_id)
            if not rows:
                raise ValueError("没有这项技能。")
            return _page(action, rows, {"skill_id": skill_id}, offset, page_version)
        if action not in ("save", "test"):
            raise ValueError("未知技能动作。")
        if not isinstance(record, dict) or skill_id or revision is not None:
            raise ValueError("请提供 record；修订时把 skill_id 放在 record 内。")
        if record.get("script_path"):
            _require(ctx, "read_file", workspace.read_file)
        if action == "test":
            trial = store.trial(record, expected_revision=expected_revision)
            if trial.get("conflict"):
                return {"ok": False, "text": "技能已被修改，未试跑。请 read 重读。", "error_code": "revision_conflict"}
            return _page(action, trial, _receipt(trial), offset, page_version)
        saved = store.save(record, expected_revision=expected_revision, source=f"model:{ctx.actor}@{ctx.where_key}")
        if saved.get("conflict"):
            return {"ok": False, "text": "技能已被修改，请 read 重读后再编辑。", "error_code": "revision_conflict",
                    "payload": {"current": _receipt(saved["current"])}}
        return {"ok": True, "text": f"技能已保存：{_status(saved)}。{saved['result']}",
                "payload": _receipt(saved)}
    except ValueError as exc:
        return {"ok": False, "text": str(exc)}


SPEC = TOOLS["skills"]
