"""Private child of Zbird Desktop. No global service or external process discovery for shutdown."""
import asyncio
import os
from pathlib import Path
import secrets
import socket
import sys
import threading


def main():
    root = Path.cwd().resolve()
    install = Path(__file__).resolve().parent
    key = sys.stdin.buffer.readline(66).strip().decode("ascii")
    if len(key) != 64 or not key.isalnum() or root == install:
        raise SystemExit("Use the Zbird desktop application.")
    os.environ["ZB_ROOT"] = str(root)
    import zhuniao
    from zhuniao import config, paths

    class InstalledPaths(paths.ZbPaths):
        @property
        def app(self):
            return install / "app"

        @property
        def plugins_dir(self):
            return install / "plugins"

    zhuniao.PATHS = paths.PATHS = InstalledPaths(root)
    paths.get_paths().ensure()
    (root / "workspace").mkdir(exist_ok=True)
    # In-memory only, never inherited by subprocesses, saved in TOML or sent as a URL.
    config.set_config(config.load_config(env={"ZB_WEBAPI_TOKEN": key}))
    import uvicorn
    from fastapi.responses import JSONResponse
    from zhuniao.service import power, zb
    from zhuniao.service.app import create_app

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        host = f"127.0.0.1:{port}"
        power.PORTS["service"] = (port,)
        power.DESC["service"] = f"竹鸟桌面内置服务（{port}），退出软件时停止"
        power.PATTERNS["service"] = ""
        zb.PORTS_WATCH = (port, *zb.PORTS_WATCH[1:])
        app = create_app()

        @app.middleware("http")
        async def desktop_only(request, call_next):
            headers = request.headers
            if (headers.get("host") != host or headers.get("origin") not in (None, "http://" + host)
                    or not secrets.compare_digest(headers.get("x-zb-token", "").encode(), key.encode())):
                return JSONResponse({"detail": "仅允许本次桌面会话访问"}, 403)
            route = request.url.path.rstrip("/").lower()
            # Desktop settings use /api/zb/settings; the legacy endpoint returns raw configuration.
            if route == "/api/config":
                return JSONResponse({"detail": "请使用桌面设置页"}, 403)
            if route == "/api/zb/power" and request.method == "POST":
                body = await request.json()
                if body.get("部件") in (None, "", "all", "service", "gateway"):
                    return JSONResponse({"detail": "请通过桌面或托盘退出竹鸟；独立 QQ 网关需另行管理。"}, 409)
            return await call_next(request)

        class DesktopServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started and not self.should_exit:
                    print(f"ZB_READY {port}", flush=True)

        server = DesktopServer(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                              access_log=False, proxy_headers=False, ws="none"))

        def wait_for_exit():
            # stdin EOF also covers a desktop crash. Stop this instance only.
            try:
                sys.stdin.buffer.readline(16)
            finally:
                server.should_exit = True

        threading.Thread(target=wait_for_exit, daemon=True).start()
        asyncio.run(server.serve(sockets=[sock]))
        if not server.started:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
