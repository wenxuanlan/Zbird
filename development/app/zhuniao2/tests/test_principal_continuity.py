"""No gateway, subprocess or model: drive real input leases and stub only the process start."""
from dataclasses import replace

import pytest
from test_daily_impressions_runtime import reply
from test_main_session import submit
from zhuniao import brain, execution, host_commands as host, video_download as downloads, work_context
from zhuniao.tools import TOOLS, call_spec


@pytest.fixture
def jobs(zb_db, monkeypatch):
    starts = []
    def start(job, cwd):
        job.started, job.starting = True, False
        starts.append(job)

    monkeypatch.setattr(host, '_WINDOWS', True)
    monkeypatch.setattr(host, '_start', start)
    monkeypatch.setattr(host, '_ADMISSION', True)
    monkeypatch.setattr(host, '_JOBS', {})
    monkeypatch.setattr(host, '_PENDING', {})
    monkeypatch.setattr(downloads, '_JOBS', {})
    monkeypatch.setattr(downloads, '_executable', lambda engine: 'fixture.exe')
    first, other = brain.MainSession(), brain.MainSession()
    try:
        yield first, other, starts
    finally:
        first.close()
        other.close()


def source(actor, where):
    return execution.service_context(actor, where, approval_source='open:tool-policy',
        names={'download_video', 'video_download_status', 'cancel_video_download',
               'run_command', 'command_status', 'cancel_command', 'current_time'})


def decision(session, ctx, tool='', **args):
    seen, results = [], []
    def model(messages, **kwargs):
        seen.append(execution.current())
        if tool and len(seen) == 1:
            return reply(calls=[(tool, args)])
        return reply('done')
    def dispatch(*a, **kw):
        result = call_spec(*a, **kw)
        results.append(result)
        return result
    submit(session, 'fixture', ctx, model, dispatch, memory_block='')
    for _ in range(3):
        result = session.advance()
        if result.idle:
            break
    assert result.idle and seen and not result.settled[0].thought.error
    if not tool:
        return seen[0]
    assert len(results) == 1
    return results[0]


def test_subject_is_session_not_address_and_child_does_not_inherit(jobs):
    session, other, _ = jobs
    seen = []
    for actor, where in [('activity', ''), ('7', 'private:7'), ('8', 'group:9'), ('adapter', 'mail:inbox')]:
        ctx = source(actor, where)
        active = decision(session, ctx)
        assert active.source == execution.InputSource(actor, where)
        assert active.budget is ctx.budget and active.grants == ctx.grants
        principal = execution.job_owner(active)
        assert principal is not None and execution.job_owner(ctx) is None
        assert execution.job_owner(active.child(['current_time'])) is None
        seen.append(principal)
    assert all(p is seen[0] for p in seen)
    assert execution.job_owner(decision(other, ctx)) is not seen[0]
    assert execution.job_owner(decision(session, replace(ctx, skill_origin='task:independent'))) is None
    assert execution.job_owner(decision(session, replace(ctx, entrusted=True))) is None
    assert execution.job_owner(decision(session, replace(ctx, approval_source='management:explicit-tool-action'))) is None
    assert execution.job_owner(decision(session, replace(ctx, approval_source=''))) is None
    guard = replace(ctx, permission_check=lambda name: name != 'command_status')
    assert not decision(session, guard).permits(TOOLS['command_status'])


def test_download_survives_new_input_and_clear_without_restarting(jobs):
    session, other, starts = jobs
    origin = source('free-activity:test', 'activity:1')
    first = decision(session, origin, 'download_video', url='https://example.invalid/test')
    assert first['ok'], first
    jid = first['payload']['jid']
    private = source('7', 'private:7')
    assert decision(other, origin, 'video_download_status', jid=jid)['error_code'] == 'jid_foreign'
    status = decision(session, private, 'video_download_status', jid=jid)
    assert status['ok'] and status['payload']['status'] == 'running', status
    session.clear_context(work_context.shared_overview()['revision'])
    assert decision(session, source('timer', ''), 'video_download_status', jid=jid)['ok']
    assert decision(session, source('3', 'group:5'), 'cancel_video_download', jid=jid)['payload']['cancel_requested']
    job, = starts
    assert job.cancel_requested and (job.actor, job.where_key) == (origin.actor, origin.where_key)
    del host._JOBS[jid]
    missing = decision(session, private, 'video_download_status', jid=jid)
    assert not missing['ok'] and missing['payload']['status'] == 'unknown'


def test_local_work_without_chat_address_and_wrong_kind_cannot_cancel(jobs, tmp_path):
    session, other, starts = jobs
    ctx = source('timer', '')
    created = decision(session, ctx, 'run_command', command='fixture', cwd=str(tmp_path))
    assert created['ok'], created
    jid = created['payload']['jid']
    later = source('mail', 'mail:inbox')
    assert not decision(session, later, 'cancel_video_download', jid=jid)['ok']
    assert not decision(other, ctx, 'cancel_command', jid=jid)['ok']
    assert not starts[0].cancel_requested
    assert decision(session, later, 'command_status', jid=jid)['ok']
    assert decision(session, later, 'cancel_command', jid=jid)['ok']
    assert len(starts) == 1 and starts[0].cancel_requested
    assert decision(session, later, 'command_status', jid=jid)['payload']['job_state'] == 'stopping'
    assert not host.status(jid, actor='timer', where_key='')['ok']


@pytest.mark.parametrize('where', ['group:5', ''])
def test_command_owned_by_exact_delegate_not_shared_parent_or_sibling(jobs, tmp_path, where):
    session, _, starts = jobs
    main = decision(session, source('actor', where))
    names = ['run_command', 'command_status', 'cancel_command']
    one, sibling = main.child(names), main.child(names)
    job = call_spec(TOOLS['run_command'], dict(command='fixture', cwd=str(tmp_path)), context=one)
    assert job['ok'], job
    args = dict(jid=job['payload']['jid'])
    for outsider in (main, sibling, source('actor', where)):
        for name in names[1:]:
            assert not call_spec(TOOLS[name], args, context=outsider)['ok']
    assert not starts[0].cancel_requested
    assert call_spec(TOOLS['command_status'], args, context=one.narrow(names[1:]))['ok']
    assert call_spec(TOOLS['cancel_command'], args, context=one)['ok']
    assert len(starts) == 1 and starts[0].cancel_requested


def test_job_completion_on_next_decision_only_once_and_no_implicit_delivery(jobs, tmp_path):
    session, other, starts = jobs
    origin = source('timer', '')
    later = source('7', 'private:7')
    created = decision(session, origin, 'run_command', command='fixture', cwd=str(tmp_path))
    jid = created['payload']['jid']
    job, = starts
    job.status, job.cleaned, job.exit_code = host.EXITCODE, True, 0
    job.output = b'synthetic-private-output'
    def inspect(s, ctx):
        requests = []
        def model(messages, **kw):
            requests.append([m['content'] for m in messages
                             if str(m.get('content')).startswith('【后台作业状态变化')])
            return reply('ok')
        submit(s, 'local', ctx, model, memory_block='')
        assert s.advance().idle and len(requests) == 1
        return requests[0]
    assert not inspect(other, origin)
    assert not inspect(session, later.narrow(['current_time']))
    info, = inspect(session, later)
    assert jid in info and 'command_status' in info and 'synthetic-private-output' not in info
    assert not inspect(session, origin)
    assert '后台作业状态变化' not in str(work_context.load_shared())


def test_qq_request_account_and_executor_are_not_the_sender(zb_db, monkeypatch):
    from zhuniao.tools import qq_admin
    from zhuniao import request_notifications as requests, outbound_gate
    monkeypatch.setitem(qq_admin.ONLINE, 'qq号', '777')
    data = requests.parse(dict(post_type='request', request_type='friend', user_id=888,
                               self_id=777, flag='fixture-request', comment='external'))
    assert data
    rid = requests.request_id(data)
    requests._open(data, rid, '101')
    tools = {n: TOOLS[n] for n in ('qq_pending_requests', 'qq_handle_request')}
    principal = object()
    def invoke(where, name, **kwargs):
        ctx = execution.main_input(execution.InputSource('adapter', where), tools, execution.Budget())
        with outbound_gate.standalone_session(), execution.bind(ctx.for_decision(principal)):
            return tools[name].handler(**kwargs)
    posts = []
    def post(*args):
        posts.append(args)
        return {'ok': True}
    monkeypatch.setattr(qq_admin, '_post', post)
    assert rid in str(invoke('', 'qq_pending_requests').get('payload'))
    monkeypatch.setitem(qq_admin.ONLINE, 'qq号', '779')
    assert not invoke('mail:box', 'qq_handle_request', request_id=rid, approve=False)['ok']
    assert not posts
    monkeypatch.setitem(qq_admin.ONLINE, 'qq号', '777')
    assert invoke('mail:box', 'qq_handle_request', request_id=rid, approve=False)['ok']
    assert not invoke('private:7', 'qq_handle_request', request_id=rid, approve=False)['ok']
    rec = requests._load(rid)
    assert len(posts) == 1 and rec['owner'] == '101' and rec['handled_by'] == 'main:qq:777'
