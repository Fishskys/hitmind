"""Turn boundary = user + Assistant-Final.

A turn is COMPLETE only once its Assistant-Final lands (role=assistant, finish_reason='stop',
no tool_calls, non-empty content, excluding display_kind failed_turn/hidden). This exercises
the real StateDBSource and DaemonTurnStore logic (not the chat-batch fakes):

  * a dangling user (no reply yet) is NOT a complete turn — it never inflates the threshold;
  * interim tool-driving assistant rows (finish_reason='tool_calls') are NOT final;
  * failed/hidden assistant rows are NOT final;
  * rows_after_turn_batch includes rows up to and including the Nth final, leaving the next,
    still-open turn for the following batch;
  * has_full_batch_after is a correct cheap early-exit.
"""

import sqlite3
import tempfile

from hitmind.core.state_source import StateDBSource


def _mk_state_db(rows):
    path = tempfile.mktemp(suffix=".db")
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE messages("
        "id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
        "tool_name TEXT, tool_calls TEXT, timestamp TEXT, finish_reason TEXT, "
        "display_kind TEXT, active INTEGER DEFAULT 1)"
    )
    for i, r in enumerate(rows, start=1):
        c.execute(
            "INSERT INTO messages(id, session_id, role, content, tool_name, tool_calls, "
            "timestamp, finish_reason, display_kind, active) VALUES(?,?,?,?,?,?,?,?,?,1)",
            (i, "s", r.get("role"), r.get("content", ""), r.get("tool_name"),
             r.get("tool_calls"), None, r.get("finish_reason"), r.get("display_kind")),
        )
    c.commit()
    c.close()
    return path


def _u(t):
    return {"role": "user", "content": t}


def _final(t):
    return {"role": "assistant", "content": t, "finish_reason": "stop"}


def _interim(t="calling tool", tc='[{"id":"1"}]'):
    return {"role": "assistant", "content": t, "finish_reason": "tool_calls", "tool_calls": tc}


def test_dangling_user_not_counted():
    db = _mk_state_db([_u("q1"), _final("a1"), _u("q2")])  # q2 has no reply yet
    src = StateDBSource(db)
    assert src.count_turns_after("s", 0) == 1  # only the completed turn
    src.close()


def test_interim_tool_turn_not_final():
    db = _mk_state_db([_u("q"), _interim(), _final("a-final")])
    src = StateDBSource(db)
    assert src.count_turns_after("s", 0) == 1
    # the whole turn (incl. the interim tool-driving row) is in the batch window
    win = src.rows_after_turn_batch("s", 0, max_turns=1)
    assert [r["role"] for r in win] == ["user", "assistant", "assistant"]
    assert win[-1]["content"] == "a-final"
    src.close()


def test_failed_and_hidden_excluded():
    db = _mk_state_db([
        _u("q"),
        {"role": "assistant", "content": "boom", "finish_reason": "stop", "display_kind": "failed_turn"},
        {"role": "assistant", "content": "hidden", "finish_reason": "stop", "display_kind": "hidden"},
        _final("real"),
    ])
    src = StateDBSource(db)
    assert src.count_turns_after("s", 0) == 1  # only the real final
    src.close()


def test_rows_after_turn_batch_cuts_on_final_boundary():
    db = _mk_state_db([
        _u("q1"), _final("a1"),          # turn 1
        _u("q2"), _final("a2"),          # turn 2
        _u("q3"),                        # turn 3, still open
    ])
    src = StateDBSource(db)
    win = src.rows_after_turn_batch("s", 0, max_turns=2)
    # up to and including the 2nd final; q3 (open next turn) is excluded
    assert [(r["role"], r["content"]) for r in win] == [
        ("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "a2"),
    ]
    assert src.count_turns_after("s", 0) == 2
    src.close()


def test_count_with_up_to_id_bounds_cursor_advance():
    db = _mk_state_db([_u("q1"), _final("a1"), _u("q2"), _final("a2")])
    src = StateDBSource(db)
    win = src.rows_after_turn_batch("s", 0, max_turns=1)
    last_id = win[-1]["id"]
    # counting only up to the batch's last id excludes the not-yet-sliced turn 2
    assert src.count_turns_after("s", 0, up_to_id=last_id) == 1
    src.close()


def test_has_full_batch_after():
    db = _mk_state_db([_u("q1"), _final("a1"), _u("q2"), _final("a2")])
    src = StateDBSource(db)
    assert src.has_full_batch_after("s", 0, 1) is True
    assert src.has_full_batch_after("s", 0, 2) is True
    assert src.has_full_batch_after("s", 0, 3) is False
    src.close()


def test_daemon_turn_store_roundtrip():
    from hitmind.daemon import DaemonTurnStore
    path = tempfile.mktemp(suffix=".db")
    st = DaemonTurnStore(path)
    sid = "sess"
    st.append(sid, "user", "q1")
    st.append(sid, "assistant", "a1", finish_reason="stop")
    assert st.count_turns_after(sid, 0) == 1
    st.append(sid, "user", "q2")  # dangling
    assert st.count_turns_after(sid, 0) == 1
    st.append(sid, "assistant", "a2", finish_reason="stop")
    assert st.count_turns_after(sid, 0) == 2
    assert st.has_full_batch_after(sid, 0, 2) is True
    assert st.has_full_batch_after(sid, 0, 3) is False
    st.close()
