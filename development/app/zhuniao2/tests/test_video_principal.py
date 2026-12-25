"""Process-owned video references. All media, inputs and jobs are synthetic."""
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace
import time

import pytest
from PIL import Image

from zhuniao import execution, qq_file_attachments, video_attachments, video_context, video_jobs
from zhuniao import video_watch as watch
from zhuniao.outbound_gate import OutboundGate, bind_operation
from zhuniao.tools import TOOLS, video


def source(actor='7', where='group:8'):
    names = ('open_video', 'watch_video_segment', 'video_transcript', 'video_status',
             'video_context', 'read_file')
    return execution.main_input(execution.InputSource(actor, where),
                                {n: TOOLS[n] for n in names}, execution.Budget())


@pytest.fixture
def inputs(zb_root):
    owner = object()
    first = source().for_decision(owner)
    second = source('local', '').for_decision(owner)
    return first, second


@pytest.mark.parametrize('tool,args', [
    ('open_video', {'url': 'BV1234567890'}),
    ('watch_video_segment', {'video_id': 'f' * 64, 'start': 0, 'end': 2}),
])
def test_pending_job_belongs_to_submitter_not_unbound_input(inputs, monkeypatch, tool, args):
    first, second = inputs
    allowed = {tool}
    first = replace(first, permission_check=allowed.__contains__)
    lease = SimpleNamespace(context=source(), id='evt', video_jobs=[])
    session = SimpleNamespace(_snapshot=lambda: [lease])
    pool = video_jobs.VideoPool(lambda: None)
    monkeypatch.setattr(pool._executor, 'submit', lambda *args: Future())
    try:
        reply = pool.submit(session, lease, TOOLS[tool], args, 'call', '', None, first)
        job_id = reply['job_id']
        another = SimpleNamespace(context=second, id='evt-next', video_jobs=[])
        repeated = pool.submit(session, another, TOOLS[tool], args, 'retry', '', None, second)
        assert repeated['job_id'] == job_id and not another.video_jobs
        status_view = video_context.control(session, {}, [], second, 'status', '')
        assert status_view['payload']['jobs'][0]['job_state'] == 'queued'

        def status(ctx):
            return video_context.control(session, {}, [], ctx, 'status', '')['text']

        assert job_id in status(second) and next(iter(args.values())) not in status(second)
        for denied in (source(), source().for_decision(object()), first.child([tool]),
                       second.narrow({'video_status'}), replace(second, file_policy=replace(second.file_policy))):
            assert job_id not in status(denied)
        allowed.clear()
        assert job_id not in status(second)
        allowed.add(tool)
        lease.video_jobs[0].cancel()
        assert job_id not in status(second)
    finally:
        pool.shutdown()


def test_status_is_metadata_only_and_restore_requires_explicit_live_receipt(inputs):
    first, second = inputs
    history = {}
    receipt = dict(kind='video_submission_receipt', video_ref='receipt', run_id='event')
    ident = 'a' * 64
    material = dict(tool='open_video', video_id=ident, local=False, model_tool_call_id='call',
                    detail=False, start_s=0, end_s=2)
    parts = [dict(type='text', text='header'), dict(type='text', text='字幕/转写 [0–1 秒] 合成字幕'),
             dict(type='image_url', image_url={'url': 'synthetic-pixels'})]
    video_context.remember(history, receipt, first, material, parts)

    def control(ctx, action='status', key='', visible=(receipt,)):
        return video_context.control(None, history, visible, ctx, action, key)

    def replay(ctx):
        return video_context.messages(history, ctx, [], [receipt], [{'source': receipt}], lambda _: True)

    gate = OutboundGate('service')
    try:
        with bind_operation(gate.new_operation()):
            info = control(second)['text']
            assert ident in info and '合成字幕' not in info and 'synthetic-pixels' not in info
            assert not replay(second) and not replay(source().for_decision(execution.job_owner(first)))
            assert not control(second, 'restore')['ok']
            assert not control(second, 'restore', ident, [])['ok']
            assert not control(source().for_decision(object()), 'restore', ident)['ok']
            assert control(second, 'restore', ident)['ok']
            assert 'synthetic-pixels' in str(replay(second))
            assert not replay(second)
    finally:
        gate.close()


@pytest.fixture
def clip(inputs, zb_root, monkeypatch):
    path = zb_root / 'sample.mp4'
    path.write_bytes(b'0000ftyp00000000')
    monkeypatch.setattr(watch, '_probe', lambda *args: (2., False, 25.))
    monkeypatch.setattr(watch, '_exe', lambda name: name)
    monkeypatch.setattr(watch, '_scan_scenes', lambda *args: [])
    monkeypatch.setattr(watch, '_run', lambda argv, *args: Image.new('RGB', (32, 24)).save(argv[-1]))
    return str(path)


def test_verified_cache_rechecks_origin_current_policy_and_ttl(inputs, clip):
    first, second = inputs
    denied = set()
    first = replace(first, permission_check=lambda name: name not in denied)
    with execution.bind(first):
        ident = video.open_video(path=clip)['payload']['video_id']
        folder, manifest = watch._load(ident, first.actor, first.where_key)
        manifest['subtitles'] = [dict(start=0, end=1, text='合成字幕')]
        watch._save(folder, manifest)
    with execution.bind(second):
        result = video.watch_video_segment(ident, 0, 2)
        assert result['ok'], result
        assert watch.resolve_observation(result['payload'], actor=second.actor, where_key=second.where_key)
        assert '合成字幕' in video.video_transcript(ident, 0, 1)['text']
        assert watch._load(ident, second.actor, second.where_key)[1]['where_key'] == first.where_key
    for ctx in (source(), source().for_decision(object()), first.child(first.grants),
                second.narrow({'watch_video_segment', 'video_transcript'})):
        with execution.bind(ctx):
            assert not video.watch_video_segment(ident, 0, 2)['ok']
            assert not video.video_transcript(ident, 0, 1)['ok']
    with execution.bind(second):
        for permission in ('read_file', 'open_video'):
            denied.add(permission)
            assert not video.watch_video_segment(ident, 0, 2)['ok']
            assert not video.video_transcript(ident, 0, 1)['ok']
            denied.clear()
        manifest['created'] = time.time() - watch.TTL - 1
        watch._save(folder, manifest)
        assert not video.watch_video_segment(ident, 0, 2)['ok']


def test_legacy_cache_cannot_be_claimed_even_at_same_address(inputs, clip):
    first, second = inputs
    with execution.bind(source()):
        ident = video.open_video(path=clip)['payload']['video_id']
        assert video.watch_video_segment(ident, 0, 2)['ok']
    with execution.bind(source('local', '')):
        assert not video.watch_video_segment(ident, 0, 2)['ok']
    with execution.bind(first):
        assert not video.watch_video_segment(ident, 0, 2)['ok']
        assert video.open_video(path=clip)['payload']['video_id'] != ident
    with execution.bind(second):
        assert not video.watch_video_segment(ident, 0, 2)['ok']


def test_delegates_do_not_share_private_video_cache(inputs, clip):
    first, _ = inputs
    names = ['open_video', 'watch_video_segment', 'read_file']
    one, sibling = first.child(names), first.child(names)
    with execution.bind(one):
        ident = video.open_video(path=clip)['payload']['video_id']
        assert video.watch_video_segment(ident, 0, 2)['ok']
    with execution.bind(sibling):
        assert not video.watch_video_segment(ident, 0, 2)['ok']


def test_verified_qq_cache_cannot_follow_an_account_switch(inputs, clip, monkeypatch):
    first, second = inputs
    monkeypatch.setattr(qq_file_attachments, 'receiving_account', lambda: '42')
    monkeypatch.setattr(video_attachments, '_ITEMS', {})
    monkeypatch.setattr(qq_file_attachments, 'receiving_owner', lambda: execution.job_owner(first))
    event = dict(uid=first.actor, where=first.where_key, message_id='1',
                 视频=[dict(url='https://multimedia.nt.qq.com/synthetic')])
    video_attachments.receive(event)

    def download(url, root, *args, **kwargs):
        root.mkdir()
        target = root / 'payload'
        target.write_bytes(b'0000ftyp00000000')
        return target

    monkeypatch.setattr(watch.file_url, 'download_resource', download)
    attachment = event['视频'][0]['attachment_id']
    with execution.bind(source().for_decision(object())):
        assert not video.open_video(attachment_id=attachment)['ok']
    with execution.bind(second):
        ident = video.open_video(attachment_id=attachment)['payload']['video_id']
    with execution.bind(first):
        assert video.watch_video_segment(ident, 0, 2)['ok']
        monkeypatch.setattr(qq_file_attachments, 'receiving_account', lambda: '43')
        assert not video.open_video(attachment_id=attachment)['ok']
        assert not video.watch_video_segment(ident, 0, 2)['ok']
