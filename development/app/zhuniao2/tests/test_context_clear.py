"""Clear only the live shared context. Temporary SQLite + actual main driver, fake model."""
import asyncio
import threading
from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zhuniao import brain, config, db, execution, memory, persona, work_context as wc
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate
from zhuniao.service.manual import ManualOwner, classify
from zhuniao.service.work_scene_api import router

ROOT = "/api/zb/work-scene/context"


def row(value):
    return {"role": "user", "content": value}


def test_clear_preserves_other_stores_and_removes_summary_and_tool_groups(zb_db):
    group = [dict(role="assistant", tool_calls=[dict(id="a")]),
             dict(role="tool", tool_call_id="a", content="result")]
    wc.save("fixture", "separate", [row("other")])
    memory.remember("long term fixture")
    wc.save_shared([row("previous"), *group], 0)
    archive = wc.compress(wc.SHARED_OWNER, wc.SHARED_SESSION, "summary", keep_last=2, expected_revision=1)
    event = dict(event_id="fixture", where_key="group:7", message_ids=[1], text="sent", status="confirmed")
    prior = wc.append_delivery(**event)
    assert wc.shared_overview()["message_count"] == 4
    with pytest.raises(wc.Conflict):
        wc.clear_shared(2)
    assert wc.load_shared() == prior
    result = wc.clear_shared(3)
    assert result == {"revision": 4, "message_count": 0}
    assert wc.load_shared() == dict(revision=4, messages=[], summary="", archives=archive["archives"])
    assert wc.load("fixture", "separate")["messages"] == [row("other")]
    assert wc.read_archive(wc.SHARED_OWNER, wc.SHARED_SESSION, archive["archive_id"])["messages"] == [row("previous")]
    assert db.scalar("SELECT content FROM memories") == "long term fixture"
    assert db.scalar("SELECT count(*) FROM shared_context_calls") == 0
    assert not wc.append_shared(prior["messages"], prior["messages"])["messages"]
    assert not wc.append_delivery(**event)["messages"]  # duplicate receipt must stay suppressed
    assert wc.append_shared(group, [])["messages"] == group


def test_large_context_clear_never_loads_the_transcript(zb_db, monkeypatch):
    from test_shared_capacity import near_full
    large = near_full()
    wc.append_shared([row("additional segment" * 100)], [])
    def forbidden(*a, **kw):
        pytest.fail("clear should not reconstruct the old context")
    with monkeypatch.context() as patch:
        patch.setattr(wc, "_materialize", forbidden)
        assert wc.shared_overview()["message_count"] == len(large) + 1
        assert wc.clear_shared(2)["revision"] == 3
    assert wc.load_shared()["messages"] == []


def test_clear_api_is_confirmed_versioned_and_does_not_echo_contents(zb_db, monkeypatch):
    assert classify("POST", ROOT + "/clear") == "business"
    app = FastAPI()
    app.include_router(router)
    gate = OutboundGate("service")
    owner = app.state.manual_owner = ManualOwner(gate=gate)
    runtime = MainRuntime()
    owner.turn_loop = NS(main_runtime=runtime)
    monkeypatch.setattr(persona, "master_uid", lambda: "fixture")
    wc.save_shared([row("do not echo")], 0)
    with TestClient(app) as client:
        async def start():
            runtime.start(gate)
        client.portal.call(start)
        try:
            assert "do not echo" in client.get(ROOT).text
            info = client.get(ROOT + "?overview=true").json()
            assert "messages" not in info and "do not echo" not in str(info)
            assert info["message_count"] == info["revision"] == 1
            def clear(**changes):
                return client.post(ROOT + "/clear", json={"confirm": True, "expected_revision": 1, **changes})
            assert client.post(ROOT + "/clear", json={"expected_revision": 1}).status_code == 400
            for bad in (dict(confirm=False), dict(confirm=1), dict(expected_revision=True),
                        dict(expected_revision=-1), dict(owner="other")):
                assert clear(**bad).status_code == 400
            assert clear(expected_revision=0).status_code == 409
            with monkeypatch.context() as scope:
                scope.setattr(persona, "master_uid", lambda: "")
                assert clear().status_code == 409
            assert wc.load_shared()["messages"] == [row("do not echo")]
            assert clear().json() == {"revision": 2, "message_count": 0}
            assert clear().status_code == 409
            assert not client.get(ROOT).json()["messages"]
            assert client.get(ROOT + "?overview=true").json()["message_count"] == 0
        finally:
            assert client.portal.call(runtime.stop, 5)["clean"]


def test_real_driver_resets_hot_material_and_queues_new_input_behind_clear(zb_db, monkeypatch):
    wires = []
    def model(messages, **kw):
        wires.append(str(messages))
        return {"choices": [{"message": {"content": "ok"}}]}
    deps = NS(config=config.get_config(), chat=model, dispatch=lambda *a, **kw: None,
              compose=lambda text, **kw: [dict(role="system", content="fixed"), row(text)])
    entered, release = threading.Event(), threading.Event()
    clear = wc.clear_shared
    def pause(revision):
        entered.set()
        assert release.wait(5)
        return clear(revision)
    monkeypatch.setattr(wc, "clear_shared", pause)

    async def run():
        runtime = MainRuntime()
        runtime.start(OutboundGate("service"))
        def submit(text):
            return runtime.submit_wait(text, context=execution.service_context("fixture", "local:test", names=[]),
                                       dependencies=deps)
        try:
            assert (await submit("old-input")).ok
            old = runtime._session._engine
            old.image_history["stale"] = {}
            assert "old-input" in str(old.convo) and brain.latest_metrics()
            rev = wc.load_shared()["revision"]
            clearing = asyncio.create_task(runtime.clear_context(rev))
            assert await asyncio.to_thread(entered.wait, 3)
            incoming = asyncio.create_task(submit("new-input"))
            await asyncio.sleep(0)
            assert len(wires) == 1
            release.set()
            assert (await clearing)["revision"] == rev + 1
            assert (await incoming).ok
            assert not old.image_history and runtime._session._engine is not old
            assert len(wires) == 2 and "old-input" not in wires[-1] and "new-input" in wires[-1]
            assert "fixed" in wires[-1] and "old-input" not in str(wc.load_shared())
            await runtime.clear_context(wc.load_shared()["revision"])
            assert not brain.latest_metrics() and not wc.load_shared()["messages"]
        finally:
            release.set()
            assert (await runtime.stop(5))["clean"]
    asyncio.run(run())


def test_clear_during_callback_is_refused_not_deferred(zb_db):
    from zhuniao.main_runtime import ContextBusy
    async def run():
        runtime = MainRuntime()
        runtime.start(OutboundGate("service"))
        checked = []
        async def complete(thought):
            before = wc.load_shared()
            with pytest.raises(ContextBusy):
                await runtime.clear_context(before["revision"])
            checked.append(before)
        deps = NS(config=config.get_config(), chat=lambda *a, **kw: {"choices": [{"message": {"content": "ok"}}]},
                  dispatch=None, compose=lambda text, **kw: [row(text)])
        try:
            out = await runtime.submit_wait("do not erase", dependencies=deps, on_complete=complete,
                                            context=execution.service_context("fixture", "local:test", names=[]))
            assert out.ok and checked == [wc.load_shared()] and "do not erase" in str(checked)
        finally:
            assert (await runtime.stop(5))["clean"]
    asyncio.run(run())


def test_failed_clear_retains_database_and_hot_context(zb_db, monkeypatch):
    original = wc.append_shared([row("retain")], [])
    def fail(*args):
        raise OSError("simulated storage failure")
    monkeypatch.setattr(wc, "_write_head", fail)
    async def run():
        runtime = MainRuntime()
        runtime.start(OutboundGate("service"))
        try:
            old = runtime._session._engine
            old.convo = [row("retain")]
            with pytest.raises(OSError):
                await runtime.clear_context(original["revision"])
            assert runtime._session._engine is old and old.convo == original["messages"]
            assert wc.load_shared() == original
            assert runtime.status()["accepting"]
        finally:
            assert (await runtime.stop(5))["clean"]
    asyncio.run(run())
