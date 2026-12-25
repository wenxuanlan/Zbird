"""合成约定、临时库和假网关：预占不能替代每一段真正提交前的复核。"""
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import replace

import pytest

from test_commitments import prepared
from test_daily_impressions_runtime import runtime
from test_intention_recall import events
from test_send_message import gateway
from zhuniao import commitments, config, db, execution, intentions, observations, plugins, private_chat, qq
from zhuniao.outbound_gate import current_operation, standalone_session
from zhuniao.tools import TOOLS, call_spec


GROUP = "group:51"


def setup_report(events, where=GROUP):
    row, page, key = prepared(events, dict(report="each", to=where))
    spec = TOOLS["send_message"]
    ctx = execution.main_input(execution.InputSource("fixture", "intention:" + page.batch),
                               {spec.name: spec}, execution.Budget()).for_decision(object())

    def send(**options):
        scope = standalone_session() if current_operation() is None else nullcontext()
        with commitments.presenting(page, ctx), scope:
            return call_spec(spec, dict(where=where, text="合成反馈", event_id=key, **options), context=ctx)

    def edit(**fields):
        intentions.save(dict(id=row["id"], **fields), expected_revision=1, source="fixture")

    return send, edit


def status():
    return db.scalar("SELECT status FROM commitment_reports")


@pytest.mark.parametrize("where", [GROUP, "local:desktop"])
def test_current_reservation_can_complete_once(events, gateway, monkeypatch, where):
    monkeypatch.setattr(private_chat, "_master_uid", lambda: "42")
    send, _ = setup_report(events, where)
    result = send(split=True)
    assert result["status"] == "confirmed" and status() == "confirmed"
    assert send()["status"] == "blocked"
    if where == GROUP:
        assert result["payload"]["已确认段"] == ["一", "二", "三"] and len(gateway.calls) == 3
    else:
        assert not gateway.calls and [m["text"] for m in private_chat._read()["messages"]] == ["合成反馈"]


def test_expired_observation_during_polish_blocks_only_associated_send(events, gateway, monkeypatch):
    send, _ = setup_report(events)

    def polish(where, text):
        key = db.scalar("SELECT event_id FROM commitment_reports")
        monkeypatch.setattr(observations, "expired_events", lambda *args, **kwargs: {key})
        return text

    monkeypatch.setattr(plugins, "run_reply_polish", polish)
    assert send(polish=True)["status"] == "blocked" and not gateway.calls and status() == "not_sent"
    monkeypatch.setattr(observations, "source_scope", lambda: pytest.fail("普通发送不能核查约定"))
    assert gateway.send(where=GROUP, text="普通发言")["ok"]


def test_decision_page_is_identity_bound_but_service_decision_cannot_send(events, gateway):
    _, page, key = prepared(events, dict(report="each", to=GROUP))
    ctx = execution.service_context("fixture", GROUP, names={"send_message"}).for_decision(object())
    assert execution.job_owner(ctx) is None
    with commitments.presenting(page, ctx), execution.bind(ctx), standalone_session():
        assert commitments.current_page() is page
        with execution.bind(replace(ctx)):
            assert commitments.current_page() is None
        result = call_spec(TOOLS["send_message"], dict(where=GROUP, event_id=key, text="测试"), context=ctx)
        saved = copy_context()
    assert result["status"] == "blocked" and not gateway.calls and status() is None
    assert saved.run(commitments.current_page) is None


@pytest.mark.parametrize("change", [dict(state="paused"), dict(commitment=None), dict(body="新版"),
                                    dict(commitment=dict(report="each", to="private:52"))])
def test_revision_during_polish_blocks_before_first_post(events, gateway, monkeypatch, change):
    send, edit = setup_report(events)

    def polish(where, text):
        assert status() == "sending"
        edit(**change)
        return text

    monkeypatch.setattr(plugins, "run_reply_polish", polish)
    result = send(polish=True)
    assert result["status"] == "blocked" and not gateway.calls and status() == "not_sent"
    assert gateway.send(where=GROUP, text="无关联消息")["ok"]


def test_cancel_after_quote_lookup_does_not_submit_text(events, gateway, monkeypatch):
    send, edit = setup_report(events)
    gateway.replies.append(dict(status="ok", retcode=0, data=dict(message_id=7, time=1,
                                                                  message_type="group", group_id=51)))
    check = qq._reply_error

    def after_quote(*args, **kwargs):
        edit(commitment=None)
        return check(*args, **kwargs)

    monkeypatch.setattr(qq, "_reply_error", after_quote)
    result = send(reply_to="7")
    assert result["status"] == "blocked" and status() == "not_sent"
    assert [action for action, _ in gateway.calls] == ["get_msg"]


def test_second_segment_revoked_during_residual_wait_is_partial(events, gateway, monkeypatch):
    send, edit = setup_report(events)

    def wait(where):
        if gateway.calls:
            yield 0
            edit(state="paused")

    monkeypatch.setattr(qq, "_send_waits", wait)
    result = send(split=True)
    assert result["status"] == "blocked" and result["payload"]["已确认段"] == ["一"]
    assert result["emitted"] and len(gateway.calls) == 1 and status() == "partial"


@pytest.mark.parametrize("revoke", ["wake", "slot", "evidence"])
def test_recheck_after_transport_admission(events, gateway, monkeypatch, revoke):
    send, _ = setup_report(events)
    transport = qq._sync_transport

    @contextmanager
    def admit():
        with transport() as client:
            if revoke == "wake":
                config.patch_config({"intention_wake_enabled": False}, persist=False)
            elif revoke == "slot":
                db.run("UPDATE commitment_reports SET status='unknown'")
            else:
                db.run("UPDATE intention_events SET status='invalid'")
            yield client

    monkeypatch.setattr(qq, "_sync_transport", admit)
    result = send()
    assert result["status"] == "blocked" and not gateway.calls
    assert status() == ("unknown" if revoke == "slot" else "not_sent")


def test_desktop_rechecks_after_reply_resolution(events, gateway, monkeypatch):
    send, edit = setup_report(events, "local:desktop")
    monkeypatch.setattr(private_chat, "_master_uid", lambda: "42")
    ref = private_chat.add_system("被引用的合成消息")["id"]
    resolve = private_chat._reply_ref

    def during_lookup(value):
        result = resolve(value)
        edit(state="paused")
        return result

    monkeypatch.setattr(private_chat, "_reply_ref", during_lookup)
    result = send(reply_to=ref)
    assert result["status"] == "blocked" and status() == "not_sent"
    assert [m["id"] for m in private_chat._read()["messages"]] == [ref]


def test_unknown_does_not_replay_or_leave_live_copy(events, gateway, monkeypatch):
    send, _ = setup_report(events)
    copied = []
    gateway.replies.append({})

    def polish(where, text):
        copied.append(copy_context())
        return text

    monkeypatch.setattr(plugins, "run_reply_polish", polish)
    with standalone_session():
        assert send(polish=True)["status"] == "unknown"
        assert send()["status"] == "blocked" and status() == "unknown"
        late = copied[0].run(qq.send_text_sync, GROUP, "迟到的发送", detailed=True)
        assert late["status"] == "blocked" and len(gateway.calls) == 1


def test_failure_saving_receipt_keeps_transport_fact_and_blocks_replay(events, gateway, monkeypatch):
    send, _ = setup_report(events)

    def fail(*args):
        raise RuntimeError("synthetic receipt store offline")

    monkeypatch.setattr(commitments, "finish", fail)
    reply = send()
    assert reply["ok"] and reply["status"] == "confirmed" and reply["emitted"]
    assert "记账未确认" in reply["text"] and status() == "sending"
    events.recover()
    assert send()["status"] == "blocked" and len(gateway.calls) == 1
