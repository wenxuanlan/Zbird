"""按章节读当前规范方法。运行记录只留动作，正文由本轮来源临时持有。"""
from .. import execution, work_grants
from ..textutil import truncate
from . import Param, TOOLS, register


@register(
    "read_method", "按章节查技术手册：意向与长期关注、手机操作。",
    [
        Param("name", "string", "attention 意向与长期关注，phone 手机。", required=True, enum=("attention", "phone")),
        Param("section", "string", "章节名；留空从全篇读。attention 可选 起步、网页清单、来源与时效、登记与展开、故障定位、复用个人技能。"),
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
        page = method_guides.get_guide(name, section, offset, version=version)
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
