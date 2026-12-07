"""Compatibility guard for the retired production learning assembly."""


def create_runtime(*, connection_scope, owner_id, config_snapshot, round_id,
                   now_ms, committed_ms, master_uid, first_wait):
    """Do not assemble the retired independent-model pipeline or call any suppliers."""
    raise RuntimeError('旧独立分页学习已退役；请使用每日记忆整理。')
