"""合成工作区、有限指令解释器、假 HTTP 传输与受管生命周期。"""
import asyncio
import json
from hashlib import sha256

import pytest

from zhuniao import config, db, execution


URL = "https://fixture.invalid/catalog"


@pytest.fixture
def root(zb_db):
    folder = zb_db / "样本"
    folder.mkdir()
    config.patch_config({"workspace_dir": str(folder)}, persist=False)
    return folder


def program(*steps):
    return {"steps": steps and list(steps) or []}


def test_script_round_trip_and_version(root):
    from zhuniao import observation_program as p
    script = program({"op": "json"}, {"op": "get", "path": ["pages", 0]},
                     {"op": "where", "key": "id", "equals": "chosen"}, {"op": "pluck", "key": "version"},
                     {"op": "sort"}, {"op": "unique"})
    raw = json.dumps(script).encode()
    (root / "版本.json").write_bytes(raw)
    saved, version = p.load_program("版本.json")
    assert saved == script and version == sha256(raw).hexdigest()
    (root / "版本.json").write_text("bad", encoding="utf-8")
    with pytest.raises(ValueError):
        p.load_program("版本.json")
    data = [{"id": "chosen", "version": v} for v in ("B", "A", "B")]
    data.append({"id": "other", "version": "never"})
    assert p.evaluate(saved, json.dumps({"pages": [data]})) == ["A", "B"]
    assert p.evaluate(p.load_program("")[0], '{"ok":false}') == {"ok": False}
    script = program({"op": "between", "start": "BEGIN", "end": "END"}, {"op": "trim"},
                     {"op": "lines"}, {"op": "contains", "text": "更新"})
    assert p.evaluate(script, "广告BEGIN  更新一\n跳过\n更新二  END广告") == ["更新一", "更新二"]


def test_malformed_steps_empty_oversized_and_invalid_content(root):
    from zhuniao.observation_program import evaluate
    for steps, text in [
        ([], "x"), ([{"op": "trim"}]*1000, "x"), ([{"op": "run_command"}], "x"),
        ([{"op": "trim", "other": True}], "x"), ([{"op": []}], "x"),
        ([{"op": "trim"}], "   "), ([{"op": "json"}], "[]"), ([{"op": "json"}], "NaN"),
        ([{"op": "get", "path": [True]}], "x"), ([{"op": "get", "path": [0]}], "abc"),
        ([{"op": "json"}, {"op": "get", "path": ["version"]}], '{"other":123}'),
        ([{"op": "where", "key": "id", "equals": 1}], "not-a-list"),
        ([{"op": "between", "start": "[", "end": "]"}], "changed layout"),
        ([{"op": "lines"}, {"op": "contains", "text": "missing"}], "old\nnew"),
        ([{"op": "trim"}], "x" * 3_000_000), ([{"op": "trim"}], "x" * 130_000),
    ]:
        with pytest.raises(ValueError):
            evaluate(program(*steps), text)


def test_scope_and_external_authorization(root):
    from zhuniao import observation_program as p
    assert config.DEFAULTS["observation_urls"] == []
    old = execution.service_context("fixture")
    key = p.workspace_key()
    p.validate_source("资料/本地.json")
    for name in (URL, URL + "/other", "../别的资料", "", str(root / "版本.json"), "http://fixture.invalid"):
        with pytest.raises(ValueError):
            p.validate_source(name)
    for value in ("https://user:pass@fixture.invalid/catalog", "http://fixture.invalid", 42, URL + "#x"):
        with pytest.raises(ValueError):
            config.patch_config({"observation_urls": [value]}, persist=False)
    config.patch_config({"observation_urls": [URL]}, persist=False)
    p.validate_source(URL)
    with pytest.raises(ValueError):
        p.validate_source(URL + "/other")
    config.patch_config({"workspace_dir": str(root.parent / "new")}, persist=False)
    assert p.workspace_key() != key
    with execution.bind(old), pytest.raises(ValueError):
        p.validate_source("资料/本地.json")


@pytest.fixture
def demo(root, monkeypatch):
    from zhuniao import observation_jobs as jobs, observation_program as p
    from zhuniao import observations as store
    config.patch_config({"intention_wake_enabled": True, "observation_urls": [URL]}, persist=False)
    script, version = p.load_program("")
    job = dict(observation_id="obs", rule_revision=1, run_id="first", source_ref=URL,
               program=script, script_version=version, workspace_key=p.workspace_key())
    claimed, settled, recovered = [], [], []
    def claim(now):
        claimed.append(now)
        return job
    def apply(oid, rev, run, sample):
        assert (oid, rev, run) == ("obs", 1, "first")
        settled.append(sample)
    monkeypatch.setattr(store, "claim_due", claim)
    monkeypatch.setattr(store, "apply_sample", apply)
    monkeypatch.setattr(store, "recover", recovered.append)
    monkeypatch.setattr(store, "is_current", lambda j: not j.get("obsolete"))
    return jobs, job, claimed, settled, recovered


@pytest.mark.parametrize("failure", ["", "oversize", "invalid", "redirect", "compressed", "timeout"])
def test_fake_stream_is_one_get_no_redirect_or_account(demo, monkeypatch, failure):
    from zhuniao.outbound_gate import OutboundGate
    jobs, job, claimed, settled, recovered = demo
    calls = []
    class Client:
        def __init__(self, **kw):
            assert kw["trust_env"] is False and kw.get("follow_redirects", False) is False
            assert not kw.get("auth") and not kw.get("cookies")
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def stream(self, method, url, **kw):
            assert "authorization" not in str(kw).lower() and "cookie" not in str(kw).lower()
            calls.append((method, url))
            self.status_code = 302 if failure == "redirect" else 200
            self.headers = {"content-encoding": "gzip"} if failure == "compressed" else {}
            return self
        async def aiter_raw(self):
            if failure == "timeout":
                await asyncio.sleep(10)
            if failure == "oversize":
                yield b" " * (2 * 1024 * 1024)
                pytest.fail("oversize: did not stop the stream")
            yield b'{"version":' if failure != "invalid" else b"invalid"
            yield b'"A"}'

    monkeypatch.setattr(jobs.httpx, "AsyncClient", Client)
    if failure == "timeout":
        monkeypatch.setattr(jobs, "TIMEOUT_S", 0.03)
    gate = OutboundGate("service")
    async def main():
        q = jobs.Jobs(now=lambda: 100)
        assert q.tick(100, gate=gate)
        assert not q.tick(100, gate=gate)
        await asyncio.wait_for(q.wait(), 2)
        assert not q.pending and gate.snapshot()["inflight"] == 0
    asyncio.run(main())
    assert recovered == claimed == [100]
    assert calls == [("GET", URL)] and len(settled) == 1
    assert settled[0]["ok"] is (not failure)
    if failure:
        assert settled[0]["error"] and "invalid" not in str(settled[0].get("value"))
    else:
        assert settled[0]["value"] == {"version": "A"}


@pytest.mark.parametrize("change", ["disabled", "closed", "unknown", "still", "paused", "quick_resume",
                                    "removed", "workspace", "tools", "gate"])
def test_lifecycle_stops_inflight_without_blocking_the_clock(demo, monkeypatch, change, root):
    from zhuniao import autonomy_state, tools
    from test_intention_wake import runtime
    jobs, job, claimed, settled, _ = demo
    started, canceled = asyncio.Event(), asyncio.Event()
    async def blocked(j):
        assert j == job
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            canceled.set()

    monkeypatch.setattr(jobs, "read_source", blocked)
    clock = [100]
    rt, host = runtime(clock)
    calls = []
    async def work():
        calls.append(True)
        return True
    monkeypatch.setattr(rt, "_work_tick", work)
    async def main():
        await asyncio.wait_for(rt._tick(), 1)
        await asyncio.wait_for(started.wait(), 1)
        assert rt.lifecycle_status()["threads"] == 1 and calls == [True]
        if change == "disabled":
            config.patch_config({"intention_wake_enabled": False}, persist=False)
        elif change == "closed":
            rt.close_admission()
        elif change == "quick_resume":
            rt.note_stop()
            rt._stop_signal = False
        elif change == "unknown":
            autonomy_state.update(phase="unknown")
        elif change == "still":
            autonomy_state.update(still=True)
        elif change == "paused":
            job["obsolete"] = True
        elif change == "removed":
            config.patch_config({"observation_urls": []}, persist=False)
        elif change == "workspace":
            config.patch_config({"workspace_dir": str(root.parent / "new")}, persist=False)
        elif change == "tools":
            monkeypatch.delitem(tools.TOOLS, "web_read")
        else:
            rt._gate.stop_accepting()
        await asyncio.wait_for(canceled.wait(), 1)
        assert (await asyncio.wait_for(rt.stop(), 1))["clean"]
    asyncio.run(main())
    assert claimed == [100] and not host.calls
    assert len(settled) == 1 and not settled[0]["ok"] and not settled[0].get("value")


@pytest.mark.parametrize("change", ["revoked", "disabled", "tool_source", "obsolete"])
def test_admission_rechecks_before_get_even_after_claim(demo, monkeypatch, change):
    from dataclasses import replace
    from zhuniao import tools
    from zhuniao.outbound_gate import OutboundGate
    jobs, job, _, settled, _ = demo
    gate = OutboundGate("service")
    calls = []
    def forbidden(*a, **kw):
        calls.append(True)
        raise RuntimeError("a denied job must not issue HTTP")
    monkeypatch.setattr(jobs.httpx, "AsyncClient", forbidden)
    async def main():
        q = jobs.Jobs()
        assert q.tick(100, gate=gate)
        if change == "revoked":
            config.patch_config({"observation_urls": []}, persist=False)
        elif change == "disabled":
            config.patch_config({"intention_wake_enabled": False}, persist=False)
        elif change == "tool_source":
            other = replace(tools.TOOLS["web_read"], source="plugin")
            monkeypatch.setitem(tools.TOOLS, "web_read", other)
        else:
            job["obsolete"] = True
        await asyncio.wait_for(q.wait(), 1)
    asyncio.run(main())
    assert not calls
    assert len(settled) == 1 and not settled[0]["ok"]
    assert not gate.snapshot()["inflight"]


def test_stop_does_not_disown_an_unfinished_worker(demo, monkeypatch):
    import threading
    from test_intention_wake import runtime
    from zhuniao import observation_program
    jobs, _, _, settled, _ = demo
    started, release = threading.Event(), threading.Event()
    rt, _ = runtime([100])
    async def read(job):
        assert execution.current().actor == "observation:first"
        return '{"ok":true}'
    def evaluate(*args):
        started.set()
        assert release.wait(3)
        return True
    monkeypatch.setattr(jobs, "read_source", read)
    monkeypatch.setattr(observation_program, "evaluate", evaluate)
    async def main():
        with execution.bind(execution.service_context("chat")):
            await rt._tick()
        try:
            assert await asyncio.to_thread(started.wait, 1)
            stopped = await rt.stop(deadline=0.3)
            assert not stopped["clean"] and stopped["remaining_threads"] == 1
            assert not settled
        finally:
            release.set()
        assert (await rt.stop())["clean"]
    asyncio.run(main())
    assert len(settled) == 1 and settled[0]["error"] == "cancelled"


def test_blocked_file_read_releases_configuration_and_keeps_one_handle(demo, root, monkeypatch):
    import threading
    from test_intention_wake import runtime
    from zhuniao import observation_program as p
    from zhuniao.tools import workspace
    _, job, _, settled, _ = demo
    job["source_ref"] = "slow.json"
    target = root / job["source_ref"]
    target.write_bytes(b'{"version":1}')
    started, release, timed_out = threading.Event(), threading.Event(), threading.Event()
    handles, sizes = [], []

    class Blocked:
        def __init__(self, path, mode):
            assert path == target and mode == "rb"
            self.file = open(path, mode)
            handles.append(self.file)
        def __enter__(self): return self
        def __exit__(self, *a): self.file.close()
        def read(self, limit):
            sizes.append(limit)
            started.set()
            if not release.wait(1.5):
                timed_out.set()
            return self.file.read(limit)

    for module in (p, workspace):
        monkeypatch.setattr(module, "open", Blocked, raising=False)
    rt, _ = runtime([100])
    async def main():
        await rt._tick()
        try:
            assert await asyncio.to_thread(started.wait, 1)
            await asyncio.sleep(0.15)  # 跨监护轮询周期，真实时钟还应能再次进入。
            await rt._tick()
            assert not timed_out.is_set() and not settled
        finally:
            release.set()
            await rt._observations.wait()
            assert (await rt.stop())["clean"]
    asyncio.run(main())
    assert len(handles) == 1 and handles[0].closed and sizes == [p.MAX_INPUT + 1]
    assert settled[0]["value"] == {"version": 1}


def test_standalone_local_read_rechecks_original_workspace_generation(root, monkeypatch):
    from zhuniao import observation_program as p
    from zhuniao.tools import workspace
    (root / "catalog").write_bytes(b"stale")
    class Switched:
        def __init__(self, path, mode): self.file = open(path, mode)
        def __enter__(self): return self
        def __exit__(self, *a): self.file.close()
        def read(self, limit):
            config.patch_config({"workspace_dir": str(root.parent / "other")}, persist=False)
            config.patch_config({"workspace_dir": str(root)}, persist=False)
            return self.file.read(limit)
    for module in (p, workspace):
        monkeypatch.setattr(module, "open", Switched, raising=False)
    with pytest.raises(ValueError):
        p.read_local("catalog", p.workspace_key())


@pytest.mark.parametrize("change", ["switch", "urls", "unrelated", "before_start"])
def test_reenabled_after_revoke_never_revives_a_claimed_job(demo, monkeypatch, change):
    from zhuniao import work_grants
    from zhuniao.outbound_gate import OutboundGate
    jobs, _, _, settled, _ = demo
    started, release = asyncio.Event(), asyncio.Event()
    grant = work_grants.snapshot()
    async def blocked(job):
        started.set()
        await release.wait()
        return '{"version":"late"}'
    monkeypatch.setattr(jobs, "read_source", blocked)
    async def main():
        q = jobs.Jobs()
        assert q.tick(100, gate=OutboundGate("service"))
        if change != "before_start":
            await asyncio.wait_for(started.wait(), 1)
        if change == "urls":
            config.patch_config({"observation_urls": []}, persist=False)
            config.patch_config({"observation_urls": [URL]}, persist=False)
        elif change == "unrelated":
            config.patch_config({"free_activity_enabled": True}, persist=False)
        else:
            config.patch_config({"intention_wake_enabled": False}, persist=False)
            config.patch_config({"intention_wake_enabled": True}, persist=False)
        release.set()
        await asyncio.wait_for(q.wait(), 1)
    asyncio.run(main())
    assert work_grants.snapshot() is grant
    assert len(settled) == 1
    if change == "unrelated":
        assert settled[0]["value"] == {"version": "late"}
    else:
        assert settled[0]["error"] == "cancelled" and not settled[0]["value"]
    assert started.is_set() is (change != "before_start")


def test_config_reset_invalidates_observation_generation(root):
    before = config.observation_revision()
    original = config.get_config()
    config.set_config(None)
    config.set_config(original)
    assert config.observation_revision() > before


def test_not_enabled_no_admission_and_recover_once(demo):
    from zhuniao import autonomy_state
    jobs, _, claimed, _, recovered = demo
    config.patch_config({"intention_wake_enabled": False}, persist=False)
    async def main():
        q = jobs.Jobs(now=lambda: 10)
        assert not q.tick(10)
        config.patch_config({"intention_wake_enabled": True}, persist=False)
        autonomy_state.update(still=True)
        assert not q.tick(20)
        autonomy_state.update(still=False, phase="unknown")
        assert not q.tick(30)
        q.close()
        autonomy_state.update(phase="ready")
        assert not q.tick(40)
    asyncio.run(main())
    assert recovered == [10] and not claimed


def test_real_clock_local_stable_values_never_call_a_model(root, monkeypatch):
    from zhuniao import observations, embedding, llm
    from test_observations import register
    from test_intention_wake import runtime
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    def forbidden(*a, **kw):
        pytest.fail("model was not needed")
    monkeypatch.setattr(llm, "chat", forbidden)
    monkeypatch.setattr(embedding, "embed", forbidden)
    (root / "catalog.json").write_text('{"version":"A","time":1}', encoding="utf-8")
    (root / "steps.json").write_text('{"steps":[{"op":"json"},{"op":"get","path":["version"]}]}',
                                    encoding="utf-8")
    rule = register(observations, script_path="steps.json")
    (root / "steps.json").write_text("unregistered change", encoding="utf-8")
    now = [100]
    rt, host = runtime(now)
    async def main():
        for i in range(25):
            now[0] = 100 + i * 100
            (root / "catalog.json").write_text(json.dumps({"time": i, "version": "A"}), encoding="utf-8")
            await rt._tick()
            await asyncio.wait_for(rt._observations.wait(), 2)
        assert (await rt.stop())["clean"]
    asyncio.run(main())
    runs = observations.runs(rule["observation_id"], limit=30)
    assert len(runs) == 25 and sum(x["status"] == "unchanged" for x in runs) == 24
    assert not host.calls and db.scalar("SELECT count(*) FROM intention_events") == 0
