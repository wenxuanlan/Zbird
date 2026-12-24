"""Real tool dispatch and send routing; only fake QQ posts and desktop writes."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from zhuniao import config, db, file_url, humanize, private_chat, qq
from zhuniao.execution import ExecutionContext
from zhuniao.outbound_gate import standalone_session
from zhuniao.paths import get_paths
from zhuniao.tools import TOOLS, call_spec
from zhuniao.tools import media  # register the real handlers

GROUP = "group:12345"
PRIVATE = "private:10001"
DESKTOP = "local:desktop"


class FakeQQ:
    def __init__(self):
        self.attempts = []
        self.delivered = []
        self.fail_on = None
        self.failure = None

    def post(self, url, *, json, **kwargs):
        action = url.rsplit("/", 1)[-1]
        assert action in {"send_group_msg", "send_private_msg"}
        segment, = json["message"]
        target = (f"group:{json['group_id']}" if action == "send_group_msg"
                  else f"private:{json['user_id']}")
        entry = (target, segment["type"], next(iter(segment["data"].values())))
        self.attempts.append(entry)
        if segment["type"] == self.fail_on:
            outcome = self.failure
        else:
            self.delivered.append(entry)
            outcome = {"status": "ok", "retcode": 0}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: outcome)


@pytest.fixture
def routes(zb_db, monkeypatch):
    config.set_config(config.get_config().with_overrides(workspace_dir=str(zb_db / "workspace")))
    assert get_paths().workspace_dir.resolve().is_relative_to(zb_db.resolve())
    fake = FakeQQ()
    monkeypatch.setattr(qq, "_sync_transport", lambda: nullcontext(fake))
    monkeypatch.setattr(humanize, "_send_times", {})
    monkeypatch.setattr(humanize, "_last_send", {})
    monkeypatch.setattr(humanize, "_send_pending", {})
    monkeypatch.setitem(config.get_config().values, "send_min_gap_ms", 0)
    allowed = {name: TOOLS[name] for name in ("send_message", "send_image")}

    def invoke(name, source, **args):
        # Keep the transport's actual trusted round and execution bindings.
        context = ExecutionContext("image-routing-test", source, allowed)
        bound = qq._cv_where.set(source)
        try:
            with standalone_session():
                return call_spec(allowed[name], args, context=context)
        finally:
            qq._cv_where.reset(bound)

    return invoke, fake


def _image(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"synthetic image payload")
    return str(path)


def _ledger():
    return [(row["where_key"], row["text"]) for row in db.rows(
        "SELECT where_key,text FROM messages WHERE is_bot=1 ORDER BY id")]


def test_group_reply_then_private_image_with_caption(routes):
    invoke, fake = routes
    image = get_paths().gallery_dir / "bird.png"
    assert invoke("send_message", GROUP, where=GROUP, text="群里回复")["ok"]
    # Even a model-supplied where_key cannot override the caller's trusted binding.
    result = invoke("send_image", GROUP, where=PRIVATE, where_key=DESKTOP,
                    path=_image(image), say="私下配话")
    assert result["ok"] and result["emitted"], result
    from zhuniao.brain import Thought
    thought = Thought(calls=[dict(name="send_image", text=result["text"], raw=result["payload"],
                                  ok=True, emitted=True)])
    assert "私下配话" in thought.memory_reply(where=PRIVATE)
    assert not thought.memory_reply(where=GROUP)
    assert fake.attempts == fake.delivered == [
        (GROUP, "text", "群里回复"), (PRIVATE, "image", image.as_uri()), (PRIVATE, "text", "私下配话")]
    assert _ledger() == [(GROUP, "群里回复"), (PRIVATE, "[图片] bird.png"), (PRIVATE, "私下配话")]


def test_explicit_current_qq_group(routes):
    invoke, fake = routes
    image = get_paths().gallery_dir / "same-group.png"
    assert invoke("send_image", GROUP, where=GROUP, path=_image(image), say="群图配话")["ok"]
    assert fake.delivered == [(GROUP, "image", image.as_uri()), (GROUP, "text", "群图配话")]
    assert _ledger() == [(GROUP, "[图片] same-group.png"), (GROUP, "群图配话")]


def test_missing_empty_or_invalid_target_sends_nothing(routes, monkeypatch):
    invoke, fake = routes
    looked_up = []
    monkeypatch.setattr(media.gallery, "get", lambda gid: looked_up.append(gid))
    for target in ({}, *({"where": value} for value in (
            None, "", " ", "group:", "group:-3", "group:²", "group:０１", "private:0",
            "private: 2", "private:3 ", "private:" + "9" * 5000,
            "private:9007199254740992", "local:other", "local:desktop ", 123, True))):
        result = invoke("send_image", GROUP, path="#1", say="不得发", where_key=GROUP, **target)
        assert not result["ok"] and not result.get("emitted"), result
    assert looked_up == fake.attempts == fake.delivered == _ledger() == []


@pytest.mark.parametrize("failed_segment", ["image", "text"])
@pytest.mark.parametrize("response,status", [(None, "unknown"), ({"status": "failed", "retcode": 100}, "rejected")])
def test_no_retry_caption_or_fallback_after_failure(routes, failed_segment, response, status):
    invoke, fake = routes
    image = get_paths().gallery_dir / "no-fallback.png"
    fake.fail_on, fake.failure = failed_segment, response
    result = invoke("send_image", GROUP, where=PRIVATE, path=_image(image), say="只发私聊")
    assert not result["ok"] and result["status"] == status, result
    image_attempt = (PRIVATE, "image", image.as_uri())
    if failed_segment == "image":
        assert not result["emitted"]
        assert fake.attempts == [image_attempt]
        assert fake.delivered == _ledger() == []
    else:
        assert result["emitted"]
        assert result["payload"]["where"] == PRIVATE
        assert fake.attempts == [image_attempt, (PRIVATE, "text", "只发私聊")]
        assert fake.delivered == [image_attempt]
        assert _ledger() == [(PRIVATE, "[图片] no-fallback.png")]


def test_desktop_source_and_file_boundary(routes, monkeypatch):
    invoke, fake = routes
    controlled = _image(get_paths().gallery_dir / "desktop.png")
    outside = _image(get_paths().root / "outside.png")
    seen = []
    monkeypatch.setattr(private_chat, "_master_uid", lambda: "fixture-owner")

    def fake_copy(source, target):
        seen.append(("image", str(source)))
        target.write_bytes(b"synthetic copied payload")

    def fake_append(text, attachment_ids=(), **kwargs):
        if text:
            seen.append(("text", text))
        else:
            assert len(attachment_ids) == 1
        return {"id": "fake"}

    monkeypatch.setattr(private_chat.shutil, "copyfile", fake_copy)
    monkeypatch.setattr(private_chat, "register_attachment", lambda *args: {"id": "fake"})
    monkeypatch.setattr(private_chat, "append_assistant", fake_append)
    monkeypatch.setattr(private_chat, "_mark_delivered", lambda ident: None)
    # Never even open synthetic desktop history; permitted sends hit fakes only.
    monkeypatch.setattr(private_chat, "_read", lambda: pytest.fail("unexpected desktop history read"))
    for source, target, file in ((GROUP, DESKTOP, controlled), (PRIVATE, DESKTOP, controlled),
                                 (DESKTOP, PRIVATE, controlled), (DESKTOP, GROUP, controlled),
                                 (DESKTOP, DESKTOP, outside)):
        result = invoke("send_image", source, where=target, where_key=DESKTOP,
                        path=file, say="不得发")
        assert not result["ok"] and not result.get("emitted"), result
    with monkeypatch.context() as patch:
        real_linked = file_url._linked
        patch.setattr(file_url, "_linked", lambda p: str(p) == controlled or real_linked(p))
        assert not invoke("send_image", DESKTOP, where=DESKTOP, path=controlled)["ok"]
    assert seen == fake.attempts == _ledger() == []
    result = invoke("send_image", DESKTOP, where=DESKTOP, path=controlled, say="桌面配话")
    assert result["ok"] and result["emitted"], result
    assert seen == [("image", controlled), ("text", "桌面配话")]
    assert fake.attempts == []
    assert _ledger() == [(DESKTOP, "[图片] desktop.png"), (DESKTOP, "桌面配话")]
