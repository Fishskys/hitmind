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

TOOL_OUTPUT_MAX = 2000         # chars per tool result; longer / binary -> short placeholder


def _tool_calls_of(row: dict) -> list[tuple[str, str]]:
    """Extract (name, args) pairs from a row's ``tool_calls`` (JSON str or list)."""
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
                out.append((str(name), str(args or "")))
    return out


def _is_binary(s: str) -> bool:
    return "\x00" in s


def canonical_entries(rows, *, tool_output_max: int = TOOL_OUTPUT_MAX) -> list[dict]:
    """Return the list of canonical entries for ``rows`` (see module docstring). Never raises.

    The ONLY size limit is on tool RESULTS (``role=tool``): longer than ``tool_output_max``
    (default 2000) chars -> truncated (binary -> placeholder). User messages, the assistant's
    final reply, and tool-call args are stored in full (no cap).
    """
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
    return out


def canonicalize(rows, *, tool_output_max: int = TOOL_OUTPUT_MAX) -> str:
    """Return a JSON array (string) of canonical entries for ``rows``. Never raises."""
    out = canonical_entries(rows, tool_output_max=tool_output_max)
    try:
        return json.dumps(out, ensure_ascii=False)
    except Exception:
        return "[]"
