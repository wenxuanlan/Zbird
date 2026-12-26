"""Assemble ONLY the v2.7.3 tag, locked upstream inputs and this Windows adapter."""
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
COMMIT = "5aa87fc231f49097804ef6c0492e99a061f80453"
PYTHON = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
ELECTRON = "10a89447ef64ac5cb9f782af48ffd83734a40ae91681259d1048ca3c9e6c5da4"
WEB = {
    "bamboo-study.svg": "0e3304e192089ce8da84b46dc63dd9b4381c904d4c310d723686d19d348a37c1",
    "index.html": "68ed0b48890d0ecf40e3410eab4a169053195145cee9b0fb037c2ac99c5d61b7",
    "zbird.svg": "348faf5ac324368903dfc819bab239d81b3bc67a1d56bd5473ab60b14e993153",
    "assets/index-DzPolfez.css": "f098626b0eb18244be374efdcb34f06d387144a003d031444ca5824567998596",
    "assets/index-Ckjtao__.js": "906b7e6afdb23c4fde3779bca2a4cc4f026d4619eab303571f1870aece0ad934",
}


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def checked(path, expected):
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == expected, path.name)
    return data


def assemble(cache, dist, build):
    build.mkdir(parents=True, exist_ok=False)
    payload = build / "payload"
    files = {}

    def put(name, data):
        path = PurePosixPath(name)
        require(not path.is_absolute() and ".." not in path.parts and name == path.as_posix()
                and not any(c in name for c in '\\:$"*?\n\r') and name.casefold() not in files, name)
        require(not set(path.parts) & {"__pycache__", "node_modules", ".env", "workspace", "logs",
                                      "zb-profile", "backups", ".git", ".venv", "config"}
                and path.suffix.lower() not in (".db", ".sqlite", ".bak", ".env", ".pfx", ".key"), name)
        dest = payload / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)
        files[name.casefold()] = (name, hashlib.sha256(data).hexdigest())

    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args])

    require(git("rev-parse", "v2.7.3^{commit}").decode().strip() == COMMIT, "unexpected tag")
    include = ["development/app/zhuniao2/zhuniao", "development/plugins", "LICENSE",
               "THIRD_PARTY_NOTICES.md", "docs/licenses/dsh-free-search.txt", "app/web/build/icon.ico"]
    with zipfile.ZipFile(io.BytesIO(git("archive", "--format=zip", "-0", COMMIT, *include))) as src:
        for item in src.infolist():
            if item.is_dir():
                continue
            name = item.filename.removeprefix("development/")
            if name.startswith("app/zhuniao2/"):
                require(name.endswith((".py", ".md")), name)
            elif name.startswith("plugins/"):
                require(PurePosixPath(name).name in ("plugin.json", "wire.py", "main.py"), name)
            else:
                require(name in include, name)
            if name == "app/web/build/icon.ico":
                name = "icon.ico"
            put(name, src.read(item))
    require(sum(n.endswith("/plugin.json") for n in files) == 8, "plugin manifests")
    for name, digest in WEB.items():
        put("app/web/dist/" + name, checked(dist / name, digest))

    with zipfile.ZipFile(io.BytesIO(checked(cache / "python.zip", PYTHON))) as py:
        for name in py.namelist():
            data = py.read(name)
            if name == "python313._pth":
                data = b"python313.zip\n.\npackages\n../app/zhuniao2\n"
            put("python/" + name, data)

    wheels = {hashlib.sha256(p.read_bytes()).hexdigest(): p for p in (cache / "wheels").glob("*.whl")}
    lines = (HERE / "requirements.txt").read_text("ascii").replace("\\\n", "").splitlines()
    require(len(lines) == 23, "unexpected dependency set")
    for line in lines:
        spec, digest = line.split("--hash=sha256:")
        archive = wheels[digest]
        require(archive.name.startswith(spec.strip().replace("-", "_").replace("==", "-") + "-"), spec)
        with zipfile.ZipFile(io.BytesIO(checked(archive, digest))) as whl:
            require(any(re.search(r"license|copying", f, re.I) for f in whl.namelist()), spec)
            for entry in whl.infolist():
                if not entry.is_dir():
                    require(".data/" not in entry.filename, entry.filename)
                    put("python/packages/" + entry.filename, whl.read(entry))
    with zipfile.ZipFile(io.BytesIO(checked(cache / "electron.zip", ELECTRON))) as el:
        for item in el.infolist():
            if item.is_dir() or item.filename == "resources/default_app.asar":
                continue
            name = {"electron.exe": "Zbird.exe", "LICENSE": "LICENSE.electron.txt"}.get(item.filename, item.filename)
            put("desktop/" + name, el.read(item))
    info = dict(name="zbird-desktop", productName="竹鸟", version="2.7.3", main="main.cjs")
    put("desktop/resources/app/package.json", json.dumps(info).encode())
    for name in ("main.cjs", "preload.cjs"):
        put("desktop/resources/app/" + name, (HERE / name).read_bytes())
    for name in ("launcher.py", "requirements.txt", "WINDOWS.md"):
        put(name, (HERE / name).read_bytes())

    entries = sorted(files.values())
    put("manifest.sha256", "".join(f"{sha}  {name}\n" for name, sha in entries).encode())
    paths = [Path(name) for name, _ in sorted(files.values())]
    dirs = {str(d) for p in paths for d in p.parents if d != Path(".")}
    uninstall = [f'Delete "$INSTDIR\\{p}"' for p in paths]
    uninstall += [f'RMDir "$INSTDIR\\{d}"' for d in sorted(dirs, key=len, reverse=True)]
    (build / "uninstall.nsh").write_text("\n".join(uninstall) + "\n", encoding="utf-8-sig")
    shutil.copyfile(HERE / "setup.nsi", build / "setup.nsi")
    print("Verified payload:", len(paths), "files")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: assemble.py CACHE WEB_DIST NEW_BUILD_DIRECTORY")
    assemble(*(Path(s).resolve() for s in sys.argv[1:]))
