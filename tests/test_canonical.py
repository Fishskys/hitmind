"""Deterministic canonicalization of raw transcript rows into an episode ``message`` JSON."""

import json

from hitmind.core.canonical import canonicalize


def _rows():
    return [
        {"id": 1, "role": "system", "content": "SYS PROMPT", "timestamp": "t0"},
        {"id": 2, "role": "user", "content": "帮我查一下天气", "timestamp": "t1"},
        {"id": 3, "role": "assistant", "content": "", "timestamp": "t2",
         "tool_calls": json.dumps([{"function": {"name": "get_weather", "arguments": '{"city":"北京"}'}}])},
        {"id": 4, "role": "tool", "content": "晴 25℃", "tool_name": "get_weather", "timestamp": "t3"},
        {"id": 5, "role": "assistant", "content": "北京今天晴，25 度。", "timestamp": "t4"},
        {"id": 6, "role": "user", "content": "   ", "timestamp": "t5"},  # empty user -> dropped
        {"id": 7, "role": "tool", "content": "X" * 5000, "tool_name": "big", "timestamp": "t6"},
        {"id": 8, "role": "internal_meta", "content": "run id 123", "timestamp": "t7"},  # dropped
    ]


def test_keeps_user_final_reply_and_tool_call_drops_system_and_meta():
    out = json.loads(canonicalize(_rows()))
    # system prompt + empty user + internal_meta dropped
    assert "system" not in [x.get("role") for x in out]
    # user kept, interim assistant (tool-driving, empty content) dropped, final assistant kept
    users = [x for x in out if x["role"] == "user"]
    assert len(users) == 1 and users[0]["content"] == "帮我查一下天气"
    finals = [x for x in out if x["role"] == "assistant"]
    assert len(finals) == 1 and finals[0]["content"].startswith("北京今天晴")
    # tool call kept with name + args
    tcs = [x for x in out if x["role"] == "tool_call"]
    assert len(tcs) == 1 and tcs[0]["name"] == "get_weather" and "北京" in tcs[0]["args"]
    # small tool result kept verbatim
    tools = [x for x in out if x["role"] == "tool"]
    assert any(t["content"] == "晴 25℃" for t in tools)
    # order preserved by seq
    assert [x["seq"] for x in out] == sorted(x["seq"] for x in out)
    # original ids + timestamps carried
    assert users[0]["id"] == 2 and users[0]["ts"] == "t1"


def test_large_tool_output_truncated_with_placeholder():
    out = json.loads(canonicalize(_rows(), tool_output_max=100))
    big = [t for t in out if t["role"] == "tool" and t.get("name") == "big"][0]
    assert len(big["content"]) <= 100 + 40  # truncated body + short suffix
    assert "truncated" in big["content"]


def test_total_budget_keeps_user_and_assistant_over_tool():
    # many tool rows would blow the budget; user/assistant entries must survive the trim
    rows = [{"id": 1, "role": "user", "content": "关键问题", "timestamp": "t"}]
    rows += [{"id": 2 + i, "role": "tool", "tool_name": "x", "content": "Z" * 500} for i in range(200)]
    rows += [{"id": 999, "role": "assistant", "content": "关键答复", "timestamp": "t"}]
    out = json.loads(canonicalize(rows, total_max=4000))
    assert len(canonicalize(rows, total_max=4000)) <= 4000 + 50
    roles = [e["role"] for e in out]
    contents = [e.get("content") for e in out if e["role"] in ("user", "assistant")]
    assert "关键问题" in contents and "关键答复" in contents   # high-priority kept
    assert roles.count("tool") < 200                            # tools trimmed


def test_never_raises_on_garbage():
    assert canonicalize(None) == "[]"
    assert canonicalize([None, 3, "x", {}]) == "[]"
    assert json.loads(canonicalize([{"role": "user", "content": "ok"}]))[0]["content"] == "ok"
