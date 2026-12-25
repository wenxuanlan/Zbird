"""Assemble ONLY the v2.6.0 tag, locked upstream inputs and this Windows adapter."""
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
COMMIT = "da0583acc628884820fb873b774947b544e18e87"
PYTHON = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
ELECTRON = "10a89447ef64ac5cb9f782af48ffd83734a40ae91681259d1048ca3c9e6c5da4"
WEB = {
    "bamboo-study.svg": "0e3304e192089ce8da84b46dc63dd9b4381c904d4c310d723686d19d348a37c1",
    "index.html": "8ad922840a097ac798bf728ec7f84517fdb755a7ea0ad5d5a1a3711e075d322c",
    "zbird.svg": "348faf5ac324368903dfc819bab239d81b3bc67a1d56bd5473ab60b14e993153",
    "assets/index-CEGkPZJG.css": "3c050505924ea09ca9f43f27e2c13de8f56a6fd151050dafc6b58f44ad8546b5",
    "assets/index-CgEvZmO0.js": "04a0035ee1e6fe6f45391b86d0d1cc7865decab65814b5328ab3b279ece4c383",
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

    require(git("rev-parse", "v2.6.0^{commit}").decode().strip() == COMMIT, "unexpected tag")
    include = ["development/app/zhuniao2/zhuniao", "development/plugins", "LICENSE",
               "THIRD_PARTY_NOTICES.md", "docs/licenses/dsh-free-search.txt", "app/web/build/icon.ico"]
    with zipfile.ZipFile(io.BytesIO(git("archive", "--format=zip", COMMIT, *include))) as src:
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
    info = dict(name="zbird-desktop", productName="竹鸟", version="2.6.0", main="main.cjs")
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
