"""Fixed downloader argv; process ownership, cancellation and cleanup stay in host_commands."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid
import weakref

from . import host_commands as host
from .config import get_config
from .file_url import _linked
from .paths import get_paths

# Process-local metadata only: restart/host eviction means unknown, never resumed.
_JOBS: dict[str, tuple[weakref.ReferenceType, str, Path]] = {}
PROGRESS = 'ZBVD_PROGRESS:'
FINAL = 'ZBVD_FILE:'


def _fail(code: str, text: str) -> dict[str, Any]:
    return {"ok": False, "text": text, "payload": None, "error_code": code}


def _engine(url: str) -> str:
    if (not isinstance(url, str) or not url or len(url) > 16384
            or any(ord(c) < 32 or ord(c) == 127 for c in url)):
        raise ValueError('invalid_video_url')
    p = urlsplit(url)
    if p.scheme in ('http', 'https') and p.hostname and p.username is None and p.password is None:
        p.port  # Validate malformed ports without network access.
        return 'yt-dlp'
    if p.scheme == 'magnet' and not p.netloc and not p.path and not p.fragment:
        xt = parse_qs(p.query).get('xt', [])
        if any(re.fullmatch(r'urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})', value) for value in xt):
            return 'aria2c'
        if any(re.fullmatch(r'urn:btmh:1220[0-9a-fA-F]{64}', value) for value in xt):
            raise ValueError('unsupported_magnet_version')
    raise ValueError('invalid_video_url')


def _quote(value: str) -> str:
    if '\x00' in value:
        raise ValueError('invalid_argument')
    return "'" + value.replace("'", "''") + "'"


def _safe(path: Path, root: Path) -> Path:
    if any(_linked(p) for p in (path, *path.parents)):
        raise ValueError('download_path_linked')
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError('download_path_outside_workspace')
    return resolved


def _folder() -> Path:
    root = get_paths().workspace_dir
    _safe(root, root)
    base = root / 'video-download'
    _safe(base, root)
    base.mkdir(parents=True, exist_ok=True)
    _safe(base, root)
    folder = base / uuid.uuid4().hex
    folder.mkdir()  # Exclusive: never reuse/overwrite any earlier download.
    return _safe(folder, root)


def _executable(engine: str) -> str:
    local = get_paths().tools_dir / 'video-download' / (engine + '.exe')
    if local.is_file():
        return str(local.resolve())
    found = shutil.which(engine + '.exe') or shutil.which(engine)
    if not found:
        raise ValueError('video_download_dependency_missing')
    return found


def _command(engine: str, exe: str, url: str, folder: Path, playlist: bool,
             referer: str = '', user_agent: str = '') -> str:
    if engine == 'yt-dlp':
        args = ['--ignore-config', '--no-plugin-dirs', '--no-cache-dir', '--newline', '--no-simulate', '--progress',
                '--progress-template', 'download:' + PROGRESS +
                '{"downloaded_bytes":%(progress.downloaded_bytes)j,"total_bytes":%(progress.total_bytes)j,'
                '"total_bytes_estimate":%(progress.total_bytes_estimate)j,"speed":%(progress.speed)j,"eta":%(progress.eta)j}',
                '--print', 'after_move:' + FINAL + '%(filepath)j',
                '--print-to-file', 'after_move:%(filepath)j', str(folder / '.zbvd-final.jsonl'),
                '--yes-playlist' if playlist else '--no-playlist',
                '--no-overwrites', '--windows-filenames', '--paths', str(folder),
                '--output', '%(id)s.%(ext)s', '--format',
                'bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b',
                '--merge-output-format', 'mp4', '--remux-video', 'mp4']
        ffmpeg = str(get_config().get('video_ffmpeg_path') or '').strip()
        if ffmpeg:
            args += ['--ffmpeg-location', ffmpeg]
        if referer:
            args += ['--referer', referer]
        if user_agent:
            args += ['--user-agent', user_agent]
        args += ['--', url]
    else:
        args = ['--no-conf=true', '--dir=' + str(folder), '--seed-time=0', '--summary-interval=1',
                '--allow-overwrite=false', '--auto-file-renaming=false', '--follow-torrent=mem',
                '--dht-file-path=' + str(folder / '.dht.dat'),
                '--dht-file-path6=' + str(folder / '.dht6.dat'), url]
    return '& ' + _quote(exe) + ' @(' + ','.join(_quote(a) for a in args) + '); exit $LASTEXITCODE'


def start(url: str, timeout_s: int, playlist: bool, *, context, spec,
          referer: str = '', user_agent: str = '') -> dict[str, Any]:
    if type(timeout_s) is not int or timeout_s < 1 or type(playlist) is not bool:
        return _fail('bad_params', 'timeout_s 必须是正整数，playlist 必须是布尔值。')
    for value, limit in ((referer, 16384), (user_agent, 4096)):
        if (not isinstance(value, str) or len(value) > limit
                or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in value)):
            return _fail('bad_params', 'referer 和 user_agent 必须是长度合理且无控制字符的字符串。')
    if referer:
        try:
            p = urlsplit(referer)
            if (p.scheme not in ('http', 'https') or not p.hostname
                    or p.username is not None or p.password is not None
                    or any(c.isspace() for c in referer)):
                raise ValueError('invalid_referer')
            p.port
        except ValueError:
            return _fail('bad_params', 'referer 必须是无用户名密码且端口有效的 HTTP(S) URL。')
    try:
        engine = _engine(url)
        if engine == 'aria2c' and playlist:
            return _fail('bad_params', 'magnet 不接受 playlist。')
        if engine == 'aria2c' and (referer or user_agent):
            return _fail('bad_params', 'magnet 不接受请求头。')
        exe = _executable(engine)
        folder = _folder()
        command = _command(engine, exe, url, folder, playlist, referer, user_agent)
    except (OSError, ValueError, RuntimeError) as exc:
        if str(exc) == 'unsupported_magnet_version':
            return _fail('unsupported_magnet_version', '当前 aria2 不保证支持纯 btmh/BitTorrent v2；请提供含 btih 的磁力。未启动。')
        if str(exc) == 'video_download_dependency_missing':
            return _fail('video_download_dependency_missing', '缺少 yt-dlp 或 aria2c 依赖，未启动下载。')
        return _fail('video_download_setup_failed', 'URL、依赖或下载目录不可用；未启动下载。')

    def check() -> None:
        from .execution import BudgetExceeded, current
        from .tools import TOOLS
        if current() is not context or TOOLS.get(spec.name) is not spec or not context.permits(spec):
            raise PermissionError('video download permission revoked')
        try:
            context.budget.check()
        except BudgetExceeded as exc:
            raise PermissionError('video download budget exhausted') from exc
        try:
            _safe(folder, get_paths().workspace_dir)
        except (OSError, ValueError, RuntimeError) as exc:
            raise PermissionError('download directory changed') from exc

    actor, where = context.actor, context.where_key
    try:
        check()
    except PermissionError:
        return _fail('authorization_revoked', '启动前许可、预算或目录已失效，未执行。')
    proposed = host.propose(command, str(folder), actor=actor, where_key=where, timeout_s=timeout_s)
    if not proposed.get('ok'):
        return _fail(str(proposed.get('error_code') or 'download_start_failed'), '下载提案失败；未启动。')
    token = proposed['payload']['token']
    try:
        result = host.decide(token, True, actor=actor, where_key=where, _before_start=check)
    finally:
        host._drop_pending(token)
    payload = result.get('payload') or {}
    jid = payload.get('jid')
    if jid:
        with host._LOCK:
            for old in list(_JOBS):
                if old not in host._JOBS:
                    _JOBS.pop(old, None)
            job = host._JOBS.get(jid)
            if job is not None:
                _JOBS[jid] = (weakref.ref(job), engine, folder)
    if not result.get('ok'):
        return {**result, 'text': '下载未成功启动；勿自动重试，请先核实。',
                'payload': {**payload, 'folder': str(folder)}}
    return {'ok': True, 'text': f'下载已启动：jid={jid}\n目录：{folder}\n用 video_download_status 查询；撤销授权不会自动停止已启动作业。',
            'payload': {'jid': jid, 'status': 'running', 'engine': engine, 'folder': str(folder)}}


def _progress(output: str) -> dict[str, Any] | None:
    for line in reversed(output.splitlines()):
        if not line.startswith(PROGRESS):
            continue
        try:
            value = json.loads(line[len(PROGRESS):])
            keys = ('downloaded_bytes', 'total_bytes', 'total_bytes_estimate', 'speed', 'eta')
            if isinstance(value, dict):
                return {k: v for k in keys if type(v := value.get(k)) in (int, float)
                        and math.isfinite(v) and v >= 0}
        except (ValueError, TypeError):
            continue
    return None


def _final_paths(folder: Path) -> list[str]:
    files = set()
    manifest = _safe(folder / '.zbvd-final.jsonl', folder)
    if not manifest.is_file():
        return []
    # yt-dlp writes only JSON final paths; never parse redacted host text as a path.
    for line in manifest.read_text(encoding='utf-8').splitlines():
        try:
            value = json.loads(line)
            if not isinstance(value, str) or not Path(value).is_absolute():
                continue
            path = _safe(Path(value), folder)
            if path.is_file() and path.stat().st_size > 0 and not path.name.endswith(('.part', '.aria2', '.torrent')):
                files.add(str(path))
        except (OSError, ValueError, RuntimeError):
            continue
    return sorted(files)


def _files(folder: Path) -> tuple[list[str], bool]:
    root = get_paths().workspace_dir
    _safe(folder, root)
    files, partial = [], False
    for directory, dirs, names in os.walk(folder, followlinks=False):
        dirs[:] = [d for d in dirs if not _linked(Path(directory) / d)]
        for name in names:
            path = Path(directory) / name
            _safe(path, root)
            if name in ('.zbvd-final.jsonl', '.dht.dat', '.dht6.dat'):
                continue
            if name.endswith('.torrent'):
                continue  # Magnet metadata is not a result, nor an unfinished media fragment.
            if (name.endswith(('.part', '.aria2', '.ytdl', '.tmp', '.temp'))
                    or '.part-Frag' in name or Path(str(path) + '.aria2').exists()):
                partial = True
            elif path.is_file() and path.stat().st_size > 0:
                files.append(str(path.resolve()))
    return sorted(files), partial


def _metadata(jid: str):
    """Host owns the job. Bind the download to that exact instance, not a chat or a recycled id."""
    with host._LOCK:
        meta = _JOBS.get(jid)
        job = host._JOBS.get(jid)
        if job is not None and meta is not None and meta[0]() is job:
            return meta[1:]
    return None


def status(jid: str, *, actor: str, where_key: str) -> dict[str, Any]:
    result = host.status(jid, actor=actor, where_key=where_key)  # Identity before metadata/files.
    if not result.get('ok'):
        if result.get('error_code') == 'jid_unknown':
            return {**result, 'text': '下载状态 unknown：服务重启、作业淘汰或编号不存在；不代表仍在运行。',
                    'payload': {'jid': jid, 'status': 'unknown', 'job_state': 'unknown'}}
        return result
    meta = _metadata(jid)
    if meta is None:
        return _fail('video_download_unknown', '没有匹配的下载作业记录，状态 unknown。')
    engine, folder = meta
    view = dict(result['payload'])
    try:
        paths, partial = _files(folder)
        has_files = bool(paths)
        if engine == 'yt-dlp':
            finals = _final_paths(folder)
            paths = [path for path in paths if path in finals]
    except (OSError, ValueError, RuntimeError):
        return _fail('download_path_unavailable', '下载目录不可安全读取，不能确认完成。')
    state = view['status']
    if state == 'exitcode':
        state = ('completed' if view.get('exit_code') == 0 and view.get('cleaned') and paths and not partial
                 else 'failed' if view.get('cleaned') else 'cleanup_pending')
    if state != 'running':
        from .job_notices import phase
        view['job_state'] = phase(state)
    view['paths_complete'] = state == 'completed'
    view.update(status=state, engine=engine, folder=str(folder), paths=paths if state == 'completed' else [],
                partial=partial or has_files and state != 'completed')
    if state == 'completed' and len(paths) == 1:
        view['path'] = paths[0]
    if engine == 'yt-dlp':
        view['progress'] = _progress(view.get('output_tail', ''))
    text = f'下载 {jid}：{state}\n目录：{folder}\npartial={view["partial"]}'
    if state == 'completed':
        text += '\n最终文件：\n' + '\n'.join(paths) + '\n可用 open_video(path=...)；本地观看仍须 read_file 许可，非 MP4 磁力视频不保证可观看。'
    if view.get('output_tail'):
        text += '\n输出尾部（aria2 为原生文本，非精确结构进度）：\n' + view['output_tail'][-2400:]
    return {'ok': True, 'text': text, 'payload': view}


def cancel(jid: str, *, actor: str, where_key: str) -> dict[str, Any]:
    verified = host.status(jid, actor=actor, where_key=where_key)
    if not verified.get('ok'):
        return verified
    with host._LOCK:
        if _metadata(jid) is None:
            return _fail('video_download_unknown', '没有匹配的下载作业记录，未取消。')
        result = host.cancel(jid, actor=actor, where_key=where_key)
    if not result.get('ok'):
        return result
    current = status(jid, actor=actor, where_key=where_key)
    if current.get('ok'):
        current['payload']['cancel_requested'] = bool((result.get('payload') or {}).get('cancel_requested'))
        current['text'] += ('\n已请求取消，须再查终态；残片保留、不自动删除。'
                            if current['payload']['cancel_requested'] else '\n作业已结束，无需取消；未删除文件。')
    return current
