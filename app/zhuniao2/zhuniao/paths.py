"""竹鸟2.0 路径解析。

所有模块只从这里取路径，禁止各写各的相对路径。
根目录固定从本发行包位置推断，不继承其他安装。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


def _detect_root() -> Path:
    """Resolve only this distribution's source tree; never another installation."""
    here = Path(__file__).resolve()
    if len(here.parents) >= 4 and here.parents[2].name == "app":
        return here.parents[3]
    raise RuntimeError("Expected app/zhuniao2/zhuniao inside the distribution")


@dataclass(frozen=True)
class ZbPaths:
    """竹鸟2.0 用到的全部目录与文件路径。"""

    root: Path

    @property
    def app(self) -> Path:
        return self.root / "app"

    @property
    def pack(self) -> Path:
        """竹鸟自身代码包。"""

        return self.app / "zhuniao2"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def tools_dir(self) -> Path:
        return self.root / "tools"

    @property
    def scripts_dir(self) -> Path:
        return self.root / "scripts"

    @property
    def docs_dir(self) -> Path:
        return self.root / "docs"

    @property
    def patches_dir(self) -> Path:
        """对上游 core 的补丁（升级后按序重放）。"""

        return self.root / "patches"

    @property
    def ui_dir(self) -> Path:
        """老界面（原生 JS 的驾驶舱）。留着当备份，静态挂在 /ui 下。"""
        return self.root / "ui"

    @property
    def web_dir(self) -> Path:
        """软件界面：React 工程（app\\web），构建产物在 app\\web\\dist，由服务挂在 / 上。"""
        return self.app / "web"

    # ---- 数据文件 ----
    @property
    def db_file(self) -> Path:
        return self.data_dir / "zhuniao.db"

    @property
    def mirror_dir(self) -> Path:
        """JSONL 兼容层：老脚本/老工具仍能按行读。"""

        return self.data_dir / "mirror"

    @property
    def filebox_dir(self) -> Path:
        """文件箱：竹鸟下载/产出的文件。"""

        return self.data_dir / "filebox"

    @property
    def gallery_dir(self) -> Path:
        return self.data_dir / "gallery"

    @property
    def faces_dir(self) -> Path:
        return self.data_dir / "faces"

    @property
    def screenshots_dir(self) -> Path:
        return self.gallery_dir / "截图"

    @property
    def shots_dir(self) -> Path:
        return self.data_dir / "shots"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def workspace_dir(self) -> Path:
        """文件工具基址；每次按当前配置读，不建目录、不碰 ensure()。"""

        from .config import get_config

        return Path(get_config().get("workspace_dir"))

    @property
    def knowledge_dir(self) -> Path:
        return self.workspace_dir / "知识库"

    @property
    def memory_keywords_file(self) -> Path:
        return self.workspace_dir / "记忆库关键词.md"

    @property
    def inbox_dir(self) -> Path:
        """收件箱：外部丢进来、等竹鸟收走的素材/文件。"""

        return self.data_dir / "inbox"

    @property
    def faces_import_dir(self) -> Path:
        """表情包导入目录：往这里扔图，扫一遍就进池子。"""

        return self.inbox_dir / "faces"

    @property
    def gallery_import_dir(self) -> Path:
        return self.inbox_dir / "gallery"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def stand_dir(self) -> Path:
        """展台：界面里预览用的临时产物。"""

        return self.data_dir / "stand"

    @property
    def plugins_dir(self) -> Path:
        """插件安装处：一个文件夹一个插件（像 DSH），运行时扫描。"""

        return self.root / "plugins"

    @property
    def persona_file(self) -> Path:
        return self.config_dir / "persona.md"

    @property
    def self_words_file(self) -> Path:
        return self.config_dir / "self_words.md"

    @property
    def rules_file(self) -> Path:
        return self.config_dir / "master_rules.md"

    def ensure(self) -> "ZbPaths":
        """建齐所有运行期目录（幂等）。"""

        for p in (
            self.app,
            self.config_dir,
            self.data_dir,
            self.logs_dir,
            self.tools_dir,
            self.scripts_dir,
            self.docs_dir,
            self.patches_dir,
            self.mirror_dir,
            self.filebox_dir,
            self.gallery_dir,
            self.faces_dir,
            self.shots_dir,
            self.tmp_dir,
            self.cache_dir,
            self.inbox_dir,
            self.faces_import_dir,
            self.gallery_import_dir,
                self.exports_dir,
            self.stand_dir,
            self.plugins_dir,
        ):
            p.mkdir(parents=True, exist_ok=True)
        return self


PATHS = ZbPaths(root=_detect_root())


def get_paths() -> ZbPaths:
    """取全局路径对象（单例）。

    注意函数名不能叫 `paths`：那会覆盖包属性 `zhuniao.paths`，
    让 `import zhuniao.paths as m` 静默拿到函数。同名遮蔽是真实事故源，禁止。
    """

    return PATHS


def media_file(folder: Path | str, name: str) -> Path:
    """Resolve a stored basename beneath the selected media directory."""

    p = Path(str(name or "").strip()) if str(name or "").strip() else None
    if p is None:
        return Path(str(folder)) / "__没记文件名__"
    if p.is_absolute():
        return p
    return Path(str(folder)) / p.name
