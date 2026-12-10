"""Deterministic canonicalization of raw transcript rows into an episode ``message`` JSON.

Keeps what has memory-extraction value — user messages, the assistant's FINAL reply, and
tool calls / tool results — carrying order (``seq``), time (``ts``) and original id.
Drops system prompts, internal run metadata, and large/binary/irrelevant tool outputs.
Zero LLM, never raises.

Entry shapes (all JSON-serialisable):
  {"seq": int, "id": <original id>, "role": "user",      "ts": ..., "content": str}
  {"seq": int, "id": <original id>, "role": "assistant", "ts": ..., "content": str}
  {"seq": int, "id": <original id>, "role": "tool_call", "ts": ..., "name": str, "args": str}
  {"seq": int, "id": <original id>, "role": "tool",      "ts": ..., "name": str, "content": str}
"""

from __future__ import annotations

import json

TOOL_OUTPUT_MAX = 800          # chars per tool result; longer / binary -> short placeholder
TOTAL_MAX = 131072             # chars for the whole JSON snapshot; trimmed if exceeded
_ROLE_PRIO = {"user": 0, "assistant": 1, "tool_call": 2, "tool": 3}


def _tool_calls_of(row: dict) -> list[tuple[str, str]]:
    """Extract (name, args-summary) pairs from a row's ``tool_calls`` (JSON str or list)."""
    tc = row.get("tool_calls")
    if not tc:
        return []
    try:
        data = json.loads(tc) if isinstance(tc, str) else tc
    except Exception:
        return []
    out: list[tuple[str, str]] = []
    if isinstance(data, list):
        for c in data:
            if not isinstance(c, dict):
                continue
            fn = c.get("function") if isinstance(c.get("function"), dict) else {}
            name = fn.get("name") or c.get("name") or ""
            args = fn.get("arguments") if fn else c.get("arguments")
            if isinstance(args, (dict, list)):
                args = json.dumps(args, ensure_ascii=False)
            if name:
                out.append((str(name), str(args or "")[:300]))
    return out


def _is_binary(s: str) -> bool:
    return "\x00" in s


def canonicalize(rows, *, tool_output_max: int = TOOL_OUTPUT_MAX, total_max: int = TOTAL_MAX) -> str:
    """Return a JSON array (string) of canonical entries for ``rows`` (list of dicts with
    id/role/content and optional timestamp/tool_name/tool_calls). Never raises.

    The result is bounded to ``total_max`` chars: when over budget, keep entries by priority
    (user > assistant > tool_call > tool), so long tool-heavy sessions never store multi-MB
    snapshots."""
    out: list[dict] = []
    seq = 0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            role = (r.get("role") or "").strip().lower()
            content = r.get("content")
            content = content if isinstance(content, str) else ("" if content is None else str(content))
            ts = r.get("timestamp") or r.get("ts")
            rid = r.get("id")
            if role.startswith("system") or role in ("developer",):
                continue  # never store system prompts
            if role == "user":
                if not content.strip():
                    continue
                seq += 1
                out.append({"seq": seq, "id": rid, "role": "user", "ts": ts, "content": content})
            elif role == "assistant":
                tcs = _tool_calls_of(r)
                for name, args in tcs:
                    seq += 1
                    out.append({"seq": seq, "id": rid, "role": "tool_call", "ts": ts,
                                "name": name, "args": args})
                # FINAL reply = assistant content WITHOUT tool calls (drops interim/tool-driving turns)
                if content.strip() and not tcs:
                    seq += 1
                    out.append({"seq": seq, "id": rid, "role": "assistant", "ts": ts, "content": content})
            elif role == "tool":
                name = r.get("tool_name") or r.get("name") or ""
                if _is_binary(content):
                    body = f"[binary tool output omitted, len={len(content)}]"
                elif len(content) > tool_output_max:
                    body = content[:tool_output_max] + f"…[truncated, len={len(content)}]"
                else:
                    body = content
                seq += 1
                out.append({"seq": seq, "id": rid, "role": "tool", "ts": ts, "name": name, "content": body})
            # any other role = internal run metadata -> dropped
        except Exception:
            continue
    try:
        full = json.dumps(out, ensure_ascii=False)
    except Exception:
        return "[]"
    if len(full) <= total_max:
        return full
    # over budget: keep by priority (user/assistant/tool_call before tool), newest-first ties
    budget = total_max
    kept: list[dict] = []
    ordered = sorted(out, key=lambda e: (_ROLE_PRIO.get(e["role"], 4), -e["seq"]))
    for e in ordered:
        s = len(json.dumps(e, ensure_ascii=False)) + 1
        if s <= budget:
            kept.append(e)
            budget -= s
    kept.sort(key=lambda e: e["seq"])
    try:
        return json.dumps(kept, ensure_ascii=False)
    except Exception:
        return "[]"
