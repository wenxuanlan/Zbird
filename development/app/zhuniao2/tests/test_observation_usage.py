"""隔离 HTTP 边界计量与观察登记、调试的关联事实。没有分摊或费用估算。"""
from uuid import UUID, uuid4

import httpx
import pytest

from zhuniao import db, execution, intentions, llm, model_usage, work_events
from test_daily_impressions_runtime import reply, runtime
from test_intention_recall import due, events, wake
from test_observation_api import MARK, auth, call, rule
from test_task_usage import REQUEST, response, wire


def receipts(kind):
    return [r for r in work_events.list_events()["events"] if r["kind"] == kind]


def test_http_facts_only_for_bound_attempts_and_without_provider_strings(wire):
    ctx = auth("read_file")
    wire.extend([response(), response(125, 0, 40),
                 httpx.Response(200, json={"usage": {"prompt_tokens": 11, "custom": MARK}}),
                 httpx.Response(503)])
    assert llm.chat(REQUEST) == "ok"
    assert not receipts("model_request")
    with execution.bind(ctx):
        assert llm.chat(REQUEST, session_key=MARK) == "ok"
        for _ in range(2):
            with pytest.raises(llm.LLMError):
                llm.chat(REQUEST)
    good, partial, failed = receipts("model_request")
    assert (good["status"], partial["status"], failed["status"]) == ("returned", "failed", "failed")
    ids = set()
    for event, values in ((good, (125, 0, 40)), (partial, (11, None, None)), (failed, (None, None, None))):
        assert event["ms"] >= 0 and event["run_id"] == ctx.id and not event["text"]
        details = event["details"]
        diagnostic = ({"failure": "invalid_response"} if event is partial else
                      {"failure": "http", "http_status": 503} if event is failed else {})
        assert details == dict(kind="other", request_id=UUID(details["request_id"]).hex, retry=False,
                               input=values[0], output=values[1], cached=values[2], **diagnostic)
        ids.add(details["request_id"])
        assert MARK not in str(event) and REQUEST[0]["content"] not in str(event)
    assert len(ids) == 3
    assert model_usage.snapshot()["other"]["attempts"] == 4


@pytest.mark.parametrize("exc,code,limit", [
    (httpx.ReadTimeout, "read_timeout", 4500),
    (httpx.ConnectTimeout, "connect_timeout", 700),
    (httpx.WriteTimeout, "write_timeout", 4500),
    (httpx.PoolTimeout, "pool_timeout", 4500),
    (httpx.ReadError, "read_error", 4500),
    (httpx.RemoteProtocolError, "remote_protocol", 4500),
    (httpx.ProxyError, "proxy", None),
    (httpx.ConnectError, "connect_error", 700),
])
def test_request_failure_keeps_only_kind_and_effective_timeout(wire, monkeypatch, exc, code, limit):
    calls = []
    def fail(self, *a, **kwargs):
        calls.append(self.timeout.read)
        raise exc(MARK)
    with httpx.Client() as client:
        monkeypatch.setattr(type(client), "post", fail)
    budget = execution.ContinuousBudget(seconds=4.5, monotonic=lambda: 0)
    ctx = execution.service_context("fixture", "private:8", names=(), budget=budget)
    with execution.bind(ctx), pytest.raises(llm.LLMError):
        llm.chat(REQUEST, timeout=120, connect_timeout=.7)
    event, = receipts("model_request")
    details = event["details"]
    assert calls == [4.5] and event["status"] == "failed"
    assert details["failure"] == code and details.get("limit_ms") == limit
    assert "http_status" not in details and details["input"] is details["output"] is details["cached"] is None
    assert MARK not in str(event) and REQUEST[0]["content"] not in str(event)


def test_model_failure_http_and_json_are_not_transport_timeouts(wire):
    wire.extend([httpx.Response(429, text=MARK), httpx.Response(200, text=MARK), response()])
    with execution.bind(auth()):
        for _ in range(2):
            with pytest.raises(llm.LLMError):
                llm.chat(REQUEST)
        assert llm.chat(REQUEST) == "ok"
    limited, malformed, recovered = receipts("model_request")
    assert limited["details"]["http_status"] == 429 and limited["details"]["failure"] == "http"
    assert malformed["details"]["failure"] == "invalid_json" and "http_status" not in malformed["details"]
    assert "failure" not in recovered["details"] and MARK not in str(receipts("model_request"))


def test_batch_links_only_the_real_request_not_its_followup(events, runtime, wire):
    batch, rows = due(events, count=2)
    wire.extend([httpx.Response(200, json={**reply(calls=[("intentions", {"action": "list"})]),
                                         "usage": {"prompt_tokens": 17, "completion_tokens": 7}}),
                 response(42, 1, 0)])
    thought = wake(runtime, batch, llm.chat)
    assert not thought.error and not wire
    first, second = receipts("model_request")
    presented, = receipts("intention_batch")
    assert first["run_id"] == second["run_id"] == presented["run_id"]
    assert first["details"]["request_id"] == presented["details"]["request_id"]
    assert second["details"]["request_id"] != first["details"]["request_id"]
    assert first["details"]["input"] == 17 and second["details"]["input"] == 42
    assert len(rows) == len(presented["details"]["event_ids"]) == 2
    assert not any(row["body"] in str(receipts("model_request")) for row in rows)


def test_host_request_id_is_one_use_even_on_retry_or_non_uuid(zb_db, monkeypatch):
    monkeypatch.setattr(model_usage, "_usage", {})
    key = uuid4().hex
    with execution.bind(auth()), model_usage.request_scope(key):
        model_usage.finish("", {}, False, 8)
        model_usage.finish("", {}, True, 9, retry=True)
        model_usage.finish("", {}, True, 10)
    with execution.bind(auth()), model_usage.request_scope(MARK):
        model_usage.finish("", {}, True, 11)
    first, retry, following, invalid = receipts("model_request")
    assert first["details"]["request_id"] == key and retry["details"]["retry"] is True
    assert MARK not in str(invalid)
    assert len({r["details"]["request_id"] for r in (first, retry, following, invalid)}) == 4


def test_trial_failure_save_and_edit_have_only_verified_links(wire, rule):
    ctx = auth("read_file")
    wire.append(response())
    with execution.bind(ctx):
        assert llm.chat(REQUEST) == "ok"
    request, = receipts("model_request")
    assert not call("test", ctx, id=MARK, text='"secret"')["ok"]
    assert call("test", ctx, text='"secret"')["ok"]
    assert not call("test", ctx, id=rule["id"], revision=99, text=MARK)["ok"]
    updated = intentions.save({"id": rule["id"], "body": "更新合成事项"},
                              expected_revision=1, source="fixture")
    assert call("test", ctx, id=rule["id"], revision=99, text='"secret"')["ok"]
    made = call("save", ctx, rule=dict(rule, revision=updated["revision"]), expected_revision=0)
    assert made["ok"], made
    oid = made["payload"]["observation_id"]
    other = auth("read_file")
    assert call("save", other, rule=dict(observation_id=oid, state="paused"), expected_revision=1)["ok"]
    invalid, unbound, bad, good, save, edit = receipts("tool_result")
    assert bad["status"] == "failed" and bad["details"]["action"] == "test"
    for row in (invalid, unbound):
        assert "id" not in row["details"] and "revision" not in row["details"]
    for row, revision in ((bad, 1), (good, 2), (save, 2), (edit, 2)):
        assert row["details"]["id"] == rule["id"] and row["details"]["revision"] == revision
        if row is not edit:
            assert row["run_id"] == request["run_id"] == ctx.id
    assert edit["run_id"] == other.id != ctx.id
    assert MARK not in str(receipts("tool_result")) and "secret" not in str(receipts("tool_result"))
    assert db.rows("SELECT context_id FROM observation_versions WHERE observation_id=? ORDER BY rule_revision",
                   (oid,)) == [{"context_id": ctx.id}, {"context_id": other.id}]
