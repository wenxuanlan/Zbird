"""技能的受限、纯 JSON 解释器。它既不读工作区，也不查工具注册表。"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

IMAGE_TOOLS = frozenset({"list_image_models", "generate_image"})
SEND_TOOLS = frozenset({"send_image", "send_message"})
_ARGS = {
    "list_directory": {"path"},
    "glob_files": {"path", "pattern"},
    "search_files": {"path", "query", "limit"},
    "read_file": {"path", "offset", "limit"},
    "write_file": {"path", "content", "expected_sha256"},
    "current_time": set(),
    "list_image_models": set(),
    "generate_image": {"prompt", "size", "reference_image", "reference_images", "image_model", "loras"},
    "send_image": {"path", "where", "say"},
    "send_message": {"where", "text", "reply_row", "reply_to", "mentions", "split"},
}
TOOLS = frozenset(_ARGS)
MAX_NODES = 64
_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_TOOL_FIELDS = frozenset({"ok", "text", "payload", "emitted", "status", "error_code"})


def _explicit_where(where):
    # 只核对本次合成/真实参数的格式。窗口权限仍由原工具执行。
    if not isinstance(where, str):
        return False
    if where == "local:desktop":
        return True
    target = re.fullmatch(r"(?:private|group):([0-9]{1,16})", where)
    return bool(target and 0 < int(target[1]) <= 2**53 - 1)


def _check_json(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("流程 JSON 最多嵌套 32 层。")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if isinstance(value, list):
        for part in value:
            _check_json(part, depth + 1)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for part in value.values():
            _check_json(part, depth + 1)
        return
    raise ValueError("流程只接受有效 JSON。")


def dumps(value: Any, *, max_bytes: int = 2**20) -> str:
    _check_json(value)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        size = len(encoded.encode())
    except (ValueError, OverflowError) as exc:
        raise ValueError("流程只接受有效 JSON。") from exc
    if size > max_bytes:
        raise ValueError("本次流程材料过大。")
    return encoded


def _references(value):
    if isinstance(value, dict):
        if "$ref" in value:
            address = value["$ref"]
            if (value.keys() != {"$ref"} or not isinstance(address, str) or len(address) > 512
                    or not all(x and x == x.strip() for x in address.split("."))):
                raise ValueError("$ref 必须是单一的路径引用。")
            yield address.split(".")
        else:
            for part in value.values():
                yield from _references(part)
    elif isinstance(value, list):
        for part in value:
            yield from _references(part)


def _resolve(value, values):
    if isinstance(value, dict):
        if "$ref" in value:
            address = value["$ref"]
            current = values
            for part in address.split("."):
                if isinstance(current, dict) and part in current:
                    current = current[part]
                elif (isinstance(current, list) and re.fullmatch(r"0|[1-9][0-9]{0,9}", part)
                      and int(part) < len(current)):
                    current = current[int(part)]
                else:
                    raise ValueError(f"引用 {address} 在本次材料中不存在。")
            return current
        return {key: _resolve(part, values) for key, part in value.items()}
    if isinstance(value, list):
        return [_resolve(part, values) for part in value]
    return value


@dataclass(frozen=True)
class Flow:
    nodes: list[dict]
    dependencies: list[str]
    targets: dict[str, int]

    def instruction(self, index: int, inputs: dict, values: dict) -> tuple[str, Any]:
        node = self.nodes[index]
        env = {**values, "input": inputs}
        if "tool" in node:
            args = _resolve(node.get("args", {}), env)
            if node["tool"] in SEND_TOOLS:
                where = args["where"]
                if not _explicit_where(where):
                    raise ValueError("发送必须在本次运行输入中明确提供收件窗口 where。")
            return "tool", args
        if "ask" in node:
            return "ask", {"ask": node["ask"], "data": _resolve(node.get("data"), env)}
        condition = node["if"]
        equal = dumps(_resolve(condition["left"], env)) == dumps(_resolve(condition["equals"], env))
        return "jump", self.targets[node["then"] if equal else node["else"]]


def compile_flow(workflow) -> Flow:
    if not isinstance(workflow, list) or len(workflow) > MAX_NODES:
        raise ValueError(f"workflow 请填步骤数组，最多 {MAX_NODES} 步。")
    nodes = json.loads(dumps(workflow))
    ids = {"end": len(nodes)}
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise ValueError("每个流程步骤都必须是对象。")
        name = node.get("id")
        if not isinstance(name, str) or not _ID.fullmatch(name) or name in ids or name == "input":
            raise ValueError("步骤 id 无效、重名，或使用了保留名称 input/end。")
        ids[name] = index

    dependencies, types = [], {}
    # 前向 DAG 的所有入边都已处理：只允许引用在所有可达路径上已产生的步骤。
    incoming: dict[int, list[set[str]]] = {0: [set()]}
    earlier: set[str] = set()
    for index, node in enumerate(nodes):
        name = node["id"]
        parents = incoming.get(index)
        available = set.intersection(*parents) if parents else earlier.copy()
        outgoing = (index + 1,)
        if "tool" in node and node.keys() <= {"id", "tool", "args"}:
            tool, args = node["tool"], node.get("args", {})
            if not isinstance(tool, str) or tool not in TOOLS:
                raise ValueError(f"步骤 {name} 的工具不在流程白名单中。")
            if not isinstance(args, dict) or args.keys() - _ARGS[tool]:
                raise ValueError(f"步骤 {name} 的 args 须为允许的参数对象，不能传执行来源或未知参数。")
            if tool in SEND_TOOLS and args.get("where") != {"$ref": "input.where"}:
                raise ValueError("发送步骤的 where 只允许引用本次输入 input.where。")
            if tool not in dependencies:
                dependencies.append(tool)
            types[name], expression = "tool", args
        elif "ask" in node and node.keys() <= {"id", "ask", "data"}:
            if not isinstance(node["ask"], str) or not node["ask"].strip():
                raise ValueError(f"步骤 {name} 的 ask 必须是非空文本。")
            types[name], expression = "ask", node.get("data")
        elif node.keys() == {"id", "if", "then", "else"}:
            expression = node["if"]
            if not isinstance(expression, dict) or expression.keys() != {"left", "equals"}:
                raise ValueError(f"步骤 {name} 的 if 必须包含 left 与 equals。")
            destinations = [node["then"], node["else"]]
            if any(not isinstance(t, str) or t not in ids or ids[t] <= index for t in destinations):
                raise ValueError(f"步骤 {name} 只能跳到后方步骤或 end。")
            outgoing = tuple(ids[t] for t in destinations)
            types[name] = "jump"
        else:
            raise ValueError(f"步骤 {name} 不是有效的 tool、ask 或 if。")

        # if 自身没有值；其 left/equals 是表达式，外层结构并非可引用对象。
        for address in _references(expression):
            base, *fields = address
            if base != "input" and (base not in available
                                    or (types.get(base) == "tool" and fields and fields[0] not in _TOOL_FIELDS)):
                raise ValueError(f"步骤 {name} 引用了不会先产生的材料：{'.'.join(address)}。")
        if types[name] != "jump":
            available.add(name)
            earlier.add(name)
        if parents:
            for target in set(outgoing):
                incoming.setdefault(target, []).append(available)
    return Flow(nodes, dependencies, ids)


def validate(workflow) -> list[str]:
    return compile_flow(workflow).dependencies


def tool_receipt(raw) -> dict:
    if (not isinstance(raw, dict) or type(raw.get("ok")) is not bool
            or ("text" in raw and not isinstance(raw["text"], str))
            or ("emitted" in raw and type(raw["emitted"]) is not bool)
            or any(key in raw and not isinstance(raw[key], str) for key in ("status", "error_code"))):
        raise ValueError("工具结果必须包含布尔 ok，可提供 text、payload、emitted、status、error_code。")
    result = {"ok": raw["ok"], "text": raw.get("text", ""), "payload": raw.get("payload"),
              "emitted": raw.get("emitted", False)}
    for key in ("status", "error_code"):
        if raw.get(key):
            result[key] = raw[key]
    dumps(result)
    return result


def receipt_status(tool: str, receipt: dict, *, stage: str = "") -> tuple[str, str]:
    if (receipt.get("status") == "unknown" or receipt.get("error_code") == "qq_result_unknown"
            or (stage in ("execute", "normalize") and tool in SEND_TOOLS | {"generate_image", "write_file"})):
        return "unknown", "qq_result_unknown" if tool in SEND_TOOLS else "skill_effect_unknown"
    return ("completed", "") if receipt["ok"] else ("failed", receipt.get("error_code", ""))


def _simulation_result(status, step, output, emitted, *, error="", error_code=""):
    data = {"simulation": True, "status": status, "step": step, "output": output, "emitted": emitted,
            "error": error}
    if error_code:
        data["error_code"] = error_code
    return data


def simulate(workflow, trial) -> dict:
    """只执行合成回执；格式不正确的表单报错，流程失败则返回失败状态。"""
    flow = compile_flow(workflow)
    if not isinstance(trial, dict) or trial.keys() - {"input", "mock", "answers"}:
        raise ValueError("trial 请填包含 input、mock、answers 的对象。")
    trial = json.loads(dumps(trial))
    inputs, mocks, answers = (trial.get(key, {}) for key in ("input", "mock", "answers"))
    if not all(isinstance(v, dict) for v in (inputs, mocks, answers)):
        raise ValueError("trial 的 input、mock、answers 必须是对象。")
    by_id = {node["id"]: node for node in flow.nodes}
    if (any("tool" not in by_id.get(key, {}) for key in mocks)
            or any("ask" not in by_id.get(key, {}) for key in answers)):
        raise ValueError("mock/answers 的键必须是对应类型的步骤 id。")
    receipts = {key: tool_receipt(raw) for key, raw in mocks.items()}
    values, index, output, emitted, step = {}, 0, None, False, ""
    while index < len(flow.nodes):
        node = flow.nodes[index]
        step = node["id"]
        try:
            instruction, data = flow.instruction(index, inputs, values)
        except ValueError as exc:
            return _simulation_result("failed", step, output, emitted, error=str(exc))
        if instruction == "jump":
            index = data
            continue
        if instruction == "ask":
            if step not in answers:
                return _simulation_result("waiting", step, data, emitted)
            output = answers[step]
        else:
            if step not in receipts:
                return _simulation_result("failed", step, output, emitted, error=f"缺少步骤 {step} 的合成工具回执。")
            output = receipts[step]
            emitted |= output["emitted"]
            status, code = receipt_status(node["tool"], output)
            if status != "completed":
                return _simulation_result(status, step, output, emitted, error="合成工具未成功。", error_code=code)
        values[step] = output
        index += 1
    return _simulation_result("completed", step, output, emitted)
