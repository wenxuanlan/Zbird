"""Unwired, pure same-session visibility policy (A09).

TRUST BOUNDARY: only trusted server code may call trusted_session_source,
trusted_target, or trusted_group_review, after verifying actual input provenance,
request routing, or performing an independent safety review respectively. Never
unpack a model/request/backup dict into these factories; `public`/`checked` and
owner identity confer no permission. The source factory checks consistency, NOT
authenticity of strings or message membership. The caller must verify evidence
membership and reference integrity. Python types/factories are API boundaries,
not a sandbox, cryptographic attestation, or protection from malicious Python.

A group review is a separate authority from provenance: it binds the exact full
text and source. A server provenance binder is not automatically a safety reviewer.
No deserializer, historical backfill, I/O, consumers, DB or services are provided.
Regex/format screening is deliberately conservative and NOT semantic proof;
unreviewed group text is always hidden. Same-session private text needs trusted
provenance but not group review. There is no cross-session/public/owner override.
"""

from dataclasses import dataclass
import re
import unicodedata


POLICY_VERSION = "a09-session-v1"
_WHERE = re.compile(r"(?:group|private):[1-9][0-9]*", re.ASCII)
# 本机桌面私聊是唯一合法的非 QQ 会话；仍是同一会话范围内可见，不外扩。
LOCAL_WHERE = "local:desktop"


def _valid_where(value: object) -> bool:
    # No coercion, trimming, Unicode aliases, leading zeros or suffixes.
    return type(value) is str and (value == LOCAL_WHERE or _WHERE.fullmatch(value) is not None)


def _reference(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and all(
        not unicodedata.category(c).startswith("C") for c in value
    )


@dataclass(frozen=True, slots=True)
class Source:
    """Source data only; constructing this is a trusted-caller operation."""

    kind: str = "unknown"
    where_key: str = ""
    evidence_ref: str = ""


@dataclass(frozen=True, slots=True)
class Target:
    """Server-authenticated current routing context, not a model argument."""

    where_key: str


@dataclass(frozen=True, slots=True)
class GroupReview:
    """Independent trusted safety decision bound to full content and provenance."""

    content: str
    source: Source
    review_ref: str
    policy_version: str = POLICY_VERSION


UNKNOWN_SOURCE = Source()


def _session_source(source: object) -> bool:
    return (
        type(source) is Source
        and type(source.kind) is str
        and source.kind == "session"
        and _valid_where(source.where_key)
        and _reference(source.evidence_ref)
    )


def trusted_session_source(
    *, where_key: object, evidence_where_keys: object, evidence_ref: object
) -> Source:
    """Bind server-verified evidence from exactly one domain; otherwise unknown.

    evidence_where_keys must be a nonempty immutable tuple of actual source keys,
    not the destination of an admin action or a model's claimed input sources.
    The caller, not this consistency checker, authenticates each evidence item.
    """
    if not _valid_where(where_key) or not _reference(evidence_ref):
        return UNKNOWN_SOURCE
    if type(evidence_where_keys) is not tuple or not evidence_where_keys:
        return UNKNOWN_SOURCE
    if any(not _valid_where(key) or key != where_key for key in evidence_where_keys):
        return UNKNOWN_SOURCE
    return Source("session", where_key, evidence_ref)


def trusted_target(where_key: object) -> Target | None:
    """Bind an already-authenticated server route; malformed context is absent."""
    return Target(where_key) if _valid_where(where_key) else None


def has_group_sensitive_form(content: object) -> bool:
    """Fail closed on nontext; screen common phone/ID/card/password forms.

    NFKC and separator removal catch common Unicode/spacing obfuscations.
    Any run of >=11 decimal digits is rejected (including phone/ID/card forms),
    as are common credential labels. False positives are intentional; arbitrary
    encodings, paraphrase, spelled-out numbers and semantics are NOT covered.
    This gate never substitutes for independent group safety review.
    """
    if type(content) is not str:
        return True
    compact = "".join(c for c in unicodedata.normalize("NFKC", content).casefold() if c.isalnum())
    compact = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in compact)
    if re.search(r"[0-9]{11,}", compact):
        return True
    return any(label in compact for label in (
        "密码", "口令", "验证码", "银行卡", "卡号", "身份证", "手机号",
        "password", "passwd", "pwd", "pincode", "pin", "passcode", "cvv", "cvc",
    ))


def trusted_group_review(
    *, content: object, source: object, approved: object, review_ref: object
) -> GroupReview | None:
    """Record an independent trusted review, never model-dict `checked`.

    approved must be the exact bool True from a trusted review workflow. The
    factory cannot authenticate that workflow. Even approval cannot bypass the
    hard gate, authorize another content/source, or permit a different domain.
    """
    if approved is not True or not _session_source(source) or not _reference(review_ref):
        return None
    if not source.where_key.startswith("group:") or has_group_sensitive_form(content):
        return None
    return GroupReview(content, source, review_ref)


def is_visible(
    content: object, *, source: object = None, target: object = None,
    group_review: object = None,
) -> bool:
    """Decide on the FULL untruncated content; malformed inputs are invisible."""
    if type(content) is not str or not content.strip() or not _session_source(source):
        return False
    if type(target) is not Target or not _valid_where(target.where_key):
        return False
    if source.where_key != target.where_key:
        return False
    if target.where_key.startswith("private:") or target.where_key == LOCAL_WHERE:
        return True
    if has_group_sensitive_form(content):
        return False
    return (
        type(group_review) is GroupReview
        and type(group_review.content) is str
        and group_review.content == content
        and _session_source(group_review.source)
        and group_review.source == source
        and _reference(group_review.review_ref)
        and type(group_review.policy_version) is str
        and group_review.policy_version == POLICY_VERSION
    )


def visible_text(
    content: object, *, source: object = None, target: object = None,
    group_review: object = None, max_chars: int = 600,
) -> str | None:
    """Filter the original text BEFORE truncation; None means no disclosure.

    Consumers must supply the original untruncated text. This cannot detect that
    an upstream caller already discarded a sensitive suffix.
    """
    if type(max_chars) is not int or max_chars <= 0:
        return None
    if not is_visible(content, source=source, target=target, group_review=group_review):
        return None
    return content[:max_chars]
