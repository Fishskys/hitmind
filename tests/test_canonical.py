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


def test_only_tool_output_is_limited_others_full():
    # a long user msg, a long final assistant reply, and long tool-call args must NOT be truncated
    long = "甲" * 10000
    rows = [
        {"id": 1, "role": "user", "content": long, "timestamp": "t1"},
        {"id": 2, "role": "assistant", "content": "", "timestamp": "t2",
         "tool_calls": json.dumps([{"function": {"name": "t", "arguments": long}}])},
        {"id": 3, "role": "assistant", "content": long, "timestamp": "t3"},
        {"id": 4, "role": "tool", "content": long, "tool_name": "t", "timestamp": "t4"},
    ]
    out = json.loads(canonicalize(rows))  # default tool_output_max=2000
    users = [e for e in out if e["role"] == "user"]
    finals = [e for e in out if e["role"] == "assistant"]
    tcs = [e for e in out if e["role"] == "tool_call"]
    tools = [e for e in out if e["role"] == "tool"]
    assert len(users[0]["content"]) == 10000          # user: full
    assert len(finals[0]["content"]) == 10000         # final assistant: full
    assert len(tcs[0]["args"]) == 10000               # tool-call args: full (no 300 cap)
    assert len(tools[0]["content"]) <= 2000 + 40      # tool output: truncated at 2000


def test_never_raises_on_garbage():
    assert canonicalize(None) == "[]"
    assert canonicalize([None, 3, "x", {}]) == "[]"
    assert json.loads(canonicalize([{"role": "user", "content": "ok"}]))[0]["content"] == "ok"
