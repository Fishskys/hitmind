"""Host-owned LLM wrapper for cluster finalization (Hermes only).

Uses the host's ``ctx.llm`` (``agent.plugin_llm.PluginLlm``) — the ONLY LLM access
surface, so HitMind never touches provider config or API keys. The topic-finalize
call is routed through a plugin-registered auxiliary task ``hitmind_topic``:
the user picks provider/model for that task in the standard ``auxiliary`` config;
if they leave it empty the host falls back to the main model automatically.

Duck-typed on purpose: this module never imports ``agent`` — the provider passes in
the ``ctx.llm`` object at initialize() time.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from ...logging_setup import HERMES, get_logger

logger = get_logger(HERMES)

TASK_KEY = "hitmind_topic"

# Per-attempt ceiling for a host LLM call. A hung/very-slow host call must NOT block an
# idle pass forever, so each attempt runs on a daemon thread joined with this timeout
# (attempts themselves are already bounded: task-routed then main-model, i.e. <=2).
HARD_TIMEOUT_S = float(os.environ.get("HITMIND_LLM_TIMEOUT_S", "90"))


def _bounded(fn, timeout: float):
    """Run fn() on a daemon thread, returning (result, exc); on timeout -> (None, TimeoutError)."""
    box: dict[str, Any] = {}

    def run():
        try:
            box["res"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["exc"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return None, TimeoutError(f"hitmind llm call exceeded {timeout}s")
    return box.get("res"), box.get("exc")

_SYS = (
    "你是长期记忆聚类审核器。给定同一候选簇按时间排序的记忆（[0]、[1]…）：\n"
    "1. 判断它们是否围绕**同一具体事物/项目/偏好/事件**（仅大类领域相近不算同一件事）。\n"
    "2. 若为同一件事，检查较新条目是否**推翻、修改或更新**了较旧条目的事实/参数/状态（仅补充平行细节不算更正）。\n"
    '输出 JSON：{"same_matter":true/false,"topic":"同一件事时填<=30字中文主题（含主体+对象），否则空串","corrections":[{"index":较新序号,"corrects":被更正的旧序号,"note":"变更点简述"}]}'
)

_SEG_SYS = (
    "你是长期记忆提取器。从下方【累积会话摘要】中提取值得跨会话保留的记忆点（可为空）。\n"
    '输出 JSON：{"memories":[{"kind":"persona|fact|event|procedure","title":"可选短标题","content":"..."}]}'
)

_DELTA_SYS = (
    "你是长期记忆增量提取器。对比【上一版摘要】与【最新摘要】，仅提取**新增**或**状态/结论发生变化**的长期记忆点；"
    "上一版已涵盖或仅换说法的内容一律忽略（可为空）。\n"
    '输出 JSON：{"memories":[{"kind":"persona|fact|event|procedure","title":"可选短标题","content":"..."}]}'
)

_MSG_SYS = (
    "你是长期记忆提取器。从下方真实对话中提取值得跨会话保留的记忆点（可为空）。"
    "重点捕获用户明确陈述的偏好、决策、环境配置与项目事实；忽略寒暄、一次性调试过程及助手的通用知识科普。\n"
    '输出 JSON：{"memories":[{"kind":"persona|fact|event|procedure","title":"可选短标题","content":"..."}]}'
)

_REVIEW_SYS = (
    "你是长期记忆去重复核器。对比【旧记忆】与【新候选】：\n"
    "- same：二者是否描述同一具体事实、偏好、事件或流程。\n"
    "- update：仅当 same=true 时有效。若新候选包含**状态变更、参数更正或旧记忆缺失的关键新细节**（应以新版取代旧版），填 true；"
    "若语义等价、仅换说法或旧记忆已完整涵盖，填 false。\n"
    '输出 JSON：{"same":true/false,"update":true/false}'
)


class HostClusterLLM:
    """Adapter over ``ctx.llm`` (PluginLlm). ``ok`` gates use in run_finalize_pass."""

    def __init__(self, plugin_llm: Any, *, task: str = TASK_KEY) -> None:
        self._llm = plugin_llm
        self._task = task
        self.ok = plugin_llm is not None
        # per-memory length limit surfaced dynamically in the extraction prompts (0=off)
        self.memory_max_chars = 1024

    def _sys(self, base: str) -> str:
        """Append the shared memory-extraction requirements to an extraction prompt.

        Always appends the shared suffix (kind taxonomy / admission bar / atomicity &
        self-contained rules), and — only when ``memory_max_chars > 0`` — the
        configurable per-memory length instruction (otherwise a short expression hint).
        """
        suffix = (
            "\n约束：\n"
            "- 分类（kind）：persona（身份/长期偏好/习惯）、fact（客观事实/环境配置/项目状态）、"
            "event（已发生或已排期的关键节点）、procedure（可复用的操作流程/规范）。\n"
            "- 准入：仅提取未来跨会话仍有用的信息；剔除临时报错细节、工具原始输出及无长期价值的问答。\n"
            "- 原子化与自包含：单条只讲一件事，合并同义表述避免重复；将“我/它/该项目”还原为具体名称，确保脱离对话独立可读。"
        )
        if self.memory_max_chars > 0:
            suffix += f"\n- 长度：单条 content 不超过 {self.memory_max_chars} 个字符（直接写清事实与关键参数，勿为凑字数压缩省略）。"
        else:
            suffix += "\n- 表达：直接写清事实与关键参数，勿无故压缩省略。"
        return base + suffix

    def _structured(self, instructions: str, user_text: str) -> dict | None:
        # Host structured completion (JSON mode); task-routed, else main model.
        # Attempts are bounded (<=2) and each is time-boxed by HARD_TIMEOUT_S so a hung
        # host call can never block an idle pass indefinitely.
        attempts = []
        if self._task:
            attempts.append({"task": self._task})
        attempts.append({})
        for extra in attempts:
            res, exc = _bounded(
                lambda extra=extra: self._llm.complete_structured(
                    instructions=instructions,
                    input=[{"type": "text", "text": user_text}],
                    json_mode=True,
                    **extra,
                ),
                HARD_TIMEOUT_S,
            )
            if exc is not None:
                logger.debug("structured call %r failed: %s", extra.get("task"), exc)
                continue
            parsed = getattr(res, "parsed", None)
            if isinstance(parsed, dict):
                return parsed
        return None

    def _complete_structured(self, user_text: str) -> dict | None:
        return self._structured(_SYS, user_text)

    def finalize(self, members: list[str]) -> dict | None:
        if not members or not self.ok:
            return None
        block = "\n".join(f"[{i}] {t}" for i, t in enumerate(members))
        obj = self._complete_structured(block)
        if not isinstance(obj, dict):
            return None
        topic = str(obj.get("topic") or "").strip()[:40]
        same = bool(obj.get("same_matter")) and bool(topic)
        return {"same_matter": same, "topic": topic, "corrections": obj.get("corrections") or []}

    def extract_from_summary(self, new_summary: str, prev_summary: str | None) -> dict | None:
        """Extract memories from a Hermes compaction summary.

        First compaction (prev_summary is None): extract all durable memories.
        Later compactions: extract ONLY what changed vs the previous summary.
        (Hermes summaries are cumulative & budget-bounded, so a plain re-extract would
        duplicate; the delta compare keeps it cheap and non-redundant.)
        """
        if not self.ok or not (new_summary or "").strip():
            return None
        if prev_summary is None:
            obj = self._structured(self._sys(_SEG_SYS), new_summary)
        else:
            text = f"【上一版摘要】\n{prev_summary}\n\n【最新摘要】\n{new_summary}"
            obj = self._structured(self._sys(_DELTA_SYS), text)
        if not isinstance(obj, dict):
            return None
        mems = obj.get("memories") or []
        return {"memories": mems if isinstance(mems, list) else []}

    def extract_from_messages(self, messages: list[dict]) -> dict | None:
        """Chat batch: extract durable memories from a window of raw conversation.

        Returns ``{"memories": [...]}`` on SUCCESS (possibly empty), or ``None`` on
        FAILURE (LLM unavailable / unparseable) so the caller keeps the cursor & retries.
        """
        if not self.ok or not messages:
            return None
        block = "\n".join(f"{m.get('role', 'user')}: {m.get('content', '')}" for m in messages)
        obj = self._structured(self._sys(_MSG_SYS), block)
        if not isinstance(obj, dict):
            return None
        mems = obj.get("memories") or []
        return {"memories": mems if isinstance(mems, list) else []}

    def review_verdict(self, candidate: str, prior: str) -> dict | None:
        """Decide whether an inactive candidate is the SAME matter as a prior memory and,
        if so, whether it UPDATES (bumps a new version) or merely CORROBORATES it.
        Returns {"same": bool, "update": bool} or None on failure."""
        if not self.ok:
            return None
        text = f"【旧记忆】\n{prior}\n\n【新候选】\n{candidate}"
        obj = self._structured(_REVIEW_SYS, text)
        if not isinstance(obj, dict) or "same" not in obj:
            return None
        return {"same": bool(obj.get("same")), "update": bool(obj.get("update"))}
