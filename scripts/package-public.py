"""Package only reviewed public runtime inputs. Stdlib; never starts the application."""
from pathlib import Path
import hashlib
import json
import os
import stat
import struct
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = '2.1.0'
BLOCKED = {'data', 'config', 'logs', 'cache', 'tmp', 'review', 'review-privacy',
           '__pycache__', 'node_modules', '.venv', 'workspace', 'backups',
           'zb-profile', 'browser-profile', 'browser-profiles', 'user-data', 'user data'}
SUFFIXES = {'.pyc', '.pyo', '.map', '.bak', '.backup', '.pfx', '.p12', '.pem', '.key',
            '.cer', '.crt', '.der', '.db', '.sqlite', '.sqlite3', '.wal', '.shm'}
PLUGINS = ('gemini-compat', 'org.zhuniao.context-detail', 'org.zhuniao.daily',
           'org.zhuniao.image-generation', 'org.zhuniao.initial-setup',
           'org.zhuniao.reply-polish', 'org.zhuniao.subagent', 'org.zhuniao.voice')
SCRIPTS = ('启动竹鸟-后台.cmd', 'runtime-python.ps1', 'service-instance.py',
           'service-process-identity.py', 'start-gateway.ps1', 'zhuniao-start.ps1',
           'zhuniao-stop.ps1')


def regular(path):
    """Reject links/reparse points in every ancestor before following a directory."""
    path.relative_to(ROOT)
    for part in (path, *path.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('link/reparse input: ' + path.relative_to(ROOT).as_posix())
        if part == ROOT:
            break
    return path


def safe_name(relative):
    return (not any(p.lower() in BLOCKED for p in relative.parts)
            and relative.suffix.lower() not in SUFFIXES
            and not relative.name.lower().startswith('.env')
            and '.sqlite' not in relative.name.lower()
            and '.db-' not in relative.name.lower()
            and not relative.name.lower().endswith(('-wal', '-shm', '.tsbuildinfo')))


def walk(directory):
    regular(directory)
    for entry in sorted(directory.iterdir()):
        regular(entry)
        if not safe_name(entry.relative_to(directory)):
            raise ValueError('forbidden runtime input: ' + entry.relative_to(ROOT).as_posix())
        if entry.is_dir():
            yield from walk(entry)
        elif entry.is_file():
            yield entry
        else:
            raise ValueError('nonregular input')


def verify_asar(path):
    regular(path)
    data = path.read_bytes()
    if len(data) < 16:
        raise ValueError('truncated ASAR')
    size_payload, header_size, header_payload, json_size = struct.unpack_from('<4I', data)
    if (size_payload != 4 or header_size != header_payload + 4
            or header_payload != (json_size + 4 + 3) // 4 * 4
            or header_size > 1024 * 1024 or 8 + header_size > len(data)):
        raise ValueError('invalid ASAR header bounds')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate ASAR key')
            result[key] = value
        return result
    header = json.loads(data[16:16 + json_size], object_pairs_hook=unique)
    expected = {'electron/main.cjs', 'electron/preload.cjs', 'electron/smoke.cjs', 'package.json', 'LICENSE'}
    found, ranges = set(), []
    base = 8 + header_size
    def visit(entries, prefix=''):
        for name, node in entries.items():
            if not name or name in ('.', '..') or '/' in name or '\\' in name or ':' in name:
                raise ValueError('unsafe ASAR entry')
            relative = prefix + name
            if 'link' in node or 'unpacked' in node:
                raise ValueError('linked/unpacked ASAR entry')
            if 'files' in node:
                if relative != 'electron' or set(node) != {'files'}:
                    raise ValueError('unexpected ASAR directory')
                visit(node['files'], relative + '/')
                continue
            if relative not in expected or relative in found:
                raise ValueError('unexpected ASAR file')
            offset, size = node.get('offset'), node.get('size')
            if not isinstance(offset, str) or not offset.isascii() or not offset.isdigit() or type(size) is not int or size < 0:
                raise ValueError('invalid ASAR file bounds')
            start, end = int(offset), int(offset) + size
            if end > len(data) - base:
                raise ValueError('ASAR file exceeds archive')
            source = regular(ROOT / 'app/web' / relative).read_bytes()
            packed = data[base + start:base + end]
            if relative == 'package.json':
                metadata = json.loads(source, object_pairs_hook=unique)
                # electron-builder 26.15.3 fileTransformer.js:59-98 cleans main metadata.
                # Only these removable keys exist in the reviewed source.
                for key in ('scripts', 'devDependencies', 'build'):
                    metadata.pop(key, None)
                metadata.update(dependencies=None, pnpm=None)
                if json.loads(packed, object_pairs_hook=unique) != metadata:
                    raise ValueError('ASAR package metadata differs from reviewed transformation')
            elif hashlib.sha256(packed).digest() != hashlib.sha256(source).digest():
                raise ValueError('ASAR differs from reviewed source: ' + relative)
            found.add(relative)
            ranges.append((start, end))
    if set(header) != {'files'}:
        raise ValueError('unexpected ASAR root metadata')
    visit(header['files'])
    cursor = 0
    for start, end in sorted(ranges):
        if start != cursor:
            raise ValueError('ASAR gap or overlap')
        cursor = end
    if found != expected or cursor != len(data) - base:
        raise ValueError('ASAR missing files or trailing payload')


def collect():
    files = {}
    def add(path, target):
        regular(path)
        if not path.is_file() or not safe_name(Path(target)) or target in files:
            raise ValueError('invalid or duplicate package entry: ' + target)
        files[target] = path
    for name in ('README.md', '初始化环境.ps1', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
                 'docs/licenses/dsh-free-search.txt', 'app/zhuniao2/LICENSE'):
        add(ROOT / name, name)
    project_license = files['LICENSE'].read_bytes()
    if (b'SPDX-License-Identifier: LicenseRef-MITNC-1.0' not in project_license
            or any(regular(ROOT / folder / 'LICENSE').read_bytes() != project_license
                   for folder in ('app/web', 'app/zhuniao2'))):
        raise ValueError('missing or inconsistent MITNC-1.0 license')
    backend = ROOT / 'app/zhuniao2'
    add(backend / 'pyproject.toml', 'app/zhuniao2/pyproject.toml')
    for path in walk(backend / 'zhuniao'):
        if path.suffix != '.py':
            raise ValueError('non-Python backend input: ' + path.relative_to(ROOT).as_posix())
        add(path, path.relative_to(ROOT).as_posix())
    for plugin in PLUGINS:
        for name in ('main.py', 'plugin.json') + (('wire.py',) if plugin == 'gemini-compat' else ()):
            path = ROOT / 'plugins' / plugin / name
            add(path, path.relative_to(ROOT).as_posix())
    for name in SCRIPTS:
        add(ROOT / 'scripts' / name, 'scripts/' + name)
    for source, target in ((ROOT / 'app/web/dist', 'app/web/dist'),
                           (ROOT / 'app/web/release/win-unpacked', 'desktop')):
        for path in walk(source):
            relative = path.relative_to(source)
            if target == 'app/web/dist':
                if relative.as_posix() not in {'index.html', 'bamboo-study.svg', 'zbird.svg'} and not (
                        relative.parent.as_posix() == 'assets' and relative.suffix in {'.js', '.css'}):
                    raise ValueError('unexpected frontend output: ' + relative.as_posix())
            elif 'default_app' in relative.as_posix().lower() or '.unpacked' in relative.as_posix().lower():
                raise ValueError('unreviewed desktop app content')
            add(path, target + '/' + relative.as_posix())
    required = ('app/web/dist/index.html', 'desktop/resources/app.asar',
                'desktop/LICENSE.electron.txt', 'desktop/LICENSES.chromium.html')
    if not all(name in files for name in required):
        raise ValueError('incomplete frontend/desktop or missing third-party licenses')
    if not any(Path(name).parent.as_posix() == 'desktop' and name.endswith('.exe') for name in files):
        raise ValueError('missing desktop executable')
    verify_asar(files['desktop/resources/app.asar'])
    return files


def main():
    # Pure guards: no test fixtures, applications or network calls.
    assert not safe_name(Path('data/private.txt'))
    assert not safe_name(Path('assets/private.sqlite3-wal'))
    assert not safe_name(Path('assets/private.map'))
    assert safe_name(Path('desktop/LICENSES.chromium.html'))
    if os.environ.get('GITHUB_REF') != 'refs/tags/v' + VERSION:
        raise ValueError('packaging requires exact release tag')
    package = json.loads((ROOT / 'app/web/package.json').read_text(encoding='utf-8'))
    backend = tomllib.loads((ROOT / 'app/zhuniao2/pyproject.toml').read_text(encoding='utf-8'))
    if package['version'] != VERSION or backend['project']['version'] != VERSION:
        raise ValueError('version mismatch')
    files = collect()
    output = ROOT / 'public-artifacts'
    if output.exists():
        raise ValueError('refusing to overwrite existing artifacts')
    output.mkdir()
    archive = output / f'Zbird-{VERSION}-windows-x64.zip'
    manifest = []
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as zipped:
        for name, path in sorted(files.items()):
            regular(path)
            data = path.read_bytes()
            manifest.append({'path': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
            zipped.writestr(name, data)
    with zipfile.ZipFile(archive) as zipped:
        if zipped.testzip() is not None or sorted(zipped.namelist()) != sorted(files):
            raise ValueError('ZIP integrity or manifest mismatch')
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    checksums = []
    for path in (archive, output / 'manifest.json'):
        with path.open('rb') as handle:
            digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        checksums.append(digest + '  ' + path.name)
    (output / 'SHA256SUMS').write_text('\n'.join(checksums) + '\n', encoding='utf-8')
    print('Packaged reviewed runtime files:', len(files))


if __name__ == '__main__':
    main()
