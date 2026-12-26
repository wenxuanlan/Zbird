"""One main session, durable filtered inboxes. No credentials in SQLite or model tools."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from typing import NamedTuple
import time
from collections import OrderedDict

from . import db, model_usage

REVIEWS = 'chat_window_reviews_v1'
REVISIT_SECONDS = 300
NOTICE = 'local:inbox'
OBSERVE = ('【聊天记录】按时间观察聊天记录，不是每个人都在向你提问。'
           '先分清谁说话、对谁说。引用指向、点名、紧接的问答和话题比单个代词重要；群里的“你”可能指别人。'
           '别人之间的请求不是对你的委托；可以接话，指代不清可以先听或问清。'
           'new_ids 是本批首次呈现的收件行号，非刚刚到达；注意时间和之后的实际发言。'
           'send_message 引用已读行用 reply_row，引用平台 message_id 用 reply_to，二选一。'
           '可以参与或不说话。历史不是新委托。阅读不指定收件人，发言须调用 send_message 并写明地址。'
           '接下需要稍后兑现的事时，用 start_task 留下目标和下一步；处理消息不代表任务交付。')

# Shared by the runtime timeline and the task dashboard. Only these codes leave the driver.
NOTICE_ERRORS = {
    'selection_failed': '查阅提醒失败（未记录具体原因）',
    'selection_store': '收件提醒请求被拒绝（HTTP 400，字段 store），请从请求主体中移除 store',
    'selection_http_400': '收件提醒请求参数被拒绝（HTTP 400）',
    'selection_http_401': '收件提醒请求未通过认证（HTTP 401）',
    'selection_http_402': '收件提醒请求需要付款或额度（HTTP 402）',
    'selection_http_403': '收件提醒请求被服务商拒绝（HTTP 403）',
    'selection_http_404': '收件提醒接口或模型未找到（HTTP 404）',
    'selection_http_429': '收件提醒请求受到限流（HTTP 429）',
    'selection_upstream': '收件提醒时模型服务出错（HTTP 5xx）',
    'selection_prepare': '收件提醒请求准备失败，请核对模型配置',
    'selection_budget': '收件提醒请求未取得执行预算',
    'selection_request': '收件提醒请求未成功，请检查连接和模型服务',
    'selection_response': '收件提醒模型没有返回可用结果',
    'selection_tool': '收件提醒模型返回的工具调用无效',
    'selection_local': '本地处理收件提醒失败',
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


def default_delta(where):
    # 桌面即时查看默认查未读。QQ 的缺省行为仍是双方时间线。
    return where == 'local:desktop'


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
        'name': 'chat_inbox',
        'description': ('list 列出会话及未读。read 指定 where，一次请求查阅时的未读原材料（含附件，最多24条），'
                        '当前工作让出后呈现。本次决策可补同址新消息，不订阅。即时看文字用 recent_chat。'
                        'preview 预览、history 翻阅、unfinished 查未结算（before 为收件行号），均不标已读。'
                        '未结算不代表没答过。defer 指定 where、minutes 推迟提醒；skip 略过本批，保留未读。'),
        'parameters': {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['list', 'read', 'preview', 'history',
                                                   'unfinished', 'defer', 'skip']},
            'where': {'type': 'string'},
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
            gaps.append('还有更早未读，可继续查阅' if self.delta and self.where == 'local:desktop'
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
        if self.where == 'local:desktop':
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


_speech_review = ContextVar('speech_review', default=None)


def before_first_segment(where):
    """只在主过程明确派发本次文字动作时存在，模型和入站消息均不能提供此回调。"""
    review = _speech_review.get()
    return review(where) if review else ''


class RecentViews:
    """主过程的临时查阅页；只确认真正放入请求的快照，不写入共享历史。"""
    def __init__(self):
        self.pending: dict[str, RecentPage] = {}
        self.tail: RecentPage | None = None
        self._shown: dict[int | tuple[str, int], _Position] = {}  # 无正文，不用最大 ID 推断已看。

        self._after: dict[str, int] = {}
        self.refreshing = False
        self._refreshes = 0

    def _follow(self, where, edge):
        self._after[where] = max(edge, self._after.get(where, 0))

    def confirm_opened(self, texts, *, windows=None):
        """主循环仅传入有效返回且核验在请求中的完整来信；收件确认仍归各事件回调。"""
        for text in set(texts):
            if not text.startswith(OBSERVE + '\n'):
                continue
            view = json.loads(text.split('\n', 1)[1])
            if is_chat(view['where']):
                ids = view['new_ids'] + view.get('continuing_ids', [])
                if ids:
                    self._follow(view['where'], windows.read_edge(ids) if windows else max(ids))
                for row in view['records']:
                    position = _Position.of(row)
                    if not position.preview:
                        self._shown[_row_key(row)] = position

    def remember(self, spec, args, result, inbox_ids):
        from .tools import media
        page = result.get('payload')
        if (not isinstance(page, RecentPage) or spec.handler is not media.recent_chat
                or page.text != result.get('text') or page.where != (args.get('where') or '')
                or page.delta != args.get('delta', default_delta(page.where))):
            return False
        if page.delta:
            page = page.changes(self._shown)
        self.pending[page.where] = page.without(inbox_ids)
        return True

    @contextmanager
    def review_speech(self, windows):
        token = _speech_review.set(lambda target: self.recheck(windows, target))
        try:
            yield
        finally:
            _speech_review.reset(token)

    def recheck(self, windows, where):
        """返回未发送原因。只重审本次决策主动查阅的地址，不更改收件人。"""
        self.refreshing = False
        if not isinstance(where, str):
            return ''
        from . import qq
        if not qq.is_local(where):
            kind, target = qq.split_where(where)
            ident = qq._strict_id(target)
            if ident is None:
                return ''
            where = f'{kind}:{ident}'
        if windows.awaiting_read(where):
            return '完整材料尚未呈现，先让出本次工作供查阅。'
        if where not in self.pending:
            if where not in self._after or not windows.available(where):
                return ''
            if windows.flush({where}) and not windows.has_newer(where, self._after[where]):
                return ''
        if self._refreshes >= 2:
            return '材料持续变化，本次停止，不自动重试。'
        self._refreshes += 1
        self.refreshing = True
        return '目标有新到或尚未呈现的材料。请结合最新记录重新决定是否发言。'

    def attach(self, spec, windows, request, fits, *, covered=(), follow=True, opening=None):
        self.refreshing = False
        if not self.pending and not self.tail and not (follow and (opening or self._after)):
            return []
        from .tools import media
        if spec.handler is not media.recent_chat:
            return []
        shown = []
        # 定向查阅优先，随后补同址新增；总览和短摘录不能挤掉它们或重复行。
        pages = [(p, 'query') for p in self.pending.values() if p.where]
        if follow:
            # 查阅工具返回至组装请求之间也可能到信。这里只借用本次快照边界，
            # 成功呈现前不把临时边界写进 _after。
            targets = self._after.copy()
            for where, edge in (opening or {}).items():
                targets[where] = max(edge, targets.get(where, 0))
            for page, _ in pages:
                if page.edge is not None:
                    targets[page.where] = max(page.edge, targets.get(page.where, 0))
            targets = {w: edge for w, edge in targets.items() if windows.available(w)}
            if targets:
                windows.flush(targets)
                pages.extend((p, 'update') for p in windows.updates(targets))
        if '' in self.pending:
            pages.append((self.pending[''], 'query'))
        elif not self.pending and self.tail:
            pages.append((self.tail, 'tail'))
        used = set(covered)
        first = len(request)
        missing = set()
        for page, kind in pages:
            if page.where in missing:
                continue
            if page.where and not windows.available(page.where):
                continue
            if not page.where:
                allowed = {w for w in {r.where for r in page.records} if windows.available(w)}
                page = page._replace(records=tuple(r for r in page.records if r.where in allowed))
            page = page.without(used)
            if kind != 'query' and not page.lines:
                continue
            label = {
                'query': '聊天快照；状态为查阅前，非新委托，不改变发言目标。请核对之后的实际发言',
                'update': '本次查阅后同址新增，结合前文一起判断，不必逐条回应；附件需另行查阅',
                'tail': '上次查阅时的聊天节选，不是实时未读；后续发言以工具回执和新记录为准',
            }[kind]
            if kind == 'query' and page.where == 'local:desktop':
                label = ('桌面私密对话·查阅前未读；未读不代表刚到或尚未答复' if page.delta else
                         '桌面私密对话·主动回看；已读历史与实际发言不是新来信')
            entry = {'role': 'user', 'content': f'【{label}】\n' + page.text}
            if fits([entry]):
                if page.unread:
                    page = windows.hold_recent(page)
                    entry['content'] = f'【{label}】\n' + page.text
                # 旧摘录最后试预算，但阅读顺序仍为旧 → 新。
                if kind == 'tail':
                    request.insert(first, entry)
                else:
                    request.append(entry)
                shown.append((entry, page))
                used.update(r.key for r in page.lines)
            elif kind != 'tail':
                missing.add(page.where)
                hint = {'role': 'user', 'content': '【聊天快照未放入本次预算；可调小 limit 后再看】'}
                if fits([hint]):
                    request.append(hint)
        return shown

    def finish(self, windows, shown, request):
        if self.pending:
            self.tail = None
        for entry, page in shown:
            if (not page.where or not windows.available(page.where)
                    or not any(m is entry for m in request)
                    or entry.get('role') != 'user' or not isinstance(entry.get('content'), str)
                    or not entry['content'].endswith('\n' + page.text)):
                continue
            if page.edge is None and page.where not in self.pending:
                continue  # 短摘录被去重后也不是新的阅读事实。
            windows.read_recent(page)
            if page.edge is not None:
                self._follow(page.where, page.edge)
            self._shown.update((r.key, r.position) for r in page.lines)
            if page.lines:
                if self.tail and self.tail.where == page.where:
                    page = page._replace(records=self.tail.records + page.lines)
                self.tail = page.followup()
        self.pending.clear()


def _incoming_entry(row, directed, desktop_plain=()):
    item = _unpack(row)
    inc = item['inc']
    data = record(item)
    # The full material read owns attachments, local paths and their authority hints.
    desktop = row['where_key'] == 'local:desktop'
    plain = False
    if desktop:
        from .private_chat import SOURCE_NOTE
        # 只去掉确定的来源说明。其余前缀可能携带附件、转写、引用或特殊处理信息。
        plain = (inc.get('message_id') in desktop_plain
                 and item['ask'] in (item['text'], SOURCE_NOTE + '\n' + item['text']))
        data['content'] = item['text']
        if row['seen']:
            data['history'] = '已读历史，非新增'
    partial = ((desktop and not plain) or item.get('muted') or '引用' in inc
               or any(inc.get(k) for k in ('图片', '视频', '文件', '转发图片', '引用id', '合并转发')))
    if partial:
        data['content'] = item['text']
        data['preview'] = '已屏蔽，仅作背景' if item.get('muted') else '仅文字预览'
    full = directed and not partial and 0 < len(data.get('content', '')) <= 1200
    data.update(where=row['where_key'], seen=bool(row['seen']), processed=bool(row['processed']))
    if row['delivery']:
        data['delivery'] = row['delivery']
    return data['time'], row['history_id'], data, full and not row['seen']


def _recent_line(stamp, data, available):
    data['time'] = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(stamp / 1000))
    if len(data.get('content', '')) > 1200:
        data['content'] = data['content'][:1200] + '…（节选）'
        data['preview'] = '正文未完整展示'
    return _RecentLine(_row_key(data), data['where'], dumps(data), available, _Position.of(data))


def _desktop_plain(conn, where):
    if where != 'local:desktop':
        return ()
    from . import private_chat
    try:
        return private_chat.plain_message_ids(conn)
    except private_chat.StateError:
        return ()  # 本地记录不可核实时只展示过滤后的预览，不据此消未读。


def recent_page(where, limit, *, delta=None):
    """Merge filtered inbox packets with actual sends and pre-window history."""
    if delta is None:
        delta = default_delta(where)
    unread_only = where == 'local:desktop' and delta
    scope = 'WHERE where_key=?' if where else ''
    args = (where, limit + 1) if where else (limit,)
    with db.ro() as conn:
        conn.execute('BEGIN')
        # 查未读时先过滤再限条，自己的发言和已读历史不能挤掉真正的未读行。
        clause = scope + (' AND seen=0' if unread_only else '')
        incoming = conn.execute(f'SELECT * FROM chat_inbox {clause} ORDER BY id DESC LIMIT ?', args).fetchall()
        boundary = None
        if unread_only:
            boundary = conn.execute('SELECT COALESCE(MAX(id),0) FROM chat_inbox WHERE where_key=?',
                                    (where,)).fetchone()[0]
        elif is_chat(where):
            boundary = incoming[0]['id'] if incoming else 0
        desktop_plain = _desktop_plain(conn, where) if incoming else ()
        entries = [_incoming_entry(row, is_chat(where), desktop_plain) for row in incoming]
        if not unread_only:
            # Raw text arriving before plugin/filter completion is not a second inbox.
            history = conn.execute(f"""
                SELECT id,ts_ms,where_key,text FROM messages
                {scope} {'AND' if where else 'WHERE'} is_bot=1 ORDER BY ts_ms DESC,id DESC LIMIT ?""", args)
            for row in history:
                data = dict(_sent(row), where=row['where_key'])
                entries.append((row['ts_ms'], row['id'], data, False))
    if where and not unread_only and len(entries) < limit:
        edge = json.loads(incoming[-1]['packet'])['inc']['ts_ms'] if incoming else 2**63 - 1
        for old in ChatInbox._older_dialogue(where, edge):
            entries.append((old['time'], 0, dict(old, where=where), False))
    records = []
    for stamp, _, data, available in sorted(entries, key=lambda x: x[:2], reverse=True)[:limit]:
        records.append(_recent_line(stamp, data, available))
    return RecentPage(where, tuple(reversed(records)), delta, older=len(entries) > limit, edge=boundary)


class Notice:
    """通知只记录展示边界、操作和费用；模型推理及工具分派全部归主循环。"""

    def __init__(self, rows):
        self.rows = rows
        self.costs = {}
        self.lookups = set()
        self.decisions = {}
        self.selected = set()
        self.done = self.skip = self.presented = False

    def act(self, windows, args):
        key = dumps(args)
        if key in self.lookups:
            self.done = True
            return '同一批通知已经查过，保留未读。'
        self.lookups.add(key)
        result = windows.act(args, notices=self.rows, decisions=self.decisions, selected=self.selected)
        self.done = bool(self.selected or self.decisions)
        return result


class _Read(NamedTuple):
    ids: tuple[int, ...]
    edge: int  # 查阅当时的最新行，可能超出 24 条上限或本批材料边界。


class ChatInbox:
    """Filtered records, one-shot read requests and reminder deadlines. No conversation focus."""

    def __init__(self):
        self.wake = lambda: None
        self.flush = lambda addresses: True
        self.available = lambda where: True
        self.live = OrderedDict()
        self.lock = RLock()
        self.paused = {}
        self._requests = OrderedDict()
        self.reserved = set()
        self._reserved_edge = 0
        self.presenting = set()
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
        self._requests.clear()
        self.release()
        self.presenting.clear()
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
        """Deliver a decision at most once, only to its exact requested batch."""
        with self._cost_lock:
            selected, costs = self._selection_cost.pop(where, (None, None))
            return costs if selected == edge else None

    def next_alarm(self):
        # After an overdue check, blocked/busy windows wait for the normal wake
        # (idle, new arrival), not a zero-delay polling loop.
        with self.lock:
            due = [item[1] for item in self.reviews.values() if item[1] > self.checked_at]
            return min(due, default=0)

    def expire(self):
        with self.lock:
            self.checked_at = time.time()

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
        for item in items:
            self.paused.pop(item['where'], None)

    def unread(self, *, exclude=()):
        omit = ' AND id NOT IN (' + ','.join('?' for _ in exclude) + ')' if exclude else ''
        return db.rows('SELECT where_key, COUNT(*) AS n, MAX(at_me) AS mention, '
                       'MAX(id) AS edge, MIN(notified) AS notified FROM chat_inbox '
                       'WHERE seen=0' + omit + ' GROUP BY where_key ORDER BY MIN(id)', tuple(exclude))

    @staticmethod
    def metadata(rows):
        return [dict(where=r['where_key'], unread=r['n'], at_me=bool(r['mention'])) for r in rows]

    @property
    def reading(self):
        # A temporary row reservation is not a selected conversation.
        return bool(self.reserved)

    def pause_failed(self, items):
        if items:
            with self.lock:
                self.paused[items[0]['where']] = items[-1]['inbox_id']

    def pending_read(self):
        with self.lock:
            return next((k for k in self._requests if self.available(k)), '')

    def awaiting_read(self, where):
        with self.lock:
            read = self._requests.get(where)
            if read is None:
                return False
            marks = ','.join('?' for _ in read.ids)
            return bool(db.one(f'SELECT 1 FROM chat_inbox WHERE seen=0 AND id IN ({marks}) LIMIT 1', read.ids))

    def claim(self, where):
        """A read owns only its snapshot. Never fill holes with later arrivals."""
        with self.lock:
            if self.reserved:
                return []
            read = self._requests.pop(where, None)
            if not read or not self.available(where):
                return []
            batch = self._take(where, ids=read.ids)
            if not batch or self.presenting.intersection(read.ids):
                return []
            self._reserved_edge = read.edge
            self.reserved = {item['inbox_id'] for item in batch}
            return batch

    def postpone(self, where, items):
        """Work arrived during material preparation; retry only the original rows."""
        with self.lock:
            ids = tuple(i['inbox_id'] for i in items)
            self._requests.setdefault(where, _Read(ids, self.read_edge(ids)))
            self._requests.move_to_end(where, last=False)
        self.wake()

    def notices(self, rows=None):
        with self.lock:
            now = time.time()
            def ready(r):
                edge, due, _ = self.reviews.get(r['where_key'], (0, 0, False))
                return not r['notified'] or (edge == r['edge'] and 0 < due <= now)
            # Don't count a reserved message twice, or hide a newer arrival at the same address.
            if rows is None or self.reserved:
                rows = self.unread(exclude=self.reserved)
            return [r for r in rows if ready(r)
                    and self.paused.get(r['where_key']) != r['edge']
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

    def take(self, where, *, reserve=False):
        with self.lock:
            items = self._take(where)
            if items and reserve:
                if self.reserved or any(item['inbox_id'] in self.presenting for item in items):
                    return []
                self.reserved = {item['inbox_id'] for item in items}
            return items

    def read_edge(self, ids):
        with self.lock:
            edge = self._reserved_edge if self.reserved.intersection(ids) else 0
            return max(edge, max(ids))

    def release(self):
        with self.lock:
            self.reserved.clear()
            self._reserved_edge = 0

    def remaining_notices(self, rows, shown):
        covered = {page.where for _, page in shown if page.where}
        remaining = []
        for row in rows:
            where = row['where_key']
            if where not in covered:
                remaining.append(row)
                continue
            with self.lock:
                ids = set(self.reserved)
            ids.update(i for _, page in shown if page.where == where for i in page.unread)
            omit = ' AND id NOT IN (' + ','.join('?' for _ in ids) + ')' if ids else ''
            rest = db.one('SELECT COUNT(*) AS n, MAX(at_me) AS mention FROM chat_inbox '
                          'WHERE where_key=? AND id<=? AND seen=0' + omit, (where, row['edge'], *ids))
            if rest['n']:
                remaining.append({**row, **rest})
        return remaining

    def has_newer(self, where, edge):
        with self.lock:
            return bool(db.one('SELECT 1 FROM chat_inbox WHERE where_key=? AND id>? AND seen=0 LIMIT 1',
                               (where, edge)))

    def updates(self, targets):
        """仅取已过滤的新行。按到达顺序截前缀，不因截断把中间未提交的行算作看过。"""
        pages = []
        remaining = 12000
        with self.lock, db.ro() as conn:
            for where, edge in targets.items():
                if self.awaiting_read(where):
                    continue  # 完整收件的原始材料与凭据仍由该次查阅领取。
                rows = conn.execute('SELECT * FROM chat_inbox WHERE where_key=? AND id>? AND seen=0 '
                                    'ORDER BY id LIMIT 25', (where, edge))
                lines = []
                clipped = False
                desktop_plain = None
                for row in rows:
                    if row['id'] in self.reserved or len(lines) == 24:
                        clipped = True
                        break
                    if desktop_plain is None:
                        desktop_plain = _desktop_plain(conn, where)
                    stamp, _, data, full = _incoming_entry(row, True, desktop_plain)
                    line = _recent_line(stamp, data, full)
                    cost = len(line.text) + 1
                    if cost > remaining:
                        clipped = True
                        break
                    remaining -= cost
                    lines.append(line)
                if lines:
                    pages.append(RecentPage(where, tuple(lines), delta=True, clipped=clipped, edge=lines[-1].key))
        return pages

    def hold_recent(self, page):
        """A page and a full read may race. The first presenter owns the row."""
        with self.lock:
            page = page.without(self.reserved)
            self.presenting.update(page.unread)
            return page

    def release_recent(self):
        with self.lock:
            if not self.presenting:
                return
            self.presenting.clear()
        self.wake()

    def read_recent(self, page):
        """Only a successfully presented, directed, complete text page advances reading."""
        with self.lock:
            ids = set(page.unread) - self.reserved
            if not ids or not self.available(page.where):
                return
            marks = ','.join('?' for _ in ids)
            rows = db.rows(f'SELECT id FROM chat_inbox WHERE where_key=? AND seen=0 AND id IN ({marks})',
                           (page.where, *ids))
            if rows:
                self.seen([r['id'] for r in rows], desktop_text=page.where == 'local:desktop')

    def _take(self, where, *, ids=()):
        subset = ' AND id IN (' + ','.join('?' for _ in ids) + ')' if ids else ''
        rows = db.rows('SELECT * FROM chat_inbox WHERE where_key=? AND seen=0'
                       + subset + ' ORDER BY id LIMIT 24', (where, *ids))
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
        # 不让恢复包借用新消息的原始凭证；两者具有相同的本体工具。
        batch = []
        for item in items:
            separate = item['inc'].get('event_type') == 'poke' or item['text'].lstrip().startswith('/')
            if batch and (separate or bool(item.get('restored')) != bool(batch[0].get('restored'))):
                break
            batch.append(item)
            if separate:
                break
        return batch

    def seen(self, ids, *, desktop_text=False):
        with self.lock:
            reviews = self.reviews.copy()
            with db.tx() as conn:
                conn.executemany("UPDATE chat_inbox SET seen=1, notified=1, delivery=CASE "
                                 "WHEN delivery='processing_failed' THEN '' ELSE delivery END WHERE id=?", [(i,) for i in ids])
                if desktop_text:
                    from . import private_chat
                    marks = ','.join('?' for _ in ids)
                    mids = conn.execute(f"SELECT json_extract(packet,'$.inc.message_id') FROM chat_inbox "
                                        f"WHERE where_key=? AND id IN ({marks})", (private_chat.WHERE, *ids))
                    private_chat.mark_text_seen(conn, {mid for mid, in mids})
                for where, (edge, due, explicit) in self.reviews.items():
                    if edge not in ids:
                        continue
                    # A recent page can consume the *end* of a notification. Keep
                    # its deadline/skip on the remaining prefix, never on new arrivals.
                    prior = conn.execute('SELECT id FROM chat_inbox WHERE where_key=? AND id<? '
                                         'AND seen=0 AND notified=1 ORDER BY id DESC LIMIT 1',
                                         (where, edge)).fetchone()
                    if prior:
                        reviews[where] = [prior['id'], due, explicit]
                    else:
                        del reviews[where]
                if reviews != self.reviews:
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
            if unfinished or (not preview and (row['processed'] or row['delivery'])):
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

    def timeline(self, where, *, before=2**63 - 1, limit=12, preview=False, current_ms=None, unfinished=False):
        """Bounded two-sided history. A bot-only tail is never a conversation."""
        current = current_ms is not None
        # A directed read can leave holes: later, already seen lines are relevant too.
        old = self.history(where, before=2**63 - 1 if current else before, limit=limit,
                           preview=preview, unfinished=unfinished)
        if not preview and not unfinished and (not current or not old) and len(old) < limit:
            first = db.one('SELECT id,packet FROM chat_inbox WHERE where_key=? ORDER BY id LIMIT 1', (where,))
            if first and ((old and first['id'] == old[0]['id'])
                          or (current and not old and first['id'] == before)):
                edge = json.loads(first['packet'])['inc']['ts_ms']
                old = (self._older_dialogue(where, edge) + old)[-limit:]
        if not old and not current:
            return []
        start = min([r['time'] for r in old] + ([current_ms] if current else []))
        stop = 2**63 - 1
        if not current and before < stop:
            boundary = db.one('SELECT packet FROM chat_inbox WHERE where_key=? AND id>=? ORDER BY id LIMIT 1',
                              (where, before))
            if boundary:
                stop = json.loads(boundary['packet'])['inc']['ts_ms']
        # Reconstruct from confirmed sends in this window, never assistant drafts.
        cap = min(limit, 12)
        query = ('SELECT id,ts_ms,text FROM messages WHERE where_key=? AND is_bot=1 '
                 'AND ts_ms>=? AND ts_ms<? ')
        sent = db.rows(query + 'ORDER BY ts_ms DESC,id DESC LIMIT ?', (where, start, stop, cap + 1))
        if len(sent) > cap:
            # When opening a backlog, prefer sends immediately after the input
            # over unrelated older history. Always retain the most recent tail.
            after = sum(r['ts_ms'] >= current_ms for r in sent) if current else 0
            pivot = current_ms if after > cap else start
            count = cap // 2 if after > cap else min(cap // 2, cap - after)
            head = db.rows(query + 'ORDER BY ts_ms,id LIMIT ?', (where, pivot, stop, count))
            sent = sent[:cap - len(head)] + list(reversed(head))
        old.extend(_sent(r) for r in reversed(sent))
        return sorted(old, key=lambda r: r['time'])

    def act(self, args, *, notices=(), decisions=None, selected=None):
        where = args.get('where')
        if args.get('action') == 'read' and is_chat(where) and self.available(where):
            self.flush({where})  # 不持收件锁等待过滤线程。
        with self.lock:
            if args.get('action') in ('defer', 'skip'):
                where = args.get('where')
                row = next((r for r in notices if r['where_key'] == where), None)
                if not row or not self.available(where):
                    return '请选择本次提醒中的会话。'
                minutes = args.get('minutes', 5)
                if type(minutes) is not int or not 0 < minutes < 2**31:
                    return '请用正整数分钟。'
                delay = minutes * 60 if args['action'] == 'defer' else 0
                if decisions is not None:
                    decisions[where] = delay
                else:
                    self.acknowledge([row], decisions={where: delay})
                if where not in self._requests or self._requests[where].ids[-1] <= row['edge']:
                    self._requests.pop(where, None)
                    if selected is not None:
                        selected.discard(where)
                return '保留未读，' + (f'{minutes} 分钟后提醒。' if delay else '本批不再提醒。')
            return self._act(args, selected)

    def _act(self, args, selected):
        op, where = args.get('action'), args.get('where', '')
        if op == 'list':
            known = [r['where_key'] for r in db.rows('SELECT DISTINCT where_key FROM chat_inbox')
                     if self.available(r['where_key'])]
            return dumps(dict(conversations=known,
                              unread=self.metadata([r for r in self.unread() if self.available(r['where_key'])])))
        if (not isinstance(where, str) or not is_chat(where) or not self.available(where)
                or not db.one('SELECT id FROM chat_inbox WHERE where_key=? LIMIT 1', (where,))):
            return '没有这个可用会话。'
        elif op in ('preview', 'history', 'unfinished'):
            before = args.get('before', 2**63 - 1)
            if type(before) is not int or not 0 < before < 2**63:
                return '请用收件行号翻页。'
            records = self.timeline(where, before=before, limit=3 if op == 'preview' else 12,
                                    preview=op == 'preview', unfinished=op == 'unfinished')
            if op == 'preview':
                for row in records:
                    row['content'] = row['content'][:300]
            return dumps(dict(where=where, records=records))
        if op != 'read':
            return '请选择收件操作。'
        # 提醒的边界只限制提醒操作。主动阅读以工具调用时的过滤结果为准。
        items = self._take(where)
        if not items:
            return dumps(dict(where=where, records=self.timeline(where)))
        ids = tuple(i['inbox_id'] for i in items)
        if self.reserved.intersection(ids) or self.presenting.intersection(ids):
            return '这批材料正在呈现。'
        edge = db.scalar('SELECT MAX(id) FROM chat_inbox WHERE where_key=?', (where,))
        self._requests[where] = _Read(ids, edge)
        if selected is not None:
            selected.add(where)
        self.paused.pop(where, None)
        self.wake()
        return '已请求单次查阅，当前工作让出后呈现。未订阅。'

    def begin_notice(self):
        rows = self.notices()
        edges = tuple(r['edge'] for r in rows)
        if not rows or edges == self.failed_notice:
            return None
        self.failed_notice = edges  # 不在失败或无有效响应后忙轮询。
        return Notice(rows)

    def finish_notice(self, notice):
        self.acknowledge(notice.rows, decisions=notice.decisions, skip=notice.skip)
        if notice.costs and len(notice.selected) == 1:
            where, = notice.selected
            with self.lock:
                read = self._requests.get(where)
            if read and any(r['where_key'] == where for r in notice.rows):
                with self._cost_lock:
                    self._selection_cost[where] = (read.ids[-1], notice.costs)

    def render(self, where, items):
        """A bounded local scene plus the exact delta. Stored history holds pointers, not copies."""
        new = [record(item) for item in items]
        for order, row in enumerate(new, 1):
            if any(key in row for key in ('images', 'quoted_images', 'forwarded_images')):
                row['media_order'] = order
        return self._scene(where, new)

    def _scene(self, where, new, *, continuing=()):
        ids = [r['id'] for r in new]
        old = self.timeline(where, before=min(ids), limit=16,
                            current_ms=min(r['time'] for r in new))
        old = [r for r in old if r.get('id') not in ids]
        for r in old:
            if len(r.get('content', '')) > 600:
                r['content'] = r['content'][:600] + '…（历史摘录）'
                r['preview'] = '历史摘录'
        timeline = sorted(old + new, key=lambda r: r['time'])
        view = dict(where=where, records=timeline, new_ids=[i for i in ids if i not in continuing])
        if continuing:
            view['continuing_ids'] = [i for i in ids if i in continuing]
        return OBSERVE + '\n' + dumps(view)

    def opened(self, inputs, *, opening=None):
        """同会话多批共用一份正文；每批仍由原事件独立核对来源、确认与投递。"""
        result, covered, groups = {}, set(), {}
        for event in inputs:
            where, text = event.context.where_key, event.user_text
            ids = event.kwargs['inbox_ids']
            rows = opened_records(where, ids, text)
            result[event.id] = text
            if rows and {r['id'] for r in rows} == set(ids):
                groups.setdefault(where, []).append((event, rows))
        for where, batches in groups.items():
            if opening is not None and is_chat(where):
                opening[where] = self.read_edge([r['id'] for _, rows in batches for r in rows])
            first = batches[0][0]
            if len(batches) == 1 and not first.seen:
                text = first.user_text
            else:
                current = {r['id']: r for _, rows in batches for r in rows}
                continuing = {r['id'] for event, rows in batches if event.seen for r in rows}
                text = self._scene(where, list(current.values()), continuing=continuing)
            view = json.loads(text.split('\n', 1)[1])
            covered.update(_row_key(r) for r in view['records'])
            for event, _ in batches:
                result[event.id] = text
        return result, covered

    def shared_tail(self, exclude):
        """跨入口的近期共同经历。只取过滤后的已看记录和实际发言，绝不从原始来信补正文。"""
        rows = db.rows('SELECT * FROM chat_inbox WHERE seen=1 ORDER BY id DESC LIMIT 16')
        records = []
        allowed = {}
        for row in reversed(rows):
            where = row['where_key']
            if where in exclude:
                continue
            if where not in allowed:
                allowed[where] = self.available(where)
            if not allowed[where]:
                continue
            item = _unpack(row)
            if item.get('muted'):
                continue
            entry = record(item, brief=True)
            entry.update(where=where, processed=bool(row['processed']), delivery=row['delivery'])
            records.append(entry)
        if not records:
            return None
        targets = {r['where'] for r in records}
        marks = ','.join('?' for _ in targets)
        sent = db.rows(f'SELECT id,ts_ms,where_key,text FROM messages WHERE is_bot=1 AND where_key IN ({marks}) '
                       'AND ts_ms>=? ORDER BY ts_ms DESC,id DESC LIMIT 12',
                       (*targets, min(r['time'] for r in records)))
        for row in reversed(sent):
            records.append(dict(_sent(row), where=row['where_key'], content=row['text'][:600]))
        return {'role': 'user', 'content': '【已看过的近期对话与实际发言节选，不是新来信或新授权】\n'
                + dumps(_blocks(sorted(records, key=lambda r: r['time'])))}


def opened_records(where, inbox_ids, current_text):
    """只复用本次已渲染的收件增量。通知、预览、历史和其他会话不提供匹配依据。"""
    prefix = OBSERVE + '\n'
    if not is_chat(where) or not inbox_ids or not current_text.startswith(prefix):
        return []
    view = json.loads(current_text[len(prefix):])
    if view.get('where') != where or view.get('new_ids') != list(inbox_ids):
        return []
    wanted = set(inbox_ids)
    return [r for r in view['records'] if r.get('id') in wanted and r.get('uid')]


def project(messages, where, event_id, current_text, *, opened=None, track_history=False):
    """同一主过程的经历，不按聊天地址筛掉整组工具。只在请求中展开主动查阅的输入。"""
    if opened is None:
        opened = {event_id: current_text}
    last_receipts = [id(m) for m in messages
                     if (m.get('source') or {}).get('kind') == 'delivery_receipt'][-6:]
    old_video_ids = set()
    for msg in messages:
        # 改写后的请求副本也必须能回查原工具组的预算；这个键不上线、不入库。
        history_key = {"_history_key": id(msg)} if track_history else {}
        source = msg.get('source') or {}
        if msg.get('role') == 'assistant':
            old_video_ids = set()
            if source.get('kind') == 'assistant_draft' and source.get('window_event') != event_id:
                # 保留调用事实和配对关系，旧原稿不是实际发言；受限视频只通过原材料页展示。
                calls = msg.get('tool_calls') or []
                old_video_ids = {c.get('id') for c in calls if (c.get('function') or {}).get('name')
                                 in ('open_video', 'watch_video_segment')}
                if calls:
                    msg = {**msg, **history_key, 'content': '', 'tool_calls': [
                        {**c, 'function': {**c['function'], 'arguments': '{}'}}
                        if c.get('id') in old_video_ids else c for c in calls]}
        elif msg.get('role') == 'tool' and msg.get('tool_call_id') in old_video_ids:
            msg = {**msg, **history_key, 'content': '历史视频工具记录；实际提交以视频提交回执为准。'}
        if source.get('inbox_ids'):
            identity = source.get('input_event_id')
            if identity in opened:
                yield {**msg, 'content': opened[identity]}
            continue
        if (msg.get('role') == 'user' and len(source) == 1 and is_chat(source.get('where_key'))
                and not (msg.get('_transient') or msg.get('_unsubmitted') or msg.get('archive_ref'))):
            # 旧版裸地址不能证明正文已过滤、已查看。其他来源、归档与工具进展不按地址排除。
            continue
        if (source.get('kind') == 'inbound_chat' and is_chat(source.get('where_key'))
                and source.get('input_event_id') != event_id):
            # Pre-window inputs and other batches are not new questions.
            continue
        if (source.get('kind') == 'image_submission_receipt'
                and is_chat(source.get('where_key')) and source.get('input_event_id') not in opened):
            # Do not resubmit old pixels or accumulate empty image receipts in each chat.
            continue
        if source.get('kind') == 'assistant_draft' and not msg.get('tool_calls'):
            continue
        if source.get('kind') == 'delivery_receipt':
            try:
                facts = json.loads(msg['content'].rsplit('\n', 1)[1])
                if facts['status'] in ('confirmed', 'processed_without_send', 'no_reply'):
                    if id(msg) not in last_receipts:
                        continue
                    receipt = dict(where=source.get('where_key'), status=facts['status'],
                                   message_ids=facts['message_ids'])
                    if facts['status'] == 'confirmed' and receipt['where'] != where:
                        receipt['confirmed_text'] = facts.get('confirmed_text', '')[:600]
                    yield {**history_key, 'role': 'user', 'content': '【历史处理回执】' + dumps(receipt)}
                    continue
            except (IndexError, KeyError, TypeError, ValueError):
                pass
        yield msg


# Compatibility import for extensions; no window preference or routing API.
ChatWindows = ChatInbox
