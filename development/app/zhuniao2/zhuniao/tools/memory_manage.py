"""她自己维护自有记忆的两把工具：先巡检查版本，再按版本精确改字段。

不是数据库工具：只能碰白名单里的语义记忆和字段，没有 SQL、没有批量删、没有自动
整理，也改不了身份和来源。原始聊天是证据，不是可改写的记忆——证据改动只属于
主人授权面，这里一律拒绝。主人定的规矩（master_rules）不是她的自有记忆，也不改。

授权只认当前执行上下文对实际登记工具 spec 的 permits，不按来源、模式或委派深度另设限制。
记录类型、可改字段、revision 和真实维护人验证仍由既有维护逻辑负责。
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .. import execution, memory_manage, people
from ..textutil import truncate
from . import Param, register

#: 每种记忆在列表里先露哪几列，正文露哪一列（多列用元组，按 → 连起来）。
_VIEW = {
    'memories': (('where_key', 'kind'), 'content'),
    'impressions': (('who', 'kind'), 'content'),
    'people': (('name', 'uid'), 'note'),
    'diary': (('mood',), 'content'),
    'group_events': (('group_id',), 'event'),
    'kb': (('title',), 'body'),
    'knowledge': (('question',), 'answer'),
    'experiences': (('kind', 'title'), 'body'),
    'corpus': (('section', 'topic'), 'content'),
    'activity_notes': (('title',), 'content'),
    'expression_state': (('section',), ('content', 'meaning')),
}

#: 授权交给当前执行上下文对实际登记 spec 的 permits，保留动态撤销复核。
def _guard(name: str) -> tuple[execution.ExecutionContext | None, dict[str, Any] | None]:
    """只接受可信执行上下文及实际登记工具的有效授予。"""

    ctx = execution.current()
    if ctx is None:
        return None, _no('没有可信的执行上下文，不能动记忆')
    from . import TOOLS
    spec = TOOLS.get(name)
    if spec is None or not ctx.permits(spec):
        # 直接调函数也不能绕过分发层的授予面：按真实 spec 再核一次。
        return None, _no('这个上下文没有被正式授予记忆维护工具')
    return ctx, None


def _no(text: str) -> dict[str, Any]:
    return {'ok': False, 'text': text, 'payload': None}


def _actor(ctx: execution.ExecutionContext) -> str:
    """维护人记真实身份，不冒充主人、不冒充 management。"""

    who = str(ctx.actor or '').strip() or 'unknown'
    return who if who.startswith('self:') else f'self:{who}'


def _when(ms: Any) -> str:
    try:
        value = int(ms or 0)
    except (TypeError, ValueError):
        return ''
    if value <= 0:
        return ''
    return time.strftime('%m-%d %H:%M', time.localtime(value / 1000))


def _line(kind: str, item: dict[str, Any]) -> str:
    heads, body = _VIEW.get(kind, ((), 'content'))
    head = '/'.join(str(item.get(key) or '') for key in heads if str(item.get(key) or '').strip())
    rid = item.get('id')
    when = _when(item.get('when_ms'))
    first = f"#{rid}" + (f"｜{head}" if head else '') + (f"｜{when}" if when else '')
    first += f"｜rev={item.get('revision') or ''}"
    if item.get('file_backed'):
        first += (f"\n  路径：{item['path']}\n  文件工具 path={item['workspace_path']}"
                  f"\n  content_hash/expected_sha256={item['content_hash']}｜doc_id={item['doc_id']}")
    columns = (body,) if isinstance(body, str) else body
    text = ' → '.join(str(item.get(name) or '') for name in columns)
    return first + ('\n  ' + truncate(' '.join(text.split()), 240) if text else '')


def _render(kind: str, got: dict[str, Any]) -> str:
    spec = memory_manage.KINDS[kind]
    items = got.get('items') or []
    head = f"记忆维护 · {spec['label']}（{kind}）｜共 {got.get('total', 0)} 条"
    if got.get('query'):
        head += f"｜搜「{got['query']}」"
    if items:
        head += f"｜本次第 {got.get('offset', 0) + 1}~{got.get('offset', 0) + len(items)} 条"
    lines = [head, memory_manage.PRIVATE_NOTICE]
    lines += [_line(kind, item) for item in items]
    if not items:
        lines.append('（这次没有记录）')
    lines.append(memory_manage.KB_FILE_NOTICE if got.get('file_backed') else
                 '要改某条：edit_memory 带上它的 kind / id / 完整 revision，只写要改的字段。')
    if kind == 'impressions':
        lines.append('印象改正文 {"content":"新正文"}；删单条 {"delete":true}。')
    elif kind == 'people' and not people.legacy_retired():
        lines.append('四账先 inspect 单个人物看原数组，index 从 0 开始；修改 '
                     '{"ledger":"traits","index":0,"old":"原文","new":"新文"}；删除 '
                     '{"ledger":"traits","index":0,"old":"原文","delete":true}。')
    return '\n'.join(lines)


@register(
    'inspect_memory',
    '巡检她自己的记忆：看能维护哪些类型、多少条，按类型分页读记录，带回每条记录的 revision。'
    '改之前必须先看这个工具拿到的 revision，否则 edit_memory 会拒绝覆盖。'
    'kind 留空=只看类型目录。kb 非安全模式读取在用 MD，返回路径/文件哈希，使用已有文件工具维护。'
    '人物档案和修订编号用 who_is 查阅。'
    '不是数据库查询工具：没有 SQL，不能碰证据和主人规矩。',
    [
        Param('kind', 'string', '记忆类型；留空=看目录（memories/people/diary/group_events/'
                                'kb/knowledge/experiences/corpus/activity_notes/expression_state）'),
        Param('record_id', 'string', '看单条：数字 #id；kb 也可填完整 doc_id；人物类型填 uid'),
        Param('query', 'string', '按关键词搜（可选）'),
        Param('history', 'boolean', '查单条记忆、问答或经验的修订经过', default=False),
        Param('offset', 'integer', '从第几条开始，默认 0', default=0),
        Param('limit', 'integer', '一次看几条，默认 20，最多 50', default=20),
    ],
    scope='记忆',
    danger=True,
)
def inspect_memory(kind: str = '', record_id: str = '', query: str = '',
                   offset: Any = 0, limit: Any = 20, history: bool = False) -> dict[str, Any]:
    ctx, problem = _guard('inspect_memory')
    if problem:
        return problem
    assert ctx is not None
    key = str(kind or '').strip()
    try:
        if not key:
            catalog = memory_manage.catalog()
            total = sum(item['count'] for item in catalog)
            lines = [f'她能维护的自有记忆类型（共 {total} 条）：', memory_manage.PRIVATE_NOTICE]
            lines += [f"- {item['kind']}｜{item['label']}｜{item['count']} 条｜可改：{'、'.join(item['fields'])}"
                      + (f"｜四账修改 {item['ledger_edit']}｜删单项 {item['ledger_delete']}" if item.get('ledger_fields') else '')
                      + (f"｜删单条 {item['delete']}" if item.get('delete') else '')
                      + (f"\n  {item['note']}" if item.get('file_backed') else '')
                      for item in catalog]
            lines.append('不在这里：master_rules（主人定的规矩，不是她的自有记忆）、'
                         'messages/来源证据（原始聊天是证据，不能当记忆改）。')
            return {'ok': True, 'text': '\n'.join(lines), 'payload': {'kinds': catalog, 'total': total}}
        if str(record_id or '').strip():
            item = memory_manage.read(key, record_id)
            text = '\n'.join([
                f"{memory_manage.KINDS[key]['label']}（{key}）单条记录：",
                memory_manage.PRIVATE_NOTICE,
                _line(key, item),
                memory_manage.KB_FILE_NOTICE if item.get('file_backed') else
                '改它：edit_memory 带上 kind / id / 这条完整 revision，只写要改的字段。',
            ])
            if key == 'impressions':
                text += '\n完整 content：\n' + item['content']
                text += '\n修改 {"content":"新正文"}；删除 {"delete":true}。'
            elif key == 'people' and all(field in item for field in memory_manage.LEDGERS):
                off = memory_manage._bounded(offset, 'offset', 0, 1000000)
                lim = memory_manage._bounded(limit, 'limit', 1, 50)
                text += ('\n四账 index 从 0 开始，old 必须与原数组该项一致；修改 '
                         '{"ledger":"traits","index":0,"old":"原文","new":"新文"}；删除 '
                         '{"ledger":"traits","index":0,"old":"原文","delete":true}。')
                entries = []
                for ledger in memory_manage.LEDGERS:
                    values = json.loads(item[ledger])
                    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                        raise ValueError('这条账目格式不对，先别改')
                    entries.extend(json.dumps({'ledger': ledger, 'index': index, 'old': value},
                                              ensure_ascii=False) for index, value in enumerate(values))
                position = off
                for entry in entries[off:off + lim]:
                    if len(text) + len(entry) + 200 > 3200:
                        if position == off:
                            text += (f'\n总序 offset={position} 这一项转义后过长，未完整展示原值；'
                                     '未提供截断 old，不可据此修改。')
                            position += 1
                        break
                    text += '\n' + entry
                    position += 1
                next_offset = position if position < len(entries) else None
                text += (f'\n四账条目共 {len(entries)} 项；next_offset={next_offset}。'
                         + (f'继续 inspect_memory kind=people record_id={item["id"]} offset={next_offset} limit={lim}。'
                            if next_offset is not None else '本次已到末尾。'))
            if history is True and key in memory_manage.REVIEWABLE and not item.get('file_backed'):
                revisions = memory_manage.revisions(key, record_id, offset=offset, limit=limit)
                text += '\n修订史（仅供回顾）：' + ('无' if not revisions else '')
                for r in revisions:
                    text += (f"\n{r['ts_ms']} {r['actor']} {r['action']}：{r['reason']} "
                             f"{truncate(r['before_fields'], 180)} → {truncate(r['after_fields'], 180)}")
            return {'ok': True, 'text': text, 'payload': {'kind': key, 'item': item}}
        got = memory_manage.page(key, query=query, offset=offset, limit=limit)
        return {'ok': True, 'text': _render(key, got), 'payload': got}
    except (ValueError, LookupError) as exc:
        return _no(str(exc))
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        return _no(f'记忆读取失败：{type(exc).__name__}；未据此判断没有记录。')


@register(
    'edit_memory',
    '按 revision 精确改她自己的一条记忆的指定字段；revision 过期就不覆盖（重新 inspect 再改）。'
    '改正文时旧来源绑定和旧向量会在同一事务里失效，改后的正文按「未验证」对待。'
    '人物认识用 revise_person。'
    '她自己的说法释义（expression_state）只改 meaning，走人工改的既有语义。'
    'kb 非安全模式只提供当前 MD 的路径与文件哈希，不写旧表；改用 read_file/edit_file/write_file。'
    '改不了身份字段、is_master、来源、时间、dedup；其他类型不支持删除，没有批量/SQL。',
    [
        Param('kind', 'string', '记忆类型（先 inspect_memory 看目录）', required=True),
        Param('record_id', 'string', '要改哪条：数字 #id；人物类型填 uid；说法填 key', required=True),
        Param('changes', 'string', '要改的字段和值，JSON 对象，例如 {"content":"新正文"}；'
                                  '说法释义例如 {"meaning":"新释义"}', required=True),
        Param('expected_revision', 'string', 'inspect_memory 给的那条完整 revision（64 位十六进制）',
              required=True),
        Param('action', 'string', '记忆、经验和问答的修订动作；推翻或存疑时写出新判断', default='修正',
              enum=('修正', '变化', '补充', '存疑', '推翻')),
        Param('reason', 'string', '改变认识的原因或新依据', default=''),
    ],
    scope='记忆',
    danger=True,
)
def edit_memory(kind: str = '', record_id: str = '', changes: Any = '',
                expected_revision: str = '', action: str = '修正', reason: str = '') -> dict[str, Any]:
    ctx, problem = _guard('edit_memory')
    if problem:
        return problem
    assert ctx is not None
    try:
        payload = changes
        if isinstance(payload, str):
            text = payload.strip()
            if not text:
                raise ValueError('changes 不能为空：写清楚要改哪个字段、改成什么')
            try:
                payload = json.loads(text)
            except ValueError as exc:
                raise ValueError('changes 不是合法的 JSON 对象：' + str(exc)[:80]) from exc
        got = memory_manage.edit(kind, record_id, payload,
                                 expected_revision=expected_revision, actor=_actor(ctx), action=action, reason=reason)
        if got.get('file_backed'):
            return {'ok': False, 'text': '\n'.join([
                '未修改：知识库请使用已有文件工具维护当前 MD。', _line('kb', got['item']),
                memory_manage.PRIVATE_NOTICE, got['note']]), 'payload': got}
        changes_text = '、'.join(got['changed'])
        if got.get('deleted'):
            target = (f"{payload['ledger']} 第 {payload['index']} 项"
                      if 'ledger' in payload else '这条印象')
            body = f"删除成功：{got['label']}（{got['kind']}）{got['id']} 的 {target}。"
        elif 'ledger' in (payload if isinstance(payload, dict) else {}):
            body = (f"改好了：{got['label']}（{got['kind']}）{got['id']} 的 {payload['ledger']} 第 "
                    f"{payload['index']} 指定项已修改，其他条目保留。")
        else:
            body = f"改好了：{got['label']}（{got['kind']}）{got['id']}｜字段：{changes_text}"
        text = '\n'.join([
            body,
            f"新 revision：{got['revision']}" if got['revision'] else '记录已删除，无后续 revision。',
            memory_manage.PRIVATE_NOTICE,
            got['note'],
        ])
        return {'ok': True, 'text': text, 'payload': got}
    except (ValueError, LookupError) as exc:
        return _no(str(exc))
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        return _no(f'记忆读取失败：{type(exc).__name__}；未据此判断没有记录。')
