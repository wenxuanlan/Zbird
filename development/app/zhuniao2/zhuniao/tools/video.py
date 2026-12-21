"""Owner-authorized bounded video materials."""
import re

from . import Param, register
from .. import video_watch
from ..outbound_gate import GateClosed

_VIDEO_ID = re.compile('[a-f0-9]{64}')
_CACHE_MISSING = 'video_cache_missing_reopen'


def _receipt(result):
    """旧缓存回执补真实 video_id；浅复制回执，绝不改缓存 result 或 payload。"""
    if not isinstance(result, dict) or not result.get('ok'):
        return result
    payload = result.get('payload')
    if not isinstance(payload, dict) or payload.get('observation') != 'video_frames':
        return result
    video_id = payload.get('video_id')
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        return result
    text = result.get('text')
    text = ('' if text is None else str(text)).replace(
        '条台词通过临时材料传递。', '条字幕/转写。画面与文字将随工具结果提供。').replace(
        '条台词材料已生成，待附入模型请求。', '条字幕/转写。画面与文字将随工具结果提供。').replace(
        '；未覆盖其余区间。', '；本批覆盖以上区间。')
    return {**result, 'text': f'video_id={video_id}；续看时把它作为 watch_video_segment 的 video_id 传入。\n' + text}


def _video_call(name, fn, *args):
    def invoke():
        context = video_watch.execution.current()
        if context is None:
            raise video_watch.VideoError('video_context_required')
        spec = context.grants.get(name)
        if spec is None:
            raise GateClosed('视频工具授权已失效，已停止处理')
        token = video_watch._TOOL_SPEC.set(spec)
        try:
            video_watch._check()
            with context.budget.suspend_deadline():
                return fn(*args)
        finally:
            video_watch._TOOL_SPEC.reset(token)
    return _call(invoke)


def _call(fn, *args):
    try:
        return _receipt(fn(*args))
    except video_watch.execution.BudgetExceeded:
        raise
    except GateClosed:
        raise
    except video_watch.VideoError as exc:
        code = str(exc)
        if code == "invalid_video_url":
            return {"ok": False, "text": "首P可用纯BV号，分P请用完整链接 https://www.bilibili.com/video/你的BV号?p=2。详见 read_method 的 library「视频与片源」。",
                    "error_code": code}
        if code == _CACHE_MISSING:
            return {'ok': False, 'text': '视频缓存不存在，请用原来源重新调用 open_video，并使用新返回的 video_id 续看。',
                    'error_code': code}
        if code == 'video_cache_expired_or_forbidden':
            return {'ok': False, 'text': '此 video_id 已过期或不属于当前身份和窗口。可用原来源重新调用 open_video，按新回执续看。',
                    'error_code': code}
        return {'ok': False, 'text': '视频材料未完成：' + (exc.message or code), 'error_code': code}
    except Exception:
        return {'ok': False, 'text': '视频材料获取或处理失败，未取得完整观察。', 'error_code': 'video_processing_failed'}


@register('open_video', '先打开视频，url/attachment_id/path恰好填一个；自动粗看0-min(2100,总时长)秒并返回video_id（64位小写十六进制缓存标识）和next_start，粗看已到末尾时next_start为None。复看时把video_id原样传给watch_video_segment。BV号只放url。粗看是带编号和绝对秒时间戳的稀疏分镜，不是连续视频；动作或小字请按时间区间detail=true细看。',
          [Param('url', 'string', 'B站完整https视频URL（分P用完整链接加?p=2）或纯BV号（首P）', default=''),
           Param('attachment_id', 'string', '本轮或已验证引用给出的QQ视频标识；失效请重发/重引', default=''),
           Param('path', 'string', '本地MP4/FLV路径，可用任意可读文件的绝对路径；相对路径按当前工作区解析，须有read_file权限', default='')], scope='视频', danger=True)
def open_video(url='', attachment_id='', path=''):
    return _video_call('open_video', video_watch.open_video, url, attachment_id, path)


@register('watch_video_segment', '复看已打开的片段，必须先open_video拿到video_id；start/end是绝对秒数（number，不是时间字符串），0<=start<end且start<视频总时长；单次跨度end-start<=2100秒（detail=false）或<=15秒（detail=true）。open已自动粗看0-min(2100,总时长)，续看直接用next_start当start，不必再重复首段：总长2160秒时open已看0-2100、next_start=2100，续看传start=2100,end=2160；next_start为None表示粗看已到末尾，可直接细看片段，如30-45。粗看提供带时间戳的稀疏分镜；需要连续动作细节时选择detail=true细看，最多32帧，保留单帧细节。',
          [Param('video_id', 'string', 'open_video返回的video_id；原样复制，不要填BV号、URL或attachment_id，也不要自行编造', required=True),
           Param('start', 'number', '起始绝对秒数（number，不是时间字符串），0<=start<end', required=True),
           Param('end', 'number', '结束绝对秒数（number），须大于start；单次跨度上限见工具说明，超出会报错', required=True),
           Param('detail', 'bool', 'true=细看，单次最多15秒、32帧；false=粗看，单次最多2100秒', default=False)], scope='视频', danger=True)
def watch_video_segment(video_id, start, end, detail=False):
    return _video_call('watch_video_segment', video_watch.watch_video_segment, video_id, start, end, detail)
