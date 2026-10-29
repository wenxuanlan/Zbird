"""Pure, opt-in, single-owner scheduling values; no application imports or I/O.

The caller supplies a complete observation, adopts next_state BEFORE dispatch,
retains original PreparedPage by token, and serializes all transitions. Revision
comparison detects mismatched inputs, NOT real CAS: pure values cannot prevent
forks, forged values, or restart loss. No persistence or production defaults.
Wait time means eligibility for an opportunity, never successful completion.
"""
from dataclasses import dataclass, replace


def _int(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f'{name} must be an integer >= {minimum}')


def _text(value, name):
    if type(value) is not str or not value.strip():
        raise ValueError(f'{name} must be nonempty text')


def _cursor(value):
    if type(value) is not tuple or len(value) != 2:
        raise ValueError('cursor must be a (timestamp, id) tuple')
    for v in value:
        _int(v, 'cursor component')


@dataclass(frozen=True)
class Policy:
    policy_id: str
    max_wait_ms: int
    budget: int
    page_limit: int

    def __post_init__(self):
        _text(self.policy_id, 'policy_id')
        for key in ('max_wait_ms', 'budget', 'page_limit'):
            _int(getattr(self, key), key, 1)
        if self.page_limit > 1000:
            raise ValueError('page_limit exceeds 1000')


@dataclass(frozen=True)
class Candidate:
    where_key: str
    pending_count: int
    wait_since_ms: int | None
    min_turns: int
    cursor: tuple[int, int]

    def __post_init__(self):
        _text(self.where_key, 'where_key')
        _int(self.pending_count, 'pending_count')
        _int(self.min_turns, 'min_turns', 1)
        _cursor(self.cursor)
        if self.pending_count:
            _int(self.wait_since_ms, 'wait_since_ms')
        elif self.wait_since_ms is not None:
            raise ValueError('empty candidate requires wait_since_ms=None')


@dataclass(frozen=True)
class Token:
    epoch: str
    floor_ms: int
    policy: Policy
    round_id: int
    sequence: int
    where_key: str
    expected_cursor: tuple[int, int]

    def __post_init__(self):
        _text(self.epoch, 'epoch')
        _text(self.where_key, 'where_key')
        _int(self.floor_ms, 'floor_ms', 1)
        _int(self.round_id, 'round_id', 1)
        _int(self.sequence, 'sequence', 1)
        if type(self.policy) is not Policy:
            raise ValueError('Policy required')
        _cursor(self.expected_cursor)
        if self.expected_cursor < (self.floor_ms, 0):
            raise ValueError('cursor before floor')


@dataclass(frozen=True)
class Pending:
    token: Token
    unknown: bool

    def __post_init__(self):
        if type(self.token) is not Token or type(self.unknown) is not bool:
            raise ValueError('invalid Pending')


@dataclass(frozen=True)
class PlannerState:
    epoch: str
    floor_ms: int
    policy: Policy
    revision: int = 0
    round_id: int = 0
    last_now_ms: int = 0
    sequence: int = 0
    queue: tuple[str, ...] = ()
    waits: tuple[tuple[str, int], ...] = ()
    cursors: tuple[tuple[str, tuple[int, int]], ...] = ()
    served: tuple[str, ...] = ()
    pending: tuple[Pending, ...] = ()

    def __post_init__(self):
        _text(self.epoch, 'epoch')
        _int(self.floor_ms, 'floor_ms', 1)
        if type(self.policy) is not Policy:
            raise ValueError('Policy required')
        for key in ('revision', 'round_id', 'last_now_ms', 'sequence'):
            _int(getattr(self, key), key)
        for key in ('queue', 'waits', 'cursors', 'served', 'pending'):
            if type(getattr(self, key)) is not tuple:
                raise ValueError('state collections must be tuples')
        for keys in (self.queue, self.served):
            for key in keys:
                _text(key, 'where_key')
            if len(set(keys)) != len(keys):
                raise ValueError('duplicate state key')
        if not set(self.served) <= set(self.queue) or len(self.served) > self.policy.budget:
            raise ValueError('invalid served budget')
        for pairs in (self.waits, self.cursors):
            if any(type(p) is not tuple or len(p) != 2 for p in pairs):
                raise ValueError('invalid state pairs')
            keys = [p[0] for p in pairs]
            if any(type(k) is not str for k in keys) or len(set(keys)) != len(keys) or not set(keys) <= set(self.queue):
                raise ValueError('invalid state keys')
        for _, when in self.waits:
            _int(when, 'wait_since_ms')
            if when > self.last_now_ms:
                raise ValueError('future wait')
        for _, cursor in self.cursors:
            _cursor(cursor)
            if cursor < (self.floor_ms, 0):
                raise ValueError('cursor before floor')
        keys = []
        seqs = []
        for item in self.pending:
            if type(item) is not Pending:
                raise ValueError('Pending required')
            t = item.token
            if (t.epoch, t.floor_ms, t.policy) != (self.epoch, self.floor_ms, self.policy) or t.round_id > self.round_id or t.sequence > self.sequence:
                raise ValueError('token/state mismatch')
            if t.where_key not in self.queue or t.where_key not in dict(self.waits):
                raise ValueError('pending token missing backlog')
            if dict(self.cursors).get(t.where_key) != t.expected_cursor:
                raise ValueError('pending cursor mismatch')
            keys.append(t.where_key)
            seqs.append(t.sequence)
        if len(set(keys)) != len(keys) or len(set(seqs)) != len(seqs):
            raise ValueError('duplicate pending')
        if self.round_id == 0 and (self.sequence or self.served or self.pending):
            raise ValueError('unopened round')


@dataclass(frozen=True)
class Decision:
    where_key: str
    kind: str
    next_due_ms: int | None = None


@dataclass(frozen=True)
class RoundPlan:
    selected: tuple[Token, ...]
    next_state: PlannerState
    reasons: tuple[Decision, ...]
    next_due_ms: int | None


def _check(state, expected_revision, now_ms):
    if type(state) is not PlannerState:
        raise ValueError('PlannerState required')
    state.__post_init__()
    _int(expected_revision, 'expected_revision')
    _int(now_ms, 'now_ms')
    if expected_revision != state.revision:
        raise ValueError('revision mismatch')
    if now_ms < state.last_now_ms:
        raise ValueError('clock moved backwards')


def plan_round(candidates, state, *, complete_snapshot, epoch, floor_ms,
               policy, round_id, now_ms, expected_revision):
    """Reserve up to B dispatch slots, not model attempts or successes.

    Counts are exact cursor-after/floor-after row counts, not saturated estimates.
    Omission is NOT confirmed empty. Waits persist until an explicit zero-count
    candidate; continuous backlog must supply the unchanged caller-chosen start.
    rounds start at 1 and advance by exactly one; only the owner opens a round.
    """
    _check(state, expected_revision, now_ms)
    _text(epoch, 'epoch')
    _int(floor_ms, 'floor_ms', 1)
    _int(round_id, 'round_id', 1)
    if type(complete_snapshot) is not bool or not complete_snapshot:
        raise ValueError('explicit complete_snapshot=True required')
    if type(policy) is not Policy or (epoch, floor_ms, policy) != (state.epoch, state.floor_ms, state.policy):
        raise ValueError('epoch/floor/policy mismatch')
    if round_id not in (state.round_id, state.round_id + 1):
        raise ValueError('old or skipped round')
    if type(candidates) is not tuple or any(type(c) is not Candidate for c in candidates):
        raise ValueError('tuple of Candidate required')
    observations = {}
    for c in candidates:
        c.__post_init__()
        if c.where_key in observations:
            raise ValueError('duplicate candidate')
        if c.cursor < (floor_ms, 0) or (c.wait_since_ms is not None and c.wait_since_ms > now_ms):
            raise ValueError('cursor before floor or future wait')
        observations[c.where_key] = c
    queue = list(state.queue) + sorted(set(observations) - set(state.queue))
    waits, cursors = dict(state.waits), dict(state.cursors)
    pending = {p.token.where_key: p for p in state.pending}
    for key, c in observations.items():
        if key in pending:
            # Recovery, not a new observation, owns the original token's backlog.
            # A commit may have completed and new backlog may already exist.
            # Retain old cursor/wait; do not let this block unrelated chats.
            continue
        previous = cursors.get(key)
        if previous is not None and c.cursor < previous:
            raise ValueError('stale cursor')
        if c.pending_count:
            if key in waits and waits[key] != c.wait_since_ms:
                raise ValueError('continuous backlog wait changed')
            waits[key] = c.wait_since_ms
        else:
            waits.pop(key, None)
        cursors[key] = c.cursor
    served = list(state.served) if round_id == state.round_id else []
    selected, reasons, dues = [], [], []
    sequence = state.sequence
    for key in tuple(queue):
        c = observations.get(key)
        if key in pending:
            reasons.append(Decision(key, 'blocked'))
        elif c is None:
            reasons.append(Decision(key, 'unobserved'))
        elif not c.pending_count:
            reasons.append(Decision(key, 'empty'))
        elif c.pending_count < c.min_turns and now_ms < waits[key] + policy.max_wait_ms:
            due = waits[key] + policy.max_wait_ms
            dues.append(due)
            reasons.append(Decision(key, 'wait', due))
        elif key in served:
            reasons.append(Decision(key, 'served'))
        elif len(served) >= policy.budget:
            reasons.append(Decision(key, 'budget'))
        else:
            sequence += 1
            token = Token(epoch, floor_ms, policy, round_id, sequence, key, c.cursor)
            selected.append(token)
            served.append(key)
            pending[key] = Pending(token, False)
            queue.remove(key)
            queue.append(key)
            reasons.append(Decision(key, 'dispatch'))
    next_state = replace(state, revision=state.revision + 1, round_id=round_id,
                         last_now_ms=now_ms, sequence=sequence, queue=tuple(queue),
                         waits=tuple(sorted(waits.items())), cursors=tuple(sorted(cursors.items())),
                         served=tuple(served), pending=tuple(pending.values()))
    return RoundPlan(tuple(selected), next_state, tuple(reasons), min(dues) if dues else None)


def settle(state, token, *, outcome, now_ms, expected_revision):
    """Settle only the exact outstanding token, including prior-round unknowns.

    Unknown accepts only receipt_replayed or confirmed_not_committed. The latter
    is explicit caller recovery authorization: old execution ended, connection
    healthy, and state/source/cursor revalidated. A receipt miss is NOT evidence
    of rollback. This pure function cannot perform or certify those checks.
    No cursor is advanced here; a fresh authoritative observation supplies it.
    """
    _check(state, expected_revision, now_ms)
    if type(token) is not Token:
        raise ValueError('Token required')
    token.__post_init__()
    if type(outcome) is not str:
        raise ValueError('outcome must be text')
    item = next((p for p in state.pending if p.token == token), None)
    if item is None:
        raise ValueError('unknown, stale or already settled token')
    allowed = ('receipt_replayed', 'confirmed_not_committed') if item.unknown else (
        'committed', 'receipt_replayed', 'model_failed', 'commit_unknown',
        'precondition_failed', 'invalid_input', 'no_input')
    if outcome not in allowed:
        raise ValueError('outcome requires explicit unknown recovery')
    remaining = tuple(p for p in state.pending if p != item)
    if outcome == 'commit_unknown':
        remaining += (Pending(token, True),)
    return replace(state, revision=state.revision + 1, last_now_ms=now_ms, pending=remaining)
