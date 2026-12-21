"""作品目录和版本工具；运行页面与用户数据只在作品管理端打开。"""

from .. import db, execution, work_grants
from . import Param, TOOLS, register
from .observations import _page, _require


_GUIDE = {
    "用途": "把自己想做或受托制作的离线应用留在「生活 → 作品空间」，可以反复打开、跨对话改版。"
            "例如追番页：代码在工作区，作品保存每版快照，勾选进度用页面接口另存。"
            "草稿可只读预览。发布后从「打开作品」使用，发布只在本地生效。"
            "若要给别人文件，打包和发送另办。普通文稿可以只留在工作区。",
    "建项目": "用 create_project 在工作区子目录创建 UTF-8 离线项目。根文件 index.html 可内联样式和脚本，"
              "也可用相对路径 <link rel='stylesheet' href='./style.css'> 和 <script src='app.js'></script>。"
              "用经典脚本、附带的 JSON 和 data: 图片，不依赖网络、模块或服务器。",
    "create_project 示例": {
        "path": "counter",
        "files": {"index.html": """<button id="count"></button><output id="notice"></output>
<script>
const button = document.getElementById('count');
let state = window.zbird.read();
function show() { button.textContent = '次数：' + (state.data.n || 0); }
show();
button.disabled = window.zbird.readonly;
button.onclick = async () => {
  button.disabled = true;
  try {
    state = await window.zbird.save({...state.data,n:(state.data.n || 0)+1}, state.data_version);
    show();
    button.disabled = false;
  } catch { document.getElementById('notice').textContent = '未保存，请重开核对。'; }
};
</script>"""},
    },
    "页面接口": "window.zbird.read() 同步返回 {data,data_version} 的深拷贝。"
                "window.zbird.save(data,expected_data_version) 接受完整 JSON 对象和读到的数据版本，"
                "Promise 返回 {data,data_version}，冲突时拒绝，重开核对。window.zbird.readonly 是只读标志；"
                "预览和旧版本只读。window.zbird.files 是冻结的相对文件名到正文表，如 JSON.parse(window.zbird.files['show.json'])。",
    "存版本": "spaces save：新建用 expected_revision=0，record={op:'draft',project_path:'counter',title:'计数器'}，"
              "可填 description、schema（默认 v1）。之后 record 内都带 space_id，外层 expected_revision 填最新 revision。"
              "publish 传 version=draft_version 发布；rollback 传历史发布版 version 回退。"
              "用 read_file、edit_file 改原项目，更新时 record={op:'draft',space_id:原编号}，"
              "可另填 project_path、schema。改标题用 edit。相同内容可能复用已有版本，先核对 draft_version。"
              "保持 schema 兼容，换版和回退不改用户数据。edit 可改 title、description、pinned、hidden。",
    "长期更新": "需要时用 intentions 的 links 关联 {kind:'space',ref:space_id}，"
                "用 event 条件配合 observations 观察来源（read_method attention）。"
                "看到变化后自行决定是否改原项目、存新版并发布。无需自建定时器。隐藏只是收起作品，停更可暂停关联关注。",
}


def detail(space_id):
    from .. import spaces as store

    row = store.get(space_id)
    # 只取现在仍指向作品的意向；旧版关联和正文都不随作品展开。
    linked = db.rows("""
        SELECT id, revision, state, title FROM intention_links JOIN intentions USING(id, revision)
        WHERE kind='space' AND ref=? ORDER BY updated_ms DESC, id
    """, (row["space_id"],))
    return {**row, "intentions": linked}


def _receipt(row):
    return {key: row[key] for key in ("space_id", "revision", "draft_version", "published_version")}


@register(
    "spaces", "作品空间：保存、使用和改进本地离线交互应用。\n"
    "从工作区保存版本。草稿只读预览，发布后可反复打开、另存使用数据。"
    '本地发布不外发，关联意向也不会自动改版。用 {"action":"guide"} 看建项目和发布示例。',
    [
        Param("action", "string", "list 目录，read 详情与关联意向，save 修订，guide 方法。",
              required=True, enum=("list", "read", "save", "guide")),
        Param("space_id", "string", "read 用作品编号。"),
        Param("record", "object", "save 的 op：draft 读项目，publish 发布，rollback 回退，edit 改资料。"
              "新建填 project_path、title；再存草稿填 space_id，可另填 project_path、schema；发布或回退填 space_id、version。"),
        Param("expected_revision", "int", "save 新建填 0，修订填当前 revision。"),
        Param("offset", "int", "续读位置。"),
        Param("page_version", "string", "续读时填上页返回的内容版本。"),
    ],
    scope="文件", danger=True,
)
def spaces(action: str, space_id: str = "", record: dict | None = None,
           expected_revision: int | None = None, offset: int = 0, page_version: str = ""):
    from .. import spaces as store
    from . import workspace

    ctx = execution.current()
    if ctx is None:
        return {"ok": False, "text": "缺少执行来源。"}
    try:
        if type(offset) is not int or offset < 0:
            raise ValueError("offset 请填非负整数。")
        if action == "guide":
            return _page(action, _GUIDE, {}, offset, page_version)
        if action == "list":
            rows = store.listing()
            return _page(action, rows, {"total": len(rows)}, offset, page_version)
        if action == "read":
            row = detail(space_id)
            return _page(action, row, _receipt(row), offset, page_version)
        if action != "save" or space_id or not isinstance(record, dict) or type(expected_revision) is not int:
            raise ValueError("save 请提供 record 和 expected_revision，修订时把 space_id 放在 record 内。")
        if "initial_data" in record or "data" in record:
            raise ValueError("用户数据由打开的作品保存。")
        if record.get("op") == "draft":
            _require(ctx, "read_file", workspace.read_file)
        row = store.save(record, expected_revision=expected_revision, policy=ctx.file_policy,
                         source=f"model:{ctx.actor}@{ctx.where_key}")
        status = {
            "draft": ("草稿已保存，供只读预览，尚未发布。"
                      if row["draft_version"] is not None else "内容与已有版本相同，未生成新草稿。"),
            "publish": "本地发布版已确认，可在作品空间打开使用。未外发。",
            "rollback": "已核对本地发布版，使用数据保留。",
            "edit": "已保存作品资料。",
        }[record["op"]]
        return {"ok": True, "text": status + f"作品 {row['space_id']} revision={row['revision']}，"
                f"draft_version={row['draft_version']}，published_version={row['published_version']}。",
                "payload": _receipt(row)}
    except store.Conflict:
        return {"ok": False, "error_code": "revision_conflict", "text": "作品已变化，请 read 重读后再编辑。"}
    except store.Missing:
        return {"ok": False, "text": "没有这个作品或版本。"}
    except (ValueError, work_grants.PolicyDenied) as exc:
        return {"ok": False, "text": str(exc)}


SPEC = TOOLS["spaces"]
