"""Bounded, session-local views of QQ forwards received on the trusted WS path."""
from collections import OrderedDict
from threading import Lock

_VIEWS = OrderedDict()
_LOCK = Lock()
MAX_NODES = 40
MAX_CHARS = 8000


def _render(messages, *, self_id=None):
    """Render bounded nodes and return their image URLs without following nesting."""
    from .qq import _segments, is_sticker_segment, mention_text
    if not isinstance(messages, list):
        return '', []
    notice = '\n[有限预览：最多40条、每条1000字、总8000字；超出部分未读取。]'
    lines, images, remaining, image_number = [], [], MAX_CHARS - len(notice), 0
    for message in messages[:MAX_NODES]:
        if not isinstance(message, dict):
            continue
        node = message.get('data') if message.get('type') == 'node' else message
        if not isinstance(node, dict):
            continue
        sender = node.get('sender')
        sender = sender if isinstance(sender, dict) else {}
        name = str(sender.get('nickname') or sender.get('card') or node.get('name') or '某人')[:40]
        body = node.get('message') or node.get('content') or node.get('raw_message') or ''
        body = body[:MAX_CHARS] if isinstance(body, str) else body[:200] if isinstance(body, list) else ''
        bits, size = [], 0
        for segment in _segments(body)[:200]:
            if not isinstance(segment, dict) or not isinstance(segment.get('data'), dict):
                continue
            kind, data = segment.get('type'), segment['data']
            value = (str(data.get('text') or '') if kind == 'text' else
                     mention_text(data, self_id=self_id, sender_id=node.get('user_id'),
                                   sender_card=sender.get('card')) if kind == 'at' else
                     '[嵌套转发未展开]' if kind in ('forward', 'node') else '[附件]')
            if kind in ('image', 'mface'):
                url = str(data.get('url') or data.get('file') or '').strip()
                if url and len(images) < 2:
                    image_number += 1
                    label = f'转发图片{image_number}'
                    value = f'[{label}]'
                else:
                    value = '[转发图片未查看：缺少地址或超过两张]'
                if len(value) > min(1000 - size, remaining - len(name) - 1 - size):
                    break
                if url and len(images) < 2:
                    images.append({'url': url, 'label': label,
                                   'face': is_sticker_segment(segment)})
            value = value[:min(1000 - size, remaining)]
            bits.append(value)
            size += len(value)
            if size >= 1000:
                break
        line = (name + '：' + ''.join(bits))[:remaining]
        lines.append(line)
        remaining -= len(line) + 1
        if remaining <= 0:
            break
    return ('\n'.join(lines) + notice if lines else ''), images


def render(messages, *, self_id=None):
    return _render(messages, self_id=self_id)[0]


async def receive(incoming, call):
    """Only the WS receiver calls this; one fetch per event, no nested fetches."""
    from .memory_privacy import trusted_target
    where = str(incoming.get('where') or '')
    if trusted_target(where) is None:
        return
    self_id = incoming.get('_mention_self_id')
    segments = incoming.get('原始段') or []
    nodes = [s for s in segments[:200] if isinstance(s, dict) and s.get('type') == 'node']
    for segment in segments[:200]:
        if not isinstance(segment, dict) or segment.get('type') != 'forward':
            continue
        data = segment.get('data')
        ident = data.get('id') if isinstance(data, dict) else None
        if type(ident) not in (str, int) or not str(ident).strip() or len(str(ident)) > 256:
            continue
        ident = str(ident).strip()
        try:
            result = await call('get_forward_msg', message_id=ident, id=ident)
            fetched = result.get('messages') if isinstance(result, dict) else result
        except Exception:
            fetched = []
        with _LOCK:
            _VIEWS[(where, ident)] = render(fetched, self_id=self_id)
            _VIEWS.move_to_end((where, ident))
            # ponytail: last 300 received forwards, process-local; old cards must be resent.
            while len(_VIEWS) > 300:
                _VIEWS.popitem(last=False)
        if isinstance(fetched, list):
            nodes.extend(fetched[:MAX_NODES])
        break
    incoming['合并转发'], incoming['转发图片'] = _render(nodes, self_id=self_id)


def read(where, ident):
    with _LOCK:
        return _VIEWS.get((where, ident))
