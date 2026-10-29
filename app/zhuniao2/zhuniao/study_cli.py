"""Explicit CLI opt-in for already initialized study databases; never installs.

--study-persistent takes a JSON object, NOT a filename. It contains no credentials.
W/budget/page values are expectations of the frozen store, not a second policy.
first_wait='first-observation' starts a new backlog's W clock when first seen;
persisted continuous waits survive restarts. No historical waiting age is inferred.
One invocation opens the next scheduling round; outer scheduler cadence still applies.
No recovery, replay, migration or outbox delivery is performed.
"""
from contextlib import contextmanager
from pathlib import Path

from . import study_assembly, study_connections, study_store
from .study_plan import Policy


def create_runtime(options, *, config_snapshot, now_ms):
    required = {
        'store_path', 'business_path', 'expected_epoch', 'expected_floor_ms',
        'expected_source_policy', 'store_journal_mode', 'store_synchronous',
        'business_journal_mode', 'business_synchronous', 'owner_id',
        'expected_policy', 'retention_policy', 'first_wait',
    }
    if type(options) is not dict or set(options) != required:
        raise ValueError('study options require exactly: ' + ', '.join(sorted(required)))
    if options['retention_policy'] != 'retain_all':
        raise ValueError('explicit retain_all acceptance required')
    if options['first_wait'] != 'first-observation':
        raise ValueError('explicit first_wait=first-observation required')
    policy = options['expected_policy']
    if type(policy) is not dict or set(policy) != {'policy_id', 'max_wait_ms', 'budget', 'page_limit'}:
        raise ValueError('complete expected_policy required')
    expected = Policy(**policy)
    factory = study_connections.connection_scope(**{
        key: options[key] for key in required - {
            'owner_id', 'expected_policy', 'retention_policy', 'first_wait'}})

    @contextmanager
    def scope():
        # Products borrow this DB; all other service readers must target it too.
        if not Path(options['business_path']).samefile(config_snapshot().db_file):
            raise ValueError('study business database differs from service database')
        with factory() as (s, b):
            if study_store.load(s).envelope.state.policy != expected:
                raise ValueError('frozen study policy mismatch')
            yield s, b

    runtime = study_assembly.create_runtime(
        connection_scope=scope, owner_id=options['owner_id'],
        config_snapshot=config_snapshot,
        round_id=lambda current: current.envelope.state.round_id + 1,
        now_ms=now_ms, committed_ms=now_ms,
        master_uid=lambda: config_snapshot().master_id,
        first_wait=lambda key, now: now)
    # Fail before constructing/starting the app, not at the first scheduler tick.
    with scope():
        pass
    return runtime
