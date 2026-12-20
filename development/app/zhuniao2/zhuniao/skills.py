"""版本化个人方法；合成流程与已验证的观察脚本是不同的入口。"""
from __future__ import annotations

import json
import sqlite3
from uuid import uuid4

from . import db, method_guides, observation_program, skill_search, tools
from .textutil import now_ms as _now, truncate

_TEXT = ("title", "purpose", "scene", "inputs", "outputs", "method", "guide_name", "script_path")
_FIELDS = {*_TEXT, "skill_id", "dependencies", "samples", "state", "restore_revision",
           "experience_ids", "workflow", "trial"}
_SNAPSHOT = ("inputs", "outputs", "method", "guide_name", "guide_version", "script_path",
             "script_version", "program", "samples", "saved_state", "experience_ids", "workflow", "trial",
             "declared_dependencies")
_SUMMARY = """v.skill_id,v.revision,v.title,v.purpose,v.verification,v.dependencies,
              s.state,s.selected_revision,coalesce(json_array_length(v.snapshot,'$.workflow'),0)>0 AS is_workflow"""
_JOIN = " FROM personal_skills s JOIN skill_versions v ON s.skill_id=v.skill_id"
_BINDING = _JOIN + """ WHERE s.skill_id=? AND v.revision=?
                       AND s.state='active' AND v.verification='passed'"""
_CURRENT = _JOIN + " AND s.revision=v.revision"


def _text(value, field, *, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{field} 请填{'非空' if required else ''}文本。")
    return value


def _number(value, minimum=1):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"版本、时间或分页位置请填不小于 {minimum} 的整数。")
    return value


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("请使用有效 JSON。") from exc


def _samples(items):
    if not isinstance(items, list) or len(items) > 16:
        raise ValueError("合成样本请填数组，最多 16 条。")
    for sample in items:
        if (not isinstance(sample, dict) or sample.keys() != {"text", "expected"}
                or not isinstance(sample["text"], str)):
            raise ValueError("每条样本需包含 text 文本和 expected JSON 值。")
    encoded = _json(items)
    if len(encoded.encode()) > observation_program.MAX_INPUT:
        raise ValueError("样本合计不能超过 1 MiB。")
    value = json.loads(encoded)
    if value != items:
        raise ValueError("样本须为 JSON。")
    return value


def _builtins(registry=None):
    # 只核对当前目录，不执行依赖，也不把目录中的工具授权给调用者。
    if registry is None:
        registry = tools.tool_snapshot()
    return {name for name, spec in registry.items()
            if spec.owner is None and spec.source.startswith(f"{__package__}.tools.")
            and spec.source == getattr(spec.handler, "__module__", None)}


def _dependency_names(registry, is_workflow):
    names = _builtins(registry)
    if is_workflow:
        from . import skill_flow, skill_runs

        names.difference_update(skill_flow.TOOLS)
        names.update(name for name in skill_flow.TOOLS if skill_runs.is_flow_tool(name, registry.get(name)))
    return names


def _missing(dependencies, names=None, *, is_workflow=False):
    if not dependencies:
        return []
    if names is None:
        names = _dependency_names(tools.tool_snapshot(), is_workflow)
    return [name for name in dependencies if name not in names]


def _availability(data, names=None, *, is_workflow=False):
    data["missing"] = _missing(data["dependencies"], names, is_workflow=is_workflow)
    data["available"] = (data["state"] == "active" and not data["missing"]
                         and (data["verification"] in ("passed", "notes")
                              or is_workflow and data["verification"] == "unknown"))
    return data


def read_skill(skill_id, revision=None) -> dict | None:
    """历史保留当时的方法和验证结果；开关、依赖与选版均看现在。"""
    _text(skill_id, "skill_id")
    if revision is not None:
        _number(revision)
    row = db.one("SELECT v.*,s.state,s.revision AS latest_revision,s.selected_revision" + _JOIN +
                 " WHERE s.skill_id=? AND v.revision=coalesce(?,s.revision)", (skill_id, revision))
    if not row:
        return None
    row.update(json.loads(row.pop("snapshot")))
    row["dependencies"] = json.loads(row["dependencies"])
    row.setdefault("experience_ids", [])
    row.setdefault("workflow", [])
    row.setdefault("trial", {})
    row.setdefault("declared_dependencies", row["dependencies"])
    if row["guide_name"]:
        row["guide_tool"] = "read_method"
    return _availability(row, is_workflow=bool(row["workflow"]))


def _summaries(rows):
    items = [dict(row) for row in rows]
    registry = tools.tool_snapshot() if any(row["dependencies"] != "[]" for row in items) else {}
    names = {is_workflow: _dependency_names(registry, is_workflow) for is_workflow in (False, True)}
    for row in items:
        row["dependencies"] = json.loads(row["dependencies"])
        is_workflow = row["is_workflow"] = bool(row["is_workflow"])
        _availability(row, names[is_workflow], is_workflow=is_workflow)
        del row["dependencies"]
    return items


def _matches(conn, query, words, *, active=False):
    where = " WHERE s.state='active' AND v.verification!='failed'" if active else " WHERE 1"
    rows = conn.execute("SELECT " + _SUMMARY + ",v.scene,v.updated_ms,"
                        "substr(json_extract(v.snapshot,'$.method'),1,2400) AS keywords" + _CURRENT + where)
    matched = []
    for row in rows:
        score = skill_search.rank(query, words, (row["title"], row["purpose"], row["scene"]), row["keywords"],
                                  partial=active)
        if score:
            matched.append(((-score, -row["updated_ms"], row["skill_id"]), row))
    matched.sort(key=lambda item: item[0])
    return [row for _, row in matched]


def find_skill(query="", *, limit=20, offset=0) -> dict:
    _text(query, "query", required=False)
    _number(offset, 0)
    if _number(limit) > 100:
        raise ValueError("每页最多 100 项。")
    query, words = skill_search.terms(query)
    with db.ro() as conn:
        conn.execute("BEGIN")
        if query:
            hits = _matches(conn, query, words)
            total = len(hits)
            rows = [{key: row[key] for key in row.keys() if key not in ("scene", "updated_ms", "keywords")}
                    for row in hits[offset:offset + limit]]
        else:
            total = conn.execute("SELECT count(*)" + _CURRENT).fetchone()[0]
            rows = conn.execute("SELECT " + _SUMMARY + _CURRENT +
                                " ORDER BY v.updated_ms DESC,v.skill_id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    end = offset + len(rows)
    return {"items": _summaries(rows), "total": total, "next_offset": end if end < total else None}


def suggestions(query: str, *, limit=2, context=None, where_key=None) -> str:
    """只给相关可用方法的编号、版本和标题。上下文调用还受来源与授权约束。"""
    if not isinstance(query, str) or limit <= 0:
        return ""
    query, words = skill_search.terms(query)
    if not query or not words:
        return ""
    try:
        registry = tools.tool_snapshot()
        if context is not None:
            if not can_suggest(context, where_key, registry=registry):
                return ""
        elif where_key is not None:
            return ""  # 没有可信执行来源，不能按调用者提供的会话取建议。
        available = {is_workflow: _dependency_names(registry, is_workflow) for is_workflow in (False, True)}
        with db.ro() as conn:
            rows = _matches(conn, query, words, active=True)
        lines = []
        current_workspace = None
        for row in rows:
            try:
                deps = json.loads(row["dependencies"])
            except (ValueError, TypeError, RecursionError):
                continue
            if not isinstance(deps, list) or any(not isinstance(name, str) or not name.strip() for name in deps):
                continue
            is_workflow = bool(row["is_workflow"])
            if (row["verification"] == "unknown" and not is_workflow) or _missing(deps, available[is_workflow]):
                continue
            if context is not None:
                if any(not context.permits(registry[name]) for name in deps):
                    continue
                if is_workflow and current_workspace is None:
                    from . import skill_runs

                    try:
                        skill_runs._scope(context, active=True)  # 同运行入口复核工作区，即使流程没有文件动作。
                    except (OSError, ValueError, RuntimeError):
                        current_workspace = False
                    else:
                        current_workspace = True
                if is_workflow and not current_workspace:
                    continue
            title = truncate(" ".join(row["title"].split()), 64)
            lines.append(f"相关技能：{row['skill_id']} v{row['revision']} {title}")
            if len(lines) >= min(limit, 2):
                break
        return "\n".join(lines)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return ""  # 搜索是辅助入口，不能劫持原对话。


def can_suggest(context, where_key, *, registry=None):
    if (context is None or context.memory_scope != "session"
            or (where_key is not None and where_key != context.where_key)):
        return False
    registry = tools.TOOLS if registry is None else registry
    spec = registry.get("skills")
    return bool(spec and spec.owner is None and spec.source == f"{__package__}.tools.skills"
                and spec.source == getattr(spec.handler, "__module__", None) and context.permits(spec))


def history(skill_id) -> list[dict]:
    rows = db.rows("SELECT " + _SUMMARY + ",v.source,v.updated_ms,v.result" + _JOIN +
                   " WHERE s.skill_id=? ORDER BY v.revision DESC", (_text(skill_id, "skill_id"),))
    return _summaries(rows)


def _verify(data):
    if not data["program"]:
        return "notes", "文字方法，未试跑。"
    if data["missing"]:
        return "unknown", "缺少依赖，未试跑。"
    if not data["samples"]:
        return "unknown", "需要至少一条合成样本。"
    for index, sample in enumerate(data["samples"], 1):
        try:
            actual = observation_program.evaluate(data["program"], sample["text"])
        except ValueError as exc:
            return "failed", f"样本 {index}：{exc}"
        # Python 的 True == 1，不能直接比较嵌套对象；有序 JSON 保留值的类型。
        if _json(actual) != _json(sample["expected"]):
            return "failed", f"样本 {index} 的结果与预期不符。"
    return "passed", f"通过 {len(data['samples'])} 条样本。"


def _previous(record):
    if not isinstance(record, dict) or record.keys() - _FIELDS:
        raise ValueError("请核对个人技能的可编辑字段。")
    if "skill_id" not in record:
        return None
    old = read_skill(record["skill_id"])
    if not old:
        raise ValueError("没有这项技能；新建时无需 skill_id。")
    return old


def _experience_ids(items):
    if not isinstance(items, list) or len(items) > 100:
        raise ValueError("experience_ids 请填经验编号整数数组，最多 100 个。")
    ids = list(dict.fromkeys(_number(value) for value in items))
    if ids:
        existing = db.rows("SELECT id FROM experiences WHERE id IN (" + ",".join("?" for _ in ids) + ")", ids)
        if len(existing) != len(ids):
            raise ValueError("experience_ids 含不存在的经验编号。")
    return ids


def _workflow(data):
    workflow = data["workflow"]
    trial = data["trial"]
    if not isinstance(workflow, list) or not isinstance(trial, dict):
        raise ValueError("workflow 请填 JSON 节点数组，trial 请填 JSON 对象。")
    if workflow and data["script_path"]:
        raise ValueError("workflow 和观察 script_path 不可同时使用。")
    if trial and not workflow:
        raise ValueError("trial 只能用于 workflow。")
    if not workflow:
        return []
    from . import skill_runs
    for key in ("workflow", "trial"):
        encoded = _json(data[key])
        if len(encoded.encode()) > observation_program.MAX_INPUT:
            raise ValueError(f"{key} 不能超过 1 MiB。")
        decoded = json.loads(encoded)
        if decoded != data[key]:
            raise ValueError(f"{key} 须为 JSON。")
        data[key] = decoded
    names = skill_runs.validate(data["workflow"])
    if trial:
        data["simulation"] = skill_runs.simulate(data["workflow"], data["trial"])
    return names


def _prepare(record, old, *, explicit_trial=False):
    if "restore_revision" in record:
        if record.keys() != {"skill_id", "restore_revision"}:
            raise ValueError("选版时只填 skill_id 和 restore_revision。")
        old = read_skill(record["skill_id"], _number(record["restore_revision"]))
        if not old:
            raise ValueError("没有这个技能版本。")
    data = dict(state="active", dependencies=[], samples=[], guide_version="", program=None, script_version="",
                experience_ids=[], workflow=[], trial={})
    data.update(old or {})
    data.update(record)
    for field in _TEXT:
        _text(data.setdefault(field, ""), field, required=field in ("title", "purpose"))
    if data["state"] not in ("active", "disabled"):
        raise ValueError("state 请填 active 或 disabled。")
    dependencies = record.get("dependencies", data.get("declared_dependencies", data["dependencies"]))
    if not isinstance(dependencies, list):
        raise ValueError("dependencies 请填工具名数组。")
    data["declared_dependencies"] = list(dict.fromkeys(_text(name, "工具名") for name in dependencies))
    if "experience_ids" in record:
        data["experience_ids"] = _experience_ids(data["experience_ids"])
    if "samples" in record:
        data["samples"] = _samples(data["samples"])
    if "guide_name" in record:
        name = data["guide_name"]
        data["guide_version"] = method_guides.read_guide(name)["version"] if name else ""
    names = _workflow(data)
    if "script_path" in record:
        path = data["script_path"]
        data["program"], data["script_version"] = observation_program.load_program(path) if path else (None, "")
    if not (data["method"].strip() or data["guide_name"] or data["program"] or data["workflow"]):
        raise ValueError("请提供文字方法、规范方法名、观察程序路径或工作流。")
    data["dependencies"] = list(dict.fromkeys(data["declared_dependencies"] + names))
    data["missing"] = _missing(data["dependencies"], is_workflow=bool(data["workflow"]))
    if data["workflow"]:
        simulation = data.get("simulation")
        verification, result = "unknown", "工作流尚无合成试跑；是否能实跑取决于当前工具授权。"
        if simulation is not None:
            status = simulation.get("status")
            if status == "completed":
                result = "合成工作流试跑完成，未执行真实工具。"
            elif status == "waiting":
                result = "合成工作流试跑停在判断点，未执行真实工具。"
            else:
                verification, result = "failed", "合成工作流试跑未完成，未执行真实工具。"
    elif (not explicit_trial and data["program"] and old and not data["missing"]
          and record.keys() <= {"skill_id", "inputs", "outputs", "scene", "experience_ids"}):
        verification, result = old["verification"], old["result"]
    else:
        verification, result = _verify(data)
    data["verification"], data["result"] = verification, result
    return data


def trial(record: dict, *, expected_revision: int | None = None) -> dict:
    """验证草稿或已保存的固定版本，不写入修订。"""
    old = _previous(record)
    if expected_revision is not None and _number(expected_revision, 0) != (old["revision"] if old else 0):
        return {"conflict": True}
    data = _prepare(record, old, explicit_trial=True)
    return {k: data[k] for k in ("verification", "result", "missing", "script_version", "simulation") if k in data}


def save(record: dict, *, expected_revision: int, source: str, now_ms=None) -> dict:
    """程序装载、试跑、依赖核对都先完成，写事务内复核版本并原子交接。"""
    _number(expected_revision, 0)
    _text(source, "source")
    stamp = _number(_now() if now_ms is None else now_ms, 0)
    old = _previous(record)
    if old and old["revision"] != expected_revision:
        return {"conflict": True, "current": old}
    if not old and expected_revision:
        raise ValueError("新建请用版本 0，修改需提供 skill_id。")
    data = _prepare(record, old)
    key = old["skill_id"] if old else uuid4().hex
    rev = expected_revision + 1
    selected = old["selected_revision"] if old else None
    if data["state"] == "active" and data["verification"] == "passed":
        selected = rev
    data.update(skill_id=key, revision=rev, selected_revision=selected, saved_state=data["state"],
                source=source, updated_ms=stamp, expected=expected_revision)
    data["snapshot"] = _json({k: data[k] for k in _SNAPSHOT})
    data["dependencies"] = _json(data["dependencies"])
    with db.tx() as conn:
        if old:
            updated = conn.execute("""UPDATE personal_skills SET revision=:revision,state=:state,
                selected_revision=:selected_revision WHERE skill_id=:skill_id AND revision=:expected""", data)
            conflict = updated.rowcount != 1
        else:
            conn.execute("""INSERT INTO personal_skills(skill_id,revision,state,selected_revision)
                            VALUES(:skill_id,:revision,:state,:selected_revision)""", data)
            conflict = False
        if not conflict:
            conn.execute("""INSERT INTO skill_versions(skill_id,revision,title,purpose,scene,dependencies,
                                snapshot,verification,result,source,updated_ms)
                            VALUES(:skill_id,:revision,:title,:purpose,:scene,:dependencies,
                                   :snapshot,:verification,:result,:source,:updated_ms)""", data)
            if old and old["state"] == "active" and data["state"] == "disabled":
                from . import observations
                observations.disable_skill(conn, key, stamp)
    if conflict:
        return {"conflict": True, "current": read_skill(key)}
    return read_skill(key, rev)


def binding(skill_id, revision) -> dict:
    data = read_skill(skill_id, _number(revision))
    if not data or not data["available"] or data["verification"] != "passed" or not data["program"]:
        raise ValueError("请选择已启用、依赖齐全且试跑通过的程序版本。")
    return data


def binding_available(skill_id, revision) -> bool:
    """展示和作业复核只读绑定条件，不加载程序、方法或样本。"""
    dependencies = db.scalar("SELECT v.dependencies" + _BINDING,
                             (_text(skill_id, "skill_id"), _number(revision)))
    return dependencies is not None and not _missing(json.loads(dependencies))


def check_binding(conn, skill_id, revision) -> bool:
    """写事务内只复核开关和指定版的验证结果；新修订不替换既有绑定。"""
    return bool(conn.execute("SELECT 1" + _BINDING,
                             (_text(skill_id, "skill_id"), _number(revision))).fetchone())
