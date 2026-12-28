"""Fleet 多 Agent 家族拓扑重建、跨 Agent 协作泳道与家族 Token 无双计合并（纯 Python 3.12 标准库）。

双保险拓扑发现：
1. 优先结合官方只读 ConversationService（parentConversationId / rootConversationId / runState）
2. 本地原生落盘结构（<brain>/<cid>/.system_generated/subagents/*.json、
   swarm/{swarm.json, members.json, board.jsonl}、messages/*.json）
3. 已解析轨迹中的 invoke_subagent / send_message / swarm / post_message（childIds、fleetEdges、fleetMessages）

支持多层嵌套子 Agent（防环 BFS）、按时间折叠协作泳道（支持 focusMemberId 聚焦）、
以及严格零双计的家族 Token 汇总与各成员占比。
"""

from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

from ..contracts import (
    MAX_PREVIEW_CHARS,
    FleetEdge,
    FleetMember,
    FleetMessage,
    FleetSnapshot,
    calc_cache_hit_rate,
    empty_token_parts,
    resolve_context_window,
)
from .conversation_client import ConversationClient, ConversationMeta
from .ledger import add_token_parts, normalize_token_parts
from .parser import parse_iso_datetime, truncate_preview

_RE_AT_MENTION = re.compile(r"@([a-zA-Z0-9_-]+)")


def _safe_read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _map_subagent_state(raw_state: str | None) -> str:
    if not raw_state:
        return "RUN_STATE_IDLE"
    u = raw_state.upper()
    if "ALIVE" in u or "RUNNING" in u or "WORKING" in u:
        return "RUN_STATE_RUNNING"
    if "CANCEL" in u or "KILL" in u:
        return "RUN_STATE_CANCELED"
    return "RUN_STATE_IDLE"


def _map_swarm_phase(phase: str | None, desired_state: str | None, killed: bool) -> str:
    if killed:
        return "RUN_STATE_CANCELED"
    val = (phase or desired_state or "").lower()
    if val in ("working", "running", "active"):
        return "RUN_STATE_RUNNING"
    return "RUN_STATE_IDLE"


def _scan_local_subagents_dir(brain_dir: Path | None, parent_id: str) -> dict[str, dict[str, Any]]:
    """读取 <brain>/<parent_id>/.system_generated/subagents/*.json。"""
    out: dict[str, dict[str, Any]] = {}
    if brain_dir is None:
        return out
    sub_dir = brain_dir / parent_id / ".system_generated" / "subagents"
    if not sub_dir.is_dir():
        return out
    try:
        for entry in sorted(sub_dir.iterdir(), key=lambda p: p.name):
            if entry.suffix.lower() != ".json" or not entry.is_file():
                continue
            data = _safe_read_json(entry)
            if not isinstance(data, dict):
                continue
            cid = str(data.get("conversationId") or entry.stem).strip()
            if not cid:
                continue
            desc = data.get("subagentDescriptor") if isinstance(data.get("subagentDescriptor"), dict) else {}
            out[cid] = {
                "conversationId": cid,
                "parentId": parent_id,
                "role": str(desc.get("role") or ""),
                "typeName": str(desc.get("typeName") or ""),
                "state": str(data.get("state") or ""),
                "spawnStepIndex": int(data.get("spawnStepIndex") or 0),
                "workspaceUris": data.get("workspaceUris") if isinstance(data.get("workspaceUris"), list) else [],
            }
    except OSError:
        pass
    return out


def _scan_local_swarm(brain_dir: Path | None, cid: str) -> tuple[str | None, dict[str, dict[str, Any]], dict[str, str], list[dict[str, Any]]]:
    """读取 <brain>/<cid>/.system_generated/swarm/{swarm.json, members.json, board.jsonl}。

    返回 (swarm_title, members_by_cid, roster_name_to_cid, board_entries)。
    """
    if brain_dir is None:
        return (None, {}, {}, [])
    swarm_dir = brain_dir / cid / ".system_generated" / "swarm"
    if not swarm_dir.is_dir():
        return (None, {}, {}, [])

    swarm_title: str | None = None
    members_by_cid: dict[str, dict[str, Any]] = {}
    name_to_cid: dict[str, str] = {"coordinator": cid}

    members_data = _safe_read_json(swarm_dir / "members.json")
    if isinstance(members_data, dict):
        raw_title = members_data.get("title")
        if isinstance(raw_title, str) and raw_title.strip():
            swarm_title = raw_title.strip()
        raw_members = members_data.get("members")
        if isinstance(raw_members, dict):
            for roster_name, info in raw_members.items():
                if not isinstance(info, dict):
                    continue
                mcid = str(info.get("conversation_id") or info.get("conversationId") or "").strip()
                if not mcid:
                    continue
                name_to_cid[str(roster_name)] = mcid
                members_by_cid[mcid] = {
                    "conversationId": mcid,
                    "rosterName": str(roster_name),
                    "role": str(info.get("role") or roster_name),
                    "model": str(info.get("applied_model") or info.get("model") or info.get("desired_model") or ""),
                    "workspaceMode": str(info.get("workspace_mode") or "inherit"),
                    "phase": str(info.get("phase") or ""),
                    "desiredState": str(info.get("desired_state") or ""),
                    "killed": bool(info.get("killed", False)),
                }

    board_entries: list[dict[str, Any]] = []
    board_path = swarm_dir / "board.jsonl"
    if board_path.is_file():
        try:
            with board_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            board_entries.append(obj)
                    except ValueError:
                        continue
        except OSError:
            pass

    return (swarm_title, members_by_cid, name_to_cid, board_entries)


def _scan_local_messages(brain_dir: Path | None, cid: str) -> list[dict[str, Any]]:
    """读取 <brain>/<cid>/.system_generated/messages/*.json。"""
    if brain_dir is None:
        return []
    msg_dir = brain_dir / cid / ".system_generated" / "messages"
    if not msg_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    try:
        for entry in sorted(msg_dir.iterdir(), key=lambda p: p.name):
            if entry.suffix.lower() != ".json" or not entry.is_file():
                continue
            data = _safe_read_json(entry)
            if isinstance(data, dict):
                out.append(data)
    except OSError:
        pass
    return out


def _find_local_parent(
    cid: str,
    brain_dir: Path | None,
    known_records: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """在本地原生文件与已知缓存记录中反查 cid 的父会话（用于离线从子会话向上溯源）。"""
    if known_records:
        for rec_cid, rec in known_records.items():
            if rec_cid == cid:
                continue
            children = rec.get("childIds") or []
            if cid in children:
                return rec_cid
    if brain_dir is None or not brain_dir.is_dir():
        return None
    try:
        for entry in brain_dir.iterdir():
            if not entry.is_dir() or entry.name == cid:
                continue
            cand = entry.name
            sub_file = entry / ".system_generated" / "subagents" / f"{cid}.json"
            if sub_file.is_file():
                return cand
            members_file = entry / ".system_generated" / "swarm" / "members.json"
            if members_file.is_file():
                mdata = _safe_read_json(members_file)
                if isinstance(mdata, dict) and isinstance(mdata.get("members"), dict):
                    for info in mdata["members"].values():
                        if isinstance(info, dict):
                            mcid = info.get("conversation_id") or info.get("conversationId")
                            if mcid == cid:
                                return cand
    except OSError:
        pass
    return None


def resolve_family_root(
    conversation_id: str,
    *,
    get_record: Callable[[str], dict[str, Any] | None],
    brain_dir: Path | None = None,
    conv_client: ConversationClient | None = None,
    known_records: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, bool, bool]:
    """沿父链向上溯源根会话 ID（严格防环），返回 (root_id, used_rpc, used_local)。"""
    curr = conversation_id
    visited: set[str] = {curr}
    used_rpc = False
    used_local = False

    for _ in range(32):
        parent_id: str | None = None
        if conv_client is not None and conv_client.is_configured:
            meta = conv_client.get_conversation(curr)
            if meta is not None:
                used_rpc = True
                if meta.root_conversation_id and meta.root_conversation_id != curr:
                    if meta.root_conversation_id not in visited:
                        return (meta.root_conversation_id, used_rpc, used_local)
                if meta.parent_conversation_id:
                    parent_id = meta.parent_conversation_id

        if parent_id is None:
            rec = get_record(curr)
            if isinstance(rec, dict) and isinstance(rec.get("head"), dict):
                used_local = True
                eh = rec["head"]
                r_id = eh.get("rootConversationId")
                p_id = eh.get("parentConversationId")
                if isinstance(r_id, str) and r_id and r_id != curr and r_id not in visited:
                    return (r_id, used_rpc, used_local)
                if isinstance(p_id, str) and p_id:
                    parent_id = p_id

        if parent_id is None:
            local_parent = _find_local_parent(curr, brain_dir, known_records)
            if local_parent:
                used_local = True
                parent_id = local_parent

        if not parent_id or parent_id in visited:
            break
        visited.add(parent_id)
        curr = parent_id

    return (curr, used_rpc, used_local)


def build_fleet_snapshot(
    conversation_id: str,
    *,
    get_record: Callable[[str], dict[str, Any] | None],
    brain_dir: Path | None = None,
    conv_client: ConversationClient | None = None,
    known_records: dict[str, dict[str, Any]] | None = None,
    focus_member_id: str | None = None,
    member_ids: list[str] | None = None,
    today_key: str | None = None,
) -> FleetSnapshot:
    """构建完整 FleetSnapshot（多层防环 BFS、双保险拓扑发现、协作泳道与家族无双计合并）。"""
    root_id, used_rpc, used_local = resolve_family_root(
        conversation_id,
        get_record=get_record,
        brain_dir=brain_dir,
        conv_client=conv_client,
        known_records=known_records,
    )

    visited: set[str] = {root_id}
    order: list[str] = [root_id]
    queue: deque[str] = deque([root_id])

    parent_of: dict[str, str | None] = {root_id: None}
    conv_meta_by_id: dict[str, ConversationMeta] = {}
    subagent_info_by_id: dict[str, dict[str, Any]] = {}
    swarm_info_by_id: dict[str, dict[str, Any]] = {}
    roster_name_to_cid: dict[str, str] = {"coordinator": root_id}
    swarm_title: str | None = None
    has_swarm = False

    raw_edges: dict[tuple[str, str], FleetEdge] = {}
    raw_messages: list[FleetMessage] = []
    records_by_id: dict[str, dict[str, Any]] = {}

    if conv_client is not None and conv_client.is_configured:
        root_meta = conv_client.get_conversation(root_id)
        if root_meta is not None:
            used_rpc = True
            conv_meta_by_id[root_id] = root_meta

    def enqueue_child(parent: str, child: str) -> None:
        if not child or child == parent:
            return
        if child not in parent_of:
            parent_of[child] = parent
        if child not in visited:
            visited.add(child)
            order.append(child)
            queue.append(child)

    while queue:
        curr = queue.popleft()

        # 1) ConversationService 子会话发现
        if conv_client is not None and conv_client.is_configured:
            rpc_children = conv_client.list_conversations(parent_conversation_id=curr)
            if rpc_children:
                used_rpc = True
            for child_meta in rpc_children:
                conv_meta_by_id[child_meta.id] = child_meta
                enqueue_child(curr, child_meta.id)

        # 2) 本地原生文件：subagents/*.json
        local_subs = _scan_local_subagents_dir(brain_dir, curr)
        if local_subs:
            used_local = True
            for child_id, sinfo in local_subs.items():
                subagent_info_by_id[child_id] = sinfo
                enqueue_child(curr, child_id)
                key = (curr, child_id)
                if key not in raw_edges:
                    raw_edges[key] = FleetEdge(
                        fromId=curr,
                        toId=child_id,
                        spawnStepIndex=int(sinfo.get("spawnStepIndex") or 0),
                        spawnTime="",
                        role=str(sinfo.get("role") or sinfo.get("typeName") or "subagent"),
                        promptPreview="",
                    )

        # 3) 本地原生文件：swarm/{swarm.json, members.json, board.jsonl}
        s_title, s_members, s_name_map, board_entries = _scan_local_swarm(brain_dir, curr)
        if s_title or s_members or board_entries:
            used_local = True
            has_swarm = True
            if s_title and not swarm_title:
                swarm_title = s_title
            roster_name_to_cid.update(s_name_map)
            for child_id, minfo in s_members.items():
                swarm_info_by_id[child_id] = minfo
                enqueue_child(curr, child_id)
                key = (curr, child_id)
                if key not in raw_edges:
                    raw_edges[key] = FleetEdge(
                        fromId=curr,
                        toId=child_id,
                        spawnStepIndex=0,
                        spawnTime="",
                        role=str(minfo.get("rosterName") or minfo.get("role") or "worker"),
                        promptPreview="",
                    )
            for b_idx, entry in enumerate(board_entries, start=1):
                agent_name = str(entry.get("agent") or "").strip()
                text = str(entry.get("text") or "")
                b_time = str(entry.get("time") or "")
                b_kind = str(entry.get("kind") or "").lower()
                b_seq = int(entry.get("seq") or b_idx)

                from_id = roster_name_to_cid.get(agent_name, curr if agent_name == "coordinator" else agent_name)
                mentions = _RE_AT_MENTION.findall(text)
                to_id = root_id if from_id != root_id else "all"
                to_role = "coordinator" if to_id == root_id else "all"
                for m_name in mentions:
                    if m_name.lower() == "all":
                        to_id = "all"
                        to_role = "all"
                        break
                    if m_name in roster_name_to_cid:
                        to_id = roster_name_to_cid[m_name]
                        to_role = m_name
                        break

                msg_kind: Literal["invoke", "send_message", "swarm_brief", "subagent_reply"]
                if b_kind == "brief":
                    msg_kind = "swarm_brief"
                elif from_id == root_id or agent_name == "coordinator":
                    msg_kind = "send_message"
                else:
                    msg_kind = "subagent_reply"

                raw_messages.append(
                    FleetMessage(
                        seq=b_seq,
                        time=b_time,
                        fromId=from_id,
                        toId=to_id,
                        kind=msg_kind,
                        previewText=truncate_preview(text),
                        fromRole=agent_name,
                        toRole=to_role,
                    )
                )

        # 4) 本地原生文件：messages/*.json
        local_msgs = _scan_local_messages(brain_dir, curr)
        if local_msgs:
            used_local = True
            for m_obj in local_msgs:
                sender = str(m_obj.get("sender") or "").strip()
                if not sender or "/task-" in sender:
                    continue
                recipient = str(m_obj.get("recipient") or curr).strip()
                content = str(m_obj.get("content") or "")
                ts = str(m_obj.get("timestamp") or "")
                kind_val: Literal["invoke", "send_message", "swarm_brief", "subagent_reply"] = (
                    "send_message" if parent_of.get(recipient) == sender else "subagent_reply"
                )
                raw_messages.append(
                    FleetMessage(
                        seq=0,
                        time=ts,
                        fromId=sender,
                        toId=recipient,
                        kind=kind_val,
                        previewText=truncate_preview(content),
                    )
                )

        # 5) 轨迹解析记录（invoke_subagent / send_message / swarm / post_message）
        rec = get_record(curr)
        if isinstance(rec, dict):
            used_local = True
            records_by_id[curr] = rec
            for child_id in rec.get("childIds") or []:
                if isinstance(child_id, str) and child_id:
                    enqueue_child(curr, child_id)
            for edge_raw in rec.get("fleetEdges") or []:
                if not isinstance(edge_raw, dict):
                    continue
                f_id = str(edge_raw.get("fromId") or curr)
                t_id = str(edge_raw.get("toId") or "")
                if not t_id:
                    continue
                enqueue_child(f_id, t_id)
                key = (f_id, t_id)
                existing = raw_edges.get(key)
                prompt_prev = truncate_preview(str(edge_raw.get("promptPreview") or ""))
                spawn_step = int(edge_raw.get("spawnStepIndex") or 0)
                spawn_time = str(edge_raw.get("spawnTime") or "")
                role = str(edge_raw.get("role") or "")
                if existing is None:
                    raw_edges[key] = FleetEdge(
                        fromId=f_id,
                        toId=t_id,
                        spawnStepIndex=spawn_step,
                        spawnTime=spawn_time,
                        role=role,
                        promptPreview=prompt_prev,
                    )
                else:
                    if not existing.promptPreview and prompt_prev:
                        existing.promptPreview = prompt_prev
                    if not existing.spawnTime and spawn_time:
                        existing.spawnTime = spawn_time
                    if not existing.spawnStepIndex and spawn_step:
                        existing.spawnStepIndex = spawn_step
                    if not existing.role and role:
                        existing.role = role

            for msg_raw in rec.get("fleetMessages") or []:
                if not isinstance(msg_raw, dict):
                    continue
                f_id = str(msg_raw.get("fromId") or "")
                t_id = str(msg_raw.get("toId") or "")
                if not f_id or not t_id:
                    continue
                raw_messages.append(
                    FleetMessage(
                        seq=int(msg_raw.get("seq") or 0),
                        time=str(msg_raw.get("time") or ""),
                        fromId=f_id,
                        toId=t_id,
                        kind=msg_raw.get("kind") or "send_message",
                        previewText=truncate_preview(str(msg_raw.get("previewText") or "")),
                        fromRole=str(msg_raw.get("fromRole") or ""),
                        toRole=str(msg_raw.get("toRole") or ""),
                    )
                )

        # 6) 已知缓存记录中的显式/推断父子关联（含分支问题 Side Question）
        if known_records:
            for cand_id, cand_rec in list(known_records.items()):
                if cand_id == curr or not isinstance(cand_rec, dict):
                    continue
                cand_head = cand_rec.get("head")
                if not isinstance(cand_head, dict):
                    continue
                if cand_head.get("parentConversationId") == curr or (
                    curr == root_id
                    and not cand_head.get("parentConversationId")
                    and cand_head.get("rootConversationId") == root_id
                ):
                    used_local = True
                    enqueue_child(curr, cand_id)

    # 补全缺失的父子边（例如仅从 ConversationService 或分支问题归属发现的子会话）
    for mid in order:
        p_id = parent_of.get(mid)
        if p_id is not None and (p_id, mid) not in raw_edges:
            sub_info = subagent_info_by_id.get(mid, {})
            sw_info = swarm_info_by_id.get(mid, {})
            rec_m = records_by_id.get(mid) or {}
            head_m = rec_m.get("head") if isinstance(rec_m.get("head"), dict) else {}
            is_sq = bool(head_m.get("isSideQuestion", False)) or str(head_m.get("subagentTypeName") or "") == "side_question"
            raw_edges[(p_id, mid)] = FleetEdge(
                fromId=p_id,
                toId=mid,
                spawnStepIndex=int(head_m.get("firstStepIndex") or 0) if is_sq else int(sub_info.get("spawnStepIndex") or 0),
                spawnTime=(
                    str(head_m.get("createdAt") or "")
                    if is_sq
                    else (str(conv_meta_by_id[mid].create_time) if mid in conv_meta_by_id else "")
                ),
                role="分支问题" if is_sq else str(sw_info.get("rosterName") or sub_info.get("role") or "subagent"),
                promptPreview="",
            )

    # 构造全量唯一 FleetMember（每名成员仅计 1 次，杜绝双计）
    all_members: list[FleetMember] = []
    role_by_id: dict[str, str] = {}
    for mid in order:
        is_root = mid == root_id
        rec = records_by_id.get(mid) or {}
        head = rec.get("head") if isinstance(rec.get("head"), dict) else {}
        cmeta = conv_meta_by_id.get(mid)
        sinfo = subagent_info_by_id.get(mid, {})
        swinfo = swarm_info_by_id.get(mid, {})

        killed = bool(swinfo.get("killed", False))
        is_side_q = bool(head.get("isSideQuestion", False)) or str(head.get("subagentTypeName") or "") == "side_question"
        if is_root:
            role = "coordinator" if has_swarm else (str(head.get("title") or "").strip() or "Main")
            type_name = "coordinator" if has_swarm else "root"
        elif is_side_q:
            raw_title = str(head.get("title") or "").strip()
            if len(raw_title) > 42:
                raw_title = raw_title[:42].rstrip() + "…"
            role = raw_title or f"分支问题 {mid[:8]}"
            type_name = "side_question"
        else:
            role = (
                str(swinfo.get("rosterName") or "").strip()
                or str(sinfo.get("role") or "").strip()
                or str(head.get("subagentRole") or "").strip()
                or str(swinfo.get("role") or "").strip()
                or mid[:8]
            )
            type_name = (
                str(sinfo.get("typeName") or "").strip()
                or str(head.get("subagentTypeName") or "").strip()
                or ("worker" if mid in swarm_info_by_id else "subagent")
            )
        role_by_id[mid] = role

        model = (
            str(head.get("currentModel") or "").strip()
            or str(swinfo.get("model") or "").strip()
        )
        ws_mode = (
            str(swinfo.get("workspaceMode") or "").strip()
            or str(head.get("workspaceMode") or "").strip()
            or "inherit"
        )
        if cmeta is not None and cmeta.run_state:
            run_state = "RUN_STATE_CANCELED" if killed else cmeta.run_state
        elif mid in swarm_info_by_id:
            run_state = _map_swarm_phase(swinfo.get("phase"), swinfo.get("desiredState"), killed)
        elif mid in subagent_info_by_id:
            run_state = _map_subagent_state(sinfo.get("state"))
        else:
            run_state = str(head.get("runState") or "RUN_STATE_IDLE")

        in_t = int(head.get("totalInputTokens") or 0)
        cr_t = int(head.get("totalCacheReadTokens") or 0)
        cw_t = int(head.get("totalCacheWriteTokens") or 0)
        out_t = int(head.get("totalOutputTokens") or 0)
        billed_t = int(head.get("totalBilledTokens") or (in_t + cr_t + cw_t + out_t))

        all_members.append(
            FleetMember(
                conversationId=mid,
                parentId=parent_of.get(mid),
                role=role,
                typeName=type_name,
                model=model,
                workspaceMode=ws_mode,
                runState=run_state,
                steps=int(head.get("totalSteps") or 0),
                contextUsedTokens=int(head.get("currentContextTokens") or 0),
                contextWindow=(
                    resolve_context_window(model, int(head.get("currentContextTokens") or 0))[0]
                    if model
                    else int(head.get("contextWindow") or 200_000)
                ),
                totalTokens=billed_t,
                inputTokens=in_t,
                cacheReadTokens=cr_t,
                cacheWriteTokens=cw_t,
                outputTokens=out_t,
                cacheHitRate=calc_cache_hit_rate(in_t, cr_t, cw_t),
                modelLatencyTotalMs=int(head.get("modelLatencyTotalMs") or 0),
                modelLatencyCount=int(head.get("modelLatencyCount") or 0),
                isRoot=is_root,
                killed=killed,
            )
        )

    # 汇总家族 Token 总账与核心指标（零双计：按唯一成员集合累加）
    fam_billed = sum(m.totalTokens for m in all_members)
    fam_in = sum(m.inputTokens for m in all_members)
    fam_cr = sum(m.cacheReadTokens for m in all_members)
    fam_cw = sum(m.cacheWriteTokens for m in all_members)
    fam_out = sum(m.outputTokens for m in all_members)
    fam_hit = calc_cache_hit_rate(fam_in, fam_cr, fam_cw)
    fam_steps = sum(m.steps for m in all_members)
    fam_latency_ms = sum(m.modelLatencyTotalMs for m in all_members)
    fam_latency_count = sum(m.modelLatencyCount for m in all_members)
    fam_turns = 0
    fam_human_inputs = 0
    fam_tool_calls = 0
    fam_today_billed = 0
    eff_today_key = today_key or datetime.now().astimezone().date().isoformat()
    fam_billed_parts = empty_token_parts()
    for m in all_members:
        rec = records_by_id.get(m.conversationId)
        head = rec.get("head") if isinstance(rec, dict) and isinstance(rec.get("head"), dict) else {}
        fam_turns += int(head.get("totalTurns") or 0)
        fam_human_inputs += int(head.get("humanInputs") or 0)
        fam_tool_calls += int(head.get("toolCalls") or 0)
        if isinstance(rec, dict):
            days_map = rec.get("days")
            if isinstance(days_map, dict):
                d_today = days_map.get(eff_today_key)
                if isinstance(d_today, dict):
                    fam_today_billed += int(d_today.get("tokens") or 0)
        parts = normalize_token_parts(head.get("billedParts"))
        parts_sum = sum(parts.values())
        if parts_sum > 0:
            add_token_parts(fam_billed_parts, parts)
            diff = m.totalTokens - parts_sum
            if diff > 0:
                fam_billed_parts["unattributed"] += diff
        elif m.totalTokens > 0:
            fam_billed_parts["unattributed"] += m.totalTokens

    member_shares = [
        {
            "conversationId": m.conversationId,
            "role": m.role,
            "totalTokens": m.totalTokens,
            "sharePercent": round(m.totalTokens * 100.0 / fam_billed, 2) if fam_billed > 0 else 0.0,
        }
        for m in sorted(all_members, key=lambda x: (-x.totalTokens, x.conversationId))
    ]
    family_totals = {
        "totalBilledTokens": fam_billed,
        "todayBilledTokens": fam_today_billed,
        "totalInputTokens": fam_in,
        "totalCacheReadTokens": fam_cr,
        "totalCacheWriteTokens": fam_cw,
        "totalOutputTokens": fam_out,
        "cacheHitRate": fam_hit,
        "billedParts": fam_billed_parts,
        "totalTurns": fam_turns,
        "totalSteps": fam_steps,
        "humanInputs": fam_human_inputs,
        "toolCalls": fam_tool_calls,
        "modelLatencyTotalMs": fam_latency_ms,
        "modelLatencyCount": fam_latency_count,
        "memberShares": member_shares,
    }

    # 过滤并按时间顺序折叠跨 Agent 协作消息（去重）
    family_set = set(order)
    dedup_msgs: list[FleetMessage] = []
    seen_msg_keys: set[tuple[str, str, str, str]] = set()
    for msg in raw_messages:
        # 仅保留与本家族相关的消息
        if msg.fromId not in family_set and msg.toId not in family_set:
            continue
        f_role = msg.fromRole or role_by_id.get(msg.fromId, msg.fromId[:8])
        t_role = msg.toRole or ("all" if msg.toId == "all" else role_by_id.get(msg.toId, msg.toId[:8]))
        dedup_key = (msg.fromId, msg.toId, msg.time[:19], msg.previewText[:80])
        if dedup_key in seen_msg_keys:
            continue
        seen_msg_keys.add(dedup_key)
        dedup_msgs.append(
            FleetMessage(
                seq=msg.seq,
                time=msg.time,
                fromId=msg.fromId,
                toId=msg.toId,
                kind=msg.kind,
                previewText=truncate_preview(msg.previewText, MAX_PREVIEW_CHARS),
                fromRole=f_role,
                toRole=t_role,
            )
        )

    def _msg_sort_key(m: FleetMessage) -> tuple[float, str, int]:
        dt = parse_iso_datetime(m.time.replace(" ", "T", 1) if m.time else None)
        if dt is not None:
            return (dt.timestamp(), m.time, m.seq)
        return (float("inf"), m.time or "9999", m.seq)

    dedup_msgs.sort(key=_msg_sort_key)
    if focus_member_id:
        dedup_msgs = [
            m
            for m in dedup_msgs
            if m.fromId == focus_member_id or m.toId == focus_member_id or m.toId == "all"
        ]
    for idx, m in enumerate(dedup_msgs, start=1):
        m.seq = idx

    # 边表按派生步序与时间排序
    edges = sorted(raw_edges.values(), key=lambda e: (e.spawnTime or "", e.spawnStepIndex, e.toId))

    # mode == "batch" 时按 member_ids 筛选返回成员（仍保留全家族 familyTotals）
    if member_ids is not None:
        wanted = set(member_ids)
        returned_members = [m for m in all_members if m.conversationId in wanted]
    else:
        returned_members = all_members

    source: Literal["conversation_service", "local_files", "hybrid"]
    if used_rpc and used_local:
        source = "hybrid"
    elif used_rpc:
        source = "conversation_service"
    else:
        source = "local_files"

    return FleetSnapshot(
        rootConversationId=root_id,
        swarmTitle=swarm_title,
        source=source,
        members=returned_members,
        edges=edges,
        messages=dedup_msgs,
        familyTotals=family_totals,
    )
