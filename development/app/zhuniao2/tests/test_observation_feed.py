"""合成订阅源：只处理本次文本，临时工作区和临时库中验证技能及观察。"""
import json

import pytest

from zhuniao import config, execution, observation_program as p, observations, skills, tools
from test_observation_skills import run_jobs
from test_observations import evidence, register


FEED = {"op": "feed_ids"}
SCRIPT = {"steps": [FEED, {"op": "sort"}]}
ATOM = "http://www.w3.org/2005/Atom"


def rss(items):
    return f'<rss version="2.0"><channel>{items}</channel></rss>'


def ids(text):
    return p.evaluate({"steps": [FEED]}, text)


def test_rss_direct_items_prefer_guid_and_keep_first_order():
    text = rss("""
        <link>channel</link>
        <item><title>旧标题</title><link>ignore</link><guid isPermaLink="false"> B </guid></item>
        <item><guid> </guid><link> https://fixture.invalid/a?x=1&amp;y=2 </link></item>
        <item><guid><![CDATA[B]]></guid></item>
        <item><title>无标识</title><description><link>nested</link></description></item>
        <item><link>A</link></item>
        <other><item><guid>nested</guid></item></other>
    """)
    assert ids(text) == ["B", "https://fixture.invalid/a?x=1&y=2", "A"]
    assert p.evaluate(SCRIPT, text.replace("旧标题", "新标题")) == ["A", "B", "https://fixture.invalid/a?x=1&y=2"]


def test_atom_uses_entry_id_or_alternate_href_not_feed_metadata_or_extensions():
    text = f"""<a:feed xmlns:a="{ATOM}" xmlns:x="urn:other">
        <a:id>feed</a:id><a:link rel="next" href="https://fixture.invalid/more"/>
        <a:entry><a:link href="ignore"/><a:id> urn:文章:1 </a:id></a:entry>
        <a:entry><a:id/><a:link rel="self" href="self"/><a:link rel="alternate" href=" /2 "/></a:entry>
        <a:entry><x:id>other</x:id><a:link href="/3"/></a:entry>
        <a:entry><a:link href="/2"/></a:entry>
        <a:entry><a:link rel="enclosure" href="ignore"/></a:entry>
        <x:entry><a:id>other</a:id></x:entry>
    </a:feed>"""
    assert ids(text) == ["urn:文章:1", "/2", "/3"]
    assert ids(f'<feed xmlns="{ATOM}"><entry><id>甲</id></entry></feed>') == ["甲"]


@pytest.mark.parametrize("text", [
    rss(""), rss("<item><guid> </guid><link/></item>"),
    f'<feed xmlns="{ATOM}"><id>root</id><entry><link href=" "/></entry></feed>',
])
def test_empty_feed_or_all_missing_ids_is_not_a_success(text):
    with pytest.raises(p.StepError, match="feed_ids.*结果为空"):
        ids(text)


@pytest.mark.parametrize("text", [
    "", "合成秘密", "<rss>合成秘密", rss("<item><guid>合成秘密</guid></item>") + "<bad>",
    "<html><item><guid>合成秘密</guid></item></html>",
    '<rss version="0.91"><channel><item><guid>x</guid></item></channel></rss>',
    '<rss version="2.0"><item><guid>x</guid></item></rss>',
    '<feed xmlns="urn:other"><entry><id>x</id></entry></feed>',
    rss("<item><guid>x</guid></item>").encode("utf-16-le").decode("ascii"),
    '<!ENTITY name "合成秘密">' + rss("<item><guid>x</guid></item>"),
    rss("<item><guid>&unknown;</guid></item>"),
])
def test_malformed_or_unsupported_input_has_only_fixed_diagnostics(text):
    with pytest.raises(p.StepError) as err:
        ids(text)
    diagnostic = err.value.diagnostic
    assert diagnostic["op"] == "feed_ids" and diagnostic["actual"] == "文本"
    assert p.diagnostic_text(diagnostic) == str(err.value) != ""
    assert "合成秘密" not in str(err.value)


@pytest.mark.parametrize("declaration", [
    "<!DOCTYPE rss>",
    '<!DOCTYPE rss SYSTEM "https://fixture.invalid/合成秘密">',
    '<!DOCTYPE rss [<!ENTITY example "合成秘密">]>',
    '<!DOCTYPE rss [<!ENTITY example SYSTEM "file:///合成秘密">]>',
])
def test_rejects_dtd_even_when_unused(declaration):
    with pytest.raises(p.StepError, match="feed_ids.*DTD") as err:
        ids(declaration + rss("<item><guid>ok</guid></item>"))
    assert "合成秘密" not in str(err.value)


def test_entity_reference_is_rejected_and_links_are_data_only(monkeypatch):
    import httpx

    def forbidden(*args, **kwargs):
        pytest.fail("提取标识时不能再读文件或发请求")

    monkeypatch.setattr(p, "read_local", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "stream", forbidden)
    with pytest.raises(p.StepError, match="feed_ids.*DTD"):
        ids('<!DOCTYPE rss [<!ENTITY key "secret">]>' + rss("<item><guid>&key;</guid></item>"))
    text = rss('<item><link>https://fixture.invalid/item</link></item>'
               '<xi:include xmlns:xi="http://www.w3.org/2001/XInclude" href="more.xml"/>')
    assert ids(text) == ["https://fixture.invalid/item"]


def test_feed_is_a_parameterless_text_step():
    with pytest.raises(p.StepError, match="第 1 步 feed_ids.*未知指令或参数"):
        p.evaluate({"steps": [dict(FEED, url="https://fixture.invalid/")]}, "x")
    with pytest.raises(p.StepError, match="第 2 步 feed_ids.*输入类型不符"):
        p.evaluate({"steps": [{"op": "lines"}, FEED]}, "x")
    with pytest.raises(p.InputError, match="1 MiB"):
        ids(b"<rss/>")


def test_feed_bounds_count_source_entries_before_dedup_and_json_bytes():
    items = "".join(f"<item><guid>{i}</guid></item>" for i in range(p.MAX_ITEMS))
    assert len(ids(rss(items))) == p.MAX_ITEMS
    with pytest.raises(p.StepError, match="条目过多"):
        ids(rss(items + "<item><guid>0</guid></item>"))
    with pytest.raises(p.StepError, match="条目过多"):
        ids(f'<feed xmlns="{ATOM}"><entry><id>x</id></entry>{"<entry/>" * p.MAX_ITEMS}</feed>')
    value = "甲" * ((p.MAX_OUTPUT - 4) // 3)
    assert ids(rss(f"<item><guid>{value}</guid></item>")) == [value]
    with pytest.raises(p.StepError, match="观察输出超过"):
        ids(rss(f"<item><guid>{value}a</guid></item>"))
    with pytest.raises(p.InputError, match="1 MiB"):
        ids(rss("<title>" + "甲" * (p.MAX_INPUT // 3) + "</title>"))


def test_trial_and_pinned_skill_share_script_and_local_semantic_diff(zb_db):
    root = zb_db / "workspace"
    root.mkdir()
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    script, source = root / "feed.json", root / "feed.xml"
    script.write_text(json.dumps(SCRIPT), encoding="utf-8")
    a, b = "<item><guid>A</guid></item>", "<item><guid>B</guid></item>"
    sample = rss(b + a + b)
    ctx = execution.service_context("fixture", names={"observations", "read_file"})
    trial = tools.call_tool("observations", dict(action="test", script_path=script.name, text=sample), context=ctx)
    assert trial["ok"] and json.loads(trial["text"]) == ["A", "B"]
    assert not observations.listing()
    skill = skills.save(dict(title="订阅条目", purpose="按标识比较", script_path=script.name,
                             samples=[dict(text=sample, expected=["A", "B"])]),
                        expected_revision=0, source="fixture")
    assert skill["verification"] == "passed"
    script.write_text('{"steps":[{"op":"json"}]}', encoding="utf-8")
    source.write_text(sample, encoding="utf-8")
    rule = register(observations, source_ref=source.name, mode="semantic", initial=False,
                    skill_id=skill["skill_id"], skill_revision=1)
    oid = rule["observation_id"]
    run_jobs(100)
    source.write_text(rss(a + b), encoding="utf-8")
    run_jobs(200)
    assert not evidence()
    source.write_text(rss("<item><title>无标识</title></item>"), encoding="utf-8")
    run_jobs(300)
    assert observations.get(oid)["baseline"] == ["A", "B"]
    assert observations.get(oid)["last_error"] == "invalid_data"
    source.write_text(rss(b + "<item><link>C</link></item>"), encoding="utf-8")
    run_jobs(400)
    runs = observations.runs(oid)
    assert [r["status"] for r in runs] == ["changed", "failed", "unchanged", "baseline"]
    assert observations.get_run(runs[0]["run_id"])["diff"] == {"added": ["C"], "removed_count": 1}
