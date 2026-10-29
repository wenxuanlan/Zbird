"""Explicit business assembly; returns the existing Runtime, never installs it.

Supply study_connections.connection_scope(...) with all file/identity/durability
expectations. Existing schemas and frozen floor/W/budget/page policy belong to the
caller; construction opens nothing, loads no config and never chooses a sink.
"""
from contextlib import contextmanager
from contextvars import ContextVar

from . import study_inputs
from .study_runtime import Runtime


def create_runtime(*, connection_scope, owner_id, config_snapshot, round_id,
                   now_ms, committed_ms, master_uid, first_wait):
    """Wire real study callbacks to caller-owned observations and borrowed DB.

    config_snapshot(), now_ms(), committed_ms(), master_uid() and
    round_id(Stored) are trusted suppliers. first_wait(key, now_ms) explicitly
    chooses initial waiting policy. Config snapshots must be stable during use.
    Page times are observations BEFORE model execution, not commit wall time.

    Only input suppliers use config_snapshot; brain/LLM keeps its existing global
    model configuration and accounting. Caller must configure that environment
    separately. Product writes reuse BatchWrite, including its mirror outbox;
    legacy product timestamps/statistics and optional provenance remain unchanged.
    Use create_app(study_runtime=result) for explicit service ownership, and
    result.drain_outbox(sink=..., delivered_ms=..., limit=...) for manual delivery.
    No startup, schema installation, binding, recovery or drain occurs here.
    """
    for callback in (connection_scope, config_snapshot, round_id, now_ms,
                     committed_ms, master_uid, first_wait):
        if not callable(callback):
            raise TypeError('explicit trusted callable required')
    from . import brain, study

    business = ContextVar('study_assembly_business')

    @contextmanager
    def scope():
        with connection_scope() as connections:
            token = business.set(connections[1])
            try:
                yield connections
            finally:
                business.reset(token)

    def supply_round(current, *, force):
        return study_inputs.round_inputs(
            business.get(), current, cfg=config_snapshot(), round_id=round_id(current),
            now_ms=now_ms(), first_wait=first_wait, force=force)

    def supply_page(current, token):
        return study_inputs.page_inputs(
            business.get(), cfg=config_snapshot(), master_uid=master_uid(),
            now_ms=now_ms(), committed_ms=committed_ms())

    def owner_policy(conn):
        # Use the borrowed business DB, not a global connection or client identity.
        rows = conn.execute('SELECT uid FROM people WHERE is_master=1 ORDER BY last_seen_ms DESC').fetchall()
        actual = str(rows[0][0]) if len(rows) == 1 else ''
        configured = str(master_uid())
        return (actual if actual == configured else '', config_snapshot().get('learn_enabled'), now_ms())

    return Runtime(connection_scope=scope, owner_id=owner_id, owner_policy=owner_policy,
                   round_inputs=supply_round, page_inputs=supply_page,
                   render_page=study.render_page, ask_json=brain.ask_json,
                   request_products=study.request_products, apply_products=study._apply_products)
