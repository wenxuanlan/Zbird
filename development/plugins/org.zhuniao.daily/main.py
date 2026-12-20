"""org.zhuniao.daily — 日常心跳（竹鸟 2.0 预装官方插件）。

她的一天从这里走：每圈收集候选表情，heavy 圈（约每 10 圈一次）
再收拾档案。每日整理在宿主心跳分流前触发，不由插件重复执行。其它闸门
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
