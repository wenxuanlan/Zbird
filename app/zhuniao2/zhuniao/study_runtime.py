"""Explicit process-local opt-in binding; importing does not open any database.

Factories/suppliers/callbacks are trusted. connection_scope owns cleanup and lends
exclusive distinct idle connections; never suppress exceptions in its __exit__.
No schema installation, policy defaults, automatic recovery, or batch retry is performed.
The legacy request_products structured-output retry policy is unchanged.
"""
from dataclasses import dataclass
from threading import Lock

from . import study_batch as batch
from . import study_coordinator as coordinator
from . import study_store as store


@dataclass(frozen=True)
class RoundInputs:
    enabled: bool
    round_id: int
    now_ms: int
    min_turns_by_chat: dict
    new_wait_since_ms: dict


@dataclass(frozen=True)
class PageInputs:
    now_ms: int
    committed_ms: int
    bot_name: str
    master_uid: str
    impression_per_person: int
    room: int


def _reply(status, *, reports=(), ok=False):
    return {'ok': ok, 'mode': 'persistent', 'status': status,
            '会话数': len(reports), '明细': list(reports), '到现在': None}


class Runtime:
    """One nonblocking serialized round per call, using only newly selected tokens.

    round_inputs(Stored, force=bool) supplies explicit policy observations.
    page_inputs(Stored, token) supplies fresh per-batch times and page arguments.
    force is informational: it never bypasses enabled, thresholds or durable CAS.
    A failed batch stops the round; remaining selections stay reserved and require
    explicit operator handling. Future calls never claim/recover those tokens.
    Cross-process writers are guarded by store CAS, not this process-local lock.
    """
    def __init__(self, *, connection_scope, owner_id, round_inputs, page_inputs,
                 render_page, ask_json, request_products, apply_products, owner_policy=None):
        store._text(owner_id)
        for cb in (connection_scope, round_inputs, page_inputs, render_page,
                   ask_json, request_products, apply_products):
            if not callable(cb):
                raise TypeError('explicit trusted callable required')
        self.connection_scope = connection_scope
        self.owner_id = owner_id
        self.owner_policy = owner_policy
        self.round_inputs = round_inputs
        self.page_inputs = page_inputs
        self.callbacks = dict(render_page=render_page, ask_json=ask_json,
                              request_products=request_products, apply_products=apply_products)
        self._lock = Lock()
        self._admission_lock = Lock()
        self._closing = False

    def _enter(self):
        with self._admission_lock:
            if self._closing:
                return 'closing'
            if not self._lock.acquire(blocking=False):
                return 'busy'
        return None

    def close_admission(self):
        """Irreversibly reject new calls; an admitted round may finish all selections.

        Does not cancel callbacks, fence database writes, or establish clean stop.
        """
        with self._admission_lock:
            self._closing = True

    def lifecycle_status(self):
        """Instantaneous process-local status, not a lease or durable clean claim."""
        with self._admission_lock:
            idle = self._lock.acquire(blocking=False)
            if idle:
                self._lock.release()
            return {'closing': self._closing, 'inflight': not idle}

    def drain_outbox(self, *, sink, delivered_ms, limit):
        """Explicit manual delivery only; rounds/report never call this method.

        Uses the same process-local lock, not a cross-process delivery lease.
        sink owns durable acceptance/deduplication; see batch.drain_outbox.
        """
        rejected = self._enter()
        if rejected is not None:
            return {'ok': False, 'mode': 'persistent', 'status': rejected}
        try:
            with self.connection_scope() as (store_conn, business_conn):
                if store_conn is business_conn:
                    raise store.StoreError('distinct store and business connections required')
                store._idle(store_conn)
                store._idle(business_conn)
                acknowledged = batch.drain_outbox(
                    business_conn, sink=sink, delivered_ms=delivered_ms, limit=limit)
                return {'ok': True, 'mode': 'persistent', 'status': 'drained',
                        'acknowledged': acknowledged}
            raise RuntimeError('connection_scope suppressed an exception')
        finally:
            self._lock.release()

    def owner_page(self, owner_uid, *, read_only=False, limit=20):
        from . import study_owner, study_page
        study_owner.uid(owner_uid)
        rejected = self._enter()
        if rejected is not None:
            return {'ok': False, 'status': rejected}
        try:
            if self.owner_policy is None:
                return {'ok': False, 'status': 'not_enabled'}
            with self.connection_scope() as (sc, bc):
                current = store.load(sc)
                actual, enabled, now = self.owner_policy(bc)
                if actual != owner_uid:
                    return {'ok': False, 'status': 'owner_changed'}
                if read_only:
                    return {'ok': True, 'status': 'records', 'uid': owner_uid, 'enabled': enabled,
                            'page_limit': current.envelope.state.policy.page_limit,
                            'records': study_owner.records(bc, current, owner_uid, limit=limit)}
                if enabled is not True:
                    return {'ok': False, 'status': 'disabled'}
                where = 'private:' + owner_uid
                s = current.envelope.state
                if any(p.token.where_key == where for p in s.pending):
                    return {'ok': False, 'status': 'owner_pending'}
                params = self.page_inputs(current, None)
                prepared = study_page.prepare_page(bc, where, epoch=s.epoch, legacy_floor_ms=s.floor_ms,
                    limit=s.policy.page_limit, bot_name=params.bot_name, master_uid=owner_uid,
                    impression_per_person=params.impression_per_person, room=params.room)
                if isinstance(prepared, study_page.PageOutcome):
                    return {'ok': False, 'status': prepared.status}
                try:
                    current, token = study_owner.reserve(sc, current=current, where_key=where,
                        cursor=(prepared.batch.expected.ts_ms, prepared.batch.expected.message_id),
                        owner_id=self.owner_id, now_ms=now)
                except store.Conflict:
                    return {'ok': False, 'status': 'conflict'}
                current = store.bind_prepared(sc, token=token, owner_id=self.owner_id,
                    prepared=prepared, expected_store_rev=current.store_rev)
                current, grant = store.start(sc, token=token, owner_id=self.owner_id,
                    expected_store_rev=current.store_rev)
                callbacks = dict(self.callbacks)
                original = callbacks['apply_products']
                def guarded_apply(*args, _batch, **kwargs):
                    # Invoked by commit_batch inside the actual business transaction.
                    uid, on, _ = self.owner_policy(_batch._conn)
                    if uid != owner_uid or on is not True:
                        raise ValueError('owner or learning policy changed before commit')
                    from .execution import current
                    from .outbound_gate import current_operation, permit
                    context = current()
                    if context is not None:
                        context.budget.check()
                    if current_operation() is not None:
                        # HTTP cancellation revokes this operation, not the live thread.
                        with permit():
                            return original(*args, _batch=_batch, **kwargs)
                    return original(*args, _batch=_batch, **kwargs)
                callbacks['apply_products'] = guarded_apply
                outcome = study_page.run_prepared(bc, grant.prepared, committed_ms=params.committed_ms, **callbacks)
                store.finish(sc, token=token, owner_id=self.owner_id, outcome=outcome.status,
                    now_ms=now, expected_store_rev=current.store_rev)
                if outcome.db_committed is True:
                    from .mirror_projection import drain
                    try:
                        drain(bc, limit=100)
                    except Exception:
                        pass  # source events remain pending; receipt remains successful
                return {'ok': outcome.db_committed is True, 'status': outcome.status,
                        'uid': owner_uid, 'batch_id': outcome.batch_id,
                        'input_count': len(prepared.batch.message_ids),
                        'start': [prepared.batch.expected.ts_ms, prepared.batch.expected.message_id],
                        'end': [prepared.batch.end.ts_ms, prepared.batch.end.message_id]}
        finally:
            self._lock.release()

    def recover(self, *, token, owner_id, expected_store_rev, now_ms):
        """Explicit trusted recovery; return coordinator's (Stored, receipt or None).

        Caller supplies token, original owner_id (possibly not self.owner_id),
        expected_store_rev and now_ms. No takeover, scan, execution or unlock.
        """
        rejected = self._enter()
        if rejected is not None:
            return {'ok': False, 'mode': 'persistent', 'status': rejected}
        try:
            with self.connection_scope() as (store_conn, business_conn):
                return coordinator.recover(
                    store_conn, business_conn, token=token, owner_id=owner_id,
                    expected_store_rev=expected_store_rev, now_ms=now_ms)
            raise RuntimeError('connection_scope suppressed an exception')
        finally:
            self._lock.release()

    def report(self):
        """Aggregate retained durable attempts; not a cursor or commit-success claim.

        No token IDs, owners, chats, prepared text or receipt products are exposed.
        Counts describe retained attempts, not lifetime business product totals.
        """
        rejected = self._enter()
        if rejected is not None:
            return {'ok': False, 'mode': 'persistent', 'status': rejected}
        try:
            with self.connection_scope() as (store_conn, business_conn):
                if store_conn is business_conn:
                    raise store.StoreError('distinct store and business connections required')
                store._idle(store_conn)
                store._idle(business_conn)
                current = store.load(store_conn)
                phases = {}
                outcomes = {}
                for attempt in current.envelope.attempts:
                    phases[attempt.phase] = phases.get(attempt.phase, 0) + 1
                    if attempt.terminal_outcome is not None:
                        key = attempt.terminal_outcome
                        outcomes[key] = outcomes.get(key, 0) + 1
                return {'ok': True, 'mode': 'persistent', 'status': 'snapshot',
                        'store_rev': current.store_rev,
                        'round_id': current.envelope.state.round_id,
                        'retained_attempts': len(current.envelope.attempts),
                        'phase_counts': phases, 'terminal_outcome_counts': outcomes}
            raise RuntimeError('connection_scope suppressed an exception')
        finally:
            self._lock.release()

    def __call__(self, where_key='', *, since_ms=None, force=False, max_turns=None):
        rejected = self._enter()
        if rejected is not None:
            return _reply(rejected)
        try:
            if where_key != '' or since_ms is not None or max_turns is not None:
                return _reply('unsupported_parameters')
            if type(force) is not bool:
                return _reply('unsupported_parameters')
            with self.connection_scope() as (store_conn, business_conn):
                if store_conn is business_conn:
                    raise store.StoreError('distinct store and business connections required')
                store._idle(store_conn)
                store._idle(business_conn)
                current = store.load(store_conn)
                inputs = self.round_inputs(current, force=force)
                if not isinstance(inputs, RoundInputs) or type(inputs.enabled) is not bool:
                    raise TypeError('explicit RoundInputs with bool enabled required')
                if not inputs.enabled:
                    return _reply('disabled')
                current, decision = coordinator.observe_and_reserve(
                    store_conn, business_conn, expected_store_rev=current.store_rev,
                    round_id=inputs.round_id, now_ms=inputs.now_ms, owner_id=self.owner_id,
                    min_turns_by_chat=inputs.min_turns_by_chat,
                    new_wait_since_ms=inputs.new_wait_since_ms)
                reports = []
                for token in decision.selected:
                    params = self.page_inputs(current, token)
                    if not isinstance(params, PageInputs):
                        raise TypeError('explicit PageInputs required')
                    result = coordinator.execute_reserved(
                        store_conn, business_conn, token=token, owner_id=self.owner_id,
                        expected_store_rev=current.store_rev,
                        now_ms=params.now_ms, committed_ms=params.committed_ms,
                        bot_name=params.bot_name, master_uid=params.master_uid,
                        impression_per_person=params.impression_per_person,
                        room=params.room, **self.callbacks)
                    current = result.stored
                    outcome = result.outcome
                    if outcome.status in ('committed', 'receipt_replayed'):
                        # Explicit projection activation alone enables bounded delivery.
                        # A file failure cannot negate the committed learning receipt.
                        from .mirror_projection import drain
                        try:
                            drain(business_conn, limit=100)
                        except Exception:
                            import logging
                            logging.getLogger(__name__).warning('learning projection pending', exc_info=False)
                    reports.append({'会话': token.where_key, 'status': outcome.status,
                                    'products': outcome.products})
                    if outcome.status not in ('committed', 'receipt_replayed'):
                        return _reply(outcome.status, reports=reports)
                return _reply('completed' if reports else 'no_selection',
                              reports=reports, ok=bool(reports))
            # A misbehaving context manager must not turn an exception into success.
            raise RuntimeError('connection_scope suppressed an exception')
        finally:
            self._lock.release()


_binding = None
_CLOSED = object()
_binding_lock = Lock()


def binding_state():
    """Return only the process binding state; never expose sentinel or runtime data."""
    with _binding_lock:
        if _binding is None:
            return 'unbound'
        if _binding is _CLOSED:
            return 'closed'
        return 'bound'


def install(runtime):
    """Bind explicitly, initially or after unbind; never activates configuration."""
    if not isinstance(runtime, Runtime):
        raise TypeError('Runtime required')
    global _binding
    with _binding_lock:
        if _binding is not None and _binding is not _CLOSED:
            raise RuntimeError('study runtime already installed')
        with runtime._admission_lock:
            if runtime._closing:
                raise RuntimeError('closing study runtime cannot be installed')
            _binding = runtime


def unbind(runtime):
    """Return True only for the matching closed, idle binding; otherwise False.

    Leave a closed tombstone: delegates never fall back to legacy during stop.
    Lock order is binding -> admission -> nonblocking operation lock. A delegate
    that already captured this runtime still observes its irreversible closing.
    """
    global _binding
    with _binding_lock:
        if _binding is not runtime or not isinstance(runtime, Runtime):
            return False
        with runtime._admission_lock:
            if not runtime._closing or not runtime._lock.acquire(blocking=False):
                return False
            try:
                _binding = _CLOSED
                return True
            finally:
                runtime._lock.release()


def delegate_if_bound(where_key='', *, since_ms=None, force=False, max_turns=None):
    """None means never configured ONLY; closed bindings never fall back."""
    with _binding_lock:
        runtime = _binding
    if runtime is None:
        return None
    if runtime is _CLOSED:
        return _reply('closing')
    return runtime(where_key, since_ms=since_ms, force=force, max_turns=max_turns)


def owner_page_if_bound(owner_uid, *, read_only=False, limit=20):
    with _binding_lock:
        runtime = _binding
    if runtime is None:
        return {'ok': False, 'status': 'not_enabled'}
    if runtime is _CLOSED:
        return {'ok': False, 'status': 'closing'}
    return runtime.owner_page(owner_uid, read_only=read_only, limit=limit)


def delegate_report_if_bound():
    """None means never configured; closed bindings reject without fallback."""
    with _binding_lock:
        runtime = _binding
    if runtime is None:
        return None
    if runtime is _CLOSED:
        return {'ok': False, 'mode': 'persistent', 'status': 'closing'}
    return runtime.report()


def manual_recover_if_bound(*, token, owner_id, expected_store_rev, now_ms):
    """Trusted manual recovery only; closed bindings reject without fallback."""
    with _binding_lock:
        runtime = _binding
    if runtime is None:
        return None
    if runtime is _CLOSED:
        return {'ok': False, 'mode': 'persistent', 'status': 'closing'}
    return runtime.recover(token=token, owner_id=owner_id,
                           expected_store_rev=expected_store_rev, now_ms=now_ms)


def manual_drain_outbox_if_bound(*, sink, delivered_ms, limit):
    """Explicit manual opt-in. None means never configured; no mirror fallback."""
    with _binding_lock:
        runtime = _binding
    if runtime is None:
        return None
    if runtime is _CLOSED:
        return {'ok': False, 'mode': 'persistent', 'status': 'closing'}
    return runtime.drain_outbox(sink=sink, delivered_ms=delivered_ms, limit=limit)
