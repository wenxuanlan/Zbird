"""Source-bound attachments. Only selected wire parts can earn a submission receipt."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
import json
import re


_SECOND = r'\d+(?:\.\d+)?(?:e[+-]?\d+)?'
_FRAME = re.compile(rf'视频帧\s*({_SECOND})\s*秒')
_CAPTION = re.compile(rf'字幕/转写 \[({_SECOND})[–-]({_SECOND})(?: 秒)?\] ')
_OMITTED = '因本轮上下文预算未附；需要该画面时可缩短区间复看。'


def sample_times(parts):
    """只读分镜标签。单格失败时整页仍有图，页标签也仍列出该格。"""
    attached, missing = set(), set()
    for i, part in enumerate(parts):
        label = part.get('text', '')
        if not label.startswith(('稀疏分镜', '细看：', '#')):
            continue
        delivered = i + 1 < len(parts) and parts[i + 1].get('type') == 'image_url'
        (attached if delivered else missing).update(map(float, _FRAME.findall(label)))
    return attached - missing, missing


def coverage(parts):
    """回执仅记录采样时间，不带字幕、调用参数或像素。"""
    samples, missing = sample_times(parts)
    attached = sorted(samples)

    def times(values):
        if len(values) > 8:
            return f'{values[0]:g}、…、{values[len(values)//2]:g}、…、{values[-1]:g}（共{len(values)}帧）'
        return '、'.join(f'{v:g}' for v in values) or '无'

    result = f'附图采样（秒）：{times(attached)}'
    if len(attached) > 1:
        a, b = max(zip(attached, attached[1:]), key=lambda pair: pair[1] - pair[0])
        result += f'；最大采样间隔{b-a:g}秒（{a:g}–{b:g}秒）'
    if missing:
        result += f'；未附采样（秒）：{times(sorted(missing))}'
    return result + '。'


def video_key(material):
    return (material['video_id'], material['start_s'], material['end_s'], material['detail'])


class VideoProjection:
    """一次请求内按已授权的实际附件求并集，不修改原批次或回执。"""

    def __init__(self):
        self.pages = {}
        self.gaps = set()
        self.captions = {}

    def _new_caption(self, video_id, label):
        # 同一句字幕在相邻片段边缘可能被裁过起止时间。异时重复台词仍要保留。
        match = _CAPTION.match(label)
        if match:
            start, end = map(float, match.groups())
            text = label[match.end():]
        else:
            start = end = 0
            text = label
        spans = self.captions.setdefault((video_id, text), [])
        index = bisect_left(spans, (start, end))
        for a, b in spans[max(0, index - 1):index + 1]:
            if (start, end) == (a, b) or max(start, a) < min(end, b):
                return False
        spans.insert(index, (start, end))
        return True

    def take(self, key, body, tool, comparison):
        kept = []
        for i, part in enumerate(body):
            label = part.get('text', '')
            if label.startswith('字幕/转写 [') and not self._new_caption(key[0], label):
                continue
            if part.get('type') == 'image_url':
                # 当前分镜的序号随片段变化，静止画面的像素则可能在多个时间点相同。
                page = body[i - 1].get('text', '') if i else ''
                identity = key, tuple(_FRAME.findall(page)) or (page, part['image_url']['url'])
                prior = self.pages.get(identity)
                if prior:
                    group, name, original = prior
                    # 同组打开与另行分段查看提供不同材料时，保留两次明确要求的比较视图。
                    if not comparison or comparison != group or name == tool or original == body:
                        if page and kept and kept[-1] is body[i - 1]:
                            kept.pop()
                        continue
                self.pages[identity] = (comparison if not prior else '', tool, body)
            kept.append(part)
        return kept

    def with_actual_gaps(self, key, body):
        """两次均匀裁剪保留的页可能互补；全部选定后再判定哪些仍未附。"""
        for part in body:
            label = part.get('text', '')
            if label.endswith(_OMITTED) and not label.startswith('字幕/转写 ['):
                identity = key, tuple(_FRAME.findall(label))
                if identity in self.pages or identity in self.gaps:
                    continue
                self.gaps.add(identity)
            yield part


@dataclass(eq=False)
class Batch:
    material: dict
    payload: object
    context: object
    spec: object
    call: dict | None = None  # read_image only; don't serialize pixels into this record
    comparison: str = ''
    duplicate_of: str = ''

    @property
    def video(self):
        return self.call is None

    @property
    def done(self):
        return self.material.get('completed' if self.video else 'receipt_recorded', False)

    @property
    def call_id(self):
        return self.material['model_tool_call_id' if self.video else 'tool_call_id']

    def messages(self, projection=None):
        if not self.video:
            return [image_label(self.material, self.payload['parts']),
                    {'role': 'user', 'content': list(self.payload['parts'])}]
        if self.duplicate_of:
            label = (f'【本次视频请求附件：model_tool_call_id={self.call_id}】本次请求已附0图0字幕；'
                     f'同组重复调用，以 model_tool_call_id={self.duplicate_of} 的实际附件为准。')
            return [{'role': 'user', 'content': [{'type': 'text', 'text': label}]}]
        body = self.payload
        if projection is not None:
            body = projection.take(video_key(self.material), body, self.material['tool'], self.comparison)
        repeated = len(body) != len(self.payload)
        if repeated and not any(video_counts(body).values()):
            body = []
        parts = [None, *body]
        video_label(self.call_id, parts)
        if repeated:
            parts[0]['text'] += '与同批视频附件重复的内容不重复提交。'
        return [{'role': 'user', 'content': parts}]


def enqueue(queue, comparison_id, batch):
    """Associate same-round siblings, including ones deferred by the wire budget."""
    for earlier in queue:
        if earlier.video == batch.video and not earlier.done:
            batch.comparison = earlier.comparison or comparison_id
            earlier.comparison = batch.comparison
            if batch.video:
                batch.material['comparison'] = earlier.material['comparison'] = batch.comparison
            break
    if batch.video and batch.comparison:
        # 重复调用可能排在另一片之后，跨过预算边界。只记关联 ID，不借用原回执或像素。
        for earlier in queue:
            if (earlier.video and not earlier.done and earlier.context is batch.context
                    and earlier.material['tool'] == batch.material['tool']
                    and video_key(earlier.material) == video_key(batch.material)
                    and earlier.payload == batch.payload):
                batch.duplicate_of = earlier.call_id
                break
    queue.append(batch)


def image_label(material, parts):
    source = {k: v for k, v in material.items() if k != 'receipt_recorded'}
    count = sum(p.get('type') == 'image_url' for p in parts)
    return {'role': 'user', 'content': '【本次图片请求附件；来源不是授权】\n'
            + json.dumps(source, ensure_ascii=False) + f'\nimage_parts={count}'}


def video_counts(parts):
    return {'image_parts': sum(p.get('type') == 'image_url' for p in parts),
            'subtitle_parts': sum(p.get('type') == 'text' and
                                  p.get('text', '').startswith('字幕/转写 [') for p in parts)}


def video_label(call_id, parts):
    counts = video_counts(parts[1:])
    images, subtitles = counts['image_parts'], counts['subtitle_parts']
    if images and subtitles:
        guide = '可直接根据本次附图和字幕观察、分析。'
    elif images:
        guide = '只有采样画面，没有字幕。'
    elif subtitles:
        guide = '只有字幕/转写，没有附图。'
    else:
        guide = '本次没有可供观察的画面或字幕。'
    if images:
        guide += '画面直接以带时间标记的图片提供，没有另写逐帧描述。'
    parts[0] = {'type': 'text', 'text':
        f'【本次视频请求附件：model_tool_call_id={call_id}】本次请求已附{images}图{subtitles}字幕；{guide}'}


def _trim(parts, images, count, detail):
    if detail or count < 2:
        keep = set(images[:count])
    else:
        keep = {images[round(i * (len(images) - 1) / (count - 1))] for i in range(count)}
    result = parts.copy()
    for index in reversed(images):
        if index not in keep:
            result.pop(index)
            result[index - 1] = {'type': 'text', 'text': parts[index - 1]['text'] + _OMITTED}
    return result


def plan(batches, fits):
    """Take the longest whole prefix. Only trim frames if the first batch alone is too big."""
    selected, extra, waiting = [], [], []
    projection = VideoProjection() if len(batches) > 1 else None
    whole = [(b, b.messages(projection)) for b in batches]
    if len(batches) > 1:
        messages = [m for _, group in whole for m in group]
        if fits(messages):
            return [(b, group[-1]['content']) for b, group in whole], messages
    for i, (batch, messages) in enumerate(whole):
        parts = messages[-1]['content']
        rest = batches[i + 1:]
        pending = ([{'role': 'user', 'content': '【本次预算未附，后续请求待提交】'
                     + '、'.join(str(b.call_id) for b in rest)}] if rest else [])
        if not fits(extra + messages + pending):
            if selected:
                extra.extend(waiting)
                break
            if batch.video:
                original = parts
                images = [j for j, p in enumerate(parts) if p.get('type') == 'image_url']
                # 每次从完整页序列重排；字幕不裁，连纯文字也放不下时仍按预算失败。
                for count in reversed(range(len(images))):
                    parts = _trim(original, images, count, batch.material['detail'])
                    video_label(batch.call_id, parts)
                    messages[-1]['content'] = parts
                    if fits(messages + pending):
                        break
        selected.append((batch, parts))
        extra.extend(messages)
        waiting = pending
    return selected, extra


def finish(values, stage):
    from . import work_events
    for batch in values.get('visuals', ()):
        if batch.video and not batch.material.get('attempted'):
            work_events.emit('progress', tool=batch.material['tool'], status='not_submitted',
                details={'phase': 'model_callable_submission', 'stage': stage,
                         'model_tool_call_id': batch.call_id, 'image_parts': 0, 'subtitle_parts': 0})
        elif not batch.video and batch.call.get('image_submission') != 'submitted':
            batch.call['image_submission'] = 'not_submitted'
            batch.call['text'] += '\n图片读取成功，但来源结束前图片未提交模型。'
    return values.get('image_calls', ())


def subtitles(material):
    status = material.get('subtitle_status') or '未知'
    gaps = '、'.join(f'{a:g}–{b:g}' for a, b in material.get('gaps', ()))
    return f'字幕状态={status}；' + (f'转写缺口（秒）：{gaps}。' if gaps else '')
