"""Explicit Runtime input suppliers; import opens nothing and loads no config.

Pass an already captured config snapshot (ZbConfig or a complete mapping), an
exclusively borrowed idle business connection, and the Runtime's Stored value.
Bind these functions with caller-owned callbacks; no Runtime wrapper is needed.
No policy, clock, round cadence, schema installation or activation is inferred.

Round key discovery is a business read snapshot, separate from coordinator's
later snapshot and store CAS. New keys/backlog may make its mappings incomplete:
coordinator rejects them before reservation; caller decides a fresh observation,
never retries execution on that basis. No cross-database snapshot or lease.
Config and trusted first_wait callbacks must remain stable during each call.
"""
from .message_cold import source_sql
from . import study_batch as batch
from . import study_store as store
from .study_runtime import RoundInputs, PageInputs


def round_inputs(conn, current, *, cfg, round_id, now_ms, first_wait, force=False):
    """Supply every queue/cursor/floor-after message key, including empty chats.

    first_wait(where_key, now_ms) MUST explicitly choose the first backlog wait;
    it runs only for observed nonempty keys without an existing continuous wait,
    outside the read transaction. Exceptions/invalid/future waits propagate.
    force is informational and never bypasses enabled or thresholds. Zero
    thresholds allowed by legacy config are rejected by the planner contract.
    """
    store._idle(conn)
    store._int(round_id, 1)
    store._int(now_ms)
    state = current.envelope.state
    if round_id not in (state.round_id, state.round_id + 1):
        raise ValueError('old or skipped round')
    if now_ms < state.last_now_ms:
        raise ValueError('clock moved backwards')
    if type(force) is not bool or type(cfg.get('learn_enabled')) is not bool:
        raise TypeError('enabled and force must be bool')
    if not callable(first_wait):
        raise TypeError('explicit first_wait callback required')
    enabled = cfg.get('learn_enabled')
    if not enabled:
        return RoundInputs(False, round_id, now_ms, {}, {})
    group, private = cfg.get('study_min_turns_group'), cfg.get('study_min_turns_private')
    store._int(group, 1)
    store._int(private, 1)
    waits = dict(state.waits)
    missing = []
    conn.execute('BEGIN')
    try:
        frozen = conn.execute(
            'SELECT epoch,legacy_floor_ms,policy FROM study_state WHERE singleton=1').fetchone()
        if frozen is None or tuple(frozen) != (
                state.epoch, state.floor_ms, current.envelope.source_policy):
            raise ValueError('business frozen state/source_policy mismatch')
        cursors = {key: (ts, mid) for key, ts, mid in conn.execute(
            'SELECT where_key,last_ts_ms,last_id FROM study_cursors')}
        keys = set(state.queue) | set(cursors) | {row[0] for row in conn.execute(
            'SELECT DISTINCT where_key FROM ' + source_sql(conn) + ' WHERE ts_ms>?', (state.floor_ms,))}
        thresholds = {}
        for key in sorted(keys):
            store._text(key)
            thresholds[key] = group if key.startswith('group:') else private
            if key not in waits:
                ts, mid = cursors.get(key, (state.floor_ms, 0))
                count = conn.execute('SELECT COUNT(*) FROM ' + source_sql(conn) + '''
                    WHERE where_key=? AND ts_ms>?
                      AND (ts_ms>? OR (ts_ms=? AND id>?))''',
                    (key, state.floor_ms, ts, ts, mid)).fetchone()[0]
                if count:
                    missing.append(key)
    finally:
        # Cleanup failure delivers no inputs; caller must discard the connection.
        conn.execute('ROLLBACK')
    new_waits = {}
    for key in missing:
        when = first_wait(key, now_ms)
        store._int(when)
        if when > now_ms:
            raise ValueError('future first wait')
        new_waits[key] = when
    return RoundInputs(enabled, round_id, now_ms, thresholds, new_waits)


def page_inputs(conn, *, cfg, master_uid, now_ms, committed_ms):
    """Reuse legacy rolling-24h corpus room and master-dependent impression cap.

    master_uid comes explicitly from the caller's identity policy. Times are
    caller observations, not sampled here. Room is advisory, not an atomic quota:
    concurrent corpus writes and request_products' room-or-6 fallback can exceed
    it. Page limit/W/budget stay in the durable policy, not legacy per-chat caps.
    """
    batch._idle(conn)
    store._int(now_ms)
    store._int(committed_ms)
    bot_name = cfg.get('bot_name')
    if type(bot_name) is not str or type(master_uid) is not str:
        raise TypeError('bot_name and master_uid must be strings')
    cap = cfg.get('corpus_daily_cap')
    per = cfg.get('impression_per_person_master' if master_uid else 'impression_per_person')
    store._int(cap)
    store._int(per)
    used = conn.execute('SELECT COUNT(*) FROM corpus WHERE ts_ms>=?',
                        (now_ms - 86_400_000,)).fetchone()[0]
    return PageInputs(now_ms, committed_ms, bot_name, master_uid, per, max(0, cap - used))

