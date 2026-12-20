"""意向的两种写入端共用临时库；不启动服务、QQ 和模型。"""

from contextlib import nullcontext
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient


URL = "/api/zb/intentions"


@pytest.fixture
def client(zb_db):
    from zhuniao import config
    from zhuniao.outbound_gate import OutboundGate
    from zhuniao.service.app import create_app
    from zhuniao.service.manual import ManualOwner

    config.set_config(config.get_config().with_overrides(webapi_token="fixture-token"))
    app = create_app()
    # 共用一个事件循环供 ManualOwner 准入，但完全跳过真实服务的启动和关停。
    app.router.lifespan_context = lambda _: nullcontext()
    app.state.manual_owner = ManualOwner(gate=OutboundGate("service"))
    with TestClient(app, headers={"x-zb-token": "fixture-token"}) as api:
        yield api


def call(action, **kwargs):
    from zhuniao import execution, tools

    context = execution.service_context("fixture", "private:8", names={"intentions"})
    return tools.call_tool("intentions", {"action": action, **kwargs}, context=context)


def test_api_auth_and_shutdown(client):
    request = {"expected_revision": 0, "record": {"body": "想画头像"}}
    bad = {"x-zb-token": "wrong"}
    assert client.get(URL, headers=bad).status_code == 401
    assert client.post(URL, headers=bad, json=request).status_code == 401
    assert client.get(URL + "/missing").status_code == 404
    assert client.post(URL, json={"expected_revision": 1, "record": {"id": "missing"}}).status_code == 404
    assert client.get(URL).json()["total"] == 0
    client.portal.call(client.app.state.manual_owner.begin_closing)
    assert client.post(URL, json=request).status_code == 503
    assert client.get(URL).json()["total"] == 0


def test_api_validation(client):
    assert client.get(URL, params={"state": "pending"}).status_code == 422
    for body in (
        {"record": {"body": "想画头像"}},
        {"expected_revision": False, "record": {"body": "想画头像"}},
        {"expected_revision": 0, "record": {"body": " "}},
        {"expected_revision": 0, "source": "fake", "record": {"body": "想画头像"}},
        {"expected_revision": 0, "record": {"body": "想画头像", "source": "fake"}},
    ):
        assert client.post(URL, json=body).status_code == 422
    assert client.get(URL).json()["total"] == 0


def test_api_and_tool_share_history_and_optimistic_updates(client):
    record = {"body": "下次见面问问她", "conditions": [{"kind": "person", "spec": {"uid": "101"}}]}
    made = client.post(URL, json={"expected_revision": 0, "record": record})
    assert made.status_code == 200, made.text
    first = made.json()
    assert first["revision"] == 1 and first["source"] == "management"
    key = first["id"]
    assert "下次见面问问她" in call("get", id=key)["text"]
    saved = call("save", expected_revision=1, record={"id": key, "body": "改天画头像", "state": "paused"},
                 actor="fake", source="fake", where_key="fake")
    assert saved["ok"] and "2" in saved["text"]
    latest = client.get(f"{URL}/{key}").json()
    assert latest["revision"] == 2 and latest["state"] == "paused"
    assert "fixture" in latest["source"] and "fake" not in latest["source"]
    assert "history" not in latest
    stale = {"expected_revision": 1, "record": {"id": key, "state": "closed"}}
    denied = client.post(URL, json=stale)
    assert denied.status_code == 409 and "重读" in denied.text
    assert denied.json()["current"] == latest
    conflict = call("save", **stale)
    assert not conflict["ok"] and "重读" in conflict["text"]
    assert "改天画头像" in conflict["text"] and conflict["payload"]["current"]["revision"] == 2
    assert client.get(URL, params={"state": "active"}).json()["total"] == 0
    detail = client.get(f"{URL}/{key}", params={"history": True}).json()
    assert detail["revision"] == 2 and any(v["body"] == record["body"] for v in detail["history"])
    assert "下次见面问问她" in call("get", id=key, history=True)["text"]


def test_model_list_summary_and_revision_bound_continuation(client):
    for suffix in ("甲", "乙"):
        result = call("save", record={"body": suffix * 4000 + "只有末尾有这句"}, expected_revision=0)
        assert result["ok"], result
    page = call("list", limit=1)
    cursor = page["payload"]["next_cursor"]
    assert cursor and cursor in page["text"] and "只有末尾" not in page["text"]
    second = client.get(URL, params={"cursor": cursor, "limit": 1}).json()
    assert len(second["items"]) == 1 and not second["next_cursor"]
    key = second["items"][0]["id"]
    assert key not in page["text"] and key in call("list", cursor=cursor)["text"]
    start = call("get", id=key)
    offset = start["payload"]["next_offset"]
    assert len(start["text"]) <= 3600 and f"offset={offset}" in start["text"]
    assert "只有末尾有这句" in call("get", id=key, offset=offset, expected_revision=1)["text"]
    assert call("save", record={"id": key, "state": "closed"}, expected_revision=1)["ok"]
    changed = call("get", id=key, offset=offset, expected_revision=1)
    assert not changed["ok"] and "重读" in changed["text"]


def test_model_invalid_input_cannot_write(client):
    from zhuniao import tools

    assert not tools.call_tool("intentions", {"action": "list"})["ok"]
    assert not call("save", record={"body": "测试"})["ok"]
    assert not call("save", expected_revision=0, record={"body": "测试", "source": "fake"})["ok"]
    assert not call("get", id="missing")["ok"]
    assert not call("list", state="wrong")["ok"]
    assert not call("invent")["ok"]
    assert client.get(URL).json()["total"] == 0


def test_history_reads_are_bounded_and_leave_no_body_in_audit(zb_db):
    from zhuniao import db

    saved = call("save", record={"body": "合成材料一" + "甲" * 3100}, expected_revision=0)
    key = saved["payload"]["id"]
    assert call("save", record={"id": key, "body": "合成材料二"}, expected_revision=1)["ok"]
    first = call("get", id=key, history=True)
    assert "合成材料一" in first["text"] and "合成材料二" not in first["text"]
    more = call("get", id=key, history=True, expected_revision=2, offset=first["payload"]["next_offset"])
    assert "合成材料二" in more["text"] and "合成材料一" not in more["text"]
    assert more["payload"]["next_offset"] is None
    entries = db.rows("SELECT args, result FROM tool_calls WHERE tool='intentions'")
    assert entries and "合成材料" not in str(entries)


def test_only_builtin_reads_keep_delivery_verification(zb_db, monkeypatch):
    from zhuniao import execution, task_scene, tools, work_runs

    invalidated = []
    monkeypatch.setattr(work_runs, "get", lambda _: {"owner": "fixture", "tid": "task-id"})
    monkeypatch.setattr(task_scene, "invalidate", invalidated.append)
    assert call("save", record={"body": "继续练习"}, expected_revision=0)["ok"]
    assert invalidated == ["task-id"]
    key = call("list")["payload"]["items"][0]["id"]
    assert call("get", id=key, history=True)["ok"]
    assert invalidated == ["task-id"]
    plugin = replace(tools.TOOLS["intentions"], handler=lambda action: "done", source="fixture-plugin")
    context = execution.ExecutionContext("fixture", "", {"intentions": plugin})
    assert tools.call_spec(plugin, {"action": "list"}, context=context)["ok"]
    assert invalidated == ["task-id", "task-id"]
