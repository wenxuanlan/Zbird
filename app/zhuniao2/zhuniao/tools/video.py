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
    text = '' if text is None else str(text)
    return {**result, 'text': f'video_id={video_id}；续看时把它作为 watch_video_segment 的 video_id 传入。\n' + text}


def _call(fn, *args):
    try:
        return _receipt(fn(*args))
    except video_watch.execution.BudgetExceeded:
        raise
    except GateClosed:
        raise
    except video_watch.VideoError as exc:
        code = str(exc)
        if code == _CACHE_MISSING:
            return {'ok': False, 'text': '视频缓存不存在，请用原来源重新调用 open_video，并使用新返回的 video_id 续看。',
                    'error_code': code}
        return {'ok': False, 'text': '视频材料未完成：' + code, 'error_code': code}
    except Exception:
        return {'ok': False, 'text': '视频材料获取或处理失败，未取得完整观察。', 'error_code': 'video_processing_failed'}


@register('open_video', '先打开视频，url/attachment_id/path恰好填一个；自动粗看0-min(1500,总时长)秒并返回video_id（64位小写十六进制缓存标识）和next_start，粗看已到末尾时next_start为None。复看时把video_id原样传给watch_video_segment。BV号只放url。粗看是带编号和绝对秒时间戳的稀疏分镜，不是连续视频；动作或小字请按时间区间detail=true细看。',
          [Param('url', 'string', 'B站https视频URL或BV号（BV只填这里，含分P）', default=''),
           Param('attachment_id', 'string', '本轮或已验证引用给出的QQ视频标识；失效请重发/重引', default=''),
           Param('path', 'string', '当前配置的工作区内MP4/FLV相对或绝对路径，须有read_file权限', default='')], scope='视频', danger=True)
def open_video(url='', attachment_id='', path=''):
    return _call(video_watch.open_video, url, attachment_id, path)


@register('watch_video_segment', '复看已打开的片段，必须先open_video拿到video_id；start/end是绝对秒数（number，不是时间字符串），0<=start<end且start<视频总时长；单次跨度end-start<=1500秒（detail=false）或<=15秒（detail=true）。open已自动粗看0-min(1500,总时长)，续看直接用next_start当start，不必再重复首段：总长1560秒时open已看0-1500、next_start=1500，续看传start=1500,end=1560；next_start为None表示粗看已到末尾，可直接细看片段，如30-45。粗看提供稀疏分镜，不能据此声称看清连续动作；按分镜绝对秒时间戳选择detail=true细看，保留单帧细节。',
          [Param('video_id', 'string', 'open_video返回的video_id；原样复制，不要填BV号、URL或attachment_id，也不要自行编造', required=True),
           Param('start', 'number', '起始绝对秒数（number，不是时间字符串），0<=start<end', required=True),
           Param('end', 'number', '结束绝对秒数（number），须大于start；单次跨度上限见工具说明，超出会报错', required=True),
           Param('detail', 'bool', 'true=细看，单次最多15秒；false=粗看，单次最多1500秒', default=False)], scope='视频', danger=True)
def watch_video_segment(video_id, start, end, detail=False):
    return _call(video_watch.watch_video_segment, video_id, start, end, detail)
