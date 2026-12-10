"""Tests for the shared capture-policy gate (hitmind/capture_policy.py) and its DSH binding."""

from __future__ import annotations

import tempfile

from hitmind import capture_policy as cp


def test_parse_roles_four_options_and_alias():
    assert cp.parse_roles("user") == {"user"}
    assert cp.parse_roles("user,assistant") == {"user", "assistant"}
    assert cp.parse_roles("user,assistant,tool_call") == {"user", "assistant", "tool_call"}
    # tool_result is an alias for the canonical 'tool' entry role
    assert cp.parse_roles("user,assistant,tool_call,tool_result") == {"user", "assistant", "tool_call", "tool"}
    assert cp.parse_roles("") == {"user"}
    assert cp.parse_roles(None) == {"user"}


def test_should_capture_role_filter():
    roles = cp.parse_roles("user")
    assert cp.should_capture("assistant", "x" * 50, roles=roles, user_min=5, assistant_min=10)[0] is False
    assert cp.should_capture("user", "a long enough user message", roles=roles, user_min=5, assistant_min=10)[0] is True


def test_should_capture_min_length():
    roles = cp.parse_roles("user,assistant")
    assert cp.should_capture("user", "hi", roles=roles, user_min=5, assistant_min=10)[0] is False      # too short
    assert cp.should_capture("user", "hello there", roles=roles, user_min=5, assistant_min=10)[0] is True
    assert cp.should_capture("assistant", "short", roles=roles, user_min=5, assistant_min=10)[0] is False
    assert cp.should_capture("assistant", "a long assistant reply", roles=roles, user_min=5, assistant_min=10)[0] is True


def test_should_capture_skip_context():
    roles = cp.parse_roles("user")
    skip = cp.parse_contexts("cron,subagent")
    ok, _ = cp.should_capture("user", "a sufficiently long message here", roles=roles, user_min=5,
                              assistant_min=10, context="cron", skip_contexts=skip)
    assert ok is False
    ok, _ = cp.should_capture("user", "a sufficiently long message here", roles=roles, user_min=5,
                              assistant_min=10, context="primary", skip_contexts=skip)
    assert ok is True


def test_machine_envelope_stripped():
    roles = cp.parse_roles("user")
    ok, clean = cp.should_capture("user", "[CONTEXT COMPACTION] blah blah", roles=roles, user_min=5, assistant_min=10)
    assert ok is False  # whole-turn machine scaffolding dropped
    ok, clean = cp.should_capture("user", "[SYSTEM NOTE] the real human question is long enough",
                                  roles=roles, user_min=5, assistant_min=10)
    assert ok is True and clean == "the real human question is long enough"


def test_custom_sanitizer_used():
    roles = cp.parse_roles("user")
    ok, clean = cp.should_capture("user", "XXX keep me please", roles=roles, user_min=5, assistant_min=10,
                                  sanitizer=lambda t: (t or "").replace("XXX ", ""))
    assert ok is True and clean == "keep me please"


def test_daemon_append_turn_stores_all_roles(monkeypatch):
    """append_turn stores ALL roles (complete message); only skip_contexts gates capture.

    Role/length no longer gate storage — they are applied later at extraction time so the
    Episode.message is always the complete normalized transcript.
    """
    monkeypatch.setenv("HITMIND_SYNC_ROLES", "user")
    monkeypatch.setenv("HITMIND_SYNC_USER_MIN", "5")
    monkeypatch.setenv("HITMIND_SKIP_CONTEXTS", "cron")
    from hitmind.daemon import Daemon
    d = Daemon(tempfile.mktemp(suffix=".db"), agent_id="t")
    try:
        # short user turn -> STILL stored (length no longer gates capture)
        r = d.handle("append_turn", {"session_id": "s1", "role": "user", "content": "hi"})
        assert r.get("ok") is True and r.get("id")
        assert d.store.count_after("s1") == 1
        # assistant NOT in sync_roles -> STILL stored (role no longer gates capture)
        r = d.handle("append_turn", {"session_id": "s1", "role": "assistant", "content": "a long assistant reply"})
        assert r.get("ok") is True and r.get("id")
        assert d.store.count_after("s1") == 2
        # skip_context still drops the turn
        r = d.handle("append_turn", {"session_id": "s1", "role": "user", "content": "run the cron job", "context": "cron"})
        assert r.get("skipped") == "policy"
        assert d.store.count_after("s1") == 2
    finally:
        d.store.close()
        for e in (d.serve, d.worker):
            try:
                e.conn.close()
            except Exception:
                pass
