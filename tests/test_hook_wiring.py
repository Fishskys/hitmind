"""Hook wiring for the session-boundary flush.

Bug background (fixed): the adapter registered ``provider.on_session_end`` on Hermes'
``on_session_end`` plugin hook, assuming it was a *session boundary*. In Hermes that hook
fires at the END OF EVERY TURN (turn_finalizer), so every turn's ending ran
``flush_session()`` → the open tail got sealed and drained EVERY turn and the
``chat_quiet_seconds=3600`` quiet-window never got a chance (log: sealed=0, chat_batch
committed 2-12s after every Turn ended).

Fix: register the flush on the REAL session boundary hook ``on_session_finalize``
(/new, /reset, compaction, shutdown) instead of the per-turn ``on_session_end``.
"""

import tempfile
import time

import hitmind.adapters.hermes as H


class _FakeCtx:
    def __init__(self):
        self.provider = None
        self.aux = []
        self.hooks = {}

    def register_memory_provider(self, provider):
        self.provider = provider

    def register_auxiliary_task(self, key, **kw):
        self.aux.append((key, kw))

    def register_hook(self, name, cb):
        self.hooks[name] = cb


def _ctx_with_hooks():
    ctx = _FakeCtx()
    H.register(ctx)
    return ctx


def test_register_uses_on_session_finalize_not_on_session_end():
    ctx = _ctx_with_hooks()
    assert ctx.hooks.get("on_session_finalize") == ctx.provider.on_session_finalize
    # the per-turn hook is NOT wired to the flush any more
    assert "on_session_end" not in ctx.hooks


class _Src:
    def __init__(self):
        self.rows = []

    def add(self, role, content):
        self.rows.append({"id": len(self.rows) + 1, "role": role, "content": content,
                          "timestamp": None})

    def count_turns_after(self, session_id, after_id=0, **_kw):
        return sum(1 for r in self.rows if r["id"] > after_id and r["role"] == "assistant"
                   and (r["content"] or "").strip())

    def latest_user_id(self, session_id):
        ids = [r["id"] for r in self.rows if r["role"] == "user"]
        return max(ids) if ids else None

    def rows_after_turn_batch(self, session_id, after_id=0, max_turns=10, page=500):
        return [r for r in self.rows if r["id"] > after_id]

    def latest_summary(self, session_id):
        return None


def _provider(consolidate=10):
    p = H.HitMindMemoryProvider()
    p.initialize("s", hermes_home=tempfile.mkdtemp(), agent_context="primary", platform="qqbot")
    p._engine.state_source = _Src()
    p._engine.consolidate_every_turns = consolidate
    p._engine.chat_quiet_seconds = 3600
    p._engine.idle_consolidate_seconds = 0
    return p


def test_on_session_finalize_flushes_the_tail():
    """The real boundary hook (on_session_finalize) seals + drains the sub-N tail."""
    p = _provider(consolidate=10)
    p._engine.state_source.add("user", "tail fact")
    p._engine.state_source.add("assistant", "ok")
    p._engine._llm = None
    p.on_session_finalize(session_id="s")
    for _ in range(100):
        if p._engine.session_state("s").get("committed"):
            break
        time.sleep(0.02)
    assert p._engine.session_state("s")["committed"] == 1
    p.shutdown()


def test_on_session_end_method_still_works_as_provider_boundary():
    """The MemoryProvider ABC's own on_session_end (called by the memory manager at real
    boundaries) is kept — it still flushes."""
    p = _provider(consolidate=10)
    p._engine.state_source.add("user", "sess-end fact")
    p._engine.state_source.add("assistant", "ok")
    p._engine._llm = None
    p.on_session_end(messages=[])
    for _ in range(100):
        if p._engine.session_state("s").get("committed"):
            break
        time.sleep(0.02)
    assert p._engine.session_state("s")["committed"] == 1
    p.shutdown()
