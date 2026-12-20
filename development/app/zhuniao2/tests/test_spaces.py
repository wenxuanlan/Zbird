"""作品、工作区与独立库；仅使用 zb_root 的合成项目。"""
import sqlite3
from contextlib import closing

import pytest

from zhuniao import config, db, work_grants
from zhuniao.paths import get_paths


@pytest.fixture
def library(zb_root):
    from zhuniao import spaces

    home = zb_root / 'work'
    config.set_config(config.get_config().with_overrides(workspace_dir=str(home)))
    project(home)
    return spaces, home


def project(home, name='追番页', text='旧版'):
    folder = home / name
    folder.mkdir(parents=True)
    (folder / 'index.html').write_text(
        f'<p>{text}</p><img src="data:image/png;base64,AA=="><script src="app.js"></script>',
        encoding='utf8')
    (folder / 'app.js').write_text('const info = window.zbird.read()', encoding='utf8')
    (folder / 'style.css').write_text('p { color: teal }', encoding='utf8')
    (folder / 'episodes.json').write_text('{"current":8}', encoding='utf8')
    return folder


def save(store, item=None, op='draft', **fields):
    record = {'op': op, **fields}
    if item:
        record['space_id'] = item['space_id']
    return store.save(record, expected_revision=item['revision'] if item else 0, source='test:offline')


def new(store, name='追番页', **fields):
    return save(store, project_path=name, title=name, **fields)


def test_space_path_is_lazy(zb_root):
    target = zb_root / 'data' / 'spaces'
    assert getattr(get_paths(), 'spaces_dir', None) == target
    assert not target.exists()


def test_empty_library_does_not_create_or_initialize_main_database(library):
    spaces, home = library
    paths = get_paths()
    assert spaces.listing() == []
    with pytest.raises(spaces.Missing):
        spaces.get('missing')
    assert not paths.spaces_dir.exists()
    new(spaces)
    assert not paths.db_file.exists()
    with db.space_read() as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 1
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='meta'").fetchone()
    with db.space_tx() as conn:
        assert conn.in_transaction
        conn.execute('PRAGMA user_version=2')
    with pytest.raises(ValueError):
        spaces.listing()
    with pytest.raises(ValueError):
        new(spaces)
    with closing(sqlite3.connect(paths.spaces_dir / 'library.sqlite3')) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 2


def test_series_progress_survives_draft_publish_reopen_and_rollback(library):
    spaces, home = library
    draft = new(spaces, initial_data={'watched': []})
    sid = draft['space_id']
    assert draft['published_version'] is None and draft['draft_version'] == 1
    assert draft['revision'] == 1 and draft['schema'] == 'v1'
    preview = spaces.frame(sid, 1)
    assert not preview['writable'] and preview['data'] == {'watched': []}
    assert set(preview['files']) == {'index.html', 'app.js', 'style.css', 'episodes.json'}
    with pytest.raises(spaces.Conflict):
        spaces.write_data(sid, version=1, expected_data_version=preview['data_version'], data={})
    published = save(spaces, draft, 'publish', version=1)
    assert published['draft_version'] is None and published['published_version'] == 1
    note = {'watched': [8], 'note': '结尾很精彩'}
    receipt = spaces.write_data(sid, version=1, expected_data_version=published['data_version'], data=note)
    assert receipt['data'] == note and receipt['data_version'] == published['data_version'] + 1
    assert spaces.get(sid)['revision'] == published['revision']
    (home / '追番页' / 'index.html').write_text('<h2>新版式</h2>', encoding='utf8')
    draft2 = save(spaces, published)
    assert draft2['draft_version'] == 2
    assert spaces.frame(sid, 1)['files'] == preview['files']
    assert not spaces.frame(sid, 2)['writable']
    live2 = save(spaces, draft2, 'publish', version=2)
    assert spaces.frame(sid, 2)['data'] == note
    assert not spaces.frame(sid, 1)['writable']
    rolled = save(spaces, live2, 'rollback', version=1)
    reopened = spaces.frame(sid, 1)
    assert reopened['data'] == note and reopened['writable']
    assert reopened['revision'] == rolled['revision']
    assert reopened['data_version'] == receipt['data_version']
    assert '新版式' in spaces.frame(sid, 2)['files']['index.html']
    assert '结尾很精彩' not in str(spaces.get(sid))
    # 回退只移动发布指针。重复收到仍在源目录里的最新播出表，不能再建第三版。
    assert save(spaces, rolled) == rolled


def test_same_schedule_same_origin_is_one_version_and_no_data_reset(library):
    spaces, home = library
    first = new(spaces)
    assert save(spaces, title='追番页', project_path='./追番页/') == first
    assert save(spaces, first) == first
    published = save(spaces, first, 'publish', version=1)
    assert save(spaces, published) == published
    assert new(spaces) == published
    (home / '追番页' / 'episodes.json').write_text('{"current":9}', encoding='utf8')
    with pytest.raises(spaces.OriginConflict):
        new(spaces)
    updated = save(spaces, published)
    assert len(updated['versions']) == 2
    assert save(spaces, updated) == updated
    assert len(spaces.listing()) == 1
    with pytest.raises(ValueError):
        save(spaces, updated, initial_data={'overwritten': True})
    assert spaces.frame(first['space_id'], 1)['data'] == {}


@pytest.mark.parametrize('content', ['旧版', '已发布新版'])
def test_importing_live_or_last_published_cannot_masquerade_as_other_draft(library, content):
    spaces, home = library
    first = save(spaces, new(spaces), 'publish', version=1)
    index = home / '追番页' / 'index.html'
    index.write_text(index.read_text(encoding='utf8').replace('旧版', '已发布新版'), encoding='utf8')
    second = save(spaces, save(spaces, first), 'publish', version=2)
    rolled = save(spaces, second, 'rollback', version=1)
    index.write_text('另一个未发布草稿', encoding='utf8')
    draft = save(spaces, rolled)
    assert save(spaces, draft) == draft
    other = project(home, '其他目录', content)
    index.write_bytes((other / 'index.html').read_bytes())
    for attempt in (lambda: save(spaces, draft), lambda: new(spaces),
                    lambda: save(spaces, draft, project_path='其他目录')):
        with pytest.raises(spaces.Conflict) as rejected:
            attempt()
        assert type(rejected.value) is spaces.OriginConflict and rejected.value.args == ()
    assert spaces.get(first['space_id']) == draft
    assert new(spaces, '其他目录')['space_id'] != first['space_id']


def test_retry_create_matches_current_metadata_and_original_data_not_live_state(library):
    spaces, home = library
    args = dict(project_path='追番页', title='同源', description='原说明', initial_data={'n': [1.0, -0.0]})
    live = save(spaces, save(spaces, **args), 'publish', version=1)
    sid = live['space_id']
    spaces.write_data(sid, version=1, expected_data_version=live['data_version'], data={'n': 8})
    current = spaces.get(sid)
    args['initial_data'] = {'n': [1, 0]}
    assert save(spaces, **args) == current
    for change in (dict(title='另一个标题'), dict(description='新说明'), dict(initial_data={'n': 8})):
        with pytest.raises(spaces.Conflict) as rejected:
            save(spaces, **(args | change))
        assert type(rejected.value) is spaces.OriginConflict and rejected.value.args == ()
    renamed = save(spaces, current, 'edit', title='新名字')
    with pytest.raises(spaces.OriginConflict):
        save(spaces, **args)
    assert save(spaces, **(args | dict(title='新名字'))) == renamed
    assert spaces.frame(sid, 1)['data'] == {'n': 8} and len(spaces.listing()) == 1


def test_failed_metadata_commit_rolls_back_snapshot_and_origin(library, monkeypatch):
    spaces, home = library
    original = new(spaces)
    project(home, '更新目录', '新内容')

    def fail(*args, **kwargs):
        raise OSError('模拟写入失败')

    with monkeypatch.context() as patch:
        patch.setattr(spaces, '_update', fail)
        with pytest.raises(OSError):
            save(spaces, original, project_path='更新目录')
    assert spaces.get(original['space_id']) == original
    assert new(spaces, '更新目录')['space_id'] != original['space_id']


def test_board_is_independent_hidden_is_metadata_not_deletion(library):
    spaces, home = library
    series = new(spaces)
    project(home, '留言板', '<button>留言</button>')
    board = new(spaces, '留言板', initial_data={'posts': []})
    board = save(spaces, board, 'publish', version=1)
    board = save(spaces, board, 'edit', pinned=True, hidden=True, title='小板', description='留言')
    assert [row['title'] for row in spaces.listing()] == ['小板', '追番页']
    assert spaces.listing()[0]['hidden'] is True and 'versions' not in spaces.listing()[0]
    spaces.write_data(board['space_id'], version=1, expected_data_version=board['data_version'],
                      data={'posts': ['第一条']})
    assert spaces.frame(series['space_id'], 1)['data'] == {}
    assert spaces.frame(board['space_id'], 1)['data'] == {'posts': ['第一条']}


def test_switch_workspace_requires_fresh_policy_and_explicit_new_source(library):
    spaces, home = library
    first = new(spaces)
    old = work_grants.snapshot()
    other = home.parent / 'other'
    project(other, text='另一个同名项目')
    config.set_config(config.get_config().with_overrides(workspace_dir=str(other)))
    with pytest.raises(work_grants.PolicyDenied):
        spaces.save({'op': 'draft', 'space_id': first['space_id'], 'project_path': '追番页'},
                    expected_revision=1, source='test', policy=old)
    with pytest.raises(spaces.OriginConflict):
        save(spaces, first)
    second = new(spaces)
    assert second['space_id'] != first['space_id']
    with pytest.raises(spaces.OriginConflict):
        save(spaces, first, project_path='追番页')
    project(other, '新目录', '确认的新版')
    changed = save(spaces, first, project_path='新目录')
    assert changed['project_path'] == '新目录' and changed['space_id'] == first['space_id']
    assert '确认的新版' in spaces.frame(first['space_id'], 2)['files']['index.html']
    assert str(other) not in str(spaces.get(first['space_id']))


@pytest.mark.parametrize('bad', ['.', '../outside', '/追番页', 'absolute', 'hardlink', 'encoding',
                                 'missing', 'other_type', 'json'])
def test_invalid_project_never_damages_publication(library, bad):
    spaces, home = library
    live = save(spaces, new(spaces), 'publish', version=1)
    folder = home / '追番页'
    target = '追番页'
    if bad == 'hardlink':
        (folder / 'linked.js').hardlink_to(folder / 'app.js')
    elif bad == 'encoding':
        (folder / 'app.js').write_bytes(b'\xff')
    elif bad == 'missing':
        (folder / 'index.html').rename(folder / 'index.js')
    elif bad == 'other_type':
        (folder / 'program.exe').write_bytes(b'x')
    elif bad == 'json':
        (folder / 'episodes.json').write_bytes(b'{')
    else:
        target = str(folder) if bad == 'absolute' else bad
    with pytest.raises(ValueError):
        save(spaces, live, project_path=target)
    assert spaces.get(live['space_id']) == live
    assert spaces.frame(live['space_id'], 1)['writable']
