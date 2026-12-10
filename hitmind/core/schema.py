"""DDL and idempotent schema init. Single source of truth for table shapes."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 2

_DDL = """
CREATE TABLE IF NOT EXISTS memories (
    id              TEXT PRIMARY KEY,
    root_id         TEXT NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    agent_id        TEXT NOT NULL,
    scope           TEXT NOT NULL DEFAULT 'shared',
    kind            TEXT NOT NULL,
    tags            TEXT NOT NULL DEFAULT '[]',
    title           TEXT,
    content         TEXT NOT NULL,
    search_text     TEXT NOT NULL DEFAULT '',
    importance      REAL NOT NULL DEFAULT 0.5,
    source          TEXT NOT NULL DEFAULT 'manual',
    status          TEXT NOT NULL DEFAULT 'active',
    dedup_hash      TEXT,
    superseded_by   TEXT,
    conflict_of     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    last_recalled_at TEXT,
    recalled_times  INTEGER NOT NULL DEFAULT 0,
    valid_from      TEXT,
    valid_until     TEXT,
    embedding       BLOB,
    topic           TEXT,            -- LLM 定稿 topic（每条唯一；生成时为空）
    pending_since   TEXT,
    cluster_id      TEXT,            -- 聚类 id（生成时为空，预聚类/直接聚类时生成）
    cluster_stats   TEXT,            -- unclustered / pre_clustered / clustered
    episode_id      TEXT,            -- FK -> episodes.id (context anchor)
    normalized_text TEXT             -- write-time relative-date-normalized content (raw content kept)
);
CREATE INDEX IF NOT EXISTS idx_memories_topic  ON memories(topic);
CREATE INDEX IF NOT EXISTS idx_memories_cluster ON memories(cluster_id);
CREATE INDEX IF NOT EXISTS idx_memories_pending ON memories(pending_since);
CREATE INDEX IF NOT EXISTS idx_memories_root   ON memories(root_id);
CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_memories_kind   ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_memories_dedup  ON memories(dedup_hash);
CREATE INDEX IF NOT EXISTS idx_memories_scope  ON memories(scope, agent_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    search_text,
    tokenize='unicode61'
);

-- Episode layer: MANY rows per session (one per chat batch / per compaction event). Each
-- row is an independent context anchor; L2 memories point back via episode_id. The old
-- "one row per session (UNIQUE session_id)" model is GONE (it caused chat batch rows and
-- compaction summaries to overwrite each other). TTL may physically delete rows.
CREATE TABLE IF NOT EXISTS episodes (
    id          TEXT PRIMARY KEY,
    agent_id    TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'shared',
    session_id  TEXT NOT NULL,          -- many episodes per session (batch / compaction)
    mode        TEXT,                   -- work / chat
    trigger     TEXT,                   -- compaction / chat_batch / manual
    summary     TEXT NOT NULL,          -- compaction summary (work) or "" (chat window)
    message     TEXT,                   -- normalized raw messages (JSON) for this episode; chat & work
    summary_kind TEXT NOT NULL DEFAULT 'compaction',  -- compaction | window
    message_id_range TEXT,              -- JSON [start_id, end_id] of the chat window (optional)
    revision    INTEGER NOT NULL DEFAULT 1,  -- informational (each episode is its own row)
    status      TEXT NOT NULL DEFAULT 'active',  -- active / archived / expired
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    valid_until TEXT                    -- TTL; expired -> physically DELETEd
);
CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodes(session_id);
CREATE INDEX IF NOT EXISTS idx_episodes_valid   ON episodes(valid_until);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Per-conversation processor state (chat batch cursor, activity clock, pending batch).
-- One row per host session; a generic KV per session so future tasks can add state
-- without new columns. Cursor-based => no gap, no double-process.
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    cursor_id     INTEGER NOT NULL DEFAULT 0,  -- last processed state.db message rowid (no-gap watermark)
    last_activity TEXT,                        -- ISO; idle detection (quiet-window timer)
    pending_batch INTEGER NOT NULL DEFAULT 0,  -- DEPRECATED (kept for backward compat; unused)
    batch_start   INTEGER NOT NULL DEFAULT 0,  -- cooldown deadline snapshot (epoch secs) / debug
    fails         INTEGER NOT NULL DEFAULT 0,  -- consecutive extraction failures
    committed     INTEGER NOT NULL DEFAULT 0,  -- 1 => the open tail was sealed (quiet/on_session_end)
    committed_at  TEXT,                        -- ISO; when the tail was sealed
    updated_at    TEXT NOT NULL
);

-- Topic clustering task QUEUE. One task per candidate cluster (cluster_id UNIQUE =>
-- no duplicate tasks; accumulates until the idle runner finalizes them). status:
--   queued  = waiting for the idle LLM finalize
--   done    = finalized (topic set, cluster_stats=clustered)
--   dropped = LLM said not-same-matter (members reset to unclustered)
-- A cluster whose size later grows (new same_matter member joins) is re-queued by
-- enqueue_topic_tasks; cached_members detects that growth => no gap.
CREATE TABLE IF NOT EXISTS topic_tasks (
    cluster_id     TEXT PRIMARY KEY,
    size           INTEGER NOT NULL DEFAULT 0,  -- member count when enqueued
    cached_members TEXT,                        -- JSON [{id,content}] snapshot at enqueue
    status         TEXT NOT NULL DEFAULT 'queued',  -- queued | done | dropped
    fails          INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topic_tasks_status ON topic_tasks(status);
"""


def _add_column(conn: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    """Idempotent ADD COLUMN that is safe when several processes/threads run it
    concurrently: re-check under the write lock, tolerate 'duplicate column'."""
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col in cols:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        conn.commit()
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def _episodes_needs_rebuild(conn: sqlite3.Connection) -> bool:
    """True when an existing ``episodes`` table predates the v2 model (session_id UNIQUE
    and/or no ``message`` column). CREATE-IF-NOT-EXISTS can't change a UNIQUE column, so we
    rebuild. Safe on a fresh DB (CREATE above already made the v2 shape -> returns False)."""
    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(episodes)").fetchall()}
    if not cols:
        return False
    if "message" not in cols:
        return True
    # session_id should be NOT NULL with no UNIQUE member; detect the legacy unique index.
    for row in conn.execute("PRAGMA index_list(episodes)").fetchall():
        # row: (seq, name, unique, origin, partial)
        name, is_unique = row[1], row[2]
        if not is_unique:
            continue
        idx_cols = [ir[2] for ir in conn.execute(f"PRAGMA index_info('{name}')").fetchall()]
        if idx_cols == ["session_id"]:
            return True
    return False


def _rebuild_episodes_v2(conn: sqlite3.Connection) -> None:
    """Drop the one-row-per-session UNIQUE constraint + add the ``message`` column on a live
    DB, preserving existing rows (message left NULL; caller may backfill a placeholder).
    Idempotent-safe: only runs when ``_episodes_needs_rebuild`` says so."""
    if not _episodes_needs_rebuild(conn):
        return
    try:
        conn.execute("ALTER TABLE episodes RENAME TO episodes_v1_legacy")
    except sqlite3.OperationalError:
        return  # already renamed by a concurrent init; let the re-run finish the copy
    conn.executescript(
        """
        CREATE TABLE episodes (
            id          TEXT PRIMARY KEY,
            agent_id    TEXT NOT NULL,
            scope       TEXT NOT NULL DEFAULT 'shared',
            session_id  TEXT NOT NULL,
            mode        TEXT,
            trigger     TEXT,
            summary     TEXT NOT NULL,
            message     TEXT,
            summary_kind TEXT NOT NULL DEFAULT 'compaction',
            message_id_range TEXT,
            revision    INTEGER NOT NULL DEFAULT 1,
            status      TEXT NOT NULL DEFAULT 'active',
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            valid_until TEXT
        );
        INSERT INTO episodes(id, agent_id, scope, session_id, mode, trigger, summary, message,
                             summary_kind, message_id_range, revision, status,
                             created_at, updated_at, valid_until)
            SELECT id, agent_id, scope, session_id, mode, trigger, summary,
                   '[旧数据：无规范化消息快照]',
                   summary_kind, message_id_range, revision, status,
                   created_at, updated_at, valid_until
            FROM episodes_v1_legacy;
        DROP TABLE episodes_v1_legacy;
        CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodes(session_id);
        CREATE INDEX IF NOT EXISTS idx_episodes_valid   ON episodes(valid_until);
        """
    )
    conn.commit()


def init_schema(conn: sqlite3.Connection) -> None:
    _rebuild_episodes_v2(conn)
    cur = conn.cursor()
    cur.executescript(_DDL)
    conn.commit()
    # Additive, idempotent columns (safe on an existing DB that holds live data, and a
    # no-op on a fresh DB because CREATE above already includes them).
    _add_column(conn, "memories", "normalized_text", "TEXT")
    _add_column(conn, "sessions", "committed", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "sessions", "committed_at", "TEXT")
    _add_column(conn, "episodes", "message", "TEXT")
    # -- NO backward-compat migrations: this is an early-stage design; DBs created
    #    before the current schema are simply recreated (the CREATE above is authoritative).
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
