"""Explicit owner-private single-page operation; reuses durable store and receipts.

No schema installation, legacy fallback, full snapshot claim or global dispatch.
Manual reservation consumes a slot in the current round; it never resets another
chat's served/wait/pending state. A full budget requires the next automatic round.
"""
from dataclasses import replace
import json
import re
from . import study_store as store, study_plan as plan, study_batch as batch


def uid(value):
    if type(value) is not str or not re.fullmatch(r'[1-9][0-9]*', value):
        raise ValueError('owner uid must be a numeric string')
    return value


def reserve(conn, *, current, where_key, cursor, owner_id, now_ms):
    """One scoped CAS; never represents a partial observation as complete."""
    def change(e):
        s=e.state
        plan._check(s,s.revision,now_ms)
        if any(p.token.where_key == where_key for p in s.pending):
            raise store.Conflict('owner_pending')
        if where_key in s.served or len(s.served) >= s.policy.budget:
            raise store.Conflict('round_budget')
        previous=dict(s.cursors).get(where_key)
        if previous is not None and cursor < previous:
            raise store.Conflict('stale owner cursor')
        token=plan.Token(s.epoch,s.floor_ms,s.policy,max(1,s.round_id),s.sequence+1,where_key,cursor)
        queue=s.queue if where_key in s.queue else s.queue+(where_key,)
        waits=dict(s.waits);waits.setdefault(where_key,now_ms)
        cursors=dict(s.cursors);cursors[where_key]=cursor
        state=replace(s,revision=s.revision+1,round_id=max(1,s.round_id),last_now_ms=now_ms,
                      sequence=token.sequence,queue=queue,waits=tuple(waits.items()),
                      cursors=tuple(cursors.items()),served=s.served+(where_key,),
                      pending=s.pending+(plan.Pending(token,False),))
        return replace(e,state=state,attempts=e.attempts+(store.Attempt(token,owner_id,'reserved'),)),token
    return store._change(conn,current.store_rev,change)


def records(conn, current, owner_uid, *, limit=20):
    uid(owner_uid)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be 1..100')
    state=current.envelope.state
    batch.validate_state(conn,epoch=state.epoch,legacy_floor_ms=state.floor_ms)
    rows=conn.execute('SELECT batch_id,committed_ms,expected_ts,expected_id,end_ts,end_id,identity_json,result_json FROM study_batches WHERE epoch=? AND where_key=? ORDER BY committed_ms DESC,batch_id DESC LIMIT ?', (state.epoch,'private:'+owner_uid,limit)).fetchall()
    # Result is the existing count-only product receipt; never expose message snapshots.
    count_keys=('印象','档案','说法','规矩','记住','事件','知识')
    return [dict(batch_id=r[0],committed_ms=r[1],start=[r[2],r[3]],end=[r[4],r[5]],
                 input_count=len(json.loads(r[6])),products={k:v for k,v in json.loads(r[7]).items() if k in count_keys and type(v) is int}) for r in rows]
