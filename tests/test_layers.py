"""Compaction-driven capture: MANY episodes per session (one per compaction event);
delta extraction compares against the previous COMPACTION summary."""

import tempfile

from hitmind.core.engine import Engine


class _FakeLLM:
    ok = True
    def __init__(self, out):
        self._out = out
        self.calls = []
    def extract_from_summary(self, new_summary, prev_summary):
        self.calls.append((new_summary, prev_summary))
        return {"memories": self._out}


S1 = "【摘要1】讨论了文档拆分"
S2 = "【摘要2】讨论了文档拆分；决定采用分层记忆架构"


def _eng():
    return Engine(str(tempfile.mkdtemp()) + "/d.db")


def test_first_compaction_extracts_all():
    e = _eng()
    e._llm = _FakeLLM([{"kind": "fact", "content": "决定分模块写文档"}])
    r = e.ingest_compaction("sess-A", S1)["data"]
    assert r["first"] is True and r["memories"] == 1 and r["revision"] == 1
    eps = e.list_episodes(session_id="sess-A")["data"]["items"]
    assert len(eps) == 1 and eps[0]["summary"] == S1 and eps[0]["session_id"] == "sess-A"
    assert e._llm.calls[-1][1] is None  # first -> no previous summary
    e.close()


def test_second_compaction_new_row_and_deltas_against_prev_compaction():
    e = _eng()
    e._llm = _FakeLLM([{"kind": "fact", "content": "采用分层记忆架构"}])
    e.ingest_compaction("sess-A", S1)
    r = e.ingest_compaction("sess-A", S2)["data"]
    assert r["first"] is False and r["revision"] == 1
    assert e._llm.calls[-1][1] == S1  # delta compares against the previous COMPACTION summary
    # MANY episodes per session: a new row per compaction event, no overwrite
    eps = e.list_episodes(session_id="sess-A")["data"]["items"]
    assert len(eps) == 2
    summaries = [x["summary"] for x in eps]
    assert S1 in summaries and S2 in summaries
    # the newest row (list is updated_at DESC) is S2
    assert eps[0]["summary"] == S2
    e.close()


def test_episode_stores_summary_verbatim():
    e = _eng()
    e._llm = _FakeLLM([])
    e.ingest_compaction("sess-A", S1)
    ep = e.list_episodes(session_id="sess-A")["data"]["items"][0]
    assert ep["summary"] == S1  # stored as-is, NOT re-generated
    e.close()


def test_no_llm_still_stores_episode():
    e = _eng()
    e._llm = None
    r = e.ingest_compaction("sess-A", S1)["data"]
    assert r["memories"] == 0 and r.get("skipped") == "no_llm"
    assert e.list_episodes(session_id="sess-A")["data"]["count"] == 1
    e.close()


def test_episode_ttl_is_physical_delete():
    e = _eng()
    ep = e.add_episode("摘要", session_id="s", mode="work", trigger="compaction")["data"]
    mid = e.remember("x", "fact", episode_id=ep["id"])["data"]["id"]
    e.conn.execute("UPDATE episodes SET valid_until='2000-01-01T00:00:00+00:00'")
    e.conn.commit()
    e._expire_due()
    assert e.list_episodes()["data"]["count"] == 0
    assert e.get(mid)["data"]["memory"]["episode_id"] is None
    e.close()


def test_add_episode_inserts_distinct_rows():
    e = _eng()
    a = e.add_episode("A", session_id="s", trigger="compaction")["data"]["id"]
    b = e.add_episode("B", session_id="s", trigger="compaction")["data"]["id"]
    assert a != b
    assert e.list_episodes(session_id="s")["data"]["count"] == 2
    e.close()


class _Src:
    """Transcript source: rows list; exposes messages_for_session(after_id) like StateDBSource."""
    def __init__(self, rows):
        self.rows = rows
    def messages_for_session(self, session_id, *, after_id=0, max_rows=4000):
        return [r for r in self.rows if r["id"] > after_id][:max_rows]


def test_work_message_is_incremental_not_history_replay():
    """A later compaction stores ONLY the new messages (id > previous episode's last id),
    not the whole history again."""
    e = _eng()
    e._llm = _FakeLLM([])
    e.state_source = _Src([
        {"id": 1, "role": "user", "content": "第一段"},
        {"id": 2, "role": "assistant", "content": "回复一"},
    ])
    e.ingest_compaction("s", "摘要1")
    # more messages arrive
    e.state_source.rows += [
        {"id": 3, "role": "user", "content": "第二段"},
        {"id": 4, "role": "assistant", "content": "回复二"},
    ]
    e.ingest_compaction("s", "摘要2")
    eps = e.list_episodes(session_id="s")["data"]["items"]
    # newest first: 摘要2 row
    ep2 = [x for x in eps if x["summary"] == "摘要2"][0]
    import json
    ids2 = [m["id"] for m in json.loads(ep2["message"])]
    assert set(ids2) <= {3, 4}            # only the incremental slice, no replay of 1..2
    assert json.loads(ep2["message_id_range"]) == [3, 4]
    e.close()
