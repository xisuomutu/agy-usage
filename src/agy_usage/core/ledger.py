"""7 桶计费守恒账本、轻量 Token 估算与 FNV-1a 稳定 revision 计算（纯 Python 3.12 标准库）。

核心计算口径：
- context_tokens = input_tokens + cache_read_tokens + cache_write_tokens
- billed_tokens  = input_tokens + cache_read_tokens + cache_write_tokens + output_tokens
- cache_hit_rate = cache_read_tokens / context_tokens
- 7 桶严格守恒：sum(base, user, skill_inject, tool_calls, thinking, answers, unattributed) === billed_tokens
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..contracts import (
    LEDGER_DAYS_MAX,
    TOKEN_BUCKETS,
    ActivityDay,
    calc_billed_tokens,
    calc_context_tokens,
    empty_token_parts,
)

CHARS_PER_TOKEN = 4
ROLE_OVERHEAD = 4
BLOCK_OVERHEAD = 4

PROMPT_BUCKETS: tuple[str, ...] = (
    "base",
    "user",
    "skill_inject",
    "tool_calls",
    "thinking",
    "answers",
)

_BASE36_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _to_base36(value: int) -> str:
    n = value & 0xFFFFFFFF
    if n == 0:
        return "0"
    digits: list[str] = []
    while n > 0:
        n, rem = divmod(n, 36)
        digits.append(_BASE36_ALPHABET[rem])
    return "".join(reversed(digits))


def fnv1a_32(parts: Sequence[str]) -> int:
    """32-bit FNV-1a 哈希（初值 0x811c9dc5，乘 0x01000193，段间 0x1d 分隔）。

    与 storage/base.py 中的分片哈希实现保持逐位一致。
    """
    h = 0x811C9DC5
    for part in parts:
        for ch in part:
            h ^= ord(ch)
            h = (h * 0x01000193) & 0xFFFFFFFF
        h ^= 0x1D
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h & 0xFFFFFFFF


def stable_revision(parts: Sequence[str]) -> str:
    """生成稳定的 r1-<base36> revision 标识。"""
    return f"r1-{_to_base36(fnv1a_32(parts))}"


def estimate_text_tokens(text: Any) -> int:
    """轻量文本 Token 估算。"""
    if not isinstance(text, str) or not text:
        return 0
    return math.ceil(len(text) / CHARS_PER_TOKEN) + BLOCK_OVERHEAD


def estimate_json_tokens(value: Any) -> int:
    """轻量 JSON 结构 Token 估算。"""
    if value is None:
        return 0
    if isinstance(value, str):
        return estimate_text_tokens(value)
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        serialized = str(value)
    if not serialized or serialized in ("[]", "{}"):
        return 0
    return math.ceil(len(serialized) / CHARS_PER_TOKEN) + BLOCK_OVERHEAD


def normalize_token_parts(raw: Mapping[str, Any] | None) -> dict[str, int]:
    """将任意映射规范化为含完整 7 桶、非负整数的字典。"""
    out = empty_token_parts()
    if not isinstance(raw, Mapping):
        return out
    for key in TOKEN_BUCKETS:
        val = raw.get(key, 0)
        try:
            num = int(val)
        except (TypeError, ValueError):
            num = 0
        out[key] = max(0, num)
    return out


def add_token_parts(target: dict[str, int], source: Mapping[str, int]) -> dict[str, int]:
    """原地将 source 7 桶累加到 target 并返回 target。"""
    for key in TOKEN_BUCKETS:
        val = source.get(key, 0)
        if val > 0:
            target[key] = target.get(key, 0) + int(val)
    return target


def balance_token_totals(totals: Mapping[str, int], target: int) -> dict[str, int]:
    """7 桶严格守恒对账。

    - delta = target - sum(totals)
    - delta > 0：全额归入 unattributed
    - delta < 0：按 TOKEN_BUCKETS 逆序扣减至 delta == 0
    保证返回结果 7 键齐全、零负值、sum === max(0, target)。
    """
    goal = max(0, int(target))
    out = normalize_token_parts(totals)
    current = sum(out.values())
    delta = goal - current
    if delta > 0:
        out["unattributed"] += delta
        return out
    if delta == 0:
        return out
    # delta < 0：从后往前逆序扣减（先扣 unattributed、answers、thinking...）
    for key in reversed(TOKEN_BUCKETS):
        if delta >= 0:
            break
        val = out[key]
        if val <= 0:
            continue
        take = min(val, -delta)
        out[key] = val - take
        delta += take
    return out


def anchor_prompt_parts(raw_prompt: Mapping[str, int], context_tokens: int) -> dict[str, int]:
    """将估算上下文各桶按比例缩放锚定到权威 context_tokens。

    余数归最大估算桶，最后经 balance_token_totals 兜底守恒，保证 sum === max(0, context_tokens)。
    """
    target = max(0, int(context_tokens))
    if target <= 0:
        return empty_token_parts()

    cleaned = {k: max(0, int(raw_prompt.get(k, 0))) for k in PROMPT_BUCKETS}
    raw_total = sum(cleaned.values())
    if raw_total <= 0:
        parts = empty_token_parts()
        parts["unattributed"] = target
        return parts

    parts = empty_token_parts()
    if raw_total == target:
        for k in PROMPT_BUCKETS:
            parts[k] = cleaned[k]
        return parts

    scale = target / raw_total
    assigned = 0
    largest_key = PROMPT_BUCKETS[0]
    largest_raw = -1
    for k in PROMPT_BUCKETS:
        val = cleaned[k]
        if val > largest_raw:
            largest_raw = val
            largest_key = k
        scaled = int(round(val * scale))
        parts[k] = max(0, scaled)
        assigned += parts[k]

    diff = target - assigned
    if diff != 0:
        adjusted = parts[largest_key] + diff
        if adjusted >= 0:
            parts[largest_key] = adjusted
    return balance_token_totals(parts, target)


def split_output_tokens(
    output_tokens: int,
    est_thinking: int = 0,
    est_answers: int = 0,
    est_calls: int = 0,
) -> tuple[int, int, int]:
    """按本步估算占比拆分权威 output_tokens 为 (out_thinking, out_answers, out_calls)。

    拆分规则：
    - outThinking = min(estThinking, output)
    - nonThinking = output - outThinking 按 estAnswers : estCalls 分配
    - 若 estAnswers + estCalls == 0：有 thinking 全归 outThinking，否则全归 outCalls
    保证 out_thinking + out_answers + out_calls === max(0, output_tokens) 且零负值。
    """
    out = max(0, int(output_tokens))
    if out <= 0:
        return (0, 0, 0)
    g_think = max(0, int(est_thinking))
    g_ans = max(0, int(est_answers))
    g_calls = max(0, int(est_calls))

    gen_thinking = min(g_think, out)
    non_thinking = out - gen_thinking
    gen_non_thinking = g_ans + g_calls

    out_thinking = gen_thinking
    out_answers = 0
    out_calls = 0
    if gen_non_thinking > 0:
        out_answers = int(round(non_thinking * g_ans / gen_non_thinking))
        out_answers = min(non_thinking, max(0, out_answers))
        out_calls = non_thinking - out_answers
    elif gen_thinking > 0:
        out_thinking = out
    else:
        out_calls = non_thinking
    return (out_thinking, out_answers, out_calls)


@dataclass
class StepLedgerResult:
    """单步 PLANNER_RESPONSE 7 桶对账结果。"""

    context_tokens: int
    billed_tokens: int
    est_base_overhead: int
    current_breakdown: dict[str, int]
    billed_parts: dict[str, int]
    out_thinking: int
    out_answers: int
    out_calls: int


def compute_step_ledger(
    raw_context: Mapping[str, int],
    *,
    est_base_overhead: int,
    calibrate_base: bool,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    est_thinking: int = 0,
    est_answers: int = 0,
    est_calls: int = 0,
) -> StepLedgerResult:
    """计算单步权威 context/billed Token、首轮静态基座反推、当前窗口 7 桶与计费 7 桶（严格守恒）。"""
    in_t = max(0, int(input_tokens))
    cr_t = max(0, int(cache_read_tokens))
    cw_t = max(0, int(cache_write_tokens))
    out_t = max(0, int(output_tokens))

    context_tokens = calc_context_tokens(in_t, cr_t, cw_t)
    billed_tokens = calc_billed_tokens(in_t, cr_t, out_t, cw_t)

    prompt_raw = {k: max(0, int(raw_context.get(k, 0))) for k in PROMPT_BUCKETS}
    base_overhead = max(0, int(est_base_overhead))
    if calibrate_base and base_overhead == 0 and context_tokens > 0:
        non_base = sum(prompt_raw[k] for k in PROMPT_BUCKETS if k != "base")
        base_overhead = max(0, context_tokens - non_base)
    if base_overhead > 0 and prompt_raw["base"] == 0:
        prompt_raw["base"] = base_overhead

    current_breakdown = anchor_prompt_parts(prompt_raw, context_tokens)
    out_thinking, out_answers, out_calls = split_output_tokens(
        out_t,
        est_thinking=est_thinking,
        est_answers=est_answers,
        est_calls=est_calls,
    )

    combined = empty_token_parts()
    combined["base"] = current_breakdown["base"]
    combined["user"] = current_breakdown["user"]
    combined["skill_inject"] = current_breakdown["skill_inject"]
    combined["tool_calls"] = current_breakdown["tool_calls"] + out_calls
    combined["thinking"] = current_breakdown["thinking"] + out_thinking
    combined["answers"] = current_breakdown["answers"] + out_answers
    combined["unattributed"] = current_breakdown["unattributed"]

    billed_parts = balance_token_totals(combined, billed_tokens)
    return StepLedgerResult(
        context_tokens=context_tokens,
        billed_tokens=billed_tokens,
        est_base_overhead=base_overhead,
        current_breakdown=current_breakdown,
        billed_parts=billed_parts,
        out_thinking=out_thinking,
        out_answers=out_answers,
        out_calls=out_calls,
    )


def trim_activity_days(
    days: dict[str, ActivityDay],
    max_days: int = LEDGER_DAYS_MAX,
) -> dict[str, ActivityDay]:
    """按 YYYY-MM-DD 字典序保留最近 max_days 天（默认 400 天）。"""
    if len(days) <= max_days:
        return days
    kept_keys = sorted(days.keys())[-max_days:]
    return {k: days[k] for k in kept_keys}


def record_tally(
    bucket: dict[str, dict[str, Any]],
    key: str,
    ts: str,
    limit: int,
) -> None:
    """在单日排行字典内记录 {n, last}，严格遵守每类单日条目上限。"""
    name = key.strip()
    if not name:
        return
    entry = bucket.get(name)
    if entry is not None:
        entry["n"] = int(entry.get("n", 0)) + 1
        prev_last = str(entry.get("last", ""))
        if ts and ts > prev_last:
            entry["last"] = ts
        return
    if len(bucket) >= limit:
        return
    bucket[name] = {"n": 1, "last": ts}
