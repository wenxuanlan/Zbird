"""持续观察的工具入口。试跑只解释合成材料，不取数、不写基线。"""

from hashlib import sha256
import json

from .. import execution, work_events, work_grants
from . import Param, TOOLS, register


def _require(ctx, name, handler):
    spec = ctx.grants.get(name)
    if (not spec or TOOLS.get(name) is not spec or spec.handler is not handler
            or spec.source != handler.__module__ or not ctx.permits(spec)):
        raise ValueError(f"本轮没有内置 {name} 权限。")


def _authorize(ctx, row, *, reading=False):
    """展开时按实际取数版本重新核对，不能借新规则读旧来源的结果。"""
    from .. import observation_program
    from . import net, workspace

    if "workspace_key" in row and row["workspace_key"] != observation_program.workspace_key():
        raise ValueError("观察不属于当前工作区。")
    source = row.get("source_ref")
    remote = isinstance(source, str) and source.startswith("https://")
    if remote:
        _require(ctx, "web_read", net.web_read)
        if reading:
            observation_program.validate_source(source)
    if not remote or row.get("script_path"):
        _require(ctx, "read_file", workspace.read_file)


def _receipt(row):
    return {key: row[key] for key in ("observation_id", "rule_revision", "id", "revision", "run_id",
                                      "skill_id", "skill_revision", "skill_available")
            if key in row}


def _binding(row):
    if not row.get("skill_id"):
        return ""
    status = "可用" if row["skill_available"] else "不可用"
    return f" 技能={row['skill_id']} v{row['skill_revision']} {status}"


def _page(action, data, meta, offset, page_version):
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # 即使规则版本不变，后台仍可能推进基线。可变详情和重跑的样例只拼接同版页。
    if action != "result":
        version = sha256(encoded.encode()).hexdigest()
        if offset and version != page_version:
            raise ValueError("续读缺少 page_version 或内容已变，请从头重读。")
        meta["page_version"] = version
    if offset >= len(encoded):
        raise ValueError("offset 超出范围，请从头重读。")
    end = min(len(encoded), offset + 2800)
    text = encoded[offset:end]
    meta["next_offset"] = end if end < len(encoded) else None
    if end < len(encoded):
        text += f"\n尚未读完。保持 {action} 其他参数不变，续读 offset={end}"
        if "page_version" in meta:
            text += f", page_version={meta['page_version']}"
    return {"ok": True, "text": text, "payload": meta}


def _rule_summary(row):
    state = "active"
    if row["revision"] != row["current_revision"]:
        state = f"旧版，未绑定当前意向 v{row['current_revision']}"
    elif row["intention_state"] != "active":
        state = "意向已暂停" if row["intention_state"] == "paused" else "意向已结束"
    elif row["state"] == "paused":
        state = "规则已暂停"
    status = row["last_run_status"] or "本版还未运行"
    if state == "active":
        if row["last_success_ms"] is None:
            status += " 待基线"
        if row["next_due_ms"] is not None:
            status += f" 下次={row['next_due_ms']}"
    if row["last_event_status"]:
        status += f" 最近线索={row['last_event_kind']}/{row['last_event_status']}"
    return (f"{row['observation_id']} v{row['rule_revision']} {state} {row['mode']} "
            f"意向={row['id']} v{row['revision']} 最近运行={status}{_binding(row)}")


def _list(action, rows, offset, limit, meta):
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("limit 请填 1–10 的整数。")
    if offset and offset >= len(rows):
        raise ValueError("offset 超出列表。")
    page = rows[offset:offset + limit]
    if action == "list":
        lines = ["观察摘要，get 可查来源、程序和基线。"]
        if trial := meta.get("trial"):
            from ..observation_program import diagnostic_text
            result = "通过" if trial["status"] == "ok" else "失败"
            lines.append(f"意向 v{trial['revision']} 最近试跑{result}（{trial['updated_ms']}），试跑不登记规则。"
                         + diagnostic_text(trial.get("diagnostic")))
        lines.extend(_rule_summary(row) for row in page)
    else:
        lines = ["最近至多 100 次运行摘要，result 可用 run_id 展开。"]
        for row in page:
            lines.append(f"{row['run_id']} v{row['rule_revision']} {row['status']} "
                         f"排期={row['scheduled_ms']} 耗时(ms)={row['elapsed_ms']}")
    end = offset + len(page)
    if not page:
        lines.append("没有登记观察规则。" if action == "list" else "没有记录。")
    if end < len(rows):
        lines.append(f"还有更多。保持 {action} 筛选条件，续读 offset={end}")
    meta.update(items=[_receipt(row) for row in page], next_offset=end if end < len(rows) else None)
    return {"ok": True, "text": "\n".join(lines), "payload": meta}


def _test(trial, script_path, text, offset, page_version):
    from .. import observation_program, observations as store

    # 首次执行的回执与是否绑定意向无关；只有已绑定的试跑才另存到意向摘要。
    if not isinstance(text, str) or not text:
        return {"ok": False, "text": "试跑准备失败：请用 text 提供合成输入。", "payload": trial or None}
    executing = False
    try:
        program, version = observation_program.load_program(script_path)
        with work_events.observation_script("trial", trial):
            executing = True
            value = observation_program.evaluate(program, text)
    except ValueError as exc:
        payload = dict(trial)
        message = "未取得有效结果。" if executing else "请核对工作区脚本的相对路径、可读性和 UTF-8 编码。"
        if isinstance(exc, observation_program.StepError):
            d = exc.diagnostic
            payload["diagnostic"] = d
            message = observation_program.diagnostic_text(d)
            if d["expected"] == "文本" and d["actual"] == "列表":
                message += ' 若只取首项，先用 {"op":"get","path":[0]}；要处理多项则保留列表。'
        elif isinstance(exc, observation_program.InputError):
            executing = False
            message = str(exc)
        if not offset and executing:
            payload["trial_status"] = "failed"
            store.record_trial(trial, ok=False, diagnostic=payload.get("diagnostic"))
        phase = "试跑" if executing else "试跑准备"
        return {"ok": False, "text": f"{phase}失败：{message}", "payload": payload or None}
    page = _page("test", value, {**trial, "script_version": version}, offset, page_version)
    if not offset:
        page["payload"]["trial_status"] = "passed"
        store.record_trial(trial, ok=True)
    return page


def _save(ctx, rule, expected_revision):
    from .. import observations as store

    if not isinstance(rule, dict) or type(expected_revision) is not int:
        raise ValueError("save 需要 rule 和整数 expected_revision。")
    current = store.get(rule["observation_id"]) if "observation_id" in rule else None
    if "observation_id" in rule and not current:
        raise ValueError("没有这项观察。")
    if current and current["rule_revision"] != expected_revision:
        result = {"conflict": True, "current": current}
    else:
        proposed = {**(current or {}), **rule}
        if "skill_id" in rule and "script_path" not in rule:
            proposed["script_path"] = ""  # 改用已存快照，不读取旧程序文件；仍核对取数来源。
        # 仅暂停不读取材料；即使取数能力已失效，仍可撤回已登记的规则。
        pause_only = current and rule.keys() == {"observation_id", "state"} and rule["state"] == "paused"
        if not pause_only:
            _authorize(ctx, proposed)
        result = store.save(rule, expected_revision=expected_revision, source=f"model:{ctx.actor}@{ctx.where_key}")
    if result.get("conflict"):
        return {"ok": False, "text": "规则已改动，请 get 重读后再编辑。", "error_code": "revision_conflict",
                "payload": {"current": _receipt(result["current"])}}
    return {"ok": True, "text": f"观察已保存：{result['observation_id']} v{result['rule_revision']} "
            f"{result['state']}{_binding(result)}。",
            "payload": _receipt(result)}


@register(
    "observations", "定期观察固定来源的变化，为意向提供新线索。\n"
    "绑定意向的 event 条件。test 仅试样本，save 才登记定期检查；首次通常只建基线。"
    'list 加 id 可查试跑与正式运行。取数方法见 read_method {"name":"attention"}。',
    [
        Param("action", "string", "list 规则摘要，get 详情，save 登记或修订，test 试跑，runs 运行摘要，result 展开。",
              required=True, enum=("list", "get", "save", "test", "runs", "result")),
        Param("id", "string", "list 按意向编号筛选。test 调试已有关注事项时可填其意向编号。"),
        Param("observation_id", "string", "get、runs 的观察编号。"),
        Param("run_id", "string", "result 的运行编号。"),
        Param("rule", "object", "save 新建要有意向 id、revision、event 的 condition_id、source_ref（工作区相对路径"
              "或已授权 HTTPS 地址）、interval_ms。可选 script_path，或同时填 skill_id、skill_revision "
              "绑定 skills 的已验证版本。改回普通程序填 script_path，空串按完整 JSON 比较。"
              "另可填 mode(fact/semantic)、initial、next_due_ms、state(active/paused)。修订传 observation_id 和改动字段。"),
        Param("expected_revision", "int", "save 新建填 0，修订填 rule_revision。"),
        Param("script_path", "string", "test 用工作区 JSON 程序相对路径；留空直接解析 JSON。"),
        Param("text", "string", "test 的合成输入，不访问真实来源。"),
        Param("limit", "int", "list、runs 每页 1–10 条，默认 6。"),
        Param("offset", "int", "用回执提示的下一位置续读。"),
        Param("page_version", "string", "get、test 续读时传上页给出的内容版本。"),
    ],
    scope="记忆",
)
def observations(action: str, id: str = "", observation_id: str = "", run_id: str = "",
                 rule: dict | None = None, expected_revision: int | None = None, script_path: str = "",
                 text: str = "", offset: int = 0, limit: int = 6, page_version: str = "") -> dict:
    from .. import intentions, observations as store
    from . import workspace

    trial = {}
    try:
        ctx = execution.current()
        if ctx is None:
            raise ValueError("缺少执行来源。")
        if action == "test" and id != "":
            intent = intentions.get(id)
            if intent is None:
                raise ValueError("没有该意向，未试跑。")
            trial = {"id": intent["id"], "revision": intent["revision"]}
        work_grants.require(ctx.file_policy)
        if type(offset) is not int or offset < 0:
            raise ValueError("offset 请填非负整数。")
        if action == "test":
            if script_path:
                _require(ctx, "read_file", workspace.read_file)
            return _test(trial, script_path, text, offset, page_version)
        if action == "save":
            if observation_id or id or script_path:
                raise ValueError("save 请把观察编号、意向和脚本路径等字段放在 rule 中。")
            return _save(ctx, rule, expected_revision)
        if action == "list":
            summary = store.summary(id=id)
            return _list(action, summary.pop("items"), offset, limit, summary)
        if action not in ("get", "runs", "result"):
            raise ValueError("未知观察动作。")
        row = store.get_run(run_id) if action == "result" else store.get(observation_id)
        if row is None:
            raise ValueError("没有这条观察或运行。")
        _authorize(ctx, row, reading=True)
        if action == "runs":
            return _list(action, store.runs(observation_id, limit=100), offset, limit, _receipt(row))
        return _page(action, row, _receipt(row), offset, page_version)
    except (ValueError, work_grants.PolicyDenied) as exc:
        return {"ok": False, "text": str(exc), "payload": trial or None}


SPEC = TOOLS["observations"]
