"""统一聊天查阅：过滤包、只读快照、分组与按行变化。无平台传输或授权逻辑。"""
from __future__ import annotations

import json
import time
from typing import NamedTuple

from . import db
from .chat_sources import is_chat, lookup


def dumps(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


def _packet(item):
    # Only the post-plugin display version. Never resurrect a replaced original via inc.text.
    inc = item['inc']
    media = {k: inc[k] for k in ('ts_ms', 'message_id', 'event_type', 'at_me', '引用id',
             '图片', '图片是表情', '转发图片', '视频', '文件') if k in inc}
    quote = inc.get('引用')
    if isinstance(quote, dict):
        media['引用'] = {k: quote[k] for k in ('图片', '图片是表情', '转发图片', '视频') if k in quote}
    if '合并转发' in inc or (isinstance(quote, dict) and '合并转发' in quote):
        media['合并转发'] = True
    if inc.get('has_attachments') or inc.get('attachment_ids'):
        media['has_attachments'] = True
    media['ts_ms'] = inc.get('ts_ms') or int(time.time() * 1000)
    packet = dict(uid=item['uid'], name=item['name'], text=item['text'], inc=media,
                  muted=bool(item.get('muted')), mentioned=item['mentioned'], is_group=item['is_group'])
    ask = item['ask']
    if item['text'] and ask.endswith(item['text']):
        packet['prefix'] = ask[:-len(item['text'])]
    else:
        packet['ask'] = ask
    return dumps(packet)


def _unpack(row):
    item = json.loads(row['packet'])
    if 'prefix' in item:
        item['ask'] = item.pop('prefix') + item['text']
    item.update(where=row['where_key'], inbox_id=row['id'], lease=None, plan={},
                keep=False, credential=None, trigger={'seq': row['history_id']})
    item['inc'].update(where=item['where'], uid=item['uid'], text=item['text'])
    return item


def record(item, *, brief=False):
    inc = item['inc']
    data = dict(id=item['inbox_id'], time=inc['ts_ms'], uid=item['uid'], name=item['name'],
                at_me=bool(inc.get('at_me')), message_id=inc.get('message_id'),
                reply_to=inc.get('引用id'), images=len(inc.get('图片') or ()) or None,
                quoted_images=len((inc.get('引用') or {}).get('图片') or ()) or None,
                forwarded_images=len(inc.get('转发图片') or ()) or None,
                content=item['ask'][:300] if brief else item['ask'])
    return {k: v for k, v in data.items() if v not in (None, '')}


def _blocks(records):
    """输入已按时间排好；首次出现决定窗序，窗内保留原顺序。"""
    groups = {}
    for row in records:
        groups.setdefault(row['where'], []).append({k: v for k, v in row.items() if k != 'where'})
    return [dict(where=where, records=rows) for where, rows in groups.items()]


def _sent(row):
    return dict(sent_id=row['id'], time=row['ts_ms'], author='竹鸟（实际发言）', content=row['text'])


def _row_key(row):
    # 只有正整数表示 chat_inbox 行；流水号、旧版摘录和平台 message_id 均不能用于标已读。
    if 'id' in row:
        return row['id']
    if 'sent_id' in row:
        return ('sent', row['sent_id'])
    return ('turn', row['turn_id'])


class _Position(NamedTuple):
    # 不比较 seen：本页自己的已读确认不是聊天变化。预览位置不等于读到全文。
    processed: bool
    delivery: str
    preview: bool

    @classmethod
    def of(cls, row):
        return cls(bool(row.get('processed')), row.get('delivery', ''),
                   bool(row.get('preview') or not row.get('content')))


class _RecentLine(NamedTuple):
    key: int | tuple[str, int]
    where: str
    text: str
    unread: bool
    position: _Position


class RecentPage(NamedTuple):
    """只保存工具调用时的过滤快照。先扣已展示行，再按字符预算取页，确认时不重查正文。"""
    where: str
    records: tuple[_RecentLine, ...]
    delta: bool = False
    older: bool = False
    clipped: bool = False
    previewed: bool = False
    # 查询时的收件上界只用于识别之后的来信；绝不用它批量确认已读。
    edge: int | None = None
    sent_edge: int | None = None
    limit: int = 80

    @property
    def lines(self):
        return self._tail(12000)

    def _tail(self, remaining):
        for i in range(len(self.records) - 1, -1, -1):
            remaining -= len(self.records[i].text) + 1
            if remaining < 0:
                return self.records[i + 1:]
        return self.records

    @property
    def unread(self):
        return tuple(line.key for line in self.lines if line.unread)

    @property
    def text(self):
        lines = self.lines
        if not self.where:
            return dumps(_blocks(json.loads(r.text) for r in lines))
        body = [r.text for r in lines]
        gaps = []
        if self.older:
            gaps.append('还有更早未读在 limit 范围外，可继续查阅' if self.delta
                        else '有更早记录在 limit 范围外，可调大 limit 回看')
        if self.clipped or len(lines) < len(self.records):
            gaps.append('本页篇幅不足，有行未展示，可取增量或用 chat_inbox 查阅')
        elif self.delta and not lines:
            body.append(dumps(dict(where=self.where, result='截至本次检查，查阅范围内没有新增。')))
        if self.previewed or any(r.position.preview for r in lines):
            gaps.append('有记录仅作预览，未据此确认已读；完整材料用 chat_inbox.read')
        if gaps:
            body.append(dumps(dict(where=self.where, 缺口='；'.join(gaps))))
        return '\n'.join(body) or '没有额外的聊天记录。'

    def changes(self, shown):
        rows = []
        previewed = False
        for row in self.records:
            prior = shown.get(row.key)
            current = row.position
            if prior is None or (prior.preview and not current.preview):
                rows.append(row)
            elif prior.processed != current.processed or prior.delivery != current.delivery:
                # 同一行只变了结算状态，不再展开原话。
                status = dict(where=self.where, id=row.key, processed=current.processed,
                              delivery=current.delivery, change='处理状态变化')
                rows.append(row._replace(text=dumps(status), unread=False))
            elif prior.preview:
                previewed = True
        return self._replace(records=tuple(rows), previewed=previewed)

    def without(self, ids):
        if not ids:
            return self
        lines = self.lines
        return self._replace(records=tuple(r for r in lines if r.key not in ids),
                             clipped=self.clipped or len(lines) < len(self.records))

    def followup(self):
        # A short, immutable tail, not a live feed or a second acknowledgement.
        rows = tuple(r._replace(unread=False) for r in self._tail(3200)
                     if not (self.delta and r.position.preview))
        if rows:
            # 后续推理可参考原话，但不重放查阅前的未读状态。
            def recap(line):
                if not isinstance(line.key, int):
                    return line
                data = json.loads(line.text)
                data.pop('seen', None)
                data['history'] = '上次查阅，非新增'
                return line._replace(text=dumps(data))
            rows = tuple(map(recap, rows))
        return RecentPage(self.where, rows) if rows else None


def _incoming_entry(row, reader):
    """None 只作预览。所有来源都只从过滤后的包读取，不把原始附件、路径当成文字。"""
    item = _unpack(row)
    inc = item['inc']
    data = record(item)
    partial = (item.get('muted') or '引用' in inc or
               any(inc.get(k) for k in ('has_attachments', '图片', '视频', '文件', '转发图片', '引用id', '合并转发')))
    body = None if reader is None or partial else reader(item)
    if body is None:
        data['content'] = item['text']
        data['preview'] = '已屏蔽，仅作背景' if item.get('muted') else '仅文字预览'
    else:
        data['content'] = body
    data.update(where=row['where_key'], seen=bool(row['seen']), processed=bool(row['processed']))
    if row['seen']:
        data['history'] = '已读历史，非新增'
    if row['delivery']:
        data['delivery'] = row['delivery']
    full = bool(body) and len(body) <= 1200
    return data['time'], row['history_id'], data, full and not row['seen']


def _recent_line(stamp, data, available):
    data['time'] = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(stamp / 1000))
    if len(data.get('content', '')) > 1200:
        data['content'] = data['content'][:1200] + '…（节选）'
        data['preview'] = '正文未完整展示'
    return _RecentLine(_row_key(data), data['where'], dumps(data), available, _Position.of(data))


def _actual(conn, where, limit, *, after=0, through=2**63-1):
    clause = 'AND where_key=:where' if where else ''
    return conn.execute(f"""SELECT id,ts_ms,where_key,text FROM messages
        WHERE is_bot=1 {clause} AND id>:after AND id<=:through
        ORDER BY ts_ms DESC,id DESC LIMIT :limit""",
        dict(where=where, after=after, through=through, limit=limit))


def recent_page(where, limit, *, delta=None):
    """默认只取未读；显式回看才合并历史与实际发言；总览永远不确认。"""
    if delta is None:
        delta = bool(where)
    source = lookup(where)
    if (where and source is None) or (delta and not where):
        raise ValueError('请指定已接入的会话地址')
    clauses = []
    if where:
        clauses.append('where_key=:where')
    if delta:
        clauses.append('seen=0')
    condition = 'WHERE ' + ' AND '.join(clauses) if clauses else ''
    size = limit + 1 if where else limit
    boundary = sent_edge = None
    with db.ro() as conn:
        conn.execute('BEGIN')
        if where:
            # 跟进只看查询之后到达的行；不能把最大 ID 当作已读位置。
            boundary = conn.execute('SELECT COALESCE(MAX(id),0) FROM chat_inbox WHERE where_key=?',
                                    (where,)).fetchone()[0]
            sent_edge = conn.execute('SELECT COALESCE(MAX(id),0) FROM messages WHERE where_key=? AND is_bot=1',
                                     (where,)).fetchone()[0]
        incoming = conn.execute(f'SELECT * FROM chat_inbox {condition} ORDER BY id DESC LIMIT :size',
                                dict(where=where, size=size)).fetchall()
        reader = source.text_reader(conn, where) if source and incoming else None
        entries = [_incoming_entry(row, reader) for row in incoming if is_chat(row['where_key'])]
        if not delta:
            for row in _actual(conn, where, size):
                if is_chat(row['where_key']):
                    entries.append((row['ts_ms'], row['id'], dict(_sent(row), where=row['where_key']), False))
    if source and not delta and len(entries) < limit:
        edge = json.loads(incoming[-1]['packet'])['inc']['ts_ms'] if incoming else 2**63 - 1
        for old in source.older_dialogue(where, edge):
            entries.append((old['time'], 0, dict(old, where=where), False))
    rows = sorted(entries, key=lambda x: x[:2], reverse=True)[:limit]
    records = tuple(_recent_line(stamp, data, full) for stamp, _, data, full in reversed(rows))
    return RecentPage(where, records, delta, older=len(entries) > limit,
                      edge=boundary, sent_edge=sent_edge, limit=limit)


def with_receipts(page, shown, first_sent):
    """显式增量：只补已经查阅过的行的结算变化和首次查阅后的实际发送。不重读来信正文。"""
    room = page.limit - len(page.records)
    if room <= 0 or first_sent is None or page.sent_edge is None:
        return page
    # 只核对本次工作确实呈现过的收件 ID。状态摘要不充当正文，不再确认已读。
    ids = [k for k in shown if type(k) is int]
    changes = []
    with db.ro() as conn:
        conn.execute('BEGIN')
        if ids:
            for rid, done, delivery in conn.execute(
                    'SELECT id,processed,delivery FROM chat_inbox WHERE where_key=? AND seen=1 '
                    'AND id IN (SELECT value FROM json_each(?)) ORDER BY id DESC',
                    (page.where, dumps(ids))):
                old = shown[rid]
                now = old._replace(processed=bool(done), delivery=delivery)
                if old != now:
                    status = dict(where=page.where, id=rid, processed=bool(done),
                                  delivery=delivery, change='处理状态变化')
                    changes.append(_RecentLine(rid, page.where, dumps(status), False, now))
                    if len(changes) >= room:
                        break
        if page.sent_edge > first_sent and len(changes) < room:
            for r in _actual(conn, page.where, 80, after=first_sent, through=page.sent_edge):
                if ('sent', r['id']) not in shown:
                    changes.append(_recent_line(r['ts_ms'], dict(_sent(r), where=page.where), False))
                    if len(changes) >= room:
                        break
    # 尾部是未读原文；优先保证它的篇幅，回执超出预算下次仍可再查。
    return page._replace(records=tuple(reversed(changes)) + page.records)
