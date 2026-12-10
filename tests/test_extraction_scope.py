"""Extraction input is filtered by sync_roles + length floors, but the stored
Episode.message is ALWAYS the complete canonical snapshot (no filtering).

Verifies the boundary the user specified: sync_roles/length only change what is FED to the
extraction LLM (the extraction *target*), never what is saved as the episode message.
"""

import tempfile

from hitmind.core.engine import Engine


class _LLM:
    ok = True
    def __init__(self):
        self.calls = []
    def extract_from_messages(self, messages):
        self.calls.append(messages)
        return {"memories": []}


def _engine(roles="user,assistant", umin=0, amin=0):
    eng = Engine(tempfile.mktemp(suffix=".db"), sync_roles=roles,
                 sync_user_min=umin, sync_assistant_min=amin)
    eng._llm = _LLM()
    return eng


# canonical entries just like canonical_entries() would produce
_ENTRIES = [
    {"seq": 1, "id": 1, "role": "user", "content": "帮我查下天气"},
    {"seq": 2, "id": 2, "role": "tool_call", "name": "get_weather", "args": '{"city":"SH"}'},
    {"seq": 3, "id": 3, "role": "tool", "name": "get_weather", "content": "晴 25度"},
    {"seq": 4, "id": 4, "role": "assistant", "content": "上海今天晴，25 度。"},
]


def test_extraction_input_user_only():
    eng = _engine(roles="user")
    out = eng._extraction_input(_ENTRIES)
    assert [e["role"] for e in out] == ["user"]


def test_extraction_input_user_assistant():
    eng = _engine(roles="user,assistant")
    out = eng._extraction_input(_ENTRIES)
    assert [e["role"] for e in out] == ["user", "assistant"]


def test_extraction_input_with_tool_call_only():
    eng = _engine(roles="user,assistant,tool_call")
    out = eng._extraction_input(_ENTRIES)
    assert [e["role"] for e in out] == ["user", "tool_call", "assistant"]
    tc = next(e for e in out if e["role"] == "tool_call")
    assert "get_weather" in tc["content"] and "SH" in tc["content"]


def test_extraction_input_all_roles():
    eng = _engine(roles="user,assistant,tool_call,tool_result")
    out = eng._extraction_input(_ENTRIES)
    assert [e["role"] for e in out] == ["user", "tool_call", "tool", "assistant"]


def test_length_floor_filters_extraction_only():
    eng = _engine(roles="user,assistant", amin=100)  # assistant reply is 12 chars -> dropped
    out = eng._extraction_input(_ENTRIES)
    assert [e["role"] for e in out] == ["user"]  # assistant too short


def test_message_stays_complete_regardless_of_roles():
    """The stored episode message must contain ALL roles even when sync_roles='user'."""
    from hitmind.core.canonical import canonical_entries
    raw = [
        {"id": 1, "role": "user", "content": "q"},
        {"id": 2, "role": "assistant", "content": "", "tool_calls": '[{"function":{"name":"t","arguments":"{}"}}]'},
        {"id": 3, "role": "tool", "content": "result", "tool_name": "t"},
        {"id": 4, "role": "assistant", "content": "final answer"},
    ]
    entries = canonical_entries(raw)
    # message keeps user, tool_call, tool, assistant (complete)
    assert [e["role"] for e in entries] == ["user", "tool_call", "tool", "assistant"]
    # but extraction with roles='user' sees only user
    eng = _engine(roles="user")
    assert [e["role"] for e in eng._extraction_input(entries)] == ["user"]
