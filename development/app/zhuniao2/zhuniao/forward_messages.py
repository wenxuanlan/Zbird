"""Bounded, process-local views of QQ forwards received on the trusted WS path."""
from collections import OrderedDict
from dataclasses import dataclass, field
import json
import secrets
from threading import Lock

from .qq_file_attachments import receiving_account, receiving_owner

_VIEWS = OrderedDict()
_LATEST = {}
_LOCK = Lock()
MAX_NODES = 40
MAX_CHARS = 8000
_NOTICE = '\n[有限预览：最多40条、每条1000字、总8000字；超出部分未读取。]'


@dataclass(frozen=True)
class _View:
    account: str
    where: str
    actor: str
    message_id: str
    card: str
    text: str
    owner: object | None = field(repr=False)

    @property
    def key(self):
        return self.account, self.where, self.card

    @property
    def cited_text(self):
        mid = json.dumps(self.message_id, ensure_ascii=False)
        source = f'QQ 收件出处：{self.where}，发送者 {self.actor}，消息 {mid}。\n'
        return (source + self.text.removesuffix(_NOTICE))[:MAX_CHARS - len(_NOTICE)] + _NOTICE


def _remember(view):
    # Platform card ids are not unique across sources. Only a fresh receipt can
    # name a particular preview across inputs, including repeated copies.
    ref = 'qqf:' + secrets.token_hex(16)
    with _LOCK:
        _VIEWS[ref] = view
        if view.card:
            _LATEST[view.key] = ref
        while len(_VIEWS) > 300:
            old, removed = _VIEWS.popitem(last=False)
            if _LATEST.get(removed.key) == old:
                del _LATEST[removed.key]
    return ref


def _render(messages, *, self_id=None, max_chars=MAX_CHARS):
    """Render bounded nodes and return their image URLs without following nesting."""
    from .qq import _segments, is_sticker_segment, mention_text
    if not isinstance(messages, list):
        return '', []
    lines, images, remaining, image_number = [], [], max_chars - len(_NOTICE), 0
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
    return ('\n'.join(lines) + _NOTICE if lines else ''), images


def render(messages, *, self_id=None):
    return _render(messages, self_id=self_id)[0]


async def receive(incoming, call):
    """Only the WS receiver calls this; one fetch per event, no nested fetches."""
    from .memory_privacy import trusted_target
    from .qq import _strict_id
    incoming.pop('转发引用', None)
    incoming['合并转发'], incoming['转发图片'] = '', []
    where = str(incoming.get('where') or '')
    if trusted_target(where) is None or not where.startswith(('private:', 'group:')):
        return
    account = receiving_account()
    self_id = incoming.get('_mention_self_id')
    if account and self_id is not None and str(_strict_id(self_id)) != account:
        return
    actor = str(incoming.get('uid') or '')
    if actor and (not _strict_id(actor) or (where.startswith('private:') and where != 'private:' + actor)):
        return
    mid = incoming.get('message_id')
    owner = receiving_owner() if account else None
    # Validated quotes without original sender/message fields stay address-scoped.
    can_issue = (owner is not None and actor and type(mid) in (int, str)
                 and mid and str(mid).strip() and len(str(mid)) <= 200)
    segments = incoming.get('原始段') or []
    nodes = [s for s in segments[:200] if isinstance(s, dict) and s.get('type') == 'node']
    card, text = '', ''
    for segment in segments[:200]:
        if not isinstance(segment, dict) or segment.get('type') != 'forward':
            continue
        data = segment.get('data')
        ident = data.get('id') if isinstance(data, dict) else None
        if type(ident) not in (str, int) or not str(ident).strip() or len(str(ident)) > 256:
            continue
        card = str(ident).strip()
        try:
            result = await call('get_forward_msg', message_id=card, id=card)
            fetched = result.get('messages') if isinstance(result, dict) else result
        except Exception:
            fetched = []
        if account != receiving_account():
            return
        text = render(fetched, self_id=self_id)
        if isinstance(fetched, list):
            nodes.extend(fetched[:MAX_NODES])
        break
    if not card and can_issue:
        text = render(nodes, self_id=self_id)
    hint = ''
    if card or text:
        ref = _remember(_View(account, where, actor, str(mid or ''), card, text, owner))
        if can_issue and text:
            incoming['转发引用'] = ref
            hint = f'收件引用：qq_read_forward(转发id="{ref}")\n'
    preview, incoming['转发图片'] = _render(nodes, self_id=self_id, max_chars=MAX_CHARS - len(hint))
    incoming['合并转发'] = hint + preview


def read(where, ident):
    from . import execution
    ctx = execution.current()
    owner = execution.job_owner(ctx)
    account = receiving_account()
    if not isinstance(ident, str) or (ctx is not None and where != ctx.where_key):
        return None
    explicit = ident.startswith('qqf:')
    if explicit and ctx is None:
        return None
    with _LOCK:
        ref = ident if explicit else _LATEST.get((account, where, ident))
        view = _VIEWS.get(ref)
    if view is None or view.account != account:
        return None
    if owner is not None:
        if not account or view.owner is not owner:
            return None
    elif (view.where != where or (ctx is not None and where.startswith('private:')
                                  and where != 'private:' + ctx.actor)):
        return None
    if explicit:
        if not view.actor or not view.message_id or view.owner is None or not view.text:
            return None
        return view.cited_text
    return view.text
