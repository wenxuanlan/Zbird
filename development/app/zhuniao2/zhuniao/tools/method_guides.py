"""按章节读当前规范方法。运行记录只留动作，正文由本轮来源临时持有。"""
from .. import execution, work_grants
from ..method_guides import NAMES
from ..textutil import truncate
from . import Param, TOOLS, register


@register(
    "read_method", "按需查内部技术文库、长期关注和手机操作。",
    [
        Param("name", "string", "library 内部技术文库，attention 意向与长期关注，phone 手机。", required=True, enum=NAMES),
        Param("section", "string", "章节名。library 留空读目录，可选 知识维护、视频与片源、脚本与批处理、失败与续接、经验与技能、探索与意向。其他册留空从全篇读。"),
        Param("offset", "int", "续读位置，沿用原章节。"),
        Param("version", "string", "续读填上次返回的版本。"),
    ],
    scope="记忆",
)
def read_method(name: str, section: str = "", offset: int = 0, version: str = "") -> dict:
    from .. import method_guides

    ctx = execution.current()
    if ctx is None:
        return {"ok": False, "text": "缺少工作区上下文。"}
    if (not isinstance(name, str) or not isinstance(section, str) or not isinstance(version, str)
            or type(offset) is not int or offset < 0 or (offset and not version)):
        return {"ok": False, "text": "请核对方法、章节和位置；续读需带原版本。"}
    try:
        work_grants.require(ctx.file_policy)
        page = method_guides.get_guide(name, section, offset, version=version,
                                      index_only=name == "library" and not section)
        section = page["section"]
    except (ValueError, work_grants.PolicyDenied) as exc:
        return {"ok": False, "text": str(exc)}
    meta = {key: page[key] for key in ("name", "section", "version", "next_offset")}
    meta["offset"] = offset
    heading = ("章节：" + section if section else "目录：" + "、".join(page["sections"]))
    text = f"规范方法 {name} · version={page['version']}\n{truncate(heading, 400)}\n{page['text']}"
    if page["next_offset"] is not None:
        text += f"\n未读完；保持方法、章节与版本，续读 offset={page['next_offset']}。"
    return {"ok": True, "text": text, "payload": meta}


SPEC = TOOLS["read_method"]
