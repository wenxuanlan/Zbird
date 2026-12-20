"""作品库：项目快照与应用数据各自追加版本；这里只保存文本，不运行项目。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import PureWindowsPath
from uuid import uuid4

from . import db, work_grants
from .paths import get_paths
from .textutil import now_ms


class Conflict(ValueError):
    """已经有更新或当前版本不允许这次写入。"""


class OriginConflict(Conflict):
    """工作区、源目录或本次导入与已有作品不一致。"""


class Missing(ValueError):
    """指定作品或版本不存在。"""


_META = {'title', 'description', 'pinned', 'hidden'}
_FORMAT = 'zbird.space.v1'


def _text(value, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError('作品文本字段无效或缺失。')
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise ValueError('作品文本不是有效 UTF-8。') from None
    return value


def _number(value, minimum=0):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError('版本或时间必须是有效整数。')
    return value


def _json(value):
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
        text.encode('utf-8')
        return text
    except (TypeError, ValueError, RecursionError):
        raise ValueError('内容不是有效 JSON。') from None


def _page_number(raw):
    """浏览器重存 JSON 时整数浮点会去掉小数点，-0 也会变成 0。"""
    value = float(raw) if '.' in raw or 'e' in raw else int(raw)
    if isinstance(value, float) and not value.is_integer():
        return value
    if abs(value) > 2**53 - 1:
        raise ValueError('作品数据中的整数超出浏览器安全范围，请改用字符串。')
    return int(value)


def _state(data):
    normalized = json.loads(_json(data), parse_int=_page_number, parse_float=_page_number)
    if not isinstance(data, dict) or normalized != data:
        raise ValueError('作品数据必须是 JSON 对象。')
    return _json(normalized)


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _metadata(fields):
    for key, value in fields.items():
        if key in ('pinned', 'hidden'):
            if type(value) is not bool:
                raise ValueError('固定和隐藏只能填写布尔值。')
        else:
            _text(value, empty=key == 'description')


def _relative(name):
    from .tools import workspace

    if PureWindowsPath(_text(name)).anchor or re.search(r'[<>"|?*\x00-\x1f]', name):
        raise ValueError('请提供工作区内可移植的相对路径。')
    try:
        parts = workspace._parts(name)
    except workspace._Bad:
        raise ValueError('项目路径无效。') from None
    if not parts:
        raise ValueError('不能使用工作区根目录。')
    return parts


def _check_files(files):
    """恢复和导入使用相同的相对路径、格式、层级和容量约束。"""
    from .tools import workspace

    if not isinstance(files, dict) or 'index.html' not in files:
        raise ValueError('作品根目录需要 index.html。')
    entries = {}
    total = 0
    for name, text in files.items():
        parts = _relative(name)
        if ('/'.join(parts) != name or len(parts) > 64
                or name != 'index.html' and not name.lower().endswith(('.css', '.js', '.json'))):
            raise ValueError('作品只支持根 index.html 和相对路径的 CSS、JS、JSON 文件。')
        for index in range(1, len(parts) + 1):
            path = '/'.join(parts[:index])
            entry = (path, index == len(parts))
            if entries.setdefault(path.casefold(), entry) != entry:
                raise ValueError('项目中有冲突的文件名或目录。')
        size = len(_text(text, empty=True).encode('utf-8'))
        total += size
        if (size > workspace.MAX_FILE_BYTES or total > workspace._PROJECT_BYTES
                or len(entries) > workspace.MAX_ITEMS):
            raise ValueError('项目超出工作区的容量或条目限制。')
        if '\x00' in text:
            raise ValueError('作品文件应为 UTF-8 文本。')
        if name.lower().endswith('.json'):
            try:
                _json(json.loads(text))
            except (ValueError, RecursionError):
                raise ValueError('项目内有无效的 JSON 文件。') from None
    return _json(files)


def _read_project(path):
    from .tools import workspace

    normalized = '/'.join(_relative(path))
    try:
        _, target, _ = workspace._target(normalized)
        for private in (get_paths().browser_dir, get_paths().spaces_dir):
            if target.is_relative_to(private) or private.is_relative_to(target):
                raise ValueError('请选择独立的作品源目录。')
        files = {name: raw.decode('utf-8') for name, raw in workspace._project_files(target).items()}
    except (workspace._Bad, OSError, UnicodeError):
        raise ValueError('无法读取作品，请核对目录、链接、大小和 UTF-8 编码。') from None
    return normalized, _check_files(files)


def _find(conn, space_id):
    _text(space_id)
    row = conn and conn.execute('SELECT * FROM spaces WHERE space_id=?', (space_id,)).fetchone()
    if not row:
        raise Missing('找不到作品。')
    return dict(row)


def _summary(row):
    item = dict(row)
    del item['workspace_key']
    item['pinned'], item['hidden'] = bool(item['pinned']), bool(item['hidden'])
    return item


def _detail(conn, space_id):
    item = _summary(_find(conn, space_id))
    item['versions'] = [dict(row, published=bool(row['published'])) for row in conn.execute(
        """SELECT version,schema,digest,created_ms,source,
           EXISTS(SELECT 1 FROM space_changes c WHERE c.space_id=v.space_id
                  AND c.op='publish' AND c.version=v.version) AS published
           FROM space_versions v WHERE space_id=? ORDER BY version DESC""", (space_id,))]
    return item


def listing() -> list[dict]:
    with db.space_read() as conn:
        if conn is None:
            return []
        return [_summary(row) for row in conn.execute(
            'SELECT * FROM spaces ORDER BY pinned DESC,updated_ms DESC,space_id')]


def get(space_id: str) -> dict:
    with db.space_read() as conn:
        return _detail(conn, space_id)


def _insert(conn, row):
    conn.execute("""INSERT INTO spaces(space_id,title,description,project_path,workspace_key,pinned,
        hidden,revision,published_version,draft_version,data_version,schema,updated_ms)
        VALUES(:space_id,:title,:description,:project_path,:workspace_key,:pinned,
        :hidden,:revision,:published_version,:draft_version,:data_version,:schema,:updated_ms)""", row)


def _update(conn, row, op, version, source):
    row.update(revision=row['revision'] + 1, updated_ms=now_ms())
    conn.execute("""UPDATE spaces SET title=:title,description=:description,pinned=:pinned,hidden=:hidden,
        project_path=:project_path,workspace_key=:workspace_key,revision=:revision,updated_ms=:updated_ms,
        published_version=:published_version,draft_version=:draft_version WHERE space_id=:space_id""", row)
    conn.execute('INSERT INTO space_changes VALUES (?,?,?,?,?,?)',
                 (row['space_id'], row['revision'], op, version, source, row['updated_ms']))
    return _detail(conn, row['space_id'])


def _current(conn, record, expected_revision):
    row = _find(conn, record.get('space_id'))
    if row['revision'] != expected_revision:
        raise Conflict('作品已更新，请重新打开核对。')
    return row


def _draft(conn, record, expected, source):
    from .tools import workspace

    new = 'space_id' not in record
    allowed = {'op', 'project_path', 'schema'} | (
        {'title', 'description', 'initial_data'} if new else {'space_id'})
    if record.keys() - allowed or new and expected != 0:
        raise ValueError('新作品需从修订 0 开始，更新草稿仅填写作品编号、目录及结构标记。')
    row = None if new else _current(conn, record, expected)
    root_key = _digest(str(workspace.get_root().resolve()).casefold())
    if 'project_path' not in record and row and row['workspace_key'] not in ('', root_key):
        raise OriginConflict()
    path, files = _read_project(record.get('project_path', row and row['project_path']))
    schema = _text(record.get('schema', 'v1' if new else row['schema']))
    digest = _digest(files)
    origin = (root_key, path.casefold())
    owner = conn.execute('SELECT space_id FROM space_origins WHERE workspace_key=? AND path_key=?',
                         origin).fetchone()
    if new:
        title = _text(record.get('title'))
        description = _text(record.get('description', ''), empty=True)
        initial = _state(record.get('initial_data', {}))
        if owner:
            row = _find(conn, owner[0])
            # 重试新建只认创建时的初始数据，不能拿用户后来写入的进度作比较或覆盖。
            original = conn.execute('SELECT data FROM space_states WHERE space_id=? AND data_version=0',
                                    (owner[0],)).fetchone()[0]
            if title != row['title'] or description != row['description'] or initial != original:
                raise OriginConflict()
        else:
            row = dict(space_id=uuid4().hex, title=title, description=description,
                       project_path=path, workspace_key=root_key, pinned=False, hidden=False,
                       revision=0, published_version=None, draft_version=None, data_version=0,
                       schema=schema, updated_ms=now_ms())
            _insert(conn, row)
            conn.execute('INSERT INTO space_states VALUES (?,0,?)', (row['space_id'], initial))
    sid = row['space_id']
    # 源文件在回退时不会改写；重复同步最新发布内容既不覆盖回退选择，也不生成重复版。
    same = conn.execute("""SELECT max(version) FROM space_versions WHERE space_id=? AND schema=? AND digest=?
                           AND version IN (?,?,(SELECT max(version) FROM space_changes
                                               WHERE space_id=? AND op='publish'))""",
                        (sid, schema, digest, row['draft_version'], row['published_version'], sid)).fetchone()[0]
    if owner and (owner[0] != sid or new and not same):
        raise OriginConflict()
    if same and row['draft_version'] not in (None, same):
        raise OriginConflict()  # 不能返回无关草稿，也不应把目录改绑到它。
    if not owner:
        conn.execute('INSERT INTO space_origins VALUES (?,?,?)', (*origin, sid))
    if same and (new or origin == (row['workspace_key'], row['project_path'].casefold())):
        return _detail(conn, sid)
    row.update(workspace_key=root_key, project_path=path)
    if same:
        return _update(conn, row, 'origin', None, source)
    version = conn.execute('SELECT count(*)+1 FROM space_versions WHERE space_id=?', (sid,)).fetchone()[0]
    conn.execute('INSERT INTO space_versions VALUES (?,?,?,?,?,?,?)',
                 (sid, version, schema, digest, files, now_ms(), source))
    row['draft_version'] = version
    return _update(conn, row, 'draft', version, source)


def save(record: dict, *, expected_revision: int, source: str, policy=None) -> dict:
    _text(source)
    _number(expected_revision)
    if not isinstance(record, dict) or record.get('op') not in ('draft', 'publish', 'rollback', 'edit'):
        raise ValueError('请指定作品操作。')
    op = record['op']
    if op == 'draft':
        from .tools import workspace

        selection = work_grants.snapshot() if policy is None else policy
        with work_grants.operation(selection), workspace._LOCK, db.space_tx() as conn:
            return _draft(conn, record, expected_revision, source)
    with db.space_tx() as conn:
        row = _current(conn, record, expected_revision)
        sid = row['space_id']
        if op == 'edit':
            fields = {k: v for k, v in record.items() if k not in ('op', 'space_id')}
            if not fields or fields.keys() - _META:
                raise ValueError('只能修改标题、说明、固定和隐藏。')
            _metadata(fields)
            if all(row[k] == v for k, v in fields.items()):
                return _detail(conn, sid)
            row.update(fields)
            return _update(conn, row, op, None, source)
        if record.keys() != {'op', 'space_id', 'version'}:
            raise ValueError('请指定作品编号和目标版本。')
        version = _number(record['version'], 1)
        target = conn.execute('SELECT schema FROM space_versions WHERE space_id=? AND version=?',
                              (sid, version)).fetchone()
        if not target:
            raise Missing('找不到作品版本。')
        if target[0] != row['schema']:
            raise Conflict('数据结构不兼容，已保留草稿、原版和数据。')
        if op == 'publish':
            if version != row['draft_version']:
                raise Conflict('只能发布当前草稿。')
            row['draft_version'] = None
        elif not conn.execute("SELECT 1 FROM space_changes WHERE space_id=? AND op='publish' AND version=?",
                              (sid, version)).fetchone():
            raise Conflict('只能回退到曾发布的版本。')
        if row['published_version'] == version:
            return _detail(conn, sid)
        row['published_version'] = version
        return _update(conn, row, op, version, source)


def _data(conn, row):
    return conn.execute('SELECT data FROM space_states WHERE space_id=? AND data_version=?',
                        (row['space_id'], row['data_version'])).fetchone()[0]


def frame(space_id: str, version: int) -> dict:
    _number(version, 1)
    with db.space_read() as conn:
        row = _find(conn, space_id)
        target = conn.execute('SELECT files FROM space_versions WHERE space_id=? AND version=?',
                              (space_id, version)).fetchone()
        if not target:
            raise Missing('找不到作品版本。')
        return dict(space_id=space_id, version=version, revision=row['revision'],
                    files=json.loads(target[0]), writable=version == row['published_version'],
                    data=json.loads(_data(conn, row)), data_version=row['data_version'])


def write_data(space_id: str, *, version: int, expected_data_version: int, data: dict,
               expected_revision: int | None = None) -> dict:
    _number(version, 1)
    _number(expected_data_version)
    if expected_revision is not None:
        _number(expected_revision, 1)
    encoded = _state(data)
    with db.space_tx() as conn:
        row = _find(conn, space_id)
        if (version != row['published_version'] or expected_data_version != row['data_version']
                or expected_revision is not None and expected_revision != row['revision']):
            raise Conflict('作品或数据已更新，请重开核对。')
        current = row['data_version']
        if encoded != _data(conn, row):
            current += 1
            conn.execute('INSERT INTO space_states VALUES (?,?,?)', (space_id, current, encoded))
            conn.execute('UPDATE spaces SET data_version=?,updated_ms=? WHERE space_id=?',
                         (current, now_ms(), space_id))
        return dict(space_id=space_id, version=version, data_version=current, data=json.loads(encoded))


_HEAD = _META | {'schema', 'revision', 'published_version', 'draft_version', 'data_version'}


def backup(space_id: str) -> dict:
    """只导出独立副本需要的内容；不带目录绑定、意向、原编号或来源身份。"""
    with db.space_read() as conn:
        item = _summary(_find(conn, space_id))
        content = {k: item[k] for k in _HEAD}
        content['versions'] = [dict(row, files=json.loads(row['files'])) for row in conn.execute(
            'SELECT version,schema,digest,created_ms,files FROM space_versions '
            'WHERE space_id=? ORDER BY version', (space_id,))]
        content['changes'] = [dict(row) for row in conn.execute(
            'SELECT revision,op,version,updated_ms FROM space_changes WHERE space_id=? ORDER BY revision',
            (space_id,))]
        content['states'] = [dict(data_version=v, data=json.loads(data)) for v, data in conn.execute(
            'SELECT data_version,data FROM space_states WHERE space_id=? ORDER BY data_version', (space_id,))]
    return dict(format=_FORMAT, content=content, sha256=_digest(_json(content)))


def _require(valid):
    if not valid:
        raise ValueError('作品备份格式、校验和或版本关系不正确。')


def _fields(row, names):
    _require(isinstance(row, dict) and row.keys() == names)


def _validate_bundle(bundle):
    _fields(bundle, {'format', 'content', 'sha256'})
    content = bundle['content']
    _require(bundle['format'] == _FORMAT and bundle['sha256'] == _digest(_json(content)))
    _fields(content, _HEAD | {'versions', 'changes', 'states'})
    _metadata({k: content[k] for k in _META})
    schema = _text(content['schema'])
    versions, changes, states = content['versions'], content['changes'], content['states']
    _require(all(isinstance(rows, list) and rows for rows in (versions, changes, states)))
    _require(len(changes) == _number(content['revision'], 1))
    _require(len(states) == _number(content['data_version']) + 1)
    for n, row in enumerate(states):
        _fields(row, {'data_version', 'data'})
        _require(_number(row['data_version']) == n)
        _state(row['data'])
    for n, row in enumerate(versions, 1):
        _fields(row, {'version', 'schema', 'files', 'created_ms', 'digest'})
        _require(_number(row['version']) == n)
        _text(row['schema'])
        _number(row['created_ms'])
        _require(_digest(_check_files(row['files'])) == row['digest'])
    _require(versions[0]['schema'] == schema)
    # 只核算版本指针，绝不从备份执行脚本或按源路径重读。
    latest, draft, live, published = 0, None, None, set()
    for n, change in enumerate(changes, 1):
        _fields(change, {'revision', 'op', 'version', 'updated_ms'})
        _require(_number(change['revision']) == n)
        _number(change['updated_ms'])
        op, version = change['op'], change['version']
        if op == 'draft':
            _require(_number(version) == latest + 1 and version <= len(versions))
            latest = draft = version
        elif op == 'publish':
            _require(_number(version, 1) == draft and versions[version - 1]['schema'] == schema)
            published.add(version)
            live, draft = version, None
        elif op == 'rollback':
            _require(_number(version, 1) in published and version != live)
            live = version
        else:
            _require(op in ('edit', 'origin') and version is None and latest > 0)
    _require(latest == len(versions))
    for field, pointer in (('draft_version', draft), ('published_version', live)):
        actual = content[field]
        _require((actual is None or type(actual) is int) and actual == pointer)
    _require(live is not None or content['data_version'] == 0)
    return content


def restore(bundle: dict) -> dict:
    content = _validate_bundle(bundle)
    sid = uuid4().hex
    row = {k: content[k] for k in _HEAD}
    row.update(space_id=sid, updated_ms=now_ms(), project_path='', workspace_key='')
    with db.space_tx() as conn:
        _insert(conn, row)
        conn.executemany('INSERT INTO space_versions VALUES (?,?,?,?,?,?,?)',
                         ((sid, v['version'], v['schema'], v['digest'], _json(v['files']),
                           v['created_ms'], 'restore') for v in content['versions']))
        conn.executemany('INSERT INTO space_states VALUES (?,?,?)',
                         ((sid, s['data_version'], _state(s['data'])) for s in content['states']))
        conn.executemany('INSERT INTO space_changes VALUES (?,?,?,?,?,?)',
                         ((sid, r['revision'], r['op'], r['version'], 'restore', r['updated_ms'])
                          for r in content['changes']))
        return _detail(conn, sid)
