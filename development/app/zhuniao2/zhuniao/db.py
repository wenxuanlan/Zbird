"""竹鸟2.0 数据层：SQLite + JSONL 兼容层。

设计要点
- 单文件 SQLite（WAL）：服务进程（界面 + 大脑 + 工具）与署理线程（记忆提炼/任务执行）
  共享一份状态。2.0 没有内圈/外圈之分。
- 所有建表 / 加列都走 SCHEMA_STATEMENTS + user_version 迁移，幂等可重放。
- 每次写库同时镜像一份 JSONL 到 data/mirror/*.jsonl。
"""

from __future__ import annotations

from .study_batch import BatchWrite
from .profile_entries import CLASSIFICATION_SQL

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import get_config
from .paths import get_paths

# --------------------------------------------------------------------------
# 表结构
# --------------------------------------------------------------------------

DAILY_READ_COVERAGE = 'daily_read_coverage_v1'

SCHEMA_STATEMENTS: tuple[str, ...] = (
    # 仅存通过收件策略后的展示包，不存执行授权。通知、阅读、处理、外发相互独立。
    """
    CREATE TABLE IF NOT EXISTS chat_inbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        where_key TEXT NOT NULL,
        history_id INTEGER NOT NULL DEFAULT 0,
        at_me INTEGER NOT NULL,
        packet TEXT NOT NULL,
        notified INTEGER NOT NULL DEFAULT 0,
        seen INTEGER NOT NULL DEFAULT 0,
        processed INTEGER NOT NULL DEFAULT 0,
        delivery TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_inbox_window ON chat_inbox(where_key,id)",
    "CREATE INDEX IF NOT EXISTS ix_inbox_unread ON chat_inbox(where_key,id) WHERE seen=0",
    "CREATE INDEX IF NOT EXISTS ix_inbox_unfinished ON chat_inbox(where_key,id) WHERE processed=0",
    # ---------- 元信息 ----------
    """
    CREATE TABLE IF NOT EXISTS meta (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL DEFAULT '',
        updated_ms INTEGER NOT NULL DEFAULT 0
    )
    """,
    # 仅用于唯一的跨窗活动经历。替换、归档和恢复会在同一事务内重建两表。
    """CREATE TABLE IF NOT EXISTS shared_context_segments (
        revision INTEGER PRIMARY KEY,
        messages TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS shared_context_calls (
        call_id TEXT PRIMARY KEY
    ) WITHOUT ROWID""",
    # 联想词：触发词/解释/本机来源锚点。正文不存本表，来源只按 id 由主人显式打开。
    """CREATE TABLE IF NOT EXISTS association_words (
        id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'glossary',
        term TEXT NOT NULL,
        aliases_json TEXT NOT NULL,
        explanation TEXT NOT NULL,
        recall_query TEXT NOT NULL DEFAULT '',
        source_path TEXT NOT NULL DEFAULT '',
        anchor TEXT NOT NULL DEFAULT '',
        file_size INTEGER NOT NULL,
        file_mtime_ns INTEGER NOT NULL,
        file_dev INTEGER NOT NULL DEFAULT 0,
        file_ino INTEGER NOT NULL DEFAULT 0,
        created_ms INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL
    )""",
    # ---------- 独立候选收图池（保留后才进入 faces） ----------
    """
    CREATE TABLE IF NOT EXISTS face_pool (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_key TEXT NOT NULL UNIQUE,
        source_file TEXT NOT NULL DEFAULT '',
        where_key TEXT NOT NULL DEFAULT '',
        from_who TEXT NOT NULL DEFAULT '',
        from_name TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL DEFAULT '',
        local_file TEXT NOT NULL DEFAULT '',
        fingerprint TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK(status IN ('queued','pending','kept','declined','failed')),
        created_ms INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        face_id INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_retry_ms INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_face_pool_fingerprint ON face_pool(fingerprint) WHERE fingerprint<>''",
    "CREATE INDEX IF NOT EXISTS idx_face_pool_status ON face_pool(status, next_retry_ms, id)",
    # ---------- 人物 ----------
    """
    CREATE TABLE IF NOT EXISTS people (
        uid           TEXT PRIMARY KEY,
        name          TEXT NOT NULL DEFAULT '',
        nickname      TEXT NOT NULL DEFAULT '',
        call_name     TEXT NOT NULL DEFAULT '',
        aliases       TEXT NOT NULL DEFAULT '[]',
        traits        TEXT NOT NULL DEFAULT '[]',
        facts         TEXT NOT NULL DEFAULT '[]',
        topics        TEXT NOT NULL DEFAULT '[]',
        pending       TEXT NOT NULL DEFAULT '[]',
        interactions  INTEGER NOT NULL DEFAULT 0,
        first_seen_ms INTEGER NOT NULL DEFAULT 0,
        last_seen_ms  INTEGER NOT NULL DEFAULT 0,
        is_master     INTEGER NOT NULL DEFAULT 0,
        relation      TEXT NOT NULL DEFAULT '群友',
        note          TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_people_last ON people(last_seen_ms DESC)",
    # ---------- 人物正文：只追加版本，旧账不回填，当前状态由各 id 最新版本决定 ----------
    """
    CREATE TABLE IF NOT EXISTS person_book (
        id          TEXT NOT NULL,
        version     INTEGER NOT NULL,
        uid         TEXT NOT NULL,
        where_key   TEXT NOT NULL,
        title       TEXT NOT NULL,
        content     TEXT NOT NULL,
        action      TEXT NOT NULL,
        basis       TEXT NOT NULL,
        reason      TEXT NOT NULL DEFAULT '',
        period      TEXT NOT NULL DEFAULT '',
        local_only  INTEGER NOT NULL DEFAULT 0,
        consent     INTEGER NOT NULL DEFAULT 0,
        task_id     TEXT NOT NULL DEFAULT '',
        actor       TEXT NOT NULL,
        ts_ms       INTEGER NOT NULL,
        evidence    TEXT NOT NULL DEFAULT '[]',
        memory_refs TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY(id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_person_book_uid ON person_book(uid,where_key)",
    "CREATE INDEX IF NOT EXISTS idx_person_book_scope ON person_book(where_key,uid)",
    "CREATE INDEX IF NOT EXISTS idx_person_book_local ON person_book(id) WHERE local_only=1",
    "CREATE INDEX IF NOT EXISTS idx_person_book_links ON person_book(uid,where_key) WHERE memory_refs<>'[]'",
    # ---------- 会话 ----------
    """
    CREATE TABLE IF NOT EXISTS chats (
        where_key TEXT PRIMARY KEY,
        kind      TEXT NOT NULL DEFAULT '',
        target_id TEXT NOT NULL DEFAULT '',
        name      TEXT NOT NULL DEFAULT '',
        first_ms  INTEGER NOT NULL DEFAULT 0,
        last_ms   INTEGER NOT NULL DEFAULT 0,
        msg_count INTEGER NOT NULL DEFAULT 0,
        bot_count INTEGER NOT NULL DEFAULT 0,
        meta      TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chats_last ON chats(last_ms DESC)",
    # ---------- 聊天流水 ----------
    """
    CREATE TABLE IF NOT EXISTS messages (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms     INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        who_id    TEXT NOT NULL DEFAULT '',
        who_name  TEXT NOT NULL DEFAULT '',
        text      TEXT NOT NULL DEFAULT '',
        is_bot    INTEGER NOT NULL DEFAULT 0,
        is_master INTEGER NOT NULL DEFAULT 0,
        mentions_bot INTEGER NOT NULL DEFAULT 0,
        raw       TEXT NOT NULL DEFAULT '{}',
        dedup     TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_msg_where_ts ON messages(where_key, ts_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_msg_ts ON messages(ts_ms DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_msg_dedup ON messages(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_msg_who ON messages(who_id, ts_ms DESC)",
    # ---------- 记忆 ----------
    """
    CREATE TABLE IF NOT EXISTS memories (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms       INTEGER NOT NULL,
        kind        TEXT NOT NULL DEFAULT '长期',
        where_key   TEXT NOT NULL DEFAULT '',
        subject     TEXT NOT NULL DEFAULT '',
        content     TEXT NOT NULL DEFAULT '',
        importance  INTEGER NOT NULL DEFAULT 3,
        source      TEXT NOT NULL DEFAULT '',
        expires_ms  INTEGER,
        tags        TEXT NOT NULL DEFAULT '[]',
        extra       TEXT NOT NULL DEFAULT '{}',
        use_count   INTEGER NOT NULL DEFAULT 0,
        last_used_ms INTEGER NOT NULL DEFAULT 0,
        dedup       TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_mem_dedup ON memories(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind, ts_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_mem_where ON memories(where_key, ts_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS memory_revisions (
        kind          TEXT NOT NULL,
        rid           INTEGER NOT NULL,
        revision      TEXT NOT NULL,
        next_revision TEXT NOT NULL,
        before_fields TEXT NOT NULL,
        after_fields  TEXT NOT NULL,
        actor         TEXT NOT NULL,
        action        TEXT NOT NULL,
        reason        TEXT NOT NULL,
        ts_ms         INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_revisions ON memory_revisions(kind,rid)",
    # ---------- 语料（学到的知识/说法） ----------
    """
    CREATE TABLE IF NOT EXISTS corpus (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms       INTEGER NOT NULL,
        section     TEXT NOT NULL DEFAULT '杂',
        topic       TEXT NOT NULL DEFAULT '',
        content     TEXT NOT NULL DEFAULT '',
        source      TEXT NOT NULL DEFAULT '',
        weight      INTEGER NOT NULL DEFAULT 3,
        use_count   INTEGER NOT NULL DEFAULT 0,
        last_used_ms INTEGER NOT NULL DEFAULT 0,
        tags        TEXT NOT NULL DEFAULT '[]',
        dedup       TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_corpus_dedup ON corpus(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_corpus_section ON corpus(section, ts_ms DESC)",
    # ---------- 人物七栏目分类（与独立旧库 writer 共用同一结构） ----------
    CLASSIFICATION_SQL.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1),
    # ---------- 印象 ----------
    """
    CREATE TABLE IF NOT EXISTS impressions (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        who      TEXT NOT NULL DEFAULT '',
        nickname TEXT NOT NULL DEFAULT '',
        kind     TEXT NOT NULL DEFAULT '印象',
        content  TEXT NOT NULL DEFAULT '',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_imp_dedup ON impressions(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_imp_who ON impressions(who, ts_ms DESC)",
    # ---------- 任务 ----------
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        tid          TEXT NOT NULL UNIQUE,
        goal         TEXT NOT NULL DEFAULT '',
        next_step    TEXT NOT NULL DEFAULT '',
        where_key    TEXT NOT NULL DEFAULT '',
        who          TEXT NOT NULL DEFAULT '',
        created_ms   INTEGER NOT NULL DEFAULT 0,
        updated_ms   INTEGER NOT NULL DEFAULT 0,
        status       TEXT NOT NULL DEFAULT '在干',
        self_continue INTEGER NOT NULL DEFAULT 0,
        resumes      INTEGER NOT NULL DEFAULT 0,
        steps        INTEGER NOT NULL DEFAULT 0,
        result       TEXT NOT NULL DEFAULT '',
        fail_reason  TEXT NOT NULL DEFAULT '',
        priority     INTEGER NOT NULL DEFAULT 2,
        engine       TEXT NOT NULL DEFAULT 'llm',
        done_ms      INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_where ON tasks(where_key, updated_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS task_steps (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        tid    TEXT NOT NULL,
        n      INTEGER NOT NULL,
        tool   TEXT NOT NULL DEFAULT '',
        args   TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT '',
        ts     TEXT NOT NULL DEFAULT '',
        ts_ms  INTEGER NOT NULL DEFAULT 0,
        ok     INTEGER NOT NULL DEFAULT 1
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_steps_tid ON task_steps(tid, n)",
    # ---------- 表情包 ----------
    """
    CREATE TABLE IF NOT EXISTS faces (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms       INTEGER NOT NULL,
        from_who    TEXT NOT NULL DEFAULT '',
        where_key   TEXT NOT NULL DEFAULT '',
        summary     TEXT NOT NULL DEFAULT '',
        emoji_key   TEXT NOT NULL DEFAULT '',
        emoji_id    TEXT NOT NULL DEFAULT '',
        package_id  TEXT NOT NULL DEFAULT '',
        local_file  TEXT NOT NULL DEFAULT '',
        brand       TEXT NOT NULL DEFAULT '',
        reason      TEXT NOT NULL DEFAULT '',
        fingerprint TEXT NOT NULL DEFAULT '',
        status      TEXT NOT NULL DEFAULT '候选',
        score       REAL NOT NULL DEFAULT 0,
        tags        TEXT NOT NULL DEFAULT '[]',
        use_count   INTEGER NOT NULL DEFAULT 0,
        last_used_ms INTEGER NOT NULL DEFAULT 0,
        looked_ms   INTEGER NOT NULL DEFAULT 0,
        dedup       TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_face_dedup ON faces(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_face_status ON faces(status, score DESC)",
    # ---------- 图库 ----------
    """
    CREATE TABLE IF NOT EXISTS gallery (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        file     TEXT NOT NULL DEFAULT '',
        from_who TEXT NOT NULL DEFAULT '',
        reason   TEXT NOT NULL DEFAULT '',
        kind     TEXT NOT NULL DEFAULT '图',
        size     INTEGER NOT NULL DEFAULT 0,
        sha256   TEXT NOT NULL DEFAULT '',
        tags     TEXT NOT NULL DEFAULT '[]',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_gallery_dedup ON gallery(dedup)",
    # ---------- 聊天里收到的图（存表情包用）----------
    """
    CREATE TABLE IF NOT EXISTS chat_images (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        who_id   TEXT NOT NULL DEFAULT '',
        who_name TEXT NOT NULL DEFAULT '',
        url      TEXT NOT NULL DEFAULT '',
        saved    INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chatimg_where ON chat_images(where_key, ts_ms DESC)",
    # ---------- 日记 ----------
    """
    CREATE TABLE IF NOT EXISTS diary (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms   INTEGER NOT NULL,
        mood    TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '',
        tags    TEXT NOT NULL DEFAULT '[]',
        dedup   TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_diary_dedup ON diary(dedup)",
    # ---------- 群事件 ----------
    """
    CREATE TABLE IF NOT EXISTS group_events (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        group_id TEXT NOT NULL DEFAULT '',
        event    TEXT NOT NULL DEFAULT '',
        present  TEXT NOT NULL DEFAULT '[]',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_gevent_dedup ON group_events(dedup)",
    # ---------- 追番 ----------
    """
    CREATE TABLE IF NOT EXISTS anime (
        date       TEXT PRIMARY KEY,
        weekday    TEXT NOT NULL DEFAULT '',
        items      TEXT NOT NULL DEFAULT '[]',
        fetched_ms INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS anime_shows (
        id        TEXT PRIMARY KEY,
        name      TEXT NOT NULL DEFAULT '',
        name_cn   TEXT NOT NULL DEFAULT '',
        weekday   TEXT NOT NULL DEFAULT '',
        air_time  TEXT NOT NULL DEFAULT '',
        eps       INTEGER NOT NULL DEFAULT 0,
        url       TEXT NOT NULL DEFAULT '',
        watching  INTEGER NOT NULL DEFAULT 0,
        updated_ms INTEGER NOT NULL DEFAULT 0
    )
    """,
    # ---------- 轮次样本 ----------
    """
    CREATE TABLE IF NOT EXISTS turns (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms     INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        who       TEXT NOT NULL DEFAULT '',
        text      TEXT NOT NULL DEFAULT '',
        reply     TEXT NOT NULL DEFAULT '',
        score     REAL NOT NULL DEFAULT 0,
        tags      TEXT NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turns_where ON turns(where_key, ts_ms DESC)",
    # ---------- 经验层 ----------
    """
    CREATE TABLE IF NOT EXISTS experiences (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        kind     TEXT NOT NULL DEFAULT '观察',
        title    TEXT NOT NULL DEFAULT '',
        body     TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        status   TEXT NOT NULL DEFAULT '待验证',
        tags     TEXT NOT NULL DEFAULT '[]',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_exp_dedup ON experiences(dedup)",
    # ---------- 后台作业 ----------
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        jid       TEXT NOT NULL UNIQUE,
        ts_ms     INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL DEFAULT 0,
        task      TEXT NOT NULL DEFAULT '',
        where_key TEXT NOT NULL DEFAULT '',
        status    TEXT NOT NULL DEFAULT '在干',
        engine    TEXT NOT NULL DEFAULT 'llm',
        result    TEXT NOT NULL DEFAULT '',
        rounds    INTEGER NOT NULL DEFAULT 0,
        seconds   INTEGER NOT NULL DEFAULT 0,
        log_file  TEXT NOT NULL DEFAULT '',
        pid       INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, ts_ms DESC)",
    # ---------- 主人约束 ----------
    """
    CREATE TABLE IF NOT EXISTS master_rules (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        rule     TEXT NOT NULL DEFAULT '',
        kind     TEXT NOT NULL DEFAULT '约束',
        active   INTEGER NOT NULL DEFAULT 1,
        source   TEXT NOT NULL DEFAULT '',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_rule_dedup ON master_rules(dedup)",
    # ---------- 主动发言记录 ----------
    """
    CREATE TABLE IF NOT EXISTS proactive (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms     INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        reason    TEXT NOT NULL DEFAULT '',
        text      TEXT NOT NULL DEFAULT '',
        ok        INTEGER NOT NULL DEFAULT 1
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_proactive_where ON proactive(where_key, ts_ms DESC)",
    # ---------- 知识（主人教的） ----------
    """
    CREATE TABLE IF NOT EXISTS knowledge (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        question TEXT NOT NULL DEFAULT '',
        answer   TEXT NOT NULL DEFAULT '',
        where_key TEXT NOT NULL DEFAULT '',
        taught_by TEXT NOT NULL DEFAULT '',
        hits     INTEGER NOT NULL DEFAULT 0,
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_know_dedup ON knowledge(dedup)",
    # ---------- 搜索缓存（web_search 的结果，单独放，别混进「教过的问答」） ----------
    """
    CREATE TABLE IF NOT EXISTS search_cache (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        query    TEXT NOT NULL,
        engine   TEXT NOT NULL DEFAULT '',
        results  TEXT NOT NULL DEFAULT '',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_search_dedup ON search_cache(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_search_ts ON search_cache(ts_ms DESC)",
    # ---------- 知识库（长条目；和 knowledge 一问一答互补） ----------
    """
    CREATE TABLE IF NOT EXISTS kb (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        title    TEXT NOT NULL DEFAULT '',
        body     TEXT NOT NULL DEFAULT '',
        source   TEXT NOT NULL DEFAULT '',
        tags     TEXT NOT NULL DEFAULT '',
        where_key TEXT NOT NULL DEFAULT '',
        hits     INTEGER NOT NULL DEFAULT 0,
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_kb_dedup ON kb(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_kb_ts ON kb(ts_ms DESC)",
    # ---------- 屏蔽名单（她这边不接谁的话；QQ 层没有拉黑接口） ----------
    """
    CREATE TABLE IF NOT EXISTS mutes (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        who_id   TEXT NOT NULL DEFAULT '',
        note     TEXT NOT NULL DEFAULT '',
        by_who   TEXT NOT NULL DEFAULT '',
        dedup    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_mutes_dedup ON mutes(dedup)",
    "CREATE INDEX IF NOT EXISTS idx_mutes_where ON mutes(where_key)",
    # ---------- 别人委托她办的事（小活自办 / 大活问主人 / 红线拒） ----------
    """
    CREATE TABLE IF NOT EXISTS commissions (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms     INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        who_id    TEXT NOT NULL DEFAULT '',
        who_name  TEXT NOT NULL DEFAULT '',
        ask       TEXT NOT NULL DEFAULT '',
        kind      TEXT NOT NULL DEFAULT '',
        status    TEXT NOT NULL DEFAULT '待批',
        reason    TEXT NOT NULL DEFAULT '',
        decided_ms INTEGER NOT NULL DEFAULT 0,
        result    TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_comm_status ON commissions(status, ts_ms DESC)",
    # ---------- 工具调用审计 ----------
    """
    CREATE TABLE IF NOT EXISTS tool_calls (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms    INTEGER NOT NULL,
        where_key TEXT NOT NULL DEFAULT '',
        who      TEXT NOT NULL DEFAULT '',
        tool     TEXT NOT NULL DEFAULT '',
        args     TEXT NOT NULL DEFAULT '',
        ok       INTEGER NOT NULL DEFAULT 1,
        ms       INTEGER NOT NULL DEFAULT 0,
        result   TEXT NOT NULL DEFAULT '',
        error    TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_ts ON tool_calls(ts_ms DESC)",
    # ---------- 每日统计 ----------
    """
    CREATE TABLE IF NOT EXISTS stats_daily (
        date     TEXT PRIMARY KEY,
        msgs_in  INTEGER NOT NULL DEFAULT 0,
        replies  INTEGER NOT NULL DEFAULT 0,
        proactive INTEGER NOT NULL DEFAULT 0,
        faces    INTEGER NOT NULL DEFAULT 0,
        tasks_done INTEGER NOT NULL DEFAULT 0,
        tools    INTEGER NOT NULL DEFAULT 0,
        learnings INTEGER NOT NULL DEFAULT 0,
        tokens   INTEGER NOT NULL DEFAULT 0,
        extra    TEXT NOT NULL DEFAULT '{}'
    )
    """,
    # ---------- 记忆向量（A_memorix 思路的落库投影：语义召回的 embedding 缓存）----------
    """
    CREATE TABLE IF NOT EXISTS mem_vec (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        kind      TEXT NOT NULL,            -- 来源表：memories（以后可扩 impressions/diary）
        rid       INTEGER NOT NULL,         -- 来源行 id
        model     TEXT NOT NULL,            -- 嵌入模型（换模型=整批作废重嵌）
        text_hash TEXT NOT NULL,            -- 内容哈希（内容变了自动重嵌）
        dim       INTEGER NOT NULL,         -- 向量维度
        vector    BLOB NOT NULL,            -- float32 小端
        ts_ms     INTEGER NOT NULL,
        UNIQUE(kind, rid)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mem_vec_kind ON mem_vec(kind, model)",
    # ---------- 她自己的两类个人笔记（网上冲浪见闻 / 自己的回忆）----------
    # 独立表：不进 memories/corpus/people/diary，现有学习器就不会把它们当事实或人物特征提炼。
    """
    CREATE TABLE IF NOT EXISTS activity_notes (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        kind       TEXT NOT NULL CHECK(kind IN ('surf','self')),
        created_ms INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL,
        session_id TEXT NOT NULL DEFAULT '',
        title      TEXT NOT NULL DEFAULT '',
        content    TEXT NOT NULL,
        sources    TEXT NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_activity_notes_kind ON activity_notes(kind, created_ms DESC)",
    # ---------- 意向：正文版本、关联及前瞻条件；关联不改变人物或委托 ----------
    """
    CREATE TABLE IF NOT EXISTS intentions (
        id           TEXT PRIMARY KEY NOT NULL,
        revision     INTEGER NOT NULL CHECK(revision > 0),
        state        TEXT NOT NULL CHECK(state IN ('active','paused','closed')),
        title        TEXT NOT NULL,
        body         TEXT NOT NULL,
        reason       TEXT NOT NULL,
        next_thought TEXT NOT NULL,
        created_ms   INTEGER NOT NULL,
        updated_ms   INTEGER NOT NULL,
        source       TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intentions_created ON intentions(created_ms DESC,id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_intentions_state ON intentions(state,created_ms DESC,id DESC)",
    """
    CREATE TABLE IF NOT EXISTS intention_versions (
        id         TEXT NOT NULL REFERENCES intentions(id),
        revision   INTEGER NOT NULL,
        snapshot   TEXT NOT NULL,
        reason     TEXT NOT NULL,
        source     TEXT NOT NULL,
        updated_ms INTEGER NOT NULL,
        PRIMARY KEY(id,revision)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS intention_links (
        id       TEXT NOT NULL,
        revision INTEGER NOT NULL,
        position INTEGER NOT NULL,
        kind     TEXT NOT NULL CHECK(kind IN ('person','task','memory','source','space')),
        ref      TEXT NOT NULL,
        PRIMARY KEY(id,revision,kind,ref),
        FOREIGN KEY(id,revision) REFERENCES intention_versions(id,revision)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intention_links_ref ON intention_links(kind,ref,id,revision)",
    """
    CREATE TABLE IF NOT EXISTS intention_conditions (
        id           TEXT NOT NULL,
        revision     INTEGER NOT NULL,
        position     INTEGER NOT NULL,
        condition_id TEXT NOT NULL,
        kind         TEXT NOT NULL CHECK(kind IN ('time','person','context','event','absence')),
        spec         TEXT NOT NULL,
        next_due_ms  INTEGER,
        PRIMARY KEY(id,revision,condition_id),
        FOREIGN KEY(id,revision) REFERENCES intention_versions(id,revision)
    )
    """,
    """CREATE INDEX IF NOT EXISTS idx_intention_due ON intention_conditions(next_due_ms,id,revision)
       WHERE next_due_ms IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_intention_person
       ON intention_conditions(json_extract(spec,'$.uid'),id,revision) WHERE kind='person'""",
    # 发生键跨修订唯一。一次交模只标记本批实际入选的事件，处置另记。
    """
    CREATE TABLE IF NOT EXISTS intention_events (
        event_id       TEXT PRIMARY KEY NOT NULL,
        id             TEXT NOT NULL,
        revision       INTEGER NOT NULL,
        condition_id   TEXT NOT NULL,
        occurrence_key TEXT NOT NULL,
        evidence_ref   TEXT NOT NULL,
        due_ms         INTEGER NOT NULL,
        scope          TEXT NOT NULL DEFAULT '',
        status         TEXT NOT NULL CHECK(status IN ('pending','claimed','seen','unknown','invalid')),
        batch_id       TEXT NOT NULL DEFAULT '',
        submitted_ms   INTEGER,
        request_id     TEXT NOT NULL DEFAULT '',
        disposition    TEXT NOT NULL DEFAULT '',
        updated_ms     INTEGER NOT NULL,
        UNIQUE(id,condition_id,occurrence_key),
        FOREIGN KEY(id,revision,condition_id)
            REFERENCES intention_conditions(id,revision,condition_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intention_pending ON intention_events(status,scope,due_ms,event_id)",
    "CREATE INDEX IF NOT EXISTS idx_intention_batch ON intention_events(batch_id,status)",
    "CREATE INDEX IF NOT EXISTS idx_intention_recent ON intention_events(id,due_ms DESC)",
    # 同一批可有两个阅读主题；提醒交模与阅读结果是不同事实，不存正文。
    """
    CREATE TABLE IF NOT EXISTS routine_runs (
        event_id TEXT PRIMARY KEY REFERENCES intention_events(event_id),
        batch_id TEXT NOT NULL,
        status TEXT NOT NULL,
        ts_ms INTEGER NOT NULL,
        remaining INTEGER,
        changes INTEGER,
        shared INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intention_routine_batch ON routine_runs(batch_id,status)",
    # 仅在明确关联汇报时登记。进程中断留下的 sending 也是未确认，不能自动重发。
    """
    CREATE TABLE IF NOT EXISTS commitment_reports (
        event_id   TEXT PRIMARY KEY NOT NULL REFERENCES intention_events(event_id),
        status     TEXT NOT NULL CHECK(status IN ('sending','confirmed','unknown','partial','not_sent')),
        updated_ms INTEGER NOT NULL
    )
    """,
    # 当前意向版本可以在文字修订后前进；规则版本仅在观察方法本身修订时增加。
    """
    CREATE TABLE IF NOT EXISTS observations (
        observation_id TEXT PRIMARY KEY NOT NULL,
        rule_revision  INTEGER NOT NULL,
        id             TEXT NOT NULL,
        revision       INTEGER NOT NULL,
        condition_id   TEXT NOT NULL,
        state          TEXT NOT NULL CHECK(state IN ('active','paused')),
        source_ref     TEXT NOT NULL,
        workspace_key  TEXT NOT NULL,
        script_path    TEXT NOT NULL,
        script_version TEXT NOT NULL,
        program        TEXT NOT NULL,
        mode           TEXT NOT NULL CHECK(mode IN ('fact','semantic')),
        interval_ms    INTEGER NOT NULL CHECK(interval_ms > 0),
        next_due_ms    INTEGER,
        initial        INTEGER NOT NULL,
        baseline       TEXT,
        last_success_ms INTEGER,
        failure_count  INTEGER NOT NULL DEFAULT 0,
        last_error     TEXT NOT NULL DEFAULT '',
        series         INTEGER NOT NULL,
        delivery_from  INTEGER NOT NULL,
        transition     INTEGER NOT NULL DEFAULT 0,
        source         TEXT NOT NULL,
        context_id     TEXT NOT NULL,
        created_ms     INTEGER NOT NULL,
        updated_ms     INTEGER NOT NULL,
        FOREIGN KEY(id,revision,condition_id)
            REFERENCES intention_conditions(id,revision,condition_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_observation_intention_due ON observations(state,workspace_key,next_due_ms)",
    "CREATE INDEX IF NOT EXISTS idx_observation_intention_id ON observations(id,revision,condition_id)",
    """
    CREATE TABLE IF NOT EXISTS observation_versions (
        observation_id TEXT NOT NULL REFERENCES observations(observation_id),
        rule_revision  INTEGER NOT NULL,
        snapshot       TEXT NOT NULL,
        source         TEXT NOT NULL,
        context_id     TEXT NOT NULL,
        updated_ms     INTEGER NOT NULL,
        PRIMARY KEY(observation_id,rule_revision)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS observation_runs (
        run_id         TEXT PRIMARY KEY NOT NULL,
        observation_id TEXT NOT NULL,
        rule_revision  INTEGER NOT NULL,
        id             TEXT NOT NULL,
        revision       INTEGER NOT NULL,
        condition_id   TEXT NOT NULL,
        series         INTEGER NOT NULL,
        scheduled_ms   INTEGER NOT NULL,
        started_ms     INTEGER NOT NULL,
        finished_ms    INTEGER,
        elapsed_ms     INTEGER,
        interval_ms    INTEGER NOT NULL,
        status         TEXT NOT NULL,
        value          TEXT,
        diff           TEXT,
        error          TEXT NOT NULL DEFAULT '',
        event_id       TEXT NOT NULL DEFAULT '',
        UNIQUE(observation_id,rule_revision,scheduled_ms),
        FOREIGN KEY(observation_id,rule_revision)
            REFERENCES observation_versions(observation_id,rule_revision)
    )
    """,
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_observation_inflight ON observation_runs(observation_id)
       WHERE status='running'""",
    "CREATE INDEX IF NOT EXISTS idx_observation_history ON observation_runs(observation_id,series,finished_ms)",
    """CREATE INDEX IF NOT EXISTS idx_observation_material
       ON observation_runs(observation_id,series,rule_revision,scheduled_ms) WHERE value IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_observation_event ON observation_runs(event_id)
       WHERE event_id!=''""",
    # 个人技能：最新修订与可复用的已验证版本分开；观察只引用明确的版本。
    """
    CREATE TABLE IF NOT EXISTS personal_skills (
        skill_id          TEXT PRIMARY KEY NOT NULL,
        revision          INTEGER NOT NULL CHECK(revision > 0),
        state             TEXT NOT NULL CHECK(state IN ('active','disabled')),
        selected_revision INTEGER CHECK(selected_revision BETWEEN 1 AND revision)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_versions (
        skill_id     TEXT NOT NULL REFERENCES personal_skills(skill_id),
        revision     INTEGER NOT NULL CHECK(revision > 0),
        title        TEXT NOT NULL,
        purpose      TEXT NOT NULL,
        scene        TEXT NOT NULL,
        dependencies TEXT NOT NULL,
        verification TEXT NOT NULL CHECK(verification IN ('passed','failed','notes','unknown')),
        result       TEXT NOT NULL,
        source       TEXT NOT NULL,
        updated_ms   INTEGER NOT NULL,
        snapshot     TEXT NOT NULL,
        PRIMARY KEY(skill_id,revision)
    )
    """,
    # 技能：来源独立，只有判断点可以显式恢复，外部动作的登记与回执各自提交。
    """
    CREATE TABLE IF NOT EXISTS skill_runs (
        run_id       TEXT PRIMARY KEY NOT NULL,
        skill_id     TEXT NOT NULL,
        revision     INTEGER NOT NULL,
        actor        TEXT NOT NULL,
        where_key    TEXT NOT NULL,
        workspace    TEXT NOT NULL,
        origin       TEXT NOT NULL,
        status       TEXT NOT NULL CHECK(status IN ('running','waiting','completed','failed','unknown','cancelled')),
        cursor       INTEGER NOT NULL DEFAULT 0,
        step         TEXT NOT NULL DEFAULT '',
        answered     INTEGER NOT NULL DEFAULT 0 CHECK(answered >= 0),
        pending_tool TEXT NOT NULL DEFAULT '',
        owner_pid    INTEGER NOT NULL DEFAULT 0,
        owner_birth  REAL NOT NULL DEFAULT 0,
        owner_token  TEXT NOT NULL DEFAULT '',
        inputs       TEXT NOT NULL,
        materials    TEXT NOT NULL DEFAULT '{}',
        output       TEXT NOT NULL DEFAULT 'null',
        emitted      INTEGER NOT NULL DEFAULT 0,
        error        TEXT NOT NULL DEFAULT '',
        error_code   TEXT NOT NULL DEFAULT '',
        updated_ms   INTEGER NOT NULL,
        FOREIGN KEY(skill_id,revision) REFERENCES skill_versions(skill_id,revision)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_skill_run_history ON skill_runs(skill_id,updated_ms DESC,run_id)",
    """CREATE INDEX IF NOT EXISTS idx_skill_run_scope
       ON skill_runs(actor,where_key,workspace,origin,updated_ms DESC,run_id)""",
    """
    CREATE TABLE IF NOT EXISTS skill_run_requests (
        actor      TEXT NOT NULL,
        where_key  TEXT NOT NULL,
        workspace  TEXT NOT NULL,
        origin     TEXT NOT NULL,
        request_id TEXT NOT NULL,
        run_id     TEXT NOT NULL REFERENCES skill_runs(run_id),
        action     TEXT NOT NULL CHECK(action IN ('run','resume')),
        PRIMARY KEY(actor,where_key,workspace,origin,request_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_run_steps (
        run_id      TEXT NOT NULL REFERENCES skill_runs(run_id),
        step        TEXT NOT NULL,
        tool        TEXT NOT NULL,
        status      TEXT NOT NULL CHECK(status IN ('started','completed','failed','unknown')),
        emitted     INTEGER NOT NULL DEFAULT 0,
        started_ms  INTEGER NOT NULL,
        finished_ms INTEGER,
        PRIMARY KEY(run_id,step)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS observation_skills (
        observation_id TEXT NOT NULL,
        rule_revision  INTEGER NOT NULL,
        skill_id       TEXT NOT NULL,
        skill_revision INTEGER NOT NULL,
        PRIMARY KEY(observation_id,rule_revision),
        FOREIGN KEY(observation_id,rule_revision)
            REFERENCES observation_versions(observation_id,rule_revision),
        FOREIGN KEY(skill_id,skill_revision) REFERENCES skill_versions(skill_id,revision)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_observation_skills_ref ON observation_skills(skill_id,skill_revision)",
    # ---------- 工作现场事件（工具/流程的最小真实事件；不存参数与正文）----------
    """
    CREATE TABLE IF NOT EXISTS work_events (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms     INTEGER NOT NULL,
        run_id    TEXT NOT NULL DEFAULT '',
        parent_id TEXT NOT NULL DEFAULT '',
        kind      TEXT NOT NULL,
        tool      TEXT NOT NULL DEFAULT '',
        status    TEXT NOT NULL DEFAULT '',
        text      TEXT NOT NULL DEFAULT '',
        ms        INTEGER NOT NULL DEFAULT 0,
        call_id   TEXT NOT NULL DEFAULT '',
        details   TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_work_events_run ON work_events(run_id, id)",
    # 保留期按 ts_ms 淘汰：每次写入顺带删更早的行，读也按同一窗口过滤。
    "CREATE INDEX IF NOT EXISTS idx_work_events_ts ON work_events(ts_ms)",
    """
    CREATE TABLE IF NOT EXISTS calendar_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        date TEXT NOT NULL,
        start_time TEXT NOT NULL DEFAULT '',
        end_time TEXT NOT NULL DEFAULT '',
        location TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        created_ms INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_calendar_events_date ON calendar_events(date,start_time,id)",
    """
    CREATE TABLE IF NOT EXISTS weekly_classes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        weekday INTEGER NOT NULL CHECK(weekday BETWEEN 1 AND 7),
        start_time TEXT NOT NULL,
        end_time TEXT NOT NULL,
        location TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        created_ms INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_weekly_classes_day ON weekly_classes(weekday,start_time,id)",
)

SCHEMA_VERSION = 4

# 加字段的迁移（老库补列，新库建表时已经带了）。格式：版本号 → ((表, 列, 列定义), ...)
COLUMN_MIGRATIONS: dict[int, tuple[tuple[str, str, str], ...]] = {
    2: (("faces", "looked_ms", "INTEGER NOT NULL DEFAULT 0"),),
    3: (("work_events", "details", "TEXT NOT NULL DEFAULT '{}'"),),
    4: (
        ("association_words", "kind", "TEXT NOT NULL DEFAULT 'glossary'"),
        ("association_words", "recall_query", "TEXT NOT NULL DEFAULT ''"),
    ),
}


# --------------------------------------------------------------------------
# 连接与事务
# --------------------------------------------------------------------------

_LOCAL = threading.local()

# 显式数据库路径（依赖注入）。为空时按配置解析。
# 测试、迁移、多机备份都走 bind_db 显式指定，不靠改全局配置。
_DB_OVERRIDE: Path | None = None


def bind_db(path: Path | str | None) -> Path | None:
    """绑定/解绑进程级数据库路径。返回绑定后的路径。"""

    global _DB_OVERRIDE
    _DB_OVERRIDE = Path(path).resolve() if path else None
    return _DB_OVERRIDE


def db_path(db_file: Path | str | None = None) -> Path:
    """解析最终使用的数据库文件路径（显式参数 > 绑定值 > 配置）。"""

    if db_file:
        return Path(db_file)
    if _DB_OVERRIDE:
        return _DB_OVERRIDE
    return get_config().db_file


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # 临时表全放内存：这台机器上 %TEMP% 对子进程不可写（同族毛病还有 CLR 拒绝装某些目录里的
    # 程序集），SQLite 默认 temp_store=FILE，一旦语句要开「语句日志/临时 B 树」就报
    # `sqlite3.OperationalError: unable to open database file`（真机上 UPDATE 一张表全部行必复现，
    # WHERE 命中主键则不复现）。改内存后彻底不碰临时目录，顺带快一点。
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-8000")
    conn.execute(f"PRAGMA busy_timeout={int(get_config().get('db_busy_timeout_ms'))}")
    conn.row_factory = sqlite3.Row


_READY_FOR: list[str] = []
_SCHEMA_LOCK = threading.RLock()


def ensure_schema(db_file: Path | str | None = None) -> None:
    """过渡期写侧懒初始化；仅成功后发布 ready，读侧绝不进入此路径。

    这不是全部显式初始化的终态。缓存按进程/路径生效，不跟踪外部替换文件。
    显式 init_schema 仍每次检查迁移，不受此缓存跳过。
    """

    path = str(db_path(db_file).resolve())
    with _SCHEMA_LOCK:
        if path in _READY_FOR:
            return
        init_schema(path)


def _open_writer(db_file: Path | str | None = None) -> sqlite3.Connection:
    """底层可建库 writer；不调用 ensure，供初始化解环使用。"""
    path = db_path(db_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    try:
        _apply_pragmas(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def connect(db_file: Path | str | None = None) -> sqlite3.Connection:
    """写连接（过渡期保留懒初始化）；调用方负责 close。"""
    path = db_path(db_file)
    ensure_schema(path)
    return _open_writer(path)


def _open_readonly(db_file: Path | str | None = None) -> sqlite3.Connection:
    """主库只读，不创建主库/目录、不初始化、不设置 WAL。

    不是不可信 SQL 沙箱；在线 WAL 读取可能使用/创建 sidecar。
    """
    uri = db_path(db_file).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-8000")
        conn.execute(f"PRAGMA busy_timeout={int(get_config().get('db_busy_timeout_ms'))}")
        conn.row_factory = sqlite3.Row
        return conn
    except BaseException:
        conn.close()
        raise


def thread_conn() -> sqlite3.Connection:
    """线程内复用连接（插件常驻进程用，减少开销）。"""

    key = "conn"
    conn = getattr(_LOCAL, key, None)
    path = str(db_path())
    if conn is not None and getattr(_LOCAL, "path", None) == path:
        try:
            conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            pass
    conn = connect(path)
    setattr(_LOCAL, key, conn)
    _LOCAL.path = path
    return conn


@contextmanager
def tx(db_file: Path | str | None = None, retries: int = 4) -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE + 锁冲突重试。"""

    with _transaction(connect(db_file), retries=retries) as conn:
        yield conn


@contextmanager
def _transaction(conn: sqlite3.Connection, retries: int = 4) -> Iterator[sqlite3.Connection]:
    """拥有连接的事务核心：初始化和普通写共用相同重试/回滚/关闭语义。"""
    try:
        for attempt in range(retries):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == retries - 1:
                    raise
                time.sleep(0.15 * (attempt + 1))
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


@contextmanager
def ro(db_file: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """主库只读查询；缺库报错，调用方须在写入/服务边界显式初始化。"""

    conn = _open_readonly(db_file)
    try:
        yield conn
    finally:
        conn.close()


# 离线作品独立于主库：不走 ensure_schema，不混入普通记忆备份。
SPACE_SCHEMA_VERSION = 1
_SPACE_TABLES = (
    """CREATE TABLE IF NOT EXISTS spaces(
        space_id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
        project_path TEXT NOT NULL, workspace_key TEXT NOT NULL,
        pinned INTEGER NOT NULL, hidden INTEGER NOT NULL, revision INTEGER NOT NULL,
        published_version INTEGER, draft_version INTEGER, data_version INTEGER NOT NULL,
        schema TEXT NOT NULL, updated_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS space_origins(
        workspace_key TEXT NOT NULL, path_key TEXT NOT NULL,
        space_id TEXT NOT NULL REFERENCES spaces(space_id),
        PRIMARY KEY(workspace_key, path_key)
    )""",
    """CREATE TABLE IF NOT EXISTS space_versions(
        space_id TEXT NOT NULL REFERENCES spaces(space_id), version INTEGER NOT NULL,
        schema TEXT NOT NULL, digest TEXT NOT NULL, files TEXT NOT NULL,
        created_ms INTEGER NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(space_id, version)
    )""",
    """CREATE TABLE IF NOT EXISTS space_states(
        space_id TEXT NOT NULL REFERENCES spaces(space_id), data_version INTEGER NOT NULL,
        data TEXT NOT NULL, PRIMARY KEY(space_id, data_version)
    )""",
    """CREATE TABLE IF NOT EXISTS space_changes(
        space_id TEXT NOT NULL REFERENCES spaces(space_id), revision INTEGER NOT NULL,
        op TEXT NOT NULL, version INTEGER, source TEXT NOT NULL, updated_ms INTEGER NOT NULL,
        PRIMARY KEY(space_id, revision)
    )""",
)


def _space_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SPACE_SCHEMA_VERSION):
        raise ValueError("作品库版本不受支持。")
    return version


@contextmanager
def space_tx() -> Iterator[sqlite3.Connection]:
    """建表和首次写入共享一个 BEGIN IMMEDIATE；失败时一起回滚。"""
    with _transaction(_open_writer(get_paths().spaces_dir / "library.sqlite3")) as conn:
        if not _space_version(conn):
            for statement in _SPACE_TABLES:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version={SPACE_SCHEMA_VERSION}")
        yield conn


@contextmanager
def space_read() -> Iterator[sqlite3.Connection | None]:
    """多次查询读同一快照；首次提交前视作空库，不创建文件。"""
    path = get_paths().spaces_dir / "library.sqlite3"
    if not path.exists():
        yield None
        return
    conn = _open_readonly(path)
    try:
        conn.execute("BEGIN")
        yield conn if _space_version(conn) else None
    finally:
        conn.close()


# --------------------------------------------------------------------------
# 通用查询助手
# --------------------------------------------------------------------------


def rows(sql: str, params: Sequence[Any] | dict[str, Any] = (), *, db_file: Path | str | None = None) -> list[dict[str, Any]]:
    """查询并返回 dict 列表。"""

    with ro(db_file) as conn:
        cur = conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def one(sql: str, params: Sequence[Any] | dict[str, Any] = (), *, db_file: Path | str | None = None) -> dict[str, Any] | None:
    """查询单行。"""

    with ro(db_file) as conn:
        cur = conn.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row else None


def scalar(sql: str, params: Sequence[Any] | dict[str, Any] = (), *, default: Any = None, db_file: Path | str | None = None) -> Any:
    """查询单值。"""

    row = one(sql, params, db_file=db_file)
    if not row:
        return default
    v = next(iter(row.values()))
    return default if v is None else v


def run(sql: str, params: Sequence[Any] | dict[str, Any] = (), *, db_file: Path | str | None = None) -> int:
    """执行写语句，返回 lastrowid。"""

    with tx(db_file) as conn:
        cur = conn.execute(sql, params)
        return cur.lastrowid or 0


def run_affected(sql: str, params: Sequence[Any] | dict[str, Any] = (), *, db_file: Path | str | None = None) -> int:
    """执行写语句，返回受影响行数（DELETE/UPDATE 用）。run 返回的是 lastrowid，删除计数别用 run。"""

    with tx(db_file) as conn:
        cur = conn.execute(sql, params)
        return cur.rowcount


def run_many(statements: Iterable[tuple[str, Sequence[Any]]], *, db_file: Path | str | None = None) -> None:
    """一个事务里跑多条写语句。"""

    with tx(db_file) as conn:
        for sql, params in statements:
            conn.execute(sql, params)


def _cursor_one(cur: sqlite3.Cursor) -> dict[str, Any] | None:
    row = cur.fetchone()
    return dict(zip((column[0] for column in cur.description), row)) if row is not None else None


def _batch_one(sql: str, params: Sequence[Any] = (), *, _batch: BatchWrite) -> dict[str, Any] | None:
    return _cursor_one(_batch.execute(sql, params))


def _batch_rows(sql: str, params: Sequence[Any] = (), *, _batch: BatchWrite) -> list[dict[str, Any]]:
    cur = _batch.execute(sql, params)
    names = [column[0] for column in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


@contextmanager
def _write_scope(batch: BatchWrite) -> Iterator[BatchWrite]:
    """Yield the explicit writer without owning or ending its transaction."""
    yield batch


def upsert_dedup(
    table: str,
    columns: dict[str, Any],
    *,
    dedup: str,
    on_conflict: str = "IGNORE",
    db_file: Path | str | None = None,
    _batch: BatchWrite | None = None,
) -> int:
    """按 dedup 唯一键插入；已存在则按 on_conflict 处理。返回新行 id 或 0。"""

    if _batch is not None and db_file is not None:
        raise ValueError("db_file and _batch are mutually exclusive")
    cols = dict(columns)
    cols["dedup"] = dedup
    names = ", ".join(cols.keys())
    marks = ", ".join(["?"] * len(cols))
    sql = f"INSERT INTO {table} ({names}) VALUES ({marks}) ON CONFLICT(dedup) DO NOTHING"
    with (tx(db_file) if _batch is None else _write_scope(_batch)) as conn:
        cur = conn.execute(sql, list(cols.values()))
        return (cur.lastrowid or 0) if _batch is None or cur.rowcount == 1 else 0


def table_columns(table: str, *, db_file: Path | str | None = None) -> list[str]:
    """取表字段名。"""

    return [r["name"] for r in rows(f"PRAGMA table_info({table})", db_file=db_file)]


# --------------------------------------------------------------------------
# 建表与迁移
# --------------------------------------------------------------------------


def init_schema(db_file: Path | str | None = None, *, verbose: bool = False) -> int:
    """建表 + 迁移，幂等。返回当前 schema 版本。"""

    path = db_path(db_file).resolve()
    key = str(path)
    with _SCHEMA_LOCK:
        if key in _READY_FOR:
            _READY_FOR.remove(key)
        version = _init_schema_raw(path, verbose=verbose)
        _READY_FOR.append(key)
        return version


def _init_schema_raw(path: Path, *, verbose: bool = False) -> int:
    """锁内执行原迁移，不经过公共 connect/tx/ensure。"""
    with _transaction(_open_writer(path)) as conn:
        for stmt in SCHEMA_STATEMENTS:
            conn.execute(stmt)
        cur = conn.execute("PRAGMA user_version")
        head = int(cur.fetchone()[0])  # 落盘的表头版本，全程不改：它决定要补哪些迁移
        for ver in sorted(COLUMN_MIGRATIONS):
            if ver <= head:
                continue
            for table, col, ddl in COLUMN_MIGRATIONS[ver]:
                have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        if head != SCHEMA_VERSION:
            # 用最初读到的 head 判，不要用循环里「迁到哪个版本了」的变量：
            # 拿后者判会把「表头还停在旧版本」误判成已完成，PRAGMA 永远落不下去，
            # db_info 就一直报 version 0/1（真踩过：库是 2、表头是 1、meta 是 2）。
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.execute(
            "INSERT INTO meta(key, value, updated_ms) VALUES('schema_version', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
            (str(SCHEMA_VERSION), int(time.time() * 1000)),
        )
    if verbose:
        print(f"[zb.db] schema ready at {path} (version={SCHEMA_VERSION})")
    return SCHEMA_VERSION


# --------------------------------------------------------------------------
# meta / kv
# --------------------------------------------------------------------------


def meta_get(key: str, default: str = "") -> str:
    row = one("SELECT value FROM meta WHERE key=?", (key,))
    return row["value"] if row else default


def meta_set(key: str, value: str) -> None:
    run(
        "INSERT INTO meta(key, value, updated_ms) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
        (key, value, int(time.time() * 1000)),
    )


# --------------------------------------------------------------------------
# JSONL 兼容层
# --------------------------------------------------------------------------

_MIRROR_LOCK = threading.Lock()


def mirror(kind: str, record: dict[str, Any], *, also: str | None = None) -> Path:
    """把一条记录按 1.0 的 JSONL 风格追加到 data/mirror/<kind>.jsonl。

    参数
    - kind: 文件名（不带 .jsonl），如 corpus / diary / gallery / faces
    - record: 中文键的字典，保持与 1.0 一致，外部脚本可直接读
    - also: 额外再写一份（例如候选表情包同时进 faces-pool）
    """

    targets = [kind] + ([also] if also else [])
    written = None
    import logging
    with _MIRROR_LOCK:
        for name in targets:
            f = get_paths().mirror_dir / f"{name}.jsonl"
            written = f
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                with f.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception:
                logging.getLogger(__name__).warning("legacy mirror failed; DB remains authoritative (no durable retry)")
    assert written is not None
    return written


def mirror_tail(kind: str, limit: int = 50) -> list[dict[str, Any]]:
    """从镜像 JSONL 里倒着读若干条（外部写入的记录也能被看到）。"""

    f = get_paths().mirror_dir / f"{kind}.jsonl"
    if not f.exists():
        return []
    out: list[dict[str, Any]] = []
    with f.open("r", encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------


def today_key() -> str:
    return time.strftime("%Y-%m-%d")


def bump_stat(field: str, n: int = 1, *, date: str | None = None, _batch: BatchWrite | None = None) -> None:
    """给当日统计加数（字段名做白名单校验，防注入）。"""

    allowed = {
        "msgs_in",
        "replies",
        "proactive",
        "faces",
        "tasks_done",
        "tools",
        "learnings",
        "tokens",
    }
    if field not in allowed:
        raise ValueError(f"非法统计字段: {field}")
    d = date or today_key()
    with (tx() if _batch is None else _write_scope(_batch)) as conn:
        conn.execute("INSERT INTO stats_daily(date) VALUES(?) ON CONFLICT(date) DO NOTHING", (d,))
        conn.execute(f"UPDATE stats_daily SET {field} = {field} + ? WHERE date = ?", (n, d))


def stat_snapshot(days: int = 7) -> list[dict[str, Any]]:
    return rows("SELECT * FROM stats_daily ORDER BY date DESC LIMIT ?", (days,))


def db_info() -> dict[str, Any]:
    """数据库体检信息，供界面/自检用。"""

    p = db_path()
    info: dict[str, Any] = {
        "file": str(p),
        "exists": p.exists(),
        "size": p.stat().st_size if p.exists() else 0,
        "schema_version": 0,
        "tables": {},
    }
    if not p.exists():
        return info
    info["schema_version"] = int(scalar("PRAGMA user_version", default=0) or 0)
    tables = [r["name"] for r in rows("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for t in tables:
        if t.startswith("sqlite_"):
            continue
        try:
            info["tables"][t] = int(scalar(f"SELECT COUNT(*) FROM {t}", default=0) or 0)
        except sqlite3.Error:
            info["tables"][t] = -1
    return info


def reset_all(confirm: bool = False) -> None:
    """危险操作：清空所有业务表（仅供测试）。"""

    if not confirm:
        raise RuntimeError("reset_all 需要 confirm=True")
    tables = [
        "messages",
        "memories",
        "memory_revisions",
        "person_book",
        "corpus",
        "impressions",
        "tasks",
        "task_steps",
        "faces",
        "gallery",
        "diary",
        "group_events",
        "anime",
        "anime_shows",
        "turns",
        "experiences",
        "jobs",
        "master_rules",
        "proactive",
        "knowledge",
        "search_cache",
        "kb",
        "mutes",
        "commissions",
        "tool_calls",
        "stats_daily",
        "people",
        "chats",
        "meta",
    ]
    with tx() as conn:
        for t in tables:
            conn.execute(f"DELETE FROM {t}")


def env_is_windows() -> bool:
    return os.name == "nt"
