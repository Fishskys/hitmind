"""Chat batch pipeline: cursor-based no-gap/no-dup.

New model (feature/chat-quiet-batching):
  - note_activity just bumps last_activity and re-opens the tail; there is NO per-turn
    pending flag — readiness is derived live from the cursor.
  - a FULL batch (>= consolidate_every_turns unprocessed user turns) is always runnable;
  - the open sub-N tail runs only once SEALED (chat_quiet_seconds of silence, or
    on_session_end / flush_session);
  - the idle runner only runs when a session is idle >= idle_consolidate_seconds;
  - SUCCESS (even 0 memories) advances the cursor; FAILURE keeps it (cooldown-bounded).
"""

import tempfile
from datetime import UTC, datetime, timedelta

from hitmind.core.engine import Engine


class _FakeLLM:
    ok = True
    def __init__(self, out, fail=False):
        self._out = out
        self._fail = fail
        self.calls = []
    def extract_from_messages(self, messages):
        self.calls.append(messages)
        if self._fail:
            return None
        return {"memories": self._out}


class _Source:
    def __init__(self):
        self.rows = []
    def add(self, msgs):
        base = len(self.rows)
        for i, c in enumerate(msgs):
            role, content = (c if isinstance(c, tuple) else ("user", c))
            self.rows.append({"id": base + i + 1, "role": role, "content": content, "timestamp": None})
    def count_after(self, session_id, after_id=0):
        return sum(1 for r in self.rows if r["id"] > after_id)
    def count_turns_after(self, session_id, after_id=0):
        return sum(1 for r in self.rows
                   if r["id"] > after_id and r["role"] == "user" and (r["content"] or "").strip())
    def rows_after(self, session_id, after_id=0, limit=400):
        return [r for r in self.rows if r["id"] > after_id][:limit]
    def rows_after_turn_batch(self, session_id, after_id=0, max_turns=10, page=500):
        out, turns = [], 0
        for r in self.rows:
            if r["id"] <= after_id:
                continue
            is_user = (r["role"] == "user") and (r["content"] or "").strip()
            if is_user:
                if turns >= max_turns:
                    break
                turns += 1
            out.append(r)
        return out
    def latest_summary(self, session_id):
        return None


def _eng(consolidate=100, idle=0, quiet=3600):
    e = Engine(str(tempfile.mkdtemp()) + "/d.db")
    e.state_source = _Source()
    e.consolidate_every_turns = consolidate
    e.idle_consolidate_seconds = idle
    e.chat_quiet_seconds = quiet
    return e


def _age(e, sid, seconds):
    """Backdate the session's last_activity by ``seconds`` (simulate silence)."""
    ts = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    e._touch_session(sid, last_activity=ts)


def _old():
    return (datetime.now(UTC) - timedelta(days=1)).isoformat()


# ----------------------------------------------------------------- #
# note_activity: only bumps activity + re-opens the tail (no pending flag)
# ----------------------------------------------------------------- #
def test_note_activity_marks_activity_and_unseals():
    e = _eng()
    e.state_source.add(["一", "二"])
    e._touch_session("s", committed=1, committed_at=_old())  # was sealed
    out = e.note_activity("s")["data"]
    assert out["dirty"] is True
    st = e.session_state("s")
    assert st["committed"] == 0          # new turn re-opens the tail
    assert st["committed_at"] is None
    assert st["last_activity"] is not None
    e.close()


# ----------------------------------------------------------------- #
# Batching: a full N-turn batch drains immediately; the open tail waits for seal
# ----------------------------------------------------------------- #
def test_process_pending_drains_full_batch_then_waits_for_sealed_tail():
    e = _eng(consolidate=2, idle=0, quiet=3600)
    # 3 turns: batch=2 -> one full batch (turns 1-2) + open tail (turn 3)
    e.state_source.add([("user", "u1"), ("assistant", "a1")])
    e.state_source.add([("user", "u2"), ("assistant", "a2")])
    e.state_source.add([("user", "u3"), ("assistant", "a3")])
    e._llm = _FakeLLM([{"kind": "fact", "content": "x"}])
    e.note_activity("s")
    _age(e, "s", 1)  # idle (> idle_consolidate=0) but not quiet (3600)
    d = e.process_pending()["data"]
    assert d["batches"] == 1                       # exactly the full 2-turn batch
    st = e.session_state("s")
    assert st["cursor_id"] == 4                     # kthrough u2's assistant (id 4)
    assert st["committed"] == 0                     # tail not sealed yet
    # turn 3 (ids 5-6) still pending
    assert e.state_source.count_turns_after("s", st["cursor_id"]) == 1
    # now the session goes quiet past chat_quiet_seconds -> tail seals + drains
    e._age_quiet = None
    e._touch_session("s", last_activity=(datetime.now(UTC) - timedelta(seconds=4000)).isoformat())
    d2 = e.process_pending()["data"]
    assert d2["sealed"] == 1 and d2["batches"] == 1  # the sealed 1-turn tail
    assert e.session_state("s")["cursor_id"] == 6
    e.close()


def test_turn_boundary_batch_not_truncated_by_row_cap():
    """Fix for the old fixed 400-row cap: a heavy assistant/tool fan-out (well over 400 rows)
    must still be read whole, cut on a TURN boundary at exactly N user turns (the next turn's
    assistant/tool rows are left for the following batch)."""
    e = _eng(consolidate=10)
    for i in range(10):
        e.state_source.add([("user", f"问题{i}")])
        e.state_source.add([("tool", "x")] * 60)   # 10 turns * 61 rows = 610 rows
    e.state_source.add([("user", "问题10")])
    e.state_source.add([("tool", "y")] * 5)
    batch = e.state_source.rows_after_turn_batch("s", 0, max_turns=10)
    user_rows = [m for m in batch if m["role"] == "user"]
    assert len(user_rows) == 10                          # exactly 10 turns, not truncated
    assert batch[-1]["role"] == "tool"                   # full fan-out of the 10th turn kept
    assert len(batch) == 10 + 10 * 60                    # 610 rows — far beyond 400
    assert all(m["content"] != "问题10" for m in batch)   # 11th turn excluded (boundary)
    e.close()


def test_multiple_full_batches_drained_in_one_pass():
    e = _eng(consolidate=2, idle=0, quiet=3600)
    for i in range(6):                                   # 6 turns -> 3 full batches
        e.state_source.add([("user", f"u{i}")])
    e._llm = _FakeLLM([{"kind": "fact", "content": "x"}])
    e.note_activity("s")
    _age(e, "s", 1)
    d = e.process_pending()["data"]
    assert d["batches"] == 3                             # all full batches drained
    assert e.session_state("s")["cursor_id"] == 6
    e.close()


def test_short_session_captured_after_quiet():
    """The whole point: a short conversation that NEVER reaches consolidate_every_turns is
    still captured once it has been quiet for chat_quiet_seconds."""
    e = _eng(consolidate=10, idle=0, quiet=3600)
    e.state_source.add(["短对话第一句", "短对话第二句"])   # only 2 turns < 10
    e._llm = _FakeLLM([{"kind": "fact", "content": "短"}])
    e.note_activity("s")
    _age(e, "s", 1)                                      # idle but not quiet -> nothing
    assert e.process_pending()["data"]["batches"] == 0
    assert e.list(limit=10)["data"]["total"] == 0
    _age(e, "s", 4000)                                   # quiet long enough -> seal + extract
    d = e.process_pending()["data"]
    assert d["sealed"] == 1 and d["batches"] == 1
    assert e.list(limit=10)["data"]["total"] == 1
    e.close()


# ----------------------------------------------------------------- #
# Single-batch extraction semantics (cursor / empty / failure / cooldown)
# ----------------------------------------------------------------- #
def test_process_batch_success_commits_cursor_and_dedups():
    e = _eng()
    e.state_source.add(["我喜欢喝黑咖啡", "我在北京工作"])
    e._llm = _FakeLLM([{"kind": "fact", "content": "喜欢黑咖啡"},
                       {"kind": "fact", "content": "在北京工作"}])
    e.note_activity("s")
    r = e.process_chat_batch("s")["data"]
    assert r["committed"] and r["memories"] == 2
    st = e.session_state("s")
    assert st["cursor_id"] == 2 and st["committed"] == 0
    assert e.list(limit=10)["data"]["total"] == 2
    # a second identical extraction is a no-op at the gate (cursor advanced -> no msgs)
    r2 = e.process_chat_batch("s")["data"]
    assert r2.get("skipped") == "empty" and e.list(limit=10)["data"]["total"] == 2
    e.close()


def test_process_batch_empty_success_still_commits():
    e = _eng()
    e.state_source.add(["寒暄一句", "再寒暄一句"])
    e._llm = _FakeLLM([])  # success, zero memories
    e.note_activity("s")
    r = e.process_chat_batch("s")["data"]
    assert r["committed"] and r["memories"] == 0
    assert e.session_state("s")["cursor_id"] == 2  # cursor still advanced
    e.close()


def test_process_batch_failure_keeps_cursor():
    e = _eng()
    e.state_source.add(["重要事实A", "重要事实B"])
    e._llm = _FakeLLM([], fail=True)  # extraction failed
    e.note_activity("s")
    r = e.process_chat_batch("s")["data"]
    assert r["committed"] is False and r.get("skipped") == "llm_failed"
    st = e.session_state("s")
    assert st["cursor_id"] == 0 and st["fails"] == 1  # cursor NOT advanced, retry counted
    e.close()


def test_process_pending_defers_busy_processes_idle():
    e = _eng(consolidate=2, idle=300, quiet=3600)
    e.state_source.add(["x1", "x2"])
    e._llm = _FakeLLM([{"kind": "fact", "content": "记忆一"}])
    # busy session (just active) -> deferred
    e._touch_session("s", last_activity=datetime.now(UTC).isoformat())
    d = e.process_pending()["data"]
    assert d["deferred"] == 1 and d["batches"] == 0
    # age past the idle threshold -> processed (2 turns == full batch)
    e._touch_session("s", last_activity=_old())
    d2 = e.process_pending()["data"]
    assert d2["batches"] == 1
    e.close()


def test_extensible_pending_tasks():
    e = _eng()
    e.register_pending_task("noop", lambda: __import__("hitmind.core.models", fromlist=["ok"]).ok({"r": 1}))
    e.register_pending_task("boom", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    out = e.run_pending_pass()["data"]["tasks"]
    assert out["noop"] == {"r": 1} and "error" in out["boom"]
    e.close()


def test_flush_session_seals_and_drains_even_if_busy():
    e = _eng(consolidate=10)  # tail is < 10 turns -> only a flush seals it
    e.state_source.add(["尾轮事实一", "尾轮事实二"])
    e._llm = _FakeLLM([{"kind": "fact", "content": "尾巴"}])
    e._touch_session("s", last_activity=datetime.now(UTC).isoformat())  # busy
    r = e.flush_session("s")["data"]
    assert r["committed"] and r["batches"] == 1 and r["memories"] == 1
    assert e.session_state("s")["cursor_id"] == 2
    e.close()


def test_chat_batch_cooldown_keeps_messages_no_loss():
    """Repeated extraction failures enter a COOLDOWN (default 20 min) WITHOUT advancing
    the cursor -> no message is ever dropped; after cooldown it retries the same window."""
    import time

    from hitmind.core import topic as T

    e = _eng()
    e.state_source.add(["失败事实甲", "失败事实乙"])
    e._llm = _FakeLLM([], fail=True)
    e.note_activity("s")
    cooldown_seen = False
    for _ in range(T.CHAT_BATCH_MAX_FAILS):
        r = e.process_chat_batch("s")["data"]
        if r.get("skipped") == "cooldown":
            cooldown_seen = True
            break
    assert cooldown_seen
    st = e.session_state("s")
    # cursor NOT advanced (nothing lost), cooldown deadline in the future
    assert st["cursor_id"] == 0 and st["fails"] == 0
    assert int(st["batch_start"]) > int(time.time())
    # during cooldown: short-circuits, still no advance
    r2 = e.process_chat_batch("s")["data"]
    assert r2.get("skipped") == "cooldown" and e.session_state("s")["cursor_id"] == 0
    # cooldown expires -> retries the SAME window; now healthy -> both messages processed
    e._touch_session("s", batch_start=0)
    e._llm = _FakeLLM([{"kind": "fact", "content": "事实甲"},
                       {"kind": "fact", "content": "事实乙"}])
    r3 = e.process_chat_batch("s")["data"]
    assert r3["committed"] and r3["range"] == [1, 2] and r3["memories"] == 2
    assert e.session_state("s")["cursor_id"] == 2
    e.close()
