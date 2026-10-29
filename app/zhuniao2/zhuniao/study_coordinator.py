"""Opt-in candidate reservation and token coordination; no I/O on import.

No installation, scheduling, policy defaults or connection creation.
Callers exclusively lend two distinct idle SQLite connections for the whole call.
Callbacks are trusted under study_page's contract (no access to either borrowed
connection except apply's supplied BatchWrite). This is not a security boundary.
Never retry execute_reserved after an exception: reload and use recover instead.
No exception, including BaseException, is converted into a guessed failure.
"""
from dataclasses import dataclass

from . import study_candidates as candidates_api
from . import study_page as page
from . import study_store as store


@dataclass(frozen=True)
class ExecutionResult:
    stored: store.Stored
    outcome: page.PageOutcome


def _preflight(store_conn, business_conn, *, token, owner_id,
               expected_store_rev, now_ms, phases):
    if store_conn is business_conn:
        raise store.StoreError('distinct store and business connections required')
    # Reuse the same strict SQLite/factory/transaction contract as the store.
    store._idle(store_conn)
    store._idle(business_conn)
    store._int(expected_store_rev)
    store._int(now_ms)
    current = store.load(store_conn)
    if current.store_rev != expected_store_rev:
        raise store.Conflict('store_rev mismatch')
    attempt = store._attempt(current.envelope, token, owner_id)
    if attempt.phase not in phases:
        raise store.Conflict('phase not allowed for this coordinator entry')
    if now_ms < current.envelope.state.last_now_ms:
        raise store.StoreError('clock moved backwards')
    frozen = business_conn.execute(
        'SELECT epoch,legacy_floor_ms,policy FROM study_state WHERE singleton=1'
    ).fetchone()
    if frozen is None or tuple(frozen) != (
            token.epoch, token.floor_ms, current.envelope.source_policy):
        raise store.StoreError('business frozen state/source_policy mismatch')
    return current, attempt


def observe_and_reserve(store_conn, business_conn, *, expected_store_rev,
                        round_id, now_ms, owner_id, min_turns_by_chat,
                        new_wait_since_ms):
    """Observe a complete business snapshot, then CAS the original store revision.

    Explicit thresholds/first waits only; existing continuous waits are retained.
    The read transaction ends before reserve. This is not a cross-database atomic
    snapshot or lease: execute_reserved still checks the prepared cursor at bind.
    No model or execution grant is delivered here. A reserve exception (including
    lost COMMIT response) must lead to reload/recovery, never inferred dispatch.
    """
    if store_conn is business_conn:
        raise store.StoreError('distinct store and business connections required')
    store._idle(store_conn)
    store._idle(business_conn)
    store._int(expected_store_rev)
    store._int(round_id, 1)
    store._int(now_ms)
    store._text(owner_id)
    current = store.load(store_conn)
    if current.store_rev != expected_store_rev:
        raise store.Conflict('store_rev mismatch')
    state = current.envelope.state
    if round_id not in (state.round_id, state.round_id + 1):
        raise store.StoreError('old or skipped round')
    if now_ms < state.last_now_ms:
        raise store.StoreError('clock moved backwards')
    observations = candidates_api.read_candidates(
        business_conn, state=state, epoch=state.epoch, floor_ms=state.floor_ms,
        policy=state.policy, source_policy=current.envelope.source_policy,
        now_ms=now_ms, expected_revision=state.revision,
        min_turns_by_chat=min_turns_by_chat, new_wait_since_ms=new_wait_since_ms)
    store._idle(business_conn)
    return store.reserve(
        store_conn, candidates=observations, complete_snapshot=True,
        round_id=round_id, now_ms=now_ms, owner_id=owner_id,
        expected_store_rev=current.store_rev)


def execute_reserved(store_conn, business_conn, *, token, owner_id,
                     expected_store_rev, now_ms, committed_ms, bot_name,
                     master_uid, impression_per_person, room, render_page,
                     ask_json, request_products, apply_products):
    """Execute one reserved token, returning only after a successful finish.

    Epoch/floor/chat/page limit come from the existing token, not hidden policy.
    now_ms is the caller's explicit logical settlement time; committed_ms is P1's
    explicit receipt timestamp. Neither is sampled or advanced here. A CAS loss
    at any stage propagates without retry. A start exception never grants run.
    After start, an escaped exception leaves the durable attempt for recovery;
    finish errors propagate even if P1 committed. A lost store COMMIT response
    can mean finish itself persisted: reload, never infer phase from an exception.
    PageOutcome.retry_action is descriptive legacy page advice, NOT permission
    to execute this token again. Model failures settle without automatic retry.
    """
    current, _ = _preflight(
        store_conn, business_conn, token=token, owner_id=owner_id,
        expected_store_rev=expected_store_rev, now_ms=now_ms, phases=('reserved',))
    store._int(committed_ms)
    # Validate DI before granting execution. Page parameter errors remain legal
    # prepare outcomes and can settle the reserved attempt.
    if not all(callable(cb) for cb in
               (render_page, ask_json, request_products, apply_products)):
        raise store.StoreError('explicit trusted callbacks required')
    prepared = page.prepare_page(
        business_conn, token.where_key, epoch=token.epoch,
        legacy_floor_ms=token.floor_ms, limit=token.policy.page_limit,
        bot_name=bot_name, master_uid=master_uid,
        impression_per_person=impression_per_person, room=room)
    if isinstance(prepared, page.PageOutcome):
        if prepared.status not in ('no_input', 'invalid_input', 'precondition_failed'):
            raise store.StoreError('unexpected prepare outcome')
        outcome = prepared
    else:
        current = store.bind_prepared(
            store_conn, token=token, owner_id=owner_id, prepared=prepared,
            expected_store_rev=current.store_rev)
        current, grant = store.start(
            store_conn, token=token, owner_id=owner_id,
            expected_store_rev=current.store_rev)
        # start delivers a grant only after its transaction has committed.
        outcome = page.run_prepared(
            business_conn, grant.prepared, render_page=render_page,
            ask_json=ask_json, request_products=request_products,
            apply_products=apply_products, committed_ms=committed_ms)
    settled = store.finish(
        store_conn, token=token, owner_id=owner_id, outcome=outcome.status,
        now_ms=now_ms, expected_store_rev=current.store_rev)
    return ExecutionResult(settled, outcome)


def recover(store_conn, business_conn, *, token, owner_id,
            expected_store_rev, now_ms):
    """Return (Stored, receipt value or None); never prepare/start/run/model.

    Pending reserved/prepared/inflight is first marked unknown by CAS. Already
    unknown is queried directly. A miss is not proof of noncommit and cannot
    unlock the token. None means THIS CALL did not resolve a receipt; the returned
    Stored can already be settled by a concurrent recovery. Connections damaged
    by earlier failures must be recovered/reopened by the caller before entry.
    """
    current, attempt = _preflight(
        store_conn, business_conn, token=token, owner_id=owner_id,
        expected_store_rev=expected_store_rev, now_ms=now_ms,
        phases=('reserved', 'prepared', 'inflight', 'unknown'))
    if attempt.phase != 'unknown':
        current = store.recover_pending(
            store_conn, token=token, owner_id=owner_id, now_ms=now_ms,
            expected_store_rev=current.store_rev)
    return store.recover_receipt(
        store_conn, business_conn, token=token, owner_id=owner_id,
        now_ms=now_ms, expected_store_rev=current.store_rev)
