"""org.zhuniao.daily — 日常心跳（竹鸟 2.0 预装官方插件）。

她的一天从这里走：每圈主动找话说，heavy 圈（约每 10 圈一次）
再消化记忆、收拾档案。真正的闸门（间隔几分钟、夜里几点不打扰人）
都在 schedule 的 do_* 里，这里只管调度节奏。

想改她的一天：改这个文件就能行（改完在界面「插件·帮手」页点一下重载）。
"""

from __future__ import annotations


def create(ctx):  # noqa: ANN001 - 插件入口签名就是 create(ctx)
    class Daily:
        """听心跳、派日常。"""

        def on_tick(self, now_ms: int, *, heavy: bool = False) -> bool:
            from zhuniao import schedule

            schedule.tick_builtin(heavy=heavy)
            return True  # 这一圈我接管了，宿主不用再跑内置兜底

    return Daily()
