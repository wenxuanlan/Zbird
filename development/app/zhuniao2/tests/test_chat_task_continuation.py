"""Receipt-backed chat tasks: isolated DB, fake brain, real shared Runtime."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
import pytest
from zhuniao import brain, execution, message_provenance, persona, tasks, work_runs
from zhuniao.tools import task_tools, tool_snapshot
from test_unified_work_runtime import _runtime

OWNER = '12345'
WHERE = 'private:12345'


def owner_context(monkeypatch):
    monkeypatch.setattr(persona, 'is_master', lambda uid: uid == OWNER)
    return execution.ExecutionContext(OWNER, WHERE, tool_snapshot(), execution.ContinuousBudget(seconds=None))


def receipt(mid='1'):
    return message_provenance.Credential((WHERE, OWNER, '继续做任务', '主人', False, False, 1, mid))


def start(ctx, mid='1', continued=True):
    with execution.bind(ctx), message_provenance.bind(receipt(mid)):
        return task_tools.start_task('完成目标', '先查资料', continued)['payload']


def test_chat_task_lifecycle(zb_db, monkeypatch):
    ctx = owner_context(monkeypatch)
    registered = start(ctx, continued=False)
    assert work_runs.by_tid(registered['tid']) is None
    result = start(ctx)
    tid = result['tid']
    run = work_runs.by_tid(tid)
    assert run['source_where'] == WHERE and run['owner'] == OWNER
    assert start(ctx)['tid'] == tid
    with execution.bind(replace(ctx, actor='other')):
        for fn, args in [(task_tools.advance_task, (tid,)), (task_tools.finish_task, (tid, 'done')), (task_tools.give_up_task, (tid, 'stop')), (task_tools.resume_task, (tid,))]:
            with pytest.raises(PermissionError):
                fn(*args)
        with pytest.raises(PermissionError):
            task_tools.start_task('x', 'y')
    with execution.bind(ctx), message_provenance.bind(None):
        with pytest.raises(PermissionError):
            task_tools.start_task('x', 'y')
    with execution.bind(ctx), message_provenance.bind(receipt()):
        message_provenance.retain_unmodified({'text': 'plugin changed'})
        with pytest.raises(PermissionError):
            task_tools.start_task('x', 'y')
    # 2026-11-07 权限统一：递归深度不代替授权，子调用仍须同源原始来信。
    child = ctx.delegated_child({'start_task'})
    assert child.depth == 1
    with execution.bind(child), message_provenance.bind(None):
        with pytest.raises(PermissionError):
            task_tools.start_task('x', 'y')
    for mismatch in (replace(child, actor='other'), replace(child, where_key='group:51')):
        with execution.bind(mismatch), message_provenance.bind(receipt()):
            with pytest.raises(PermissionError):
                task_tools.start_task('x', 'y')
    assert start(child)['tid'] == tid
    assert len(work_runs.list_runs()) == 1
    fake, runtime = _runtime()
    fake.context = SimpleNamespace(permission=lambda owner, where: ctx)
    actions = iter(['progress', 'wait', 'finish'])
    def think(prompt, **kw):
        current = kw['context']
        assert current.actor == OWNER and current.where_key == WHERE
        assert current.budget.deadline is None
        assert tid in prompt
        with execution.bind(current):
            with pytest.raises(PermissionError):
                task_tools.advance_task(registered['tid'], note='wrong task')
            action = next(actions)
            if action == 'progress':
                task_tools.advance_task(tid, note='三成')
            else:
                if action == 'wait':
                    task_tools.advance_task(tid, note='等待', self_continue=False)
                else:
                    task_tools.verify_task(tid, 'verified', '已执行定向检查')
                    task_tools.finish_task(tid, '已核验完成')
                with pytest.raises(brain.ThinkStopped):
                    kw['checkpoint']('tool:after')
                return brain.Thought(text='记下了', stopped=True)
        return brain.Thought(text='完成了三成')
    monkeypatch.setattr(fake.main_runtime, 'think', think)
    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        await runtime._work_tick()
        assert work_runs.get(run['id'])['status'] == 'queued'
        await runtime._work_tick()
        assert work_runs.get(run['id'])['status'] == 'paused'
        with execution.bind(ctx), message_provenance.bind(receipt('resume')):
            task_tools.resume_task(tid)
        await runtime._work_tick()
        assert work_runs.get(run['id'])['status'] == 'completed'
    asyncio.run(main())
    assert not fake.spoken
    with execution.bind(ctx), message_provenance.bind(receipt('resume-false')):
        task_tools.resume_task(registered['tid'])
    resumed = work_runs.by_tid(registered['tid'])
    assert resumed['status'] == 'queued' and resumed['source_where'] == WHERE
    assert tasks.get(registered['tid'])['self_continue'] == 1


def test_restart_unknown_and_permission_snapshot(zb_db, monkeypatch):
    ctx = owner_context(monkeypatch)
    result = start(ctx)
    run = work_runs.by_tid(result['tid'])
    work_runs._CHAT_CONTEXTS.clear()
    assert work_runs.recover() == 0
    assert work_runs.get(run['id'])['status'] == 'queued'
    with execution.bind(ctx), message_provenance.bind(receipt('resume')):
        task_tools.resume_task(result['tid'])
    assert work_runs.chat_context(run['id']) is None  # Rebuilt from current trusted policy.
    stale = work_runs.get(run['id'])
    work_runs.update(run['id'], status='running')
    work_runs.recover()
    with pytest.raises(PermissionError):
        work_runs.resume_chat(stale, ctx)
    assert work_runs.get(run['id'])['status'] == 'unknown'
    with execution.bind(ctx), message_provenance.bind(receipt('resume2')):
        with pytest.raises(ValueError):
            task_tools.resume_task(result['tid'])
    assert work_runs.get(run['id'])['status'] == 'unknown'
    clock = tool_snapshot()['current_time']
    snap = ctx.narrow({'current_time'})
    policy = replace(snap, grants={'current_time': replace(clock, description='replaced')})
    renewed = execution.chat_task_context(snap, policy, run_id='r', owner=OWNER, source_where=WHERE, monotonic=lambda: 0)
    assert renewed.grants['current_time'] is policy.grants['current_time']


def test_stop_unknown_and_same_message_different_goals(zb_db, monkeypatch):
    ctx = owner_context(monkeypatch)
    first = start(ctx)
    with execution.bind(ctx), message_provenance.bind(receipt()):
        other = task_tools.start_task('另一件目标', '不同的下一步')['payload']
    assert first['tid'] != other['tid']
    # 同毫秒登记按随机运行 ID 排序，跟随实际队首，不假设总是 first。
    run = work_runs.next_pending()
    if run['tid'] == other['tid']:
        first, other = other, first
    assert run['tid'] == first['tid']
    fake, runtime = _runtime()
    fake.context = SimpleNamespace(permission=lambda owner, where: ctx)
    def think(prompt, **kw):
        with execution.bind(kw['context']):
            task_tools.give_up_task(first['tid'], '主人取消')
            assert work_runs.get(run['id'])['status'] == 'stopping'
            with pytest.raises(brain.ThinkStopped):
                kw['checkpoint']('tool:after')
        return brain.Thought(stopped=True)
    monkeypatch.setattr(fake.main_runtime, 'think', think)
    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        await runtime._work_tick()
        assert work_runs.get(run['id'])['status'] == 'stopped'
        second = work_runs.by_tid(other['tid'])
        def unknown(prompt, **kw):
            with execution.bind(kw['context']):
                task_tools.finish_task(other['tid'], 'unverified')
            return brain.Thought(stopped=True, error='qq_result_unknown')
        monkeypatch.setattr(fake.main_runtime, 'think', unknown)
        await runtime._work_tick()
        assert work_runs.get(second['id'])['status'] == 'unknown'
    asyncio.run(main())
