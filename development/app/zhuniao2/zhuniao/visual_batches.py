"""Source-bound attachments. Only selected wire parts can earn a submission receipt."""
from __future__ import annotations

from dataclasses import dataclass
import json


@dataclass(eq=False)
class Batch:
    material: dict
    payload: object
    context: object
    spec: object
    call: dict | None = None  # read_image only; don't serialize pixels into this record
    comparison: str = ''

    @property
    def video(self):
        return self.call is None

    @property
    def done(self):
        return self.material.get('completed' if self.video else 'receipt_recorded', False)

    @property
    def call_id(self):
        return self.material['model_tool_call_id' if self.video else 'tool_call_id']

    def messages(self):
        if not self.video:
            return [image_label(self.material, self.payload['parts']),
                    {'role': 'user', 'content': list(self.payload['parts'])}]
        parts = [None, *self.payload]
        video_label(self.call_id, parts)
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


def plan(batches, fits):
    """Take the longest whole prefix. Only trim frames if the first batch alone is too big."""
    selected, extra, waiting = [], [], []
    if len(batches) > 1:
        whole = [(b, b.messages()) for b in batches]
        messages = [m for _, group in whole for m in group]
        if fits(messages):
            return [(b, group[-1]['content']) for b, group in whole], messages
    for i, batch in enumerate(batches):
        messages = batch.messages()
        parts = messages[-1]['content']
        rest = batches[i + 1:]
        pending = ([{'role': 'user', 'content': '【本次预算未附，后续请求待提交】'
                     + '、'.join(str(b.call_id) for b in rest)}] if rest else [])
        if not fits(extra + messages + pending):
            if selected:
                extra.extend(waiting)
                break
            if batch.video:
                while True:
                    index = next((j for j in range(len(parts) - 1, 0, -1)
                                  if parts[j].get('type') == 'image_url'), None)
                    if index is None:
                        break  # Uncut subtitles: normal budget failure if they still don't fit.
                    parts.pop(index)
                    parts[index - 1] = {'type': 'text', 'text': parts[index - 1]['text']
                        + '因本轮上下文预算未附；需要该画面时可缩短区间复看。'}
                    video_label(batch.call_id, parts)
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
