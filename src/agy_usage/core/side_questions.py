"""分支问题（Side Question / CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION）本地发现与父会话精准归属。

Antigravity 中在会话内通过 `/btw` 或侧边栏发起的「分支问题」拥有独立 trajectory UUID 目录：
- 官方 ConversationService 的 `ListConversations` 不返回它，且 `GetConversation(cid)` 返回
  `not_found: trajectory ... has type CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION`；
- 父会话的 `subagents/*.json`、`swarm/members.json` 与轨迹文本中亦无显式子 ID 记录；
- 其 `transcript.jsonl` 从父会话分叉点之后的 `step_index > 0` 起步（如父会话停在 1266，分支问题
  从 1268 起步），且首步模型输入上下文（`firstContextTokens`）与父会话分叉点处的上下文规模高度吻合。

本模块仅依赖标准库与本地轨迹/元数据，结合工作区归属、分叉步号、时间戳与上下文规模多维信号，
在零误归属（不误吞 `/fork` 独立会话、不跨项目误归）前提下，将分支问题精准归属至所属父会话家族。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..contracts import calc_context_tokens
from .conversation_client import ConversationMeta
from .parser import file_uri_to_path, parse_iso_datetime

_RE_STEP_INDEX = re.compile(r'"step_index"\s*:\s*(-?\d+)')
_MAX_FORK_STEP_GAP = 16
_CLOCK_TOLERANCE_SECONDS = 15.0


def _norm_ws(path_raw: str | None) -> str:
    norm = file_uri_to_path(path_raw)
    if not norm:
        return ""
    return norm.lower() if os.name == "nt" else norm


def peek_transcript_first_step(transcript_path: Path) -> int | None:
    """O(1) 窥视 transcript.jsonl 首条非空记录的 step_index，避免全量解析冷文件。"""
    try:
        with transcript_path.open("rb") as fh:
            prefix = fh.read(512)
            if not prefix:
                return None
            head_text = prefix.decode("utf-8", errors="replace")
            m = _RE_STEP_INDEX.search(head_text)
            if m is not None:
                return int(m.group(1))
            # 兜底：若 step_index 不在前 512 字节，读取完整首行（最多 64 KiB）
            fh.seek(0)
            for _ in range(4):
                raw_line = fh.readline(65536)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                m2 = _RE_STEP_INDEX.search(line)
                if m2 is not None:
                    return int(m2.group(1))
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and obj.get("step_index") is not None:
                        return int(obj["step_index"])
                except (ValueError, TypeError):
                    pass
                break
    except OSError:
        return None
    return None


def probe_parent_step_anchor(
    transcript_path: Path,
    target_first_step: int,
) -> tuple[int, str, int, str] | None:
    """当父会话在分支问题创建后继续推进时，快速扫描至分叉步号前获取锚点信息。

    返回 `(anchor_step, anchor_time, anchor_context_tokens, anchor_model)`；
    遇到 `step_index >= target_first_step` 即刻提前终止扫描。
    """
    if target_first_step <= 0 or not transcript_path.is_file():
        return None
    last_step = -1
    last_time = ""
    last_ctx = 0
    last_model = ""
    try:
        with transcript_path.open("rb") as fh:
            for raw_line in fh:
                if not raw_line or not raw_line.strip():
                    continue
                # 快速过滤：优先用正则提取 step_index，超界立即停止
                head_chunk = raw_line[:256].decode("utf-8", errors="replace")
                m_step = _RE_STEP_INDEX.search(head_chunk)
                step_val: int | None = int(m_step.group(1)) if m_step is not None else None
                if step_val is not None and step_val >= target_first_step:
                    break
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except (ValueError, TypeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                raw_idx = obj.get("step_index")
                if raw_idx is None:
                    continue
                try:
                    step_idx = int(raw_idx)
                except (TypeError, ValueError):
                    continue
                if step_idx >= target_first_step:
                    break
                if step_idx >= last_step:
                    last_step = step_idx
                    ts = obj.get("created_at")
                    if isinstance(ts, str) and ts:
                        last_time = ts
                step_type = str(obj.get("type") or "").upper()
                if step_type == "PLANNER_RESPONSE":
                    in_t = int(obj.get("input_tokens") or 0)
                    cr_t = int(obj.get("cache_read_tokens") or 0)
                    cw_t = int(obj.get("cache_write_tokens") or 0)
                    ctx = calc_context_tokens(in_t, cr_t, cw_t)
                    if ctx > 0:
                        last_ctx = ctx
                    model = str(obj.get("model") or "").strip()
                    if model:
                        last_model = model
                elif step_type == "CHECKPOINT":
                    # 压缩节点后的上下文规模会重置，避免用压缩前旧值误罚分
                    last_ctx = 0
    except OSError:
        return None
    if last_step < 0:
        return None
    return (last_step, last_time, last_ctx, last_model)


def is_side_question_candidate(
    cid: str,
    record: dict[str, Any],
    explicit_parent_map: dict[str, str],
    rpc_map: dict[str, ConversationMeta],
) -> bool:
    """判断记录是否为待归属的分支问题（排除已知子智能体与真实独立会话如 `/fork`）。"""
    if cid in explicit_parent_map:
        return False
    head = record.get("head")
    if not isinstance(head, dict):
        return False
    if head.get("isSubagent"):
        return False
    if cid in rpc_map:
        return False
    if head.get("isSideQuestion"):
        return True
    raw_first = head.get("firstStepIndex")
    first_step = int(raw_first) if isinstance(raw_first, int) else -1
    return first_step > 0


def _workspaces_compatible(
    q_ws: str,
    q_proj: str,
    cand_ws: str,
    cand_proj: str,
) -> bool:
    if q_ws and cand_ws:
        if q_ws == cand_ws:
            return True
        if q_ws.startswith(cand_ws + "/") or cand_ws.startswith(q_ws + "/"):
            return True
        return False
    if q_proj and cand_proj:
        return q_proj == cand_proj
    return False


def match_side_question_parent(
    sq_cid: str,
    sq_record: dict[str, Any],
    records: dict[str, dict[str, Any]],
    explicit_parent_map: dict[str, str],
    rpc_map: dict[str, ConversationMeta],
) -> str | None:
    """为单条分支问题记录匹配最确信的所属根会话 ID；无高置信匹配时返回 None。"""
    sq_head = sq_record.get("head")
    if not isinstance(sq_head, dict):
        return None

    raw_q_first = sq_head.get("firstStepIndex")
    q_first_step = int(raw_q_first) if isinstance(raw_q_first, int) else -1
    if q_first_step <= 0:
        return None

    q_created_dt = parse_iso_datetime(sq_head.get("createdAt"))
    q_first_ctx = int(sq_head.get("firstContextTokens") or sq_head.get("currentContextTokens") or 0)
    q_ws = _norm_ws(sq_head.get("workspacePath"))
    q_proj = str(sq_head.get("projectName") or "").strip()
    if q_proj == "未分组工作区":
        q_proj = ""
    q_model = str(sq_head.get("currentModel") or "").strip()
    has_ws_scope = bool(q_ws or q_proj)

    eligible: list[tuple[str, dict[str, Any]]] = []
    for cand_cid, cand_rec in records.items():
        if cand_cid == sq_cid or not isinstance(cand_rec, dict):
            continue
        cand_head = cand_rec.get("head")
        if not isinstance(cand_head, dict):
            continue
        if cand_head.get("isSideQuestion") or cand_head.get("isSubagent"):
            continue
        if cand_cid in explicit_parent_map or cand_head.get("parentConversationId"):
            continue
        cand_meta = rpc_map.get(cand_cid)
        if cand_meta is not None and cand_meta.parent_conversation_id:
            continue

        raw_cand_first = cand_head.get("firstStepIndex")
        cand_first = int(raw_cand_first) if isinstance(raw_cand_first, int) else 0
        # 非 0 起步的记录只有经 RPC 确认为顶层会话时才允许作为父会话（例如 /fork 会话内再问分支问题）
        if cand_first > 0 and cand_meta is None:
            continue

        raw_cand_last = cand_head.get("lastStepIndex")
        cand_last = int(raw_cand_last) if isinstance(raw_cand_last, int) else -1
        if cand_last < 0 or (q_first_step - cand_last) > _MAX_FORK_STEP_GAP:
            continue

        cand_created_dt = parse_iso_datetime(cand_head.get("createdAt"))
        if q_created_dt is not None and cand_created_dt is not None:
            if (cand_created_dt - q_created_dt).total_seconds() > _CLOCK_TOLERANCE_SECONDS:
                continue

        eligible.append((cand_cid, cand_rec))

    if not eligible:
        return None

    strict_cross_ws = False
    if has_ws_scope:
        same_ws: list[tuple[str, dict[str, Any]]] = []
        for cand_cid, cand_rec in eligible:
            ch = cand_rec["head"]
            c_ws = _norm_ws(ch.get("workspacePath"))
            c_proj = str(ch.get("projectName") or "").strip()
            if c_proj == "未分组工作区":
                c_proj = ""
            if _workspaces_compatible(q_ws, q_proj, c_ws, c_proj):
                same_ws.append((cand_cid, cand_rec))
        if not same_ws:
            return None
        pool = same_ws
    else:
        pool = eligible
        strict_cross_ws = True

    scored: list[tuple[int, int, float, str]] = []
    for cand_cid, cand_rec in pool:
        ch = cand_rec["head"]
        cand_last = int(ch.get("lastStepIndex") if isinstance(ch.get("lastStepIndex"), int) else -1)

        if cand_last < q_first_step:
            anchor_step = cand_last
            anchor_time_str = str(ch.get("updatedAt") or ch.get("createdAt") or "")
            anchor_ctx = int(ch.get("currentContextTokens") or 0)
            anchor_model = str(ch.get("currentModel") or "").strip()
            is_tail_fork = True
        else:
            tp_raw = ch.get("transcriptPath")
            probed = (
                probe_parent_step_anchor(Path(tp_raw), q_first_step)
                if isinstance(tp_raw, str) and tp_raw.strip()
                else None
            )
            if probed is not None:
                anchor_step, anchor_time_str, anchor_ctx, anchor_model = probed
            else:
                anchor_step = q_first_step - 2
                anchor_time_str = str(ch.get("createdAt") or "")
                anchor_ctx = 0
                anchor_model = str(ch.get("currentModel") or "").strip()
            is_tail_fork = False

        gap = q_first_step - anchor_step
        if gap < 1 or gap > _MAX_FORK_STEP_GAP:
            continue

        anchor_dt = parse_iso_datetime(anchor_time_str)
        if q_created_dt is not None and anchor_dt is not None:
            if (anchor_dt - q_created_dt).total_seconds() > _CLOCK_TOLERANCE_SECONDS:
                continue

        score = 0
        if is_tail_fork and gap <= 6:
            score += 50
        elif gap <= 4:
            score += 35
        elif gap <= 10:
            score += 20
        else:
            score += 5

        if q_first_ctx > 0 and anchor_ctx > 0:
            diff = abs(q_first_ctx - anchor_ctx)
            rel = diff / float(max(1, anchor_ctx))
            if rel <= 0.05 or diff <= 3_000:
                score += 100
            elif rel <= 0.15 or diff <= 15_000:
                score += 65
            elif rel <= 0.35 or diff <= 40_000:
                score += 25
            elif rel > 0.60 and diff > 80_000:
                score -= 60

        if q_model and anchor_model and q_model == anchor_model:
            score += 10

        min_score = 100 if strict_cross_ws else 10
        if score < min_score:
            continue

        anchor_ts = anchor_dt.timestamp() if anchor_dt is not None else 0.0
        scored.append((score, -gap, anchor_ts, cand_cid))

    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][3]
