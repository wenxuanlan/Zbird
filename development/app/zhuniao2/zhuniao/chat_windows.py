"""One main session, durable filtered inboxes. No credentials in SQLite or model tools."""
from __future__ import annotations

import json
from threading import RLock
import time
from collections import OrderedDict

from . import db, model_usage

PREFS = 'chat_windows_v1'
REVIEWS = 'chat_window_reviews_v1'
REVISIT_SECONDS = 300
NOTICE = 'local:inbox'
OBSERVE = ('【聊天窗口】按时间观察聊天记录，不是每个人都在向你提问。'
           '先分清谁说话、对谁说。引用指向、点名、紧接的问答和话题比单个代词重要；群里的“你”可能指别人。'
           '别人之间的请求不是对你的委托；可以接话，指代不清可以先听或问清。'
           'new_ids 是本批窗口行号。send_message 引用已读行用 reply_row，引用平台 message_id 用 reply_to，二选一。'
           '可以参与或不说话。历史不是新委托。切窗不改变本轮的发送目标。'
           '接下需要稍后兑现的事时，用 start_task 留下目标和下一步；处理消息不代表任务交付。')
MODES = ('normal', 'chat', 'focus', 'quiet')

# Shared by the runtime timeline and the task dashboard. Only these codes leave the driver.
NOTICE_ERRORS = {
    'selection_failed': '选择聊天窗口失败（未记录具体原因）',
    'selection_store': '选窗请求被拒绝（HTTP 400，字段 store），请从请求主体中移除 store',
    'selection_http_400': '选窗请求参数被拒绝（HTTP 400）',
    'selection_http_401': '选窗请求未通过认证（HTTP 401）',
    'selection_http_402': '选窗请求需要付款或额度（HTTP 402）',
    'selection_http_403': '选窗请求被服务商拒绝（HTTP 403）',
    'selection_http_404': '选窗接口或模型未找到（HTTP 404）',
    'selection_http_429': '选窗请求受到限流（HTTP 429）',
    'selection_upstream': '选窗时模型服务出错（HTTP 5xx）',
    'selection_prepare': '选窗请求准备失败，请核对模型配置',
    'selection_budget': '选窗请求未取得执行预算',
    'selection_request': '选窗请求未成功，请检查连接和模型服务',
    'selection_response': '选窗模型没有返回可用结果',
    'selection_tool': '选窗模型返回的工具调用无效',
    'selection_local': '本地处理窗口通知失败',
}


def notice_error(exc):
    """Never persist exception text, upstream payloads or model arguments."""
    from .llm import LLMError
    if isinstance(exc, LLMError):
        status = exc.status_code
        if type(status) is int:
            if status == 400 and exc.diagnostic_field == 'store':
                return 'selection_store'
            if 500 <= status <= 599:
                return 'selection_upstream'
            if f'selection_http_{status}' in NOTICE_ERRORS:
                return f'selection_http_{status}'
        if exc.stage in ('prepare', 'budget', 'request', 'response'):
            return 'selection_' + exc.stage
        return 'selection_request'
    if isinstance(exc, InvalidWindowCall):
        return 'selection_tool'
    return 'selection_local'


class InvalidWindowCall(ValueError):
    pass


def is_chat(where):
    return isinstance(where, str) and (where.startswith(('group:', 'private:')) or where == 'local:desktop')


def dumps(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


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


def schema():
    return {'type': 'function', 'function': {
        'name': 'chat_window',
        'description': ('list 看窗口；open 切换唯一主窗口，watch/unwatch 增减关注，未读正文由该窗口独立呈现。'
                        'preview 预览、history 翻阅（before 为窗口行号），均不标已读；unfinished 看未处理。'
            'defer 指定 where、minutes 稍后再提醒，skip 略过当前未读不再提醒，均不标已读。'
            'mode: normal 正常、chat 随时聊天、focus 只看主窗口、quiet 暂停自动查看。'
                        'minutes 设置模式持续分钟数，专注和暂停默认 30 分钟。'),
        'parameters': {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['list', 'open', 'watch', 'unwatch', 'preview',
                                                   'history', 'mode', 'unfinished', 'defer', 'skip']},
            'where': {'type': 'string'}, 'mode': {'type': 'string', 'enum': list(MODES)},
            'minutes': {'type': 'integer', 'minimum': 1},
            'before': {'type': 'integer', 'minimum': 1}},
            'required': ['action'], 'additionalProperties': False}}}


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


class ChatWindows:
    def __init__(self):
        self.wake = lambda: None
        self.available = lambda where: True
        self.live = OrderedDict()
        self.lock = RLock()
        self.paused = set()
        self.explicit = set()
        self.reading = ''
        self.main = ''
        self.watching = set()
        self.mode = 'normal'
        self.until = 0
        self.failed_notice = ()
        self.reviews = {}
        self.checked_at = 0
        self._cost_lock = RLock()
        self._cost = {}
        self._selection_cost = {}

    def start(self, wake, available):
        self.wake, self.available = wake, available
        with self._cost_lock:
            self._cost.clear()
            self._selection_cost.clear()
        self.live.clear()
        self.paused.clear()
        self.explicit.clear()
        self.reading = ''
        prefs = json.loads(db.meta_get(PREFS, '{}'))
        self.main = prefs.get('main', '')
        self.watching = set(prefs.get('watching', []))
        self.mode = prefs.get('mode', 'normal')
        self.until = prefs.get('until', 0)
        self.failed_notice = ()
        # One deadline per window edge. A zero deadline is a deliberate dismissal
        # or a spent reminder. Old versions didn't distinguish these: revisit once.
        prior = json.loads(db.meta_get(REVIEWS, '{}'))
        self.reviews = {}
        for row in self.unread():
            if not row['notified']:
                continue
            where, edge = row['where_key'], row['edge']
            saved = prior.get(where)
            self.reviews[where] = (saved if saved and saved[0] == edge
                                   else [edge, time.time() + REVISIT_SECONDS, False])
        self.checked_at = 0
        if self.reviews != prior:
            db.meta_set(REVIEWS, dumps(self.reviews))

    def call(self, kind, model, request, **options):
        """Host-call counters, not a bill. Missing usage is counted separately."""
        with self._cost_lock:
            stats = self._cost.setdefault(kind, model_usage.empty())
            stats['attempts'] += 1
        token = model_usage.purpose.set(kind)
        try:
            response = model(request, **options)
        except BaseException:
            with self._cost_lock:
                stats['failed'] += 1
                model_usage.collect(stats, None)
            raise
        finally:
            model_usage.purpose.reset(token)
        with self._cost_lock:
            stats['returned'] += 1
            model_usage.collect(stats, response.get('usage') if isinstance(response, dict) else None)
        return response

    def costs(self):
        with self._cost_lock:
            return {key: dict(row) for key, row in self._cost.items()}

    def take_selection_cost(self, where, edge):
        """Deliver a decision at most once, only to its exact displayed inbox edge."""
        with self._cost_lock:
            selected, costs = self._selection_cost.pop(where, (None, None))
            return costs if selected == edge else None

    def _save(self):
        db.meta_set(PREFS, dumps(dict(main=self.main, watching=sorted(self.watching),
                                      mode=self.mode, until=self.until)))
        self.wake()

    def next_alarm(self):
        # After an overdue check, blocked/busy windows wait for the normal wake
        # (mode expiry, idle, new arrival), not a zero-delay polling loop.
        with self.lock:
            due = [item[1] for item in self.reviews.values() if item[1] > self.checked_at]
            if self.until:
                due.append(self.until)
            return min(due, default=0)

    def expire(self):
        with self.lock:
            self.checked_at = time.time()
            if self.until and self.checked_at >= self.until:
                self.mode, self.until = 'normal', 0
                self._save()

    def receive(self, items):
        with self.lock:
            self._insert(items)
        self.wake()

    def _insert(self, items):
        bindings = {}
        with db.tx() as conn:
            for item in items:
                uid = conn.execute(
                    'INSERT INTO chat_inbox(where_key,history_id,at_me,packet) VALUES(?,?,?,?)',
                    (item['where'], (item.get('trigger') or {}).get('seq', 0),
                     int(bool(item['inc'].get('at_me'))), _packet(item))).lastrowid
                bindings[uid] = (item.get('credential') if item.get('keep') else None, item.get('trigger'))
        self.live.update(bindings)
        # A dormant window must not pin an unbounded number of live capabilities.
        while len(self.live) > 512:
            self.live.popitem(last=False)
        self.paused.discard(items[0]['where'])

    def unread(self):
        return db.rows('SELECT where_key, COUNT(*) AS n, MAX(at_me) AS mention, '
                       'MAX(id) AS edge, MIN(notified) AS notified FROM chat_inbox '
                       'WHERE seen=0 GROUP BY where_key ORDER BY MIN(id)')

    @staticmethod
    def metadata(rows):
        return [dict(where=r['where_key'], unread=r['n'], at_me=bool(r['mention'])) for r in rows]

    def direct(self, rows):
        for row in rows:
            where = row['where_key']
            if where in self.paused or not self.available(where):
                continue
            # An explicit defer/skip from a busy decision also applies to watched
            # windows. A new arrival or a subsequent manual open supersedes it.
            review = self.reviews.get(where)
            if (review and review[0] == row['edge'] and review[2] and where not in self.explicit
                    and (not review[1] or review[1] > time.time())):
                continue
            if (where in self.explicit or (self.mode != 'quiet' and
                    (where == self.main or (self.mode != 'focus' and where in self.watching)))):
                return where
        return ''

    def notices(self, rows=None):
        with self.lock:
            if self.mode == 'quiet':
                return []
            now = time.time()
            def ready(r):
                edge, due, _ = self.reviews.get(r['where_key'], (0, 0, False))
                return not r['notified'] or (edge == r['edge'] and 0 < due <= now)
            return [r for r in (self.unread() if rows is None else rows)
                    if ready(r) and r['where_key'] != self.reading and r['where_key'] not in self.paused
                    and (self.mode != 'focus' or r['where_key'] == self.main)
                    and self.available(r['where_key'])]

    @staticmethod
    def _write_reviews(conn, reviews):
        conn.execute('INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) '
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_ms=excluded.updated_ms',
                     (REVIEWS, dumps(reviews), int(time.time()*1000)))

    def acknowledge(self, rows, *, decisions=None, skip=False):
        """Only move the edge actually displayed. No repeated paid polling."""
        if not rows:
            return
        with self.lock:
            reviews = self.reviews.copy()
            now = time.time()
            with db.tx() as conn:
                for r in rows:
                    where, edge = r['where_key'], r['edge']
                    if where in reviews and reviews[where][0] > edge:
                        continue  # A later decision is already recorded for the same window.
                    if not conn.execute('SELECT 1 FROM chat_inbox WHERE id=? AND where_key=? AND seen=0',
                                        (edge, where)).fetchone():
                        continue
                    conn.execute('UPDATE chat_inbox SET notified=1 WHERE where_key=? AND id<=? '
                                 'AND seen=0 AND notified=0', (where, edge))
                    delay = (decisions or {}).get(where)
                    if delay is None:
                        delay = 0 if skip or r['notified'] else REVISIT_SECONDS
                    reviews[where] = [edge, now + delay if delay else 0, skip or where in (decisions or {})]
                self._write_reviews(conn, reviews)
            self.reviews = reviews
            self.failed_notice = ()
        self.wake()

    def take(self, where):
        with self.lock:
            return self._take(where)

    def _take(self, where):
        rows = db.rows('SELECT * FROM chat_inbox WHERE where_key=? AND seen=0 ORDER BY id LIMIT 24',
                       (where,))
        items = []
        for row in rows:
            item = _unpack(row)
            if row['id'] in self.live:
                item['credential'], original = self.live[row['id']]
                item['keep'] = item['credential'] is not None
                if original:
                    item['trigger'] = original
            else:
                item['restored'] = True
            items.append(item)
        # Keep recovered display-only rows separate from live grants, and keep poke/control boundaries.
        batch = []
        for item in items:
            separate = item['inc'].get('event_type') == 'poke' or item['text'].lstrip().startswith('/')
            if batch and (separate or bool(item.get('restored')) != bool(batch[0].get('restored'))):
                break
            batch.append(item)
            if separate:
                break
        return batch

    def seen(self, ids):
        with self.lock:
            reviews = {w: pair for w, pair in self.reviews.items() if pair[0] not in ids}
            with db.tx() as conn:
                conn.executemany("UPDATE chat_inbox SET seen=1, notified=1, delivery=CASE "
                                 "WHEN delivery='processing_failed' THEN '' ELSE delivery END WHERE id=?", [(i,) for i in ids])
                if len(reviews) != len(self.reviews):
                    self._write_reviews(conn, reviews)
            self.reviews = reviews
            for i in ids:
                self.live.pop(i, None)

    def settle(self, ids, *, processed=False, delivery=''):
        with db.tx() as conn:
            if delivery == "processing_failed":
                # Failure before a successful request leaves the message unread.
                conn.executemany("UPDATE chat_inbox SET delivery='processing_failed' "
                                 "WHERE id=? AND processed=0 AND delivery=''", [(i,) for i in ids])
                return
            conn.executemany('UPDATE chat_inbox SET processed=MAX(processed,?), '
                             "delivery=CASE WHEN ?='' THEN delivery ELSE ? END WHERE id=? AND seen=1",
                             [(int(processed), delivery, delivery, i) for i in ids])

    def recall_context(self, where, before):
        rows = db.rows('SELECT packet FROM chat_inbox WHERE where_key=? AND seen=1 AND id<? '
                       'ORDER BY id DESC LIMIT 4', (where, before))
        packets = (json.loads(row['packet']) for row in reversed(rows))
        return [p['text'][:120] for p in packets if not p.get('muted')]

    def history(self, where, *, before=2**63-1, limit=12, preview=False, unfinished=False):
        clause = ("AND (processed=0 OR delivery NOT IN ('','confirmed','processed_without_send','no_reply'))"
                  if unfinished else ('' if preview else 'AND seen=1'))
        rows = db.rows('SELECT * FROM chat_inbox WHERE where_key=? AND id<? ' + clause +
                       ' ORDER BY id DESC LIMIT ?', (where, before, limit))
        records = []
        for row in reversed(rows):
            data = record(_unpack(row), brief=preview)
            if unfinished:
                data.update(seen=bool(row['seen']), processed=bool(row['processed']), delivery=row['delivery'])
            records.append(data)
        return records

    @staticmethod
    def _older_dialogue(where, edge):
        """Cold start: use only filtered chat turns matched to their pre-inbox time.

        Never replay turns.reply (drafts and tool logs) or select raw incoming text.
        A changed, merged or unidentifiable old turn is not a safe timeline anchor.
        """
        if not where.startswith(('group:', 'private:')):
            return []
        from .reply_context import QQ_CHAT_TURN
        turns = db.rows('SELECT ts_ms,who,text,tags FROM turns WHERE where_key=? AND ts_ms<? '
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
                found[m['id']] = dict(time=m['ts_ms'], name=turn['who'], content=turn['text'],
                                     history='旧版聊天摘录，不是新消息')
                if len(found) == 4:
                    break
        return sorted(found.values(), key=lambda r: r['time'])

    def timeline(self, where, *, before=2**63 - 1, limit=12, preview=False, current=False):
        """Bounded two-sided history. A bot-only tail is never a conversation."""
        old = self.history(where, before=before, limit=limit, preview=preview)
        if not preview and (not current or not old) and len(old) < limit:
            first = db.one('SELECT id,packet FROM chat_inbox WHERE where_key=? ORDER BY id LIMIT 1', (where,))
            if first and ((old and first['id'] == old[0]['id'])
                          or (current and not old and first['id'] == before)):
                edge = json.loads(first['packet'])['inc']['ts_ms']
                old = (self._older_dialogue(where, edge) + old)[-limit:]
        if not old:
            return []
        start = old[0]['time']
        stop = 2**63 - 1
        if not current and before < stop:
            boundary = db.one('SELECT packet FROM chat_inbox WHERE where_key=? AND id>=? ORDER BY id LIMIT 1',
                              (where, before))
            if boundary:
                stop = json.loads(boundary['packet'])['inc']['ts_ms']
        # Reconstruct from confirmed sends in this window, never assistant drafts.
        sent = db.rows('SELECT ts_ms,text FROM messages WHERE where_key=? AND is_bot=1 '
                       'AND ts_ms>=? AND ts_ms<? ORDER BY ts_ms DESC,id DESC LIMIT ?',
                       (where, start, stop, min(limit, 12)))
        for r in reversed(sent):
            old.append(dict(time=r['ts_ms'], author='竹鸟（实际发言）', content=r['text']))
        return sorted(old, key=lambda r: r['time'])

    def act(self, args, *, notices=(), decisions=None):
        with self.lock:
            if args.get('action') in ('defer', 'skip'):
                where = args.get('where')
                row = next((r for r in notices if r['where_key'] == where), None)
                if not row or not self.available(where):
                    return '请选择本次通知中的窗口。'
                minutes = args.get('minutes', 5)
                if type(minutes) is not int or not 0 < minutes < 2**31:
                    return '请用正整数分钟。'
                delay = minutes * 60 if args['action'] == 'defer' else 0
                if decisions is not None:
                    decisions[where] = delay
                else:
                    self.acknowledge([row], decisions={where: delay})
                return '已调整窗口。保留未读，' + (f'{minutes} 分钟后提醒。' if delay else '本批不再提醒。')
            return self._act(args)

    def _act(self, args):
        op, where = args.get('action'), args.get('where', '')
        if op == 'list':
            known = [r['where_key'] for r in db.rows('SELECT DISTINCT where_key FROM chat_inbox')
                     if self.available(r['where_key'])]
            return dumps(dict(main=self.main, watching=sorted(self.watching), mode=self.mode, windows=known,
                              unread=self.metadata([r for r in self.unread() if self.available(r['where_key'])])))
        if op == 'mode' and args.get('mode') in MODES:
            minutes = args.get('minutes', 30 if args['mode'] in ('focus', 'quiet') else 0)
            if type(minutes) is not int or not 0 <= minutes < 2**31:
                return '请用整数分钟。'
            self.mode = args['mode']
            self.until = time.time() + minutes * 60 if minutes else 0
        elif (not isinstance(where, str) or not is_chat(where) or not self.available(where)
              or not db.one('SELECT id FROM chat_inbox WHERE where_key=? LIMIT 1', (where,))):
            return '没有这个可用窗口。'
        elif op in ('preview', 'history', 'unfinished'):
            before = args.get('before', 2**63 - 1)
            if type(before) is not int or not 0 < before < 2**63:
                return '请用窗口行号翻页。'
            if op == 'unfinished':
                records = self.history(where, before=before, unfinished=True)
            else:
                records = self.timeline(where, before=before, limit=3 if op == 'preview' else 12,
                                        preview=op == 'preview')
                if op == 'preview':
                    for row in records:
                        row['content'] = row['content'][:300]
            return dumps(dict(where=where, records=records))
        elif op == 'unwatch':
            self.watching.discard(where)
        elif op in ('watch', 'open'):
            if op == 'open':
                self.main = where
                self.watching.discard(where)
            elif where != self.main:
                self.watching.add(where)
            self.paused.discard(where)
            if op == 'open':
                if db.one('SELECT id FROM chat_inbox WHERE where_key=? AND seen=0 LIMIT 1', (where,)):
                    self.explicit.add(where)
                else:
                    self.explicit.discard(where)
        else:
            return '请选择窗口操作。'
        self._save()
        if op == 'open' and where not in self.explicit:
            return dumps(dict(where=where, records=self.timeline(where)))
        return '已调整窗口。新消息会在对应窗口单独呈现，本次发言目标未变。'

    def choose(self, model, valid, thought):
        """An idle attention decision on the main driver. No speech, history or actor grants."""
        with model_usage.notice_selection() as costs:
            return self._choose(model, valid, thought, costs)

    def _choose(self, model, valid, thought, costs):
        rows = self.notices()
        edges = tuple(r['edge'] for r in rows)
        if not rows or edges == self.failed_notice:
            return
        # Never spin on a failed selection or an empty / invalid model response.
        self.failed_notice = edges
        request = [
            {'role': 'system', 'content': '你是竹鸟。聊天软件有新通知。自主选择打开、关注或暂不查看；'
             '可直接打开或先预览。用 defer 稍后再看；明确不看则用 skip 或回答略过。只调用 chat_window，不发言。'},
            {'role': 'user', 'content': dumps(self.metadata(rows))}]
        looked_up = set()
        decisions = {}
        while True:
            valid()
            result = self.call('notice', model, request, tools=[schema()], max_tokens=512, raw=True)
            msg = result['choices'][0]['message']
            thought.rounds += 1
            thought.usage = result.get('usage') or {}
            valid()
            calls = msg.get('tool_calls') or []
            if not calls:
                if msg.get('content'):
                    self.acknowledge(rows, skip=msg['content'].strip().rstrip('。.!！') == '略过')
                return
            request.append({'role': 'assistant', 'content': '', 'tool_calls': calls})
            changed = False
            selected = set()
            for call in calls:
                valid()
                fn = call['function']
                if fn.get('name') != 'chat_window' or not call.get('id'):
                    raise InvalidWindowCall()
                args = fn.get('arguments')
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        raise InvalidWindowCall() from None
                if not isinstance(args, dict):
                    raise InvalidWindowCall()
                key = json.dumps(args, sort_keys=True)
                if key in looked_up:
                    # Repeating a preview is not a decision. Stop this loop and
                    # revisit once rather than losing the unread item forever.
                    self.acknowledge(rows, decisions=decisions)
                    return
                looked_up.add(key)
                result = self.act(args, notices=rows, decisions=decisions)
                changed |= result.startswith('已调整窗口')
                if args.get('action') in ('open', 'watch') and result.startswith('已调整窗口'):
                    selected.add(args['where'])
                request.append({'role': 'tool', 'tool_call_id': call['id'], 'content': result})
            if changed:
                self.acknowledge(rows, decisions=decisions)
                # Multi-window opens are shared costs, never charge them repeatedly.
                if costs and len(selected) == 1:
                    where = selected.pop()
                    edge = next((r['edge'] for r in rows if r['where_key'] == where), None)
                    if edge is not None:
                        with self._cost_lock:
                            self._selection_cost[where] = (edge, costs)
                return

    def render(self, where, items):
        """A bounded local scene plus the exact delta. Stored history holds pointers, not copies."""
        old = self.timeline(where, before=items[0]['inbox_id'], limit=16, current=True)
        new = [record(item) for item in items]
        for order, row in enumerate(new, 1):
            if any(key in row for key in ('images', 'quoted_images', 'forwarded_images')):
                row['media_order'] = order
        for r in old:
            if len(r['content']) > 600:
                r['content'] = r['content'][:600] + '…（历史摘录）'
        timeline = sorted(old + new, key=lambda r: r['time'])
        return OBSERVE + '\n' + dumps(dict(where=where, records=timeline, new_ids=[r['id'] for r in new]))


def opened_records(where, inbox_ids, current_text):
    """只复用本次已渲染的窗口增量。通知、预览、历史和其他窗口不提供匹配依据。"""
    prefix = OBSERVE + '\n'
    if not is_chat(where) or not inbox_ids or not current_text.startswith(prefix):
        return []
    view = json.loads(current_text[len(prefix):])
    if view.get('where') != where or view.get('new_ids') != list(inbox_ids):
        return []
    wanted = set(inbox_ids)
    return [r for r in view['records'] if r.get('id') in wanted and r.get('uid')]


def project(messages, where, event_id, current_text):
    """Project a wire view only. Keep each assistant and all its tool results together."""
    include = False
    window = is_chat(where)
    # Keep unresolved actions and the current tools, not every old routine receipt.
    last_receipts = [id(m) for m in messages
                     if (m.get('source') or {}).get('where_key') == where
                     and (m.get('source') or {}).get('kind') == 'delivery_receipt'][-3:] if window else []
    for msg in messages:
        role = msg.get('role')
        if role == 'tool':
            if include:
                yield msg
            continue
        source = msg.get('source') or {}
        key = source.get('where_key', '')
        include = (role == 'system' or (not key and not window)
                   or key == where or (not window and not is_chat(key)))
        if msg.get('_transient'):
            include = msg.get('_window_owner', key) == where
        if not include:
            continue
        if source.get('inbox_ids'):
            if source.get('input_event_id') == event_id:
                yield {**msg, 'content': current_text}
            continue
        if window and source.get('kind') == 'inbound_chat':
            # Pre-window inputs and other batches are not new questions.
            continue
        if (window and source.get('kind') == 'image_submission_receipt'
                and source.get('input_event_id') != event_id):
            # Do not resubmit old pixels or accumulate empty image receipts in each chat.
            continue
        if window and source.get('kind') == 'assistant_draft' and not msg.get('tool_calls'):
            continue
        if window and source.get('kind') == 'assistant_draft' and source.get('window_event') != event_id:
            include = False
            continue
        if window and source.get('kind') == 'delivery_receipt':
            try:
                facts = json.loads(msg['content'].rsplit('\n', 1)[1])
                if facts['status'] in ('confirmed', 'processed_without_send', 'no_reply'):
                    if id(msg) not in last_receipts:
                        continue
                    yield {'role': 'user', 'content': '【历史处理回执】' + dumps(
                        dict(status=facts['status'], message_ids=facts['message_ids']))}
                    continue
            except (IndexError, KeyError, TypeError, ValueError):
                pass
        yield msg
