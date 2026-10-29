"""Offline ZIP migration. Direct-file CLI; no application imports or activation.

Only use quiesced, trusted source copies. Confirmation is an operator assertion,
not a lock: SQLite backup alone does not freeze media/config or a second DB.
Restore accepts untrusted ZIP bytes, but is not permission to RUN untrusted code,
plugins or database triggers. Inspect the source/trust before activating a new root.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import tomllib
import zipfile

if __package__:
    from .media_store import store_media
else:
    from media_store import store_media


@dataclass(frozen=True)
class Limits:
    max_files: int = 20000
    max_file_bytes: int = 2 * 1024**3
    max_total_bytes: int = 8 * 1024**3
    max_archive_bytes: int = 8 * 1024**3
    max_ratio: int = 1000
    seconds: float = 300


# Explicit reviewed projection, not a key-name blacklist over arbitrary config.
_SAFE_STRINGS = frozenset({'master_id', 'master_name', 'bot_id', 'bot_name',
                          'timezone', 'log_level', 'llm_model', 'llm_cheap_model',
                          'embedding_model', 'embedding_provider', 'search_engine'})
_SAFE_NUMBERS = frozenset('''webapi_port service_port db_busy_timeout_ms
short_term_limit short_term_hours recall_limit recall_halflife_hours
heuristic_recall_enabled heuristic_impression heuristic_recall_limit
consolidate_min_new embedding_enabled embedding_min_sim embedding_weight embedding_batch
humanize_enabled typing_ms_per_char typing_min_ms typing_max_ms split_reply_enabled
split_max_parts silence_prob silence_prob_group proactive_enabled proactive_min_gap_min
group_recent_speech_min group_recent_silence_prob group_mention_active_min group_master_silence_prob
proactive_daily_cap face_enabled face_score_threshold
face_look_gap_min face_look_per_turn task_max_steps task_step_timeout_s task_max_rounds
filebox_max_mb phone_enabled dsh_enabled dsh_max_concurrent dsh_timeout_s anime_enabled
anime_push_hour learn_enabled corpus_daily_cap consolidate_hour consolidate_max_turns_group
consolidate_max_turns_private study_min_turns_private study_min_turns_group
impression_per_person impression_per_person_master private_reply_prob group_reply_prob
group_cooldown_s batch_window_group_ms batch_window_private_ms private_reply_debounce_s proactive_quiet_min
task_max_open task_resume_min_idle_min task_max_resumes task_aging_days chat_max_rounds
task_tool_rounds proactive_tasks_enabled proactive_tasks_per_round proactive_task_steps
quiet_start_hour quiet_end_hour worker_tick_s worker_enabled mute_replies owner_fetch_max_mb
owner_push_max_mb qq_enabled qq_http_port qq_ws_port send_min_gap_ms send_rate_private
send_rate_group llm_timeout_s llm_max_tokens llm_temperature log_keep_days'''.split())
_SECRETS = frozenset({'webapi_token', 'embedding_key', 'qq_token', 'llm_api_key', 'llbot_token'})
# 唯一放行的列表项：确切 int 0..23、不重复、可为空。离线校验不 import 应用代码。
_SAFE_HOURS = frozenset({'consolidate_hours'})


def _hours_ok(value):
    return (type(value) is list
            and all(type(hour) is int and 0 <= hour <= 23 for hour in value)
            and len(set(value)) == len(value))
_URLS = frozenset({'llm_base_url', 'embedding_base_url', 'llbot_http', 'anime_source'})
_FIXED = frozenset({'data/zhuniao.db', 'data/study.db', 'config/zhuniao.toml',
                    'config/persona.md', 'config/master_rules.md'})
_MEDIA = {'faces': ('local_file', 'data/faces'), 'gallery': ('file', 'data/gallery')}


def _name(name):
    if not isinstance(name, str) or len(name) > 240 or '\\' in name:
        raise ValueError('Unsafe archive path')
    parts = name.split('/')
    for part in parts:
        if (not part or part in {'.', '..'} or part[-1:] in {'.', ' '}
                or any(ord(c) < 32 or c in ':<>"|?*' for c in part)
                or re.fullmatch(r'(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', part)):
            raise ValueError('Unsafe archive path')
    return name


def _plain(path, *, directory=False):
    path = Path(os.path.abspath(path))
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('Links/reparse points are not supported')
    mode = path.stat().st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        raise ValueError('Expected a regular file/directory')
    return path


def _clock(limits):
    import math
    for field in ('max_files', 'max_file_bytes', 'max_total_bytes', 'max_archive_bytes', 'max_ratio'):
        if type(getattr(limits, field)) is not int or getattr(limits, field) < 1:
            raise ValueError('Limits must be positive integers')
    if type(limits.seconds) not in (float, int) or not math.isfinite(limits.seconds) or limits.seconds <= 0:
        raise ValueError('Invalid deadline')
    end = time.monotonic() + limits.seconds

    def check():
        if time.monotonic() >= end:
            raise TimeoutError('Bundle deadline exceeded')
    return check


def _hash(path, limits, check):
    digest, size = hashlib.sha256(), 0
    with path.open('rb') as f:
        while chunk := f.read(1024 * 1024):
            check()
            size += len(chunk)
            if size > limits.max_file_bytes:
                raise ValueError('File size limit exceeded')
            digest.update(chunk)
    return {'size': size, 'sha256': digest.hexdigest()}


def _stable_copy(source, target, limits, check):
    source = _plain(source)
    before = source.stat()
    original = _hash(source, limits, check)
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open('rb') as src, target.open('xb') as dst:
        size = 0
        while chunk := src.read(1024 * 1024):
            check()
            size += len(chunk)
            if size > limits.max_file_bytes:
                raise ValueError('File size limit exceeded')
            dst.write(chunk)
    after = source.stat()
    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or original != _hash(target, limits, check)
            or original != _hash(source, limits, check)):
        raise ValueError('Source changed during copy')


def _database_info(path, check=lambda: None):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.set_progress_handler(lambda: (check(), 0)[1], 1000)
        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Invalid SQLite database')
        return {'user_version': conn.execute('PRAGMA user_version').fetchone()[0],
                'tables': [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]}


def _snapshot(source, target, limits, check):
    source = _plain(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
        page_count = src.execute('PRAGMA page_count').fetchone()[0]
        page_size = src.execute('PRAGMA page_size').fetchone()[0]
        if page_count * page_size > limits.max_file_bytes:
            raise ValueError('Database size limit exceeded')
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst, pages=256, progress=lambda *_: check(), sleep=0.05)
            dst.execute('PRAGMA journal_mode=DELETE')  # Snapshot only: standalone DB, never source checkpoint.
    check()
    return _database_info(target, check)


def _config(source, target, include_secrets):
    from urllib.parse import urlsplit
    raw = tomllib.loads(source.read_text(encoding='utf-8'))
    values = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            values.update({key + '_' + k: v for k, v in value.items()})
        else:
            values[key] = value
    kept = {}
    for key, value in values.items():
        if key in _SAFE_STRINGS and type(value) is str:
            kept[key] = value
        elif key in _SAFE_NUMBERS and type(value) in (bool, int, float):
            import math
            if type(value) is float and not math.isfinite(value):
                raise ValueError('Nonfinite configuration number')
            kept[key] = value
        elif key in _SAFE_HOURS:
            if not _hours_ok(value):
                raise ValueError('Invalid consolidate_hours')
            kept[key] = value
        elif key in _SECRETS and include_secrets and type(value) is str:
            kept[key] = value
        elif key in _URLS and type(value) is str:
            url = urlsplit(value)
            if include_secrets or not (url.username or url.password or url.query or url.fragment):
                kept[key] = value
    # JSON string escaping is a TOML basic string subset for the values supported here.
    lines = [f'{key} = {json.dumps(value, ensure_ascii=False)}' for key, value in sorted(kept.items())]
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return sorted(set(values) - set(kept))


def export_bundle(output: Path, *, database: Path, faces_dir: Path, gallery_dir: Path,
                  config_file: Path, persona_file: Path, rules_file: Path,
                  offline_confirmed: bool, include_secrets: bool = False,
                  study_database: Path | None = None, external_media: list[Path] | None = None,
                  filebox_dir: Path | None = None, persistent_learning: bool = False,
                  limits: Limits = Limits()) -> dict:
    """Export a trusted quiesced set. Never scans root/data or reads environment secrets.

    Includes referenced faces/gallery, not arbitrary workspaces/plugins/mirror files.
    Explicit external_media permits EXACT files, not unrestricted ancestor directories.
    """
    if offline_confirmed is not True or type(include_secrets) is not bool:
        raise ValueError('Explicit offline confirmation and boolean secret choice required')
    if type(persistent_learning) is not bool or (persistent_learning and study_database is None):
        raise ValueError('Declared persistent learning requires its quiesced study store')
    check = _clock(limits)
    output = Path(os.path.abspath(output))
    _plain(output.parent, directory=True)
    if output.exists():
        raise FileExistsError(output)
    roots = {'faces': _plain(faces_dir, directory=True), 'gallery': _plain(gallery_dir, directory=True)}
    approved = {_plain(p) for p in external_media or []}
    # ponytail: trusted offline directories, not hostile concurrent directory swaps.
    with tempfile.TemporaryDirectory(prefix='.zb-export-', dir=output.parent) as temp:
        stage = Path(temp)
        deadline_check = check

        def check():
            deadline_check()
            # ponytail: bounded inventory scan per chunk; replace with byte counters
            # if large bundles make this measurable. Includes transient copies/ZIP.
            files = [p for p in stage.rglob('*') if p.is_file()]
            if len(files) > limits.max_files + 4 or sum(p.stat().st_size for p in files) > limits.max_total_bytes * 2 + limits.max_file_bytes:
                raise ValueError('Staging space limit exceeded')

        db = stage / 'data/zhuniao.db'
        databases = {'data/zhuniao.db': _snapshot(database, db, limits, check)}
        if study_database is not None:
            if _plain(study_database).samefile(_plain(database)):
                raise ValueError('Study store and business database must differ')
            databases['data/study.db'] = _snapshot(study_database, stage / 'data/study.db', limits, check)
        if filebox_dir is not None:
            box = _plain(filebox_dir, directory=True)
            count = 0
            for source in box.rglob('*'):
                _plain(source, directory=source.is_dir())
                if source.is_file():
                    count += 1
                    if count > limits.max_files:
                        raise ValueError('Filebox entry limit exceeded')
                    name = _name('data/filebox/' + source.relative_to(box).as_posix())
                    _stable_copy(source, stage / name, limits, check)
        references = []
        with closing(sqlite3.connect(db)) as conn:
            for table, (column, folder) in _MEDIA.items():
                if table not in databases['data/zhuniao.db']['tables']:
                    raise ValueError('Application database missing media table')
                for rid, name in conn.execute(f'SELECT id, {column} FROM {table}').fetchall():
                    check()
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError('Missing media reference')
                    p = Path(name)
                    if not p.is_absolute() and (p.name != name or name in {'.', '..'}):
                        raise ValueError('Relative media references must be basenames')
                    source = _plain(p if p.is_absolute() else roots[table] / p.name)
                    if not source.is_relative_to(roots[table]) and source not in approved:
                        raise ValueError('External media requires explicit file approval')
                    suffix = source.suffix.lower()
                    suffix = suffix if re.fullmatch(r'\.[a-z0-9]{1,16}', suffix) else ''
                    copied = stage / ('selected-media' + suffix)
                    _stable_copy(source, copied, limits, check)
                    # Reuse the existing content-addressed, non-overwriting media writer.
                    safe = store_media(copied, stage / folder)
                    copied.unlink()
                    arc = safe.relative_to(stage).as_posix()
                    references.append({'table': table, 'id': rid, 'column': column, 'entry': arc})
                    # Relative basename is understood by media_file on ANY restored root.
                    conn.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (safe.name, rid))
                    if len(references) > limits.max_files:
                        raise ValueError('Media reference limit exceeded')
            conn.commit()
        databases['data/zhuniao.db'] = _database_info(db, check)
        for source, name in ((config_file, 'config-input'), (persona_file, 'config/persona.md'),
                             (rules_file, 'config/master_rules.md')):
            _stable_copy(source, stage / name, limits, check)
        omitted = _config(stage / 'config-input', stage / 'config/zhuniao.toml', include_secrets)
        (stage / 'config-input').unlink()
        entries = {}
        total = 0
        for path in sorted(stage.rglob('*')):
            if path.is_file():
                entry = _hash(path, limits, check)
                entries[path.relative_to(stage).as_posix()] = entry
                total += entry['size']
        if len(entries) + 1 > limits.max_files or total > limits.max_total_bytes:
            raise ValueError('Bundle resource limit exceeded')
        manifest = {'format_version': 1, 'mode': 'offline-new-root', 'entries': entries,
                    'databases': databases, 'media': references, 'secrets_included': include_secrets,
                    'persistent_learning': persistent_learning,
                    'omitted_config': omitted, 'requires_reconfiguration': True,
                    'excluded': ['environment', 'plugins', 'workspaces', 'mirror', 'logs', 'cache'] + ([] if filebox_dir is not None else ['filebox']),
                    'activation': 'manual-only; no replay or service start'}
        (stage / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        archive = stage / 'output.zip'
        # Stored entries avoid self-produced high compression ratio bombs and preserve predictable limits.
        with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_STORED) as z:
            for name in ['manifest.json', *entries]:
                check()
                z.write(stage / name, name)
                if archive.stat().st_size > limits.max_archive_bytes:
                    raise ValueError('Archive size limit exceeded')
        inspect_bundle(archive, limits=limits)
        check()
        with archive.open('r+b') as stream:
            os.fsync(stream.fileno())
        os.link(archive, output)  # Atomic no-overwrite publication; no rename/replace fallback.
        return manifest


def _unpack(archive, stage, limits, check):
    archive = _plain(archive)
    if archive.stat().st_size > limits.max_archive_bytes:
        raise ValueError('Archive size limit exceeded')
    total, seen = 0, set()
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        if not infos or len(infos) > limits.max_files:
            raise ValueError('Archive entry limit exceeded')
        for info in infos:
            name = _name(info.filename)
            folded = name.casefold()
            mode = info.external_attr >> 16
            if (folded in seen or info.is_dir() or info.flag_bits & 1
                    or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                    or info.file_size > limits.max_file_bytes
                    or info.file_size > max(1, info.compress_size) * limits.max_ratio):
                raise ValueError('Invalid, duplicate or oversized ZIP entry')
            seen.add(folded)
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, target.open('xb') as dst:
                count = 0
                while chunk := src.read(1024 * 1024):
                    check()
                    count += len(chunk)
                    total += len(chunk)
                    if count > limits.max_file_bytes or total > limits.max_total_bytes:
                        raise ValueError('Decompression limit exceeded')
                    dst.write(chunk)
            if count != info.file_size:
                raise ValueError('ZIP size mismatch')
    manifest_path = stage / 'manifest.json'
    if not manifest_path.is_file() or manifest_path.stat().st_size > min(limits.max_file_bytes, 16 * 1024**2):
        raise ValueError('Missing or oversized manifest')

    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError('Duplicate manifest key')
            result[k] = v
        return result
    m = json.loads(manifest_path.read_text(encoding='utf-8'), object_pairs_hook=unique)
    required = {'format_version', 'mode', 'entries', 'databases', 'media', 'secrets_included',
                'omitted_config', 'requires_reconfiguration', 'excluded', 'activation', 'persistent_learning'}
    if (type(m) is not dict or set(m) != required or type(m['format_version']) is not int
            or m['format_version'] != 1 or m['mode'] != 'offline-new-root'
            or type(m['entries']) is not dict or type(m['databases']) is not dict
            or type(m['media']) is not list or len(m['media']) > limits.max_files
            or type(m['persistent_learning']) is not bool
            or (m['persistent_learning'] and 'data/study.db' not in m['entries'])
            or type(m['secrets_included']) is not bool or m['requires_reconfiguration'] is not True
            or not all(type(m[k]) is list and all(type(v) is str for v in m[k])
                       for k in ('omitted_config', 'excluded'))
            or m['activation'] != 'manual-only; no replay or service start'):
        raise ValueError('Unsupported manifest contract')
    if set(i.filename for i in infos) != {'manifest.json', *m['entries']}:
        raise ValueError('Manifest entries mismatch')
    if not (_FIXED - {'data/study.db'}) <= set(m['entries']):
        raise ValueError('Required bundle entries missing')
    for name, meta in m['entries'].items():
        _name(name)
        if (name not in _FIXED and not name.startswith('data/filebox/')
                and not re.fullmatch(r'data/(faces|gallery)/[0-9a-f]{64}(?:\.[a-z0-9]{1,16})?', name)):
            raise ValueError('Unsupported bundle entry')
        if (type(meta) is not dict or set(meta) != {'size', 'sha256'}
                or type(meta['size']) is not int or meta['size'] < 0
                or type(meta['sha256']) is not str or not re.fullmatch('[0-9a-f]{64}', meta['sha256'])
                or _hash(stage / name, limits, check) != meta):
            raise ValueError('Entry integrity mismatch')
    expected_dbs = {'data/zhuniao.db'} | ({'data/study.db'} if 'data/study.db' in m['entries'] else set())
    if set(m['databases']) != expected_dbs:
        raise ValueError('Database manifest mismatch')
    for name in expected_dbs:
        check()
        if _database_info(stage / name, check) != m['databases'][name]:
            raise ValueError('Database schema/version mismatch')
    if m['databases']['data/zhuniao.db']['user_version'] != 2:
        raise ValueError('Only application schema version 2 is supported')
    expected_refs = []
    with closing(sqlite3.connect((stage / 'data/zhuniao.db').as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.set_progress_handler(lambda: (check(), 0)[1], 1000)
        for table, (column, folder) in _MEDIA.items():
            row = conn.execute('SELECT type,sql FROM sqlite_schema WHERE name=?', (table,)).fetchone()
            if not row or row[0] != 'table' or row[1].lstrip().upper().startswith('CREATE VIRTUAL'):
                raise ValueError('Media must use ordinary tables')
            columns = {r[1]: r for r in conn.execute(f'PRAGMA table_xinfo({table})')}
            if not {'id', column} <= columns.keys() or columns[column][6] or columns['id'][6]:
                raise ValueError('Unsupported media column layout')
            for rid, name in conn.execute(f'SELECT id, {column} FROM {table} ORDER BY id'):
                if not isinstance(name, str) or not re.fullmatch(r'[0-9a-f]{64}(?:\.[a-z0-9]{1,16})?', name):
                    raise ValueError('Unmapped media reference')
                entry = folder + '/' + name
                if entry not in m['entries'] or m['entries'][entry]['sha256'] != name[:64]:
                    raise ValueError('Missing media object')
                expected_refs.append({'table': table, 'id': rid, 'column': column, 'entry': entry})
    if sorted(m['media'], key=lambda r: (r['table'], r['id'])) != sorted(expected_refs, key=lambda r: (r['table'], r['id'])):
        raise ValueError('Media manifest mismatch')
    # Ensure parsing is safe now, never activate/import configuration from an archive.
    values = tomllib.loads((stage / 'config/zhuniao.toml').read_text(encoding='utf-8'))
    allowed = _SAFE_STRINGS | _SAFE_NUMBERS | _SAFE_HOURS | _URLS | (_SECRETS if m['secrets_included'] else set())
    if set(values) - allowed:
        raise ValueError('Unsupported restored configuration')
    projection = stage / '.config-check'
    omitted = _config(stage / 'config/zhuniao.toml', projection, m['secrets_included'])
    projection.unlink()
    if omitted:
        raise ValueError('Invalid configuration value or undeclared credential URL')
    return m


def inspect_bundle(archive: Path, *, limits: Limits = Limits()) -> dict:
    """Fully stream/check bytes and references; no application import or source writes."""
    check = _clock(limits)
    with tempfile.TemporaryDirectory(prefix='zb-inspect-') as temp:
        return _unpack(archive, Path(temp), limits, check)


def restore_new_root(archive: Path, target: Path, *, limits: Limits = Limits()) -> dict:
    """Validate completely before publishing to a NEW directory. Never merge or start."""
    check = _clock(limits)
    target = Path(os.path.abspath(target))
    _plain(target.parent, directory=True)
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    if _plain(archive).is_relative_to(target):
        raise ValueError('Archive cannot be inside destination')
    with tempfile.TemporaryDirectory(prefix='.zb-restore-', dir=target.parent) as temp:
        stage = Path(temp) / 'root'
        stage.mkdir()
        manifest = _unpack(archive, stage, limits, check)
        check()
        # Exclusive mkdir reserves the output on all platforms; never rename over
        # somebody else's empty directory. A failure may leave a marked partial root.
        target.mkdir()
        marker = target / '.restore-incomplete'
        marker.write_text('Do not activate; incomplete restore.\n', encoding='utf-8')
        try:
            for child in stage.iterdir():
                check()
                os.rename(child, target / child.name)
            marker.unlink()
        except BaseException:
            # No recursive deletion of published data; retained marker makes failure explicit.
            raise
    return {'root': str(target), 'manifest': manifest, 'requires_reconfiguration': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''Example spec.json (all paths select OFFLINE copies, not the running instance):
{"database":"C:/offline/data/zhuniao.db","faces_dir":"C:/offline/data/faces",
 "gallery_dir":"C:/offline/data/gallery","config_file":"C:/offline/config/zhuniao.toml",
 "persona_file":"C:/offline/config/persona.md","rules_file":"C:/offline/config/master_rules.md",
 "offline_confirmed":true,"include_secrets":false,"filebox_dir":"C:/offline/data/filebox"}
Optional persistent_learning:true REQUIRES study_database: quiesced paired study store.
Declare active persistent learning explicitly: CLI cannot autodetect runtime options.
Optional external_media: exact approved files.
Default credentials omitted. ZIP is not encrypted. Reconfigure/manual activation required.
Use export --spec spec.json --output NEW.zip, inspect NEW.zip, restore NEW.zip NEW_ROOT.
Never restore onto existing history; this tool does not activate services or replay work.''')
    commands = parser.add_subparsers(dest='command', required=True)
    export = commands.add_parser('export', epilog=parser.epilog,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    export.add_argument('--spec', required=True, type=Path, help='Explicit offline input JSON; never defaults to live paths')
    export.add_argument('--output', required=True, type=Path)
    inspect = commands.add_parser('inspect')
    inspect.add_argument('archive', type=Path)
    restore = commands.add_parser('restore')
    restore.add_argument('archive', type=Path)
    restore.add_argument('target', type=Path)
    args = parser.parse_args()
    if args.command == 'export':
        spec = json.loads(args.spec.read_text(encoding='utf-8'))
        result = export_bundle(args.output, **spec)
    elif args.command == 'inspect':
        result = inspect_bundle(args.archive)
    else:
        result = restore_new_root(args.archive, args.target)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
