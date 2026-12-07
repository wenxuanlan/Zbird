"""Trusted video download tools; no general command capability is required."""
from __future__ import annotations

from .. import execution, video_download as downloads
from . import TOOLS, Param, register
from .host_commands import _gate

VIDEO_DOWNLOAD_TOOLS = ('download_video', 'video_download_status', 'cancel_video_download')


def _denied(name):
    reason = _gate(name)
    if reason:
        return {'ok': False, 'text': reason, 'payload': None, 'error_code': 'execution_capability_denied'}
    return None


@register('download_video', '下载 HTTP(S) 网页视频或 magnet 到工作区独立目录，返回 jid；支持 URL、Referer、User-Agent，不自动取 cookies。',
          [Param('url', 'string', 'HTTP(S) 视频 URL，或含有效 btih 的 magnet（纯 btmh 暂不支持）', True),
           Param('timeout_s', 'int', '宿主作业超时秒数', False, 3600),
           Param('playlist', 'bool', '显式下载播放列表（仅网页视频）', False, False),
           Param('referer', 'string', '可选 HTTP(S) Referer，仅 HTTP(S) 下载', False, ''),
           Param('user_agent', 'string', '可选 User-Agent，仅 HTTP(S) 下载', False, '')],
          scope='视频下载', danger=True, tags=('video', 'download', 'danger'))
def download_video(url: str, timeout_s: int = 3600, playlist: bool = False,
                   referer: str = '', user_agent: str = ''):
    denied = _denied('download_video')
    if denied:
        return denied
    return downloads.start(url, timeout_s, playlist, context=execution.current(), spec=TOOLS['download_video'],
                           referer=referer, user_agent=user_agent)


@register('video_download_status', '查询当前会话下载状态、进度与实际最终路径；重启后可能 unknown。',
          [Param('jid', 'string', '下载作业号', True)], scope='视频下载', danger=True,
          tags=('video', 'download', 'danger'))
def video_download_status(jid: str):
    denied = _denied('video_download_status')
    if denied:
        return denied
    ctx = execution.current()
    return downloads.status(jid, actor=ctx.actor, where_key=ctx.where_key)


@register('cancel_video_download', '请求取消下载，继承宿主整组清理语义；残片保留，不自动删除。',
          [Param('jid', 'string', '下载作业号', True)], scope='视频下载', danger=True,
          tags=('video', 'download', 'danger'))
def cancel_video_download(jid: str):
    denied = _denied('cancel_video_download')
    if denied:
        return denied
    ctx = execution.current()
    return downloads.cancel(jid, actor=ctx.actor, where_key=ctx.where_key)
