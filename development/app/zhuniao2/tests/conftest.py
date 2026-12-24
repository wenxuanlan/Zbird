"""竹鸟2.0 测试公共装置。

legacy fixture 临时重绑路径、配置、DB 三处全局单例并复原，必须串行。
独立回合测试使用 app_context_factory，不重绑全局。
每个测试用独立 ZB_ROOT，绝不碰真实数据。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# 让 tests 能 import zhuniao（包在 <root>/app/zhuniao2/zhuniao）
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import zhuniao.config as config_mod  # noqa: E402
import zhuniao.db as db_mod  # noqa: E402
import zhuniao.paths as paths_mod  # noqa: E402


@pytest.fixture()
def zb_root(tmp_path):
    """临时根目录：路径、配置、数据库三处显式绑定。"""

    from zhuniao.config import load_config
    from zhuniao.paths import ZbPaths

    fresh = ZbPaths(root=Path(tmp_path)).ensure()
    old_paths = paths_mod.PATHS
    old_cfg = config_mod._CONFIG
    old_db = db_mod._DB_OVERRIDE

    paths_mod.PATHS = fresh
    # An isolated ZB_ROOT alone does not override an absolute default workspace.
    config_mod.set_config(load_config(zb_paths=fresh).with_overrides(
        workspace_dir=str(tmp_path / "workspace"), dsh_workspace=str(tmp_path / "workspace")))
    db_mod.bind_db(fresh.db_file)

    try:
        yield tmp_path
    finally:
        paths_mod.PATHS = old_paths
        config_mod.set_config(old_cfg)
        db_mod.bind_db(old_db)


@pytest.fixture()
def zb_db(zb_root):
    """建好表的临时数据库。"""

    db_mod.init_schema()
    return zb_root
