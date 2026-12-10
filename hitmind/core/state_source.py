"""Read-only adapter over Hermes' own session transcript (``state.db``).

NOT a memory layer. It is an external, optional, best-effort source: HitMind keeps a
read-only handle to the host ``state.db`` purely to read the Hermes *compaction summary*
at compaction time. The raw conversation body is never copied into HitMind, and HitMind
works fine if this source is unavailable (episodes/memories already stand alone).
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

from ..logging_setup import CORE, get_logger

logger = get_logger(CORE)


def default_state_db(hermes_home: str | os.PathLike | None = None) -> Path:
    home = Path(hermes_home) if hermes_home else Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return home / "state.db"


def _is_final_row(row: dict) -> bool:
    """True if ``row`` is an Assistant-Final — the reply that closes a turn.

    Deterministic via Hermes' standard ``finish_reason``: ``stop`` (or NULL, for legacy rows)
    with real content and no tool_calls, excluding ``display_kind`` of ``failed_turn``/``hidden``.
    Interim tool-driving assistant rows carry ``finish_reason='tool_calls'`` and are NOT final,
    so they never close a turn.
    """
    if str(row.get("role") or "").strip().lower() != "assistant":
        return False
    fr = row.get("finish_reason")
    if fr not in (None, "stop"):
        return False
    if row.get("display_kind") in ("failed_turn", "hidden"):
        return False
    tc = row.get("tool_calls")
    if tc is not None and str(tc).strip() not in ("", "null"):
        return False
    return bool(str(row.get("content") or "").strip())



class StateDBSource:
    """Read-only handle over a Hermes ``state.db``. Never writes to the host DB."""

    def __init__(self, db_path: str | os.PathLike):
        self.db_path = str(db_path)
        self.ok = os.path.exists(self.db_path)
        self._conn = None
        # The read-only source is queried from MULTIPLE threads: note_activity runs on the
        # turn-sync worker, while process_chat_batch (the actual extraction) runs on the idle
        # BackgroundTaskRunner thread. A sqlite connection is thread-affine by default, so a
        # cached connection created on one thread raises "SQLite objects created in a thread
        # can only be used in that same thread" when used from the other — which silently made
        # every chat batch read 0 rows and never produce memories. Allow cross-thread use and
        # serialize access with a lock (sqlite objects aren't safe for concurrent use).
        self._lock = threading.Lock()

    def _connect(self):
        if self._conn is None:
            # immutable/ro: never lock or modify the host DB.
            self._conn = sqlite3.connect(
                f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def close(self):
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _rows(self, sql: str, params: list) -> list[dict]:
        if not self.ok:
            return []
        try:
            with self._lock:
                cur = self._connect().execute(sql, params)
                return [dict(r) for r in cur.fetchall()]
        except Exception as e:
            logger.warning("state.db read failed (%s): %r", self.db_path, e)
            return []

    def latest_summary(self, session_id: str) -> str | None:
        """The newest Hermes cumulative compaction summary for a session (prefer the
        live/active one). Returns the summary TEXT — this is what we store as episode."""
        rows = self._rows(
            "SELECT content, active FROM messages WHERE session_id=? "
            "AND (content LIKE '[CONTEXT COMPACTION%' OR content LIKE '[PRIOR CONTEXT%' "
            "OR content LIKE '[CONTEXT SUMMARY%') "
            "ORDER BY active DESC, id DESC LIMIT 1",
            [session_id],
        )
        if rows and (rows[0].get("content") or "").strip():
            return rows[0]["content"]
        return None

    def rows_after(self, session_id: str, after_id: int = 0, limit: int = 400) -> list[dict]:
        """Real conversation messages newer than rowid ``after_id`` for a session,
        ordered by id, EXCLUDING compaction-summary rows (those are not chat content).

        Used by the chat batch processor: it reads ``[cursor, ...]`` so nothing is
        skipped and nothing is processed twice (cursor only advances on success).
        """
        out = self._rows(
            "SELECT id, role, content, timestamp FROM messages "
            "WHERE session_id=? AND id>? AND active=1 "
            "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
            "AND content NOT LIKE '[CONTEXT SUMMARY%' "
            "ORDER BY id LIMIT ?",
            [session_id, after_id, limit],
        )
        return out

    def rows_after_turn_batch(self, session_id: str, after_id: int = 0, max_turns: int = 10,
                              page: int = 500) -> list[dict]:
        """First ``max_turns`` COMPLETE turns after rowid ``after_id`` (turn-boundary window).

        A "turn" = a user message through the Assistant-Final that closes it (see
        :meth:`count_turns_after`). We include rows up to and INCLUDING the ``max_turns``-th
        Assistant-Final; anything after it (rows of the next, still-open turn) is left for
        the next batch, so a batch window always ends on a complete turn. Paged (``page``
        rows at a time) so a heavy assistant/tool fan-out is never truncated by a row cap.
        """
        out: list[dict] = []
        turns = 0
        cursor = int(after_id)
        while True:
            rows = self._rows(
                "SELECT id, role, content, timestamp, tool_calls, finish_reason, display_kind "
                "FROM messages "
                "WHERE session_id=? AND id>? AND active=1 "
                "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
                "AND content NOT LIKE '[CONTEXT SUMMARY%' "
                "ORDER BY id LIMIT ?",
                [session_id, cursor, page],
            )
            if not rows:
                break
            stop = False
            for r in rows:
                out.append(r)
                if _is_final_row(r):
                    turns += 1
                    if turns >= max_turns:
                        stop = True
                        break
            if stop or len(rows) < page:
                break
            cursor = int(rows[-1]["id"])
        return out

    def count_turns_after(self, session_id: str, after_id: int = 0, *, up_to_id: int | None = None) -> int:
        """How many COMPLETE turns are newer than ``after_id`` (and ``<= up_to_id`` if given).

        A turn counts once its Assistant-Final lands (``role='assistant'`` with
        ``finish_reason='stop'``, excluding ``display_kind`` failed/hidden, non-empty) — a user
        message that never got a final reply is an incomplete turn and is NOT counted, so a
        still-open last turn never inflates the ``consolidate_every_turns`` threshold or gets
        sliced off mid-turn.
        """
        sql = (
            "SELECT COUNT(*) c FROM messages WHERE session_id=? AND id>? AND active=1 "
            "AND role='assistant' "
            "AND (finish_reason IS NULL OR finish_reason='stop') "
            "AND (display_kind IS NULL OR display_kind NOT IN ('failed_turn','hidden')) "
            "AND TRIM(COALESCE(content,''))<>'' "
            "AND (tool_calls IS NULL OR TRIM(tool_calls)='' OR tool_calls='null') "
            "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
            "AND content NOT LIKE '[CONTEXT SUMMARY%'"
        )
        params: list = [session_id, after_id]
        if up_to_id is not None:
            sql += " AND id<=?"
            params.append(int(up_to_id))
        rows = self._rows(sql, params)
        return int(rows[0]["c"]) if rows else 0

    def has_full_batch_after(self, session_id: str, after_id: int = 0, n: int = 10) -> bool:
        """True once at least ``n`` COMPLETE turns sit after ``after_id`` (cheap early-exit)."""
        if n <= 1:
            return self.count_turns_after(session_id, after_id) > 0
        sql = (
            "SELECT id FROM messages WHERE session_id=? AND id>? AND active=1 "
            "AND role='assistant' "
            "AND (finish_reason IS NULL OR finish_reason='stop') "
            "AND (display_kind IS NULL OR display_kind NOT IN ('failed_turn','hidden')) "
            "AND TRIM(COALESCE(content,''))<>'' "
            "AND (tool_calls IS NULL OR TRIM(tool_calls)='' OR tool_calls='null') "
            "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
            "AND content NOT LIKE '[CONTEXT SUMMARY%' "
            "ORDER BY id LIMIT 1 OFFSET ?"
        )
        rows = self._rows(sql, [session_id, after_id, int(n) - 1])
        return bool(rows)

    def count_after(self, session_id: str, after_id: int = 0) -> int:
        """How many real (non-summary) messages are newer than ``after_id``."""
        rows = self._rows(
            "SELECT COUNT(*) c FROM messages WHERE session_id=? AND id>? AND active=1 "
            "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
            "AND content NOT LIKE '[CONTEXT SUMMARY%'",
            [session_id, after_id],
        )
        return int(rows[0]["c"]) if rows else 0

    def latest_user_id(self, session_id: str) -> int | None:
        """Rowid of the newest real (non-empty) ``user`` message for a session, or None."""
        rows = self._rows(
            "SELECT id FROM messages WHERE session_id=? AND active=1 AND role='user' "
            "AND TRIM(COALESCE(content,''))<>'' "
            "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
            "AND content NOT LIKE '[CONTEXT SUMMARY%' "
            "ORDER BY id DESC LIMIT 1",
            [session_id],
        )
        return int(rows[0]["id"]) if rows else None

    def messages_for_session(self, session_id: str, *, after_id: int = 0) -> list[dict]:
        """Real messages of a session with ``id > after_id`` INCLUDING soft-archived
        (``active=0``) rows and EXCLUDING compaction-summary rows — a normalized episode
        ``message`` slice (incremental via ``after_id``). No row cap (only tool OUTPUT is
        truncated by the canonicalizer)."""
        out = self._rows(
            "SELECT id, role, content, tool_name, tool_calls, timestamp FROM messages "
            "WHERE session_id=? AND id>? "
            "AND content NOT LIKE '[CONTEXT COMPACTION%' AND content NOT LIKE '[PRIOR CONTEXT%' "
            "AND content NOT LIKE '[CONTEXT SUMMARY%' "
            "ORDER BY id",
            [session_id, int(after_id)],
        )
        return out

