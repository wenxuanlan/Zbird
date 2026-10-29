"""`python -m zhuniao`：一条命令起全部（界面服务 + 心跳线程）。"""

from __future__ import annotations

import argparse
import json
import os

import uvicorn

from . import logx
from .config import get_config
from .service.app import create_app


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study-persistent', type=json.loads, metavar='JSON', default=argparse.SUPPRESS,
                        help='Explicit existing-file study policy; see study_cli. No installation or replay.')
    args = parser.parse_args(argv)
    runtime = None
    if hasattr(args, 'study_persistent'):
        from .study_cli import create_runtime
        from .textutil import now_ms
        runtime = create_runtime(args.study_persistent, config_snapshot=get_config, now_ms=now_ms)
    log = logx.get_logger("zhuniao")
    cfg = get_config()
    port = int(os.environ.get("ZB_SERVICE_PORT") or cfg.get("service_port") or 7712)
    log.info(f"竹鸟起来了：http://127.0.0.1:{port}")
    uvicorn.run(create_app(study_runtime=runtime), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
