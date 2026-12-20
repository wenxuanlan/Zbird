"""作品版本和应用数据独立 CAS，导出的完整快照只能恢复为新副本。"""
import copy
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_spaces import library, new, project, save
from zhuniao.paths import get_paths


def test_incompatible_or_unpublished_versions_cannot_replace_live_data(library):
    spaces, home = library
    live = save(spaces, new(spaces, initial_data={'progress': 8}), 'publish', version=1)
    incompatible = save(spaces, live, schema='new-schema')
    assert incompatible['draft_version'] == 2 and incompatible['schema'] == 'v1'
    with pytest.raises(spaces.Conflict):
        save(spaces, incompatible, 'publish', version=2)
    (home / '追番页' / 'index.html').write_text('new', encoding='utf8')
    valid = save(spaces, incompatible)
    assert valid['draft_version'] == 3
    for op in ('publish', 'rollback'):
        with pytest.raises(spaces.Conflict):
            save(spaces, valid, op, version=2)
    assert spaces.frame(live['space_id'], 1)['data'] == {'progress': 8}
    assert spaces.get(live['space_id']) == valid
    published = save(spaces, valid, 'publish', version=3)
    assert published['schema'] == 'v1'
    assert {v['version']: v['published'] for v in published['versions']} == {1: True, 2: False, 3: True}
    restored = spaces.restore(spaces.backup(live['space_id']))
    assert [v['published'] for v in restored['versions']] == [True, False, True]


def test_backup_survives_browser_json_number_round_trip(library):
    spaces, home = library
    initial = {'v': 1.0, 'nested': [-0.0, {'fraction': 0.5, 'on': True, 'value': -2.0}]}
    live = save(spaces, new(spaces, initial_data=initial), 'publish', version=1)
    sid = live['space_id']
    assert type(spaces.frame(sid, 1)['data']['v']) is int
    receipt = spaces.write_data(sid, version=1, expected_data_version=live['data_version'],
                                data={'nested': [3.0, -0.0, False, 0.125]})
    assert type(receipt['data']['nested'][0]) is int
    bundle = spaces.backup(sid)
    # 等价于浏览器解析、转存上述小数字：1.0 → 1，-0.0 → 0。
    wire = json.loads(json.dumps(bundle), parse_float=lambda s: int(float(s)) if float(s).is_integer() else float(s))
    restored = spaces.restore(wire)
    assert spaces.frame(restored['space_id'], 1)['data'] == {'nested': [3, 0, False, 0.125]}
    assert spaces.backup(restored['space_id'])['content']['states'][0]['data'] == initial


def test_js_unsafe_integer_requires_string_without_overwriting_data(library):
    spaces, home = library
    with pytest.raises(ValueError, match='字符串'):
        new(spaces, initial_data={'ids': [9007199254740993]})
    live = save(spaces, new(spaces, initial_data={'id': '9007199254740993'}), 'publish', version=1)
    sid = live['space_id']
    with pytest.raises(ValueError, match='字符串'):
        spaces.write_data(sid, version=1, expected_data_version=live['data_version'],
                          data={'ids': [{'id': -9007199254740993}]})
    assert spaces.frame(sid, 1)['data'] == {'id': '9007199254740993'}


def test_stale_frame_after_round_trip_and_concurrent_edits_are_rejected(library):
    spaces, home = library
    first = save(spaces, new(spaces), 'publish', version=1)
    sid = first['space_id']
    opened = spaces.frame(sid, 1)
    (home / '追番页' / 'app.js').write_text('new', encoding='utf8')
    second = save(spaces, save(spaces, first), 'publish', version=2)
    with pytest.raises(spaces.Conflict):
        save(spaces, first, 'edit', title='过期改名')
    rolled = save(spaces, second, 'rollback', version=1)
    args = dict(version=1, expected_data_version=opened['data_version'])
    with pytest.raises(spaces.Conflict):
        spaces.write_data(sid, **args, expected_revision=opened['revision'], data={'stale': True})
    with pytest.raises(spaces.Conflict):
        spaces.write_data(sid, version=2, expected_data_version=opened['data_version'], data={})

    def submit(number):
        try:
            return spaces.write_data(sid, **args, expected_revision=rolled['revision'], data={'progress': number})
        except spaces.Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [r for r in pool.map(submit, [8, 9]) if r]
    assert len(results) == 1
    receipt, = results
    assert spaces.frame(sid, 1)['data'] == receipt['data']
    assert spaces.write_data(sid, version=1, expected_data_version=receipt['data_version'],
                             data=receipt['data']) == receipt
    with pytest.raises(spaces.Conflict):
        spaces.write_data(sid, **args, data={'stale': True})


@pytest.mark.parametrize('data', [None, 'text', [], {'n': float('nan')}, {'x': object()}, {1: 'not a JSON key'}])
def test_invalid_data_is_not_a_partial_write(library, data):
    spaces, home = library
    with pytest.raises(ValueError):
        new(spaces, initial_data=data)
    assert spaces.listing() == []
    live = save(spaces, new(spaces), 'publish', version=1)
    with pytest.raises(ValueError):
        spaces.write_data(live['space_id'], version=1, expected_data_version=live['data_version'], data=data)
    assert spaces.get(live['space_id']) == live


def test_portable_backup_restores_independent_copy_and_history(library):
    spaces, home = library
    paths = get_paths()
    paths.browser_dir.mkdir()
    (paths.browser_dir / 'state.json').write_text('browser-private', encoding='utf8')
    live = save(spaces, new(spaces, initial_data={'progress': 7}), 'publish', version=1)
    sid = live['space_id']
    spaces.write_data(sid, version=1, expected_data_version=live['data_version'], data={'progress': 8})
    (home / '追番页' / 'app.js').write_text('new', encoding='utf8')
    second = save(spaces, save(spaces, live), 'publish', version=2)
    current = save(spaces, second, 'edit', title='收藏', pinned=True)
    bundle = spaces.backup(sid)
    text = json.dumps(bundle, ensure_ascii=False)
    assert 'browser-private' not in text and 'project_path' not in text and str(home.parent.name) not in text
    assert '"progress": 7' in text and '"progress": 8' in text
    restored = spaces.restore(json.loads(text))
    copy_id = restored['space_id']
    assert copy_id != sid and restored['project_path'] == ''
    assert restored['title'] == '收藏' and restored['pinned'] and len(restored['versions']) == 2
    rollback = save(spaces, restored, 'rollback', version=1)
    assert spaces.frame(copy_id, 1)['data'] == {'progress': 8}
    spaces.write_data(copy_id, version=1, expected_data_version=rollback['data_version'], data={})
    assert spaces.get(sid) == current and spaces.frame(sid, 2)['data'] == {'progress': 8}
    with pytest.raises(ValueError):
        save(spaces, rollback)
    project(home, '恢复目录', '改副本')
    assert save(spaces, rollback, project_path='恢复目录')['draft_version'] == 3
    assert spaces.restore(bundle)['space_id'] not in (sid, copy_id)


def test_bad_backup_never_creates_partial_copy_even_with_recomputed_checksum(library):
    spaces, home = library
    live = save(spaces, new(spaces), 'publish', version=1)
    bundle = spaces.backup(live['space_id'])
    broken = copy.deepcopy(bundle)
    broken['sha256'] = 'bad'
    with pytest.raises(ValueError):
        spaces.restore(broken)
    for mutate in (
        lambda c: c.update(published_version=2),
        lambda c: c.update(schema='other'),
        lambda c: c['versions'][0].update(version=0),
        lambda c: c['versions'][0]['files'].update({'../x.js': 'bad'}),
        lambda c: c['versions'][0]['files'].update({'index.html': 'silent change'}),
        lambda c: c['states'][0].update(data=[]),
        lambda c: c['states'].clear(),
        lambda c: c['changes'].clear(),
    ):
        broken = copy.deepcopy(bundle)
        mutate(broken['content'])
        raw = json.dumps(broken['content'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        broken['sha256'] = hashlib.sha256(raw.encode()).hexdigest()
        with pytest.raises(ValueError):
            spaces.restore(broken)
    assert [row['space_id'] for row in spaces.listing()] == [live['space_id']]
