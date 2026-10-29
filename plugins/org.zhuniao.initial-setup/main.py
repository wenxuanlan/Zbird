"""仅管理设置：无运行钩子、工具、网络或启动动作。"""
import re
import unicodedata

from zhuniao import people, persona
from zhuniao.config import get_config


class InitialSetup:
    def get_settings(self):
        cfg = get_config()
        return {
            "ok": True,
            "owner": {"uid": persona.master_uid(), "name": persona.master_name(),
                      "registered": bool(people.master())},
            "bot_name": cfg.get("bot_name"),
            "model": {"configured": bool(cfg.get("llm_base_url") and cfg.get("llm_model")),
                      "key_saved": bool(cfg.get("llm_api_key"))},
        }

    def save_settings(self, body):
        # 全局管理鉴权验证请求口令；空口令配置也不得开放匿名登记。
        if not get_config().get("webapi_token"):
            raise ValueError("请先在本机配置管理口令，再登记主人")
        if set(body) != {"uid", "name", "expected_uid", "confirm"} or body.get("confirm") is not True:
            raise ValueError("需要 uid/name/expected_uid 和显式 confirm=true，不接受其他字段")
        uid, name = body["uid"], body["name"]
        if not isinstance(uid, str) or re.fullmatch(r"[1-9][0-9]{4,11}", uid) is None:
            raise ValueError("uid 必须是非零开头的 5-12 位 ASCII QQ 数字")
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
                or any(unicodedata.category(c).startswith("C") for c in name)):
            raise ValueError("name 去除首尾空白后须为 1-80 字，且不能含控制字符")
        # 宿主 plugin_settings 生命周期锁串行化此入口的核验、写入与回读。
        if body["expected_uid"] != persona.master_uid():
            raise ValueError("主人已变化，请刷新后重新确认")
        people.set_master(uid, name.strip())
        # 不覆盖既有 call_name/nickname；回读实际显示名。
        return self.get_settings()


def create(ctx):
    return InitialSetup()
