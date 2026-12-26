"""服务装配的聊天来源。地址选择记录格式，不授予身份、发送或工具权限。"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock

from . import db


@dataclass(frozen=True)
class ChatSource:
    """声明一个独占地址前缀。标准消息只需过滤后文字和明确的附件标记。"""
    namespace: str

    def accepts(self, target: str) -> bool:
        return bool(target) and all(ch.isprintable() and not ch.isspace() for ch in target)

    def speech_target(self, where: str) -> str:
        return where

    def text_reader(self, conn, where):
        """返回只在该快照中使用的函数。None 表示只能预览过滤过的文字。"""
        return lambda item: item['text'] if item['ask'] == item['text'] else None

    def on_text_seen(self, conn, where, ids):
        """可在收件事务中同步本地状态；不在这里请求网络或派发动作。"""

    def older_dialogue(self, where, edge):
        return []


class _Desktop(ChatSource):
    def accepts(self, target):
        return target == 'desktop'

    def text_reader(self, conn, where):
        from . import private_chat
        try:
            plain = private_chat.plain_message_ids(conn)
        except private_chat.StateError:
            plain = set()
        def read(item):
            mid = item['inc'].get('message_id')
            if (isinstance(mid, str) and mid in plain
                    and item['ask'] in (item['text'], private_chat.SOURCE_NOTE + '\n' + item['text'])):
                return item['text']
            return None
        return read

    def on_text_seen(self, conn, where, ids):
        from . import private_chat
        marks = ','.join('?' for _ in ids)
        mids = conn.execute(f"SELECT json_extract(packet,'$.inc.message_id') FROM chat_inbox "
                            f"WHERE where_key=? AND id IN ({marks})", (where, *ids))
        private_chat.mark_text_seen(conn, {mid for mid, in mids})


class _QQ(ChatSource):
    def speech_target(self, where):
        from . import qq
        kind, target = qq.split_where(where)
        ident = qq._strict_id(target)
        return f'{kind}:{ident}' if ident is not None else ''

    def text_reader(self, conn, where):
        # QQ 的展示文字可能包含已过滤的协议点名。引用和附件仍由完整收件提供。
        return lambda item: item['ask']

    def older_dialogue(self, where, edge):
        """Cold start: use only filtered chat turns matched to their pre-inbox time.

        Never replay turns.reply (drafts and tool logs) or select raw incoming text.
        A changed, merged or unidentifiable old turn is not a safe timeline anchor.
        """
        from .reply_context import QQ_CHAT_TURN
        turns = db.rows('SELECT id,ts_ms,who,text,tags FROM turns WHERE where_key=? AND ts_ms<? '
                        'ORDER BY ts_ms DESC,id DESC LIMIT 12', (where, edge))
        found = {}
        for turn in turns:
            try:
                tags = json.loads(turn['tags'])
            except (TypeError, ValueError):
                continue
            if (not isinstance(tags, list) or QQ_CHAT_TURN not in tags or not turn['text']
                    or turn['who'] == '多人'):
                continue
            # Only the timestamp is imported. A match cannot turn a raw row into input.
            match = db.rows("SELECT id,ts_ms FROM messages WHERE where_key=? AND is_bot=0 "
                            "AND ts_ms BETWEEN ? AND ? AND text=? AND who_name=? LIMIT 2",
                            (where, turn['ts_ms'] - 120000, turn['ts_ms'], turn['text'], turn['who']))
            if len(match) == 1:
                m = match[0]
                found[m['id']] = dict(turn_id=turn['id'], time=m['ts_ms'], name=turn['who'], content=turn['text'],
                                     history='旧版聊天摘录，不是新消息')
                if len(found) == 4:
                    break
        return sorted(found.values(), key=lambda r: r['time'])


_sources = {s.namespace: s for s in (_Desktop('local'), _QQ('private'), _QQ('group'))}
_lock = RLock()


def lookup(where) -> ChatSource | None:
    if not isinstance(where, str):
        return None
    prefix, sep, target = where.partition(':')
    source = _sources.get(prefix)
    return source if source and sep and source.accepts(target) else None


def is_chat(where) -> bool:
    return lookup(where) is not None


@contextmanager
def registered(*sources: ChatSource):
    """按服务生命周期成批安装；失败不留半批，读取方始终看到完整的一版。"""
    global _sources
    additions = {}
    with _lock:
        for source in sources:
            if not isinstance(source, ChatSource):
                raise ValueError('invalid chat source')
            key = source.namespace
            if (not isinstance(key, str) or not re.fullmatch('[a-z][a-z0-9_-]{0,47}', key)
                    or key in _sources or key in additions):
                raise ValueError('invalid or duplicate chat namespace')
            additions[key] = source
        _sources = {**_sources, **additions}
    try:
        yield
    finally:
        with _lock:
            _sources = {k: v for k, v in _sources.items() if k not in additions}


def group_outcomes():
    """Only read flags from a bounded inbox sample; never infer intent from an empty reply."""
    import sqlite3
    try:
        rows = db.rows("SELECT where_key,seen,delivery FROM chat_inbox ORDER BY id DESC LIMIT 100")
    except sqlite3.Error:  # Endpoint can be queried before the inbox exists.
        return None
    group = [r for r in rows if r["where_key"].startswith("group:")]
    return dict(sample=len(rows), groups=len(group),
                unseen=sum(not r["seen"] and not r["delivery"] for r in group),
                no_reply=sum(r["delivery"] == "no_reply" for r in group),
                failed=sum(r["delivery"] == "processing_failed" for r in group))
