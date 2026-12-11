"""Content-free representation estimates; never provider usage or billing estimates."""

import json
import math


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def chars_per_token_for_model(model: str | None) -> tuple[float, str]:
    """Hiệu chỉnh tỉ lệ ký tự/token theo họ model (đo trên dữ liệu thực tế DevSprout).

    - Claude/Anthropic trên mã nguồn + tiếng Việt: ~2,1 chars/tok (thực đo 2,04–2,24).
    - GPT / Codex (`cx/`): ~3,5 chars/tok (thực đo 3,59–3,62).
    - Gemini: ~3,2 chars/tok.
    - Mặc định / không rõ / mock: 4,0 chars/tok (`json-chars-div4-v1`) để tương thích ngược.
    """
    if not isinstance(model, str) or not model.strip():
        return 4.0, "json-chars-div4-v1"
    lower = model.strip().lower()
    if lower in {"mock", "fixture", "test", "default"}:
        return 4.0, "json-chars-div4-v1"
    if "claude" in lower or "anthropic" in lower or lower.startswith("cc/"):
        return 2.1, "model-calibrated-chars-div2.1-v1"
    if any(tag in lower for tag in ("gpt", "codex", "o1", "o3", "o4")) or lower.startswith("cx/"):
        return 3.5, "model-calibrated-chars-div3.5-v1"
    if "gemini" in lower:
        return 3.2, "model-calibrated-chars-div3.2-v1"
    return 3.0, "model-calibrated-chars-div3.0-v1"


def estimate_tokens(value, *, model: str | None = None, chars_per_token: float | None = None) -> int:
    text = value if isinstance(value, str) else encoded(value)
    cpt = chars_per_token if (chars_per_token is not None and chars_per_token > 0) else chars_per_token_for_model(model)[0]
    return math.ceil(len(text) / cpt)


def size(value, *, chars_per_token: float = 4.0):
    text = encoded(value)
    return {"chars": len(text), "bytes": len(text.encode("utf-8")),
            "estimated_tokens": math.ceil(len(text) / chars_per_token)}


def request_metrics(messages, tools, *, model: str | None = None, chars_per_token: float | None = None):
    cpt, estimator = (
        (float(chars_per_token), f"model-calibrated-chars-div{chars_per_token:g}-v1")
        if (chars_per_token is not None and chars_per_token > 0)
        else chars_per_token_for_model(model)
    )
    groups = {name: [] for name in ("system", "task_handoff", "assistant_history", "tool_results", "synthesized_context")}
    for index, message in enumerate(messages):
        role = message.get("role")
        name = ("system" if role == "system" else "task_handoff" if index == 1 and role == "user"
                else "assistant_history" if role == "assistant" else "tool_results" if role == "tool"
                else "synthesized_context")
        groups[name].append(message)
    return {"estimator": estimator, "groups": {name: size(value, chars_per_token=cpt) for name, value in groups.items()},
            "tool_schemas": size(tools, chars_per_token=cpt),
            "total": size({"messages": messages, "tools": tools}, chars_per_token=cpt)}


def common_prefix_length(left: str, right: str) -> int:
    """Length of the shared leading text (binary search on C-level slice comparisons)."""
    low, high = 0, min(len(left), len(right))
    while low < high:
        middle = (low + high + 1) // 2
        if left[:middle] == right[:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def prefix_reuse(previous: str | None, current: str, *, scope: str) -> dict:
    """How much of this request repeats the previous request of the same role and work, from the first byte.

    A provider prefix cache can only reuse that leading part. Counts only; no content is recorded.
    """
    shared = common_prefix_length(previous, current) if previous else 0
    return {"scope": scope if previous else "none", "shared_chars": shared, "request_chars": len(current),
            "ratio": round(shared / len(current), 4) if current else 0.0}
