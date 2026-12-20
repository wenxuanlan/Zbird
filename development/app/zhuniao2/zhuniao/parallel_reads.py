"""只调度已授权的连续内置读取；会话写入由调用者按原顺序处理。"""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from .tools import TOOLS, ToolSpec


_MODULES = {'who_is': 'basic', 'current_time': 'basic', 'read_file': 'workspace', 'web_read': 'net'}


def _builtin(name, spec):
    # 不因探测而导入工具模块（导入会触发注册）。
    module = f'{__package__}.tools.{_MODULES[name]}'
    return (isinstance(spec, ToolSpec) and spec.name == name and spec is TOOLS.get(name)
            and spec.owner is None and spec.source == module
            and spec.handler is getattr(sys.modules.get(module), name, None))


def _failure(text):
    return {'ok': False, 'text': text, 'payload': None}


def run_batch(calls, start, *, allowed, deferred, granted, context, dispatch, parse,
              checkpoint, interrupted) -> list[dict]:
    from .brain import ThinkStopped
    from .execution import BudgetExceeded
    from .outbound_gate import GateClosed
    batch = []
    keys = set()
    for call in calls[start:start + 4]:
        fn = call.get('function') or {}
        name = str(fn.get('name') or '')
        if name not in _MODULES or name not in allowed or name in deferred:
            break
        spec = granted.get(name)
        if not _builtin(name, spec) or not context.permits(spec):
            break
        args = parse(fn.get('arguments'))
        if name == 'web_read':
            # 与 tools.net.web_read 的缓存文件名一致（包括哈希碰撞）。
            key = abs(hash(str(args.get('url')).strip())) & 0xFFFFFFFF
            if key in keys:
                break
            keys.add(key)
        batch.append((spec, args))

    if len(batch) < 2:
        return []
    for spec, _ in batch:
        if interrupted():
            return []
        checkpoint(f'tool:{spec.name}')
        try:
            context.budget.check()
        except BudgetExceeded as exc:
            raise ThinkStopped('读取批次预算耗尽') from exc
        if interrupted():
            return []

    def invoke(spec, args):
        try:
            context.budget.check()
            if not _builtin(spec.name, spec) or not context.permits(spec):
                return _failure('工具或授权已变化，未执行。')
            result = dispatch(spec, args, context=context)
            if isinstance(result, dict) and 'ok' in result and 'text' in result:
                return result
            return _failure('读取工具回执格式异常。')
        except (ThinkStopped, BudgetExceeded, GateClosed):
            return {**_failure('执行已停止，未取得读取结果。'), '_batch_stop': True}
        except Exception as exc:
            return _failure(f'读取失败：{type(exc).__name__}')

    with ThreadPoolExecutor(max_workers=len(batch), thread_name_prefix='parallel-read') as pool:
        futures = [pool.submit(copy_context().run, invoke, spec, args) for spec, args in batch]
        return [future.result() for future in futures]
