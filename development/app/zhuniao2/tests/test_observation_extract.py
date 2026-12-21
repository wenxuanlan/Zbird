"""离线合成样本和临时工作区，不访问外部来源。"""
import json
import os
import time

import pytest

from zhuniao import config, observation_program as p


pytestmark = pytest.mark.usefixtures("zb_db")
LINKS = {"op": "html_links", "prefix": "/entry/"}


def test_html_links_keep_first_href_order_and_ignore_label_changes():
    html = """
        <!-- <a href="/entry/comment"> -->
        <script>const link = '<a href="/entry/script">';</script>
        <link href="/entry/style"><a href><a><a href="">
        <a href="/Entry/wrong"><a href=" /entry/spaced">
        <a href="https://fixture.invalid/entry/absolute">
        <A class="note" HREF="/entry/b?x=1&amp;y=2#part">旧题</A>
        <a href=/entry/a>甲</a>
        <a href="/entry/b?x=1&amp;y=2#part">重复</a>
        <a href="/entry/丙%20丁" />
    """
    expected = ["/entry/b?x=1&y=2#part", "/entry/a", "/entry/丙%20丁"]
    assert p.evaluate({"steps": [LINKS]}, html) == expected
    assert p.evaluate({"steps": [LINKS]}, html.replace("旧题", "新题")) == expected
    assert p.evaluate({"steps": [LINKS, {"op": "get", "path": [1]}]}, html) == "/entry/a"


@pytest.mark.parametrize("steps,expected,actual,reason", [
    ([{"op": "html_links"}], "指令对象", "对象", "未知指令或参数"),
    ([{**LINKS, "other": "私有"}], "指令对象", "对象", "未知指令或参数"),
    ([{**LINKS, "prefix": ""}], "文本", "文本", "指令文本参数不能为空"),
    ([{**LINKS, "prefix": 7}], "文本", "数字", "指令文本参数不能为空"),
    ([{"op": "lines"}, LINKS], "文本", "列表", "输入类型不符"),
    ([LINKS], "非空结果", "列表", "结果为空"),
])
def test_html_links_diagnoses_bad_steps_types_and_no_match(steps, expected, actual, reason):
    with pytest.raises(p.StepError) as exc:
        p.evaluate({"steps": steps}, '<a href="/renamed/私有">内容</a>')
    assert exc.value.diagnostic == dict(step=len(steps), op="html_links", expected=expected,
                                        actual=actual, reason=reason)
    assert "html_links" in str(exc.value) and "私有" not in str(exc.value)


def test_html_links_count_distinct_matches_and_bound_output():
    program = {"steps": [{"op": "html_links", "prefix": "/"}]}
    html = "".join(f'<a href="/{i:x}">' for i in range(p.MAX_ITEMS))
    assert len(p.evaluate(program, html + '<a href="/0">')) == p.MAX_ITEMS
    with pytest.raises(p.StepError, match="条目过多"):
        p.evaluate(program, html + '<a href="/extra">')
    href = "/" + "x" * (p.MAX_OUTPUT - 5)  # 包含列表括号、双引号和前缀共 5 字节
    assert p.evaluate(program, f'<a href="{href}">') == [href]
    with pytest.raises(p.StepError, match="观察输出超过"):
        p.evaluate(program, f'<a href="{href}x">')


@pytest.fixture
def root(zb_db):
    folder = zb_db / "样本"
    folder.mkdir()
    config.patch_config({"workspace_dir": str(folder)}, persist=False)
    return folder


def test_max_age_is_optional_and_never_expires_a_script_or_synthetic_input(root):
    assert p.load_program("")[0] == {"steps": [{"op": "json"}]}
    path = root / "脚本.json"
    for age in (1, 2**63 - 1):
        program = {"max_age_ms": age, "steps": [LINKS]}
        path.write_text(json.dumps(program), encoding="utf-8")
        os.utime(path, (1_600_000_000, 1_600_000_000))
        saved, _ = p.load_program(path.name)
        assert saved == program
        assert p.evaluate(saved, '<a href="/entry/甲">') == ["/entry/甲"]
    with pytest.raises(p.InputError):
        p.evaluate({**program, "other": True}, "不放开其他字段")
    with pytest.raises(p.InputError):
        p.evaluate({"max_age_ms": 1}, "仍需 steps")


@pytest.mark.parametrize("bad", [None, True, False, 0, -1, 1.0, "1", 2**63])
def test_program_max_age_must_be_a_positive_int64(bad):
    with pytest.raises(p.InputError, match="max_age_ms"):
        p.evaluate({"max_age_ms": bad, "steps": [{"op": "trim"}]}, "样本")


def test_max_age_requires_a_local_source():
    url = "https://fixture.invalid/page"
    program = {"steps": [LINKS]}
    p.validate_freshness(url, program)
    program["max_age_ms"] = 1000
    p.validate_freshness("catalog.html", program)
    with pytest.raises(ValueError, match="max_age_ms.*工作区文件.*HTTPS"):
        p.validate_freshness(url, program)


def test_read_local_accepts_exact_age_and_clock_skew_boundaries(root, monkeypatch):
    path = root / "catalog"
    path.write_bytes(b"data")
    key = p.workspace_key()
    modified_ns = path.stat().st_mtime_ns
    for age_ms in (0, 1000, -60_000):
        now = modified_ns + age_ms * 1_000_000
        monkeypatch.setattr(time, "time_ns", lambda now=now: now)
        assert p.read_local(path.name, key, max_age_ms=1000) == "data"
    for age_ms in (1001, -60_001):
        now = modified_ns + age_ms * 1_000_000
        monkeypatch.setattr(time, "time_ns", lambda now=now: now)
        assert p.read_local(path.name, key) == "data"
        with pytest.raises(p.StaleSource) as exc:
            p.read_local(path.name, key, max_age_ms=1000)
        assert isinstance(exc.value, ValueError) and "catalog" not in str(exc.value)


def test_read_local_uses_mtime_of_open_handle_not_the_path(root, monkeypatch):
    path, old = root / "catalog", root / "old"
    path.write_bytes(b"new")
    old.write_bytes(b"old")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    # 模拟路径检查与实际打开之间文件被替换；路径的时间与读取句柄不一致。
    monkeypatch.setattr(p, "open", lambda path, mode: old.open(mode), raising=False)
    with pytest.raises(p.StaleSource):
        p.read_local(path.name, p.workspace_key(), max_age_ms=60_000)


def test_read_local_freshness_preserves_key_and_size_checks(root):
    path = root / "catalog"
    path.write_bytes(b"data")
    key = p.workspace_key()
    with pytest.raises(ValueError, match="工作区已变更"):
        p.read_local(path.name, "old", max_age_ms=60_000)
    with pytest.raises(ValueError, match="大小限制"):
        p.read_local(path.name, key, limit=3, max_age_ms=60_000)
    with pytest.raises(ValueError, match="max_age_ms"):
        p.read_local(path.name, key, max_age_ms=True)
