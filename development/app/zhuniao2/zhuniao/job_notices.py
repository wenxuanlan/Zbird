"""Bounded host job receipts for the next decision. No model polling, output text or delivery."""
from __future__ import annotations

from . import execution


def phase(status, *, stopping=False, exit_code=None):
    """Shared query label. Native status/progress and evidence remain authoritative."""
    if status == 'running' and stopping:
        return 'stopping'
    if status == 'exitcode':
        return 'unknown' if exit_code is None else 'completed' if exit_code == 0 else 'failed'
    if status in ('queued', 'running', 'stopping', 'completed', 'failed', 'unknown'):
        return status
    return {'done': 'completed', 'error': 'failed', 'timeout': 'failed',
            'cancelled': 'stopped', 'stopped': 'stopped', 'cleanup_pending': 'stopping',
            'pending_notice': 'pending_notice'}.get(status, 'unknown')


def pending(context):
    from . import host_commands, video_download
    owner = execution.job_owner(context)
    if owner is None:
        return ()
    from .tools import TOOLS
    available = set()
    for name in ('command_status', 'video_download_status'):
        spec = context.grants.get(name)
        if spec is not None and spec is TOOLS.get(name) and context.permits(spec):
            available.add(name)
    if not available:
        return ()
    items = []
    with host_commands._LOCK:
        for job in host_commands._JOBS.values():
            if job.main_owner is not owner or job.completion_seen or job.status not in host_commands.TERMINAL:
                continue
            tool = 'video_download_status' if video_download._metadata(job.jid) else 'command_status'
            if tool in available:
                items.append((job, tool))
            if len(items) == 8:
                break
    return tuple(items)


def page(items):
    # Status is for the process only. An exit code cannot attest to a valid final file.
    rows = [f'{tool}(jid="{job.jid}")：进程 {job.status}' for job, tool in items]
    return {'role': 'user', 'content': '【后台作业状态变化，非来信】按需查结果；进程结束不代表产物已验收，不要重复启动。\n'
            + '\n'.join(rows)}


def received(items):
    from . import host_commands
    with host_commands._LOCK:
        for job, _ in items:
            job.completion_seen = True
