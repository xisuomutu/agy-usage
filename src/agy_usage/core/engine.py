"""无宿主依赖核心引擎 UsageEngine（纯 Python 3.12 标准库）。

通过鸭子类型/Protocol 协同 SessionStore，向 MCP Server（mcp-quota）提供全部高层视图查询：
- get_active_conversation_id()
- list_session_options()
- get_session_view()（支持 revision 短路 unchanged: true 与 eventKinds 筛选）
- get_commands_page()（向后分页 + status/program 筛选 + revision 短路）
- get_fleet()（summary/batch + focusMemberId + revision 短路）
- get_overview()（full/summary/days/page/tally + today/7d/30d/custom + 家族合并 KPI +
  7 天柱图 + 近一年日历热力图 + 3 类排行及点击筛选 + 7 桶环 + recent/tokens/context 排序 +
  按项目分组 + revision 短路）
- trigger_background_backfill()
- shutdown()

返回字典字段名与结构 100% 严格匹配 agy-usage/ui/src/contracts.ts。
"""

from __future__ import annotations

import copy
import os
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from ..contracts import (
    SCHEMA_VERSION,
    PluginSettings,
    calc_cache_hit_rate,
    empty_token_parts,
    resolve_context_window,
)
from .cold_read import BackfillWorkerPool, ColdReadGate, ColdReadPriority
from .conversation_client import ConversationClient, ConversationMeta
from .fleet import build_fleet_snapshot, resolve_family_root
from .ledger import add_token_parts, balance_token_totals, normalize_token_parts, stable_revision
from .parser import derive_project_name, file_uri_to_path, parse_session_incremental, to_local_day_key
from .side_questions import (
    is_side_question_candidate,
    match_side_question_parent,
    peek_transcript_first_step,
)

_FOREGROUND_OVERVIEW_BATCH = 24
_RPC_LIST_CACHE_TTL_SECONDS = 5.0


@runtime_checkable
class SessionStoreProtocol(Protocol):
    """与 storage/base.py 对齐的鸭子类型存储协议。"""

    def get_session(self, cid: str) -> dict[str, Any] | None: ...
    def put_session(self, cid: str, record: dict[str, Any], immediate: bool = False) -> None: ...
    def delete_session(self, cid: str) -> None: ...
    def list_all_sessions(self) -> dict[str, dict[str, Any]]: ...
    def flush(self) -> None: ...
    def load_settings(self) -> PluginSettings: ...


def _default_brain_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir.strip()) / "brain"
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _parse_day_str(value: str | None) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _resolve_date_range(
    preset: str,
    start_date: str | None,
    end_date: str | None,
    today: date,
) -> tuple[str, date, date]:
    p = preset if preset in ("today", "7d", "30d", "1y", "custom") else "7d"
    if p == "today":
        return ("today", today, today)
    if p == "7d":
        return ("7d", today - timedelta(days=6), today)
    if p == "30d":
        return ("30d", today - timedelta(days=29), today)
    if p == "1y":
        return ("1y", today - timedelta(days=364), today)
    d_start = _parse_day_str(start_date)
    d_end = _parse_day_str(end_date)
    if d_start is None and d_end is None:
        return ("7d", today - timedelta(days=6), today)
    if d_start is None:
        d_start = d_end  # type: ignore[assignment]
    if d_end is None:
        d_end = d_start
    assert d_start is not None and d_end is not None
    if d_start > d_end:
        d_start, d_end = d_end, d_start
    return ("custom", d_start, d_end)


def _program_distribution(commands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    for c in commands:
        prog = str(c.get("program") or "shell")
        counts[prog] += 1
    return [
        {"program": prog, "count": cnt}
        for prog, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


class UsageEngine:
    """Antigravity 用量统计核心引擎。"""

    def __init__(
        self,
        store: Any,
        brain_dir: str | Path | None = None,
        conv_client: ConversationClient | None = None,
        cold_read_gate: ColdReadGate | None = None,
        backfill_pool: BackfillWorkerPool | None = None,
        today_fn: Callable[[], date] | None = None,
    ) -> None:
        self.store = store
        self.brain_dir = Path(brain_dir) if brain_dir is not None else _default_brain_dir()
        self.conv_client = conv_client if conv_client is not None else ConversationClient.from_env()
        self.cold_read_gate = cold_read_gate if cold_read_gate is not None else ColdReadGate()
        self.backfill_pool = backfill_pool if backfill_pool is not None else BackfillWorkerPool()
        self._today_fn = today_fn or (lambda: datetime.now().astimezone().date())

        self._lock = threading.RLock()
        self._hook_runtime_states: dict[str, dict[str, Any]] = {}
        self._rpc_cache_ts: float = 0.0
        self._rpc_cache_map: dict[str, ConversationMeta] = {}
        self._shared_meta_sig: tuple[int, int] | None = None
        self._probed_non_sq_cids: set[str] = set()

    # ------------------------------------------------------------------
    # 内部存储与发现辅助
    # ------------------------------------------------------------------

    def _load_settings(self) -> PluginSettings:
        loader = getattr(self.store, "load_settings", None)
        if callable(loader):
            try:
                val = loader()
                if isinstance(val, PluginSettings):
                    return val.normalized()
                if isinstance(val, dict):
                    return PluginSettings(**val).normalized()
            except Exception:
                pass
        return PluginSettings().normalized()

    def _read_hook_events(self, cid: str, byte_offset: int) -> tuple[list[dict[str, Any]], int]:
        fn = getattr(self.store, "read_hook_events", None)
        if not callable(fn):
            return ([], byte_offset)
        try:
            events, new_off = fn(cid, byte_offset)
            return (list(events or []), int(new_off))
        except Exception:
            return ([], byte_offset)

    def _latest_hook_activity(self) -> list[tuple[str, float]]:
        fn = getattr(self.store, "latest_hook_activity", None)
        if not callable(fn):
            return []
        try:
            return list(fn() or [])
        except Exception:
            return []

    def _load_shared_rpc_meta(self) -> dict[str, ConversationMeta]:
        loader = getattr(self.store, "load_conversation_meta", None)
        if not callable(loader):
            return {}
        try:
            raw_items = loader()
        except Exception:
            return {}
        if not isinstance(raw_items, dict):
            return {}
        out: dict[str, ConversationMeta] = {}
        for cid, entry in raw_items.items():
            meta = ConversationMeta.from_dict(entry)
            if meta is not None:
                out[meta.id] = meta
        return out

    def _save_shared_rpc_meta(self, metas: dict[str, ConversationMeta]) -> None:
        saver = getattr(self.store, "save_conversation_meta", None)
        if not callable(saver) or not metas:
            return
        try:
            saver({cid: meta.to_dict() for cid, meta in metas.items()})
        except Exception:
            pass

    def _supports_deleted_archive(self) -> bool:
        return callable(getattr(self.store, "load_deleted_sessions", None)) and callable(
            getattr(self.store, "save_deleted_sessions", None)
        )

    def _load_deleted_sessions(self) -> dict[str, dict[str, Any]]:
        loader = getattr(self.store, "load_deleted_sessions", None)
        if not callable(loader):
            return {}
        try:
            raw = loader()
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for cid, rec in raw.items():
            if isinstance(cid, str) and cid and isinstance(rec, dict) and isinstance(rec.get("head"), dict):
                out[cid] = rec
        return out

    def _save_deleted_sessions(self, items: dict[str, dict[str, Any]]) -> bool:
        saver = getattr(self.store, "save_deleted_sessions", None)
        if not callable(saver):
            return False
        try:
            return bool(saver(items))
        except Exception:
            return False

    def _get_rpc_meta_map(self, *, force: bool = False) -> dict[str, ConversationMeta]:
        now = time.monotonic()

        if self.conv_client.is_configured:
            if not force and self._rpc_cache_ts > 0.0 and (now - self._rpc_cache_ts) < _RPC_LIST_CACHE_TTL_SECONDS:
                return self._rpc_cache_map
            metas = self.conv_client.list_conversations(page_size=100, include_archived=True, max_pages=5)
            if metas:
                fresh = {m.id: m for m in metas}
                self._rpc_cache_map = fresh
                self._save_shared_rpc_meta(fresh)
            elif not self._rpc_cache_map:
                shared = self._load_shared_rpc_meta()
                if shared:
                    self._rpc_cache_map = shared
            self._rpc_cache_ts = now
            return self._rpc_cache_map

        # 无 ConversationService 凭据时（如 Stdio MCP Server），按文件 (mtime_ns, size) 零延迟感知 Sidecar 更新
        sig_fn = getattr(self.store, "conversation_meta_signature", None)
        if callable(sig_fn):
            try:
                cur_sig = sig_fn()
            except Exception:
                cur_sig = None
            if not force and cur_sig is not None and cur_sig == self._shared_meta_sig and self._rpc_cache_ts > 0.0:
                return self._rpc_cache_map
            self._shared_meta_sig = cur_sig
        elif not force and self._rpc_cache_ts > 0.0 and (now - self._rpc_cache_ts) < _RPC_LIST_CACHE_TTL_SECONDS:
            return self._rpc_cache_map

        shared = self._load_shared_rpc_meta()
        self._rpc_cache_map = shared
        self._rpc_cache_ts = now
        return self._rpc_cache_map

    def sync_conversation_metadata(self, *, force: bool = True) -> int:
        """同步全量会话权威命名与 projectId 至共享元数据文件与已索引缓存分片。"""
        rpc_map = self._get_rpc_meta_map(force=force)
        if not rpc_map:
            return 0
        updated = 0
        try:
            stored = self.store.list_all_sessions()
        except Exception:
            return len(rpc_map)
        for cid, meta in rpc_map.items():
            rec = stored.get(cid)
            if isinstance(rec, dict) and self._overlay_rpc_meta(rec, meta):
                try:
                    self.store.put_session(cid, rec)
                    updated += 1
                except Exception:
                    pass
        if updated > 0:
            flush_fn = getattr(self.store, "flush", None)
            if callable(flush_fn):
                try:
                    flush_fn()
                except Exception:
                    pass
        return len(rpc_map)

    def _transcript_path_for(self, cid: str, existing: dict[str, Any] | None = None) -> Path:
        if isinstance(existing, dict) and isinstance(existing.get("head"), dict):
            tp = existing["head"].get("transcriptPath")
            if isinstance(tp, str) and tp.strip():
                p = Path(tp)
                if p.is_file():
                    return p
        return self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"

    def _discover_transcript_files(self) -> dict[str, tuple[Path, int, int]]:
        """扫描 brain_dir 下的全部 transcript.jsonl，返回 cid -> (path, size, mtime_ms)。"""
        found: dict[str, tuple[Path, int, int]] = {}
        if not self.brain_dir.is_dir():
            return found
        try:
            for entry in self.brain_dir.iterdir():
                if not entry.is_dir():
                    continue
                tp = entry / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    st = tp.stat()
                    found[entry.name] = (tp, int(st.st_size), int(st.st_mtime * 1000))
                except OSError:
                    continue
        except OSError:
            pass
        return found

    def _overlay_rpc_meta(self, record: dict[str, Any], meta: ConversationMeta | None) -> bool:
        if meta is None or not isinstance(record.get("head"), dict):
            return False
        head = record["head"]
        changed = False
        if meta.title and meta.title != head.get("title"):
            # ConversationService 标题优先于首条用户输入截断标题
            head["title"] = meta.title
            changed = True
        if meta.project_id and meta.project_id != head.get("projectId"):
            head["projectId"] = meta.project_id
            changed = True
        if meta.parent_conversation_id and meta.parent_conversation_id != head.get("parentConversationId"):
            head["parentConversationId"] = meta.parent_conversation_id
            head["isSubagent"] = True
            changed = True
        if meta.root_conversation_id and meta.root_conversation_id != head.get("rootConversationId"):
            head["rootConversationId"] = meta.root_conversation_id
            changed = True
        if meta.run_state and meta.run_state != head.get("runState"):
            head["runState"] = meta.run_state
            changed = True
        if meta.create_time and not head.get("createdAt"):
            head["createdAt"] = meta.create_time
            changed = True
        if meta.update_time and meta.update_time > str(head.get("updatedAt") or ""):
            head["updatedAt"] = meta.update_time
            changed = True
        return changed

    def _is_deleted_brain_record(
        self,
        cid: str,
        rec: dict[str, Any],
        discovered: dict[str, tuple[Path, int, int]],
    ) -> bool:
        """判断缓存记录对应的 brain/<cid>/transcript.jsonl 是否已被用户在宿主中删除。"""
        if cid in discovered:
            return False
        head = rec.get("head") if isinstance(rec, dict) else None
        if not isinstance(head, dict):
            return False
        tp_raw = head.get("transcriptPath")
        if not isinstance(tp_raw, str) or not tp_raw.strip():
            return False
        try:
            tp = Path(tp_raw)
            if tp.is_file():
                return False
            brain_norm = os.path.normcase(str(self.brain_dir.resolve()))
            tp_norm = os.path.normcase(str(tp.resolve()))
            return tp_norm.startswith(brain_norm + os.sep)
        except OSError:
            return False

    def _propagate_workspaces_and_rpc(
        self,
        records: dict[str, dict[str, Any]],
        families: dict[str, list[str]],
    ) -> None:
        """跨会话补齐工作区归属（Tier 3 同 projectId 传播 + 家族传播 + 已知工作区前缀收敛）并持久化 RPC 元数据。"""
        rpc_map = self._get_rpc_meta_map()
        dirty: set[str] = set()

        # 1) 融合 ConversationService 元数据（标题、projectId、父子关系；跳过已删除归档）
        for cid, rec in records.items():
            if rec["head"].get("isDeleted"):
                continue
            meta = rpc_map.get(cid)
            if meta is not None and self._overlay_rpc_meta(rec, meta):
                dirty.add(cid)

        # 2) 收集已知有效工作区路径及 projectId -> workspacePath 映射
        project_ws_map: dict[str, str] = {}
        known_workspaces: list[str] = []
        seen_ws_cmp: set[str] = set()
        for rec in records.values():
            head = rec["head"]
            ws = file_uri_to_path(head.get("workspacePath"))
            if not ws or derive_project_name(ws) == "未分组工作区":
                continue
            cmp_key = ws.lower() if os.name == "nt" else ws
            if cmp_key not in seen_ws_cmp:
                seen_ws_cmp.add(cmp_key)
                known_workspaces.append(ws)
            pid = head.get("projectId")
            if isinstance(pid, str) and pid and pid not in project_ws_map:
                project_ws_map[pid] = ws

        # 按路径长度升序排列，优先收敛至外层真实工作区目录（避免嵌套子仓库误拆成独立项目）
        known_workspaces.sort(key=lambda p: len(p))

        def _snap_to_known_parent(ws_path: str) -> str:
            low = ws_path.lower() if os.name == "nt" else ws_path
            for kws in known_workspaces:
                klow = kws.lower() if os.name == "nt" else kws
                if low != klow and low.startswith(klow + "/"):
                    return kws
            return ws_path

        # 3) 家族内与同 projectId 间传播工作区路径
        for root_id, members in families.items():
            root_head = records[root_id]["head"]
            root_ws = file_uri_to_path(root_head.get("workspacePath"))

            if not root_ws:
                pid = root_head.get("projectId")
                if isinstance(pid, str) and pid in project_ws_map:
                    root_ws = project_ws_map[pid]
            if not root_ws:
                for mid in members:
                    m_ws = file_uri_to_path(records[mid]["head"].get("workspacePath"))
                    if m_ws:
                        root_ws = m_ws
                        break
            if root_ws:
                snapped = _snap_to_known_parent(root_ws)
                pname = derive_project_name(snapped)
                if root_head.get("workspacePath") != snapped or root_head.get("projectName") != pname:
                    root_head["workspacePath"] = snapped
                    root_head["projectName"] = pname
                    dirty.add(root_id)

        uses_deleted_archive = self._supports_deleted_archive()
        for cid in dirty:
            if uses_deleted_archive and records[cid]["head"].get("isDeleted"):
                continue
            try:
                self.store.put_session(cid, records[cid])
            except Exception:
                pass

    def _needs_transcript_refresh(
        self,
        existing: dict[str, Any] | None,
        file_size: int,
        file_mtime_ms: int,
    ) -> bool:
        if existing is None or not isinstance(existing.get("head"), dict):
            return True
        eh = existing["head"]
        if int(eh.get("schemaVersion") or 0) != SCHEMA_VERSION:
            return True
        if int(eh.get("fileSizeBytes") or 0) != file_size:
            return True
        if int(eh.get("fileMtimeMs") or 0) != file_mtime_ms:
            return True
        if int(eh.get("parsedByteOffset") or 0) < file_size:
            return True
        return False

    def _needs_full_reparse(
        self,
        existing: dict[str, Any] | None,
        file_exists: bool,
        file_size: int,
        file_mtime_ms: int,
    ) -> bool:
        if existing is None or not isinstance(existing.get("head"), dict):
            return True
        eh = existing["head"]
        if int(eh.get("schemaVersion") or 0) != SCHEMA_VERSION:
            return True
        if not file_exists:
            return False
        prev_offset = int(eh.get("parsedByteOffset") or 0)
        prev_size = int(eh.get("fileSizeBytes") or 0)
        prev_mtime = int(eh.get("fileMtimeMs") or 0)
        if file_size < prev_offset:
            return True
        if file_size == prev_size and file_mtime_ms != prev_mtime and file_size > 0:
            return True
        return False

    def refresh_session(
        self,
        cid: str,
        *,
        priority: ColdReadPriority = "foreground",
        yield_between_chunks: bool = False,
        allow_individual_rpc: bool = True,
    ) -> tuple[dict[str, Any] | None, bool]:
        """按需增量刷新单个会话。返回 (record, gate_rejected)。"""
        existing = self.store.get_session(cid)
        tp = self._transcript_path_for(cid, existing)
        try:
            st = tp.stat()
            file_exists = True
            file_size = int(st.st_size)
            file_mtime_ms = int(st.st_mtime * 1000)
        except OSError:
            file_exists = False
            file_size = 0
            file_mtime_ms = 0

        full_reparse = self._needs_full_reparse(existing, file_exists, file_size, file_mtime_ms)
        hook_offset = (
            0
            if full_reparse
            else (
                int(existing["head"].get("hookByteOffset") or 0)
                if isinstance(existing, dict) and isinstance(existing.get("head"), dict)
                else 0
            )
        )
        hook_events, new_hook_offset = self._read_hook_events(cid, hook_offset)

        needs_parse = (file_exists and self._needs_transcript_refresh(existing, file_size, file_mtime_ms)) or bool(
            hook_events
        )
        if not needs_parse:
            if existing is not None:
                rpc_meta = self._get_rpc_meta_map().get(cid)
                if rpc_meta is not None and self._overlay_rpc_meta(existing, rpc_meta):
                    self.store.put_session(cid, existing)
            return (existing, False)

        if not file_exists and existing is None and not hook_events:
            return (None, False)

        def _do_parse() -> dict[str, Any]:
            with self._lock:
                if hook_offset == 0:
                    self._hook_runtime_states[cid] = {}
                h_state = self._hook_runtime_states.setdefault(cid, {})
            updated = parse_session_incremental(
                cid,
                tp,
                existing_record=existing,
                hook_events=hook_events,
                new_hook_offset=new_hook_offset,
                hook_state=h_state,
                chunk_lines=self.backfill_pool.chunk_lines,
                yield_between_chunks=yield_between_chunks,
            )
            # 融合 ConversationService 元数据（批量冷刷仅用 ListConversations 缓存，避免逐会话串行 RPC）
            rpc_meta = self._get_rpc_meta_map().get(cid)
            if rpc_meta is None and allow_individual_rpc and self.conv_client.is_configured:
                rpc_meta = self.conv_client.get_conversation(cid)
            if rpc_meta is not None:
                self._overlay_rpc_meta(updated, rpc_meta)
            elif self.conv_client.is_side_question(cid):
                updated["head"]["isSideQuestion"] = True
            self.store.put_session(cid, updated)
            return updated

        result = self.cold_read_gate.admit(_do_parse, priority=priority)
        if result is None:
            # 内存高水位或队满拒绝：保旧返回已有缓存，标 gate_rejected=True
            return (existing, True)
        return (result, False)

    def _quick_fleet_count(
        self,
        cid: str,
        record: dict[str, Any] | None,
        extra_child_ids: list[str] | None = None,
    ) -> int:
        """快速估算会话所属家族成员数（避免在列表/会话视图全量扫描）。"""
        ids: set[str] = {cid}
        head = record.get("head") if isinstance(record, dict) and isinstance(record.get("head"), dict) else {}
        if head.get("parentConversationId"):
            ids.add(str(head["parentConversationId"]))
        if head.get("rootConversationId"):
            ids.add(str(head["rootConversationId"]))
        for ch in (record.get("childIds") or []) if isinstance(record, dict) else []:
            if isinstance(ch, str) and ch:
                ids.add(ch)
        for ch in extra_child_ids or ():
            if isinstance(ch, str) and ch:
                ids.add(ch)
        sub_dir = self.brain_dir / cid / ".system_generated" / "subagents"
        if sub_dir.is_dir():
            try:
                for p in sub_dir.iterdir():
                    if p.suffix.lower() == ".json":
                        ids.add(p.stem)
            except OSError:
                pass
        swarm_members = self.brain_dir / cid / ".system_generated" / "swarm" / "members.json"
        if swarm_members.is_file():
            try:
                import json

                with swarm_members.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and isinstance(data.get("members"), dict):
                    for info in data["members"].values():
                        if isinstance(info, dict):
                            mcid = info.get("conversation_id") or info.get("conversationId")
                            if isinstance(mcid, str) and mcid:
                                ids.add(mcid)
            except Exception:
                pass
        return len(ids)

    # ------------------------------------------------------------------
    # 公开高层接口（严格对齐 ui/src/contracts.ts 与 mcp-quota 需求）
    # ------------------------------------------------------------------

    def _resolve_root_for_active(
        self,
        cid: str,
        stored: dict[str, dict[str, Any]],
        discovered: dict[str, tuple[Path, int, int]],
        rpc_map: dict[str, ConversationMeta],
    ) -> str:
        """若当前活跃信号来自子智能体/Swarm Worker，沿父链自动回溯到其所属根会话。"""
        meta = rpc_map.get(cid)
        if meta is not None and meta.parent_conversation_id:
            root_id = meta.root_conversation_id or meta.parent_conversation_id
            if root_id and (root_id in discovered or root_id in stored):
                return root_id
        root_id, _used_rpc, _used_local = resolve_family_root(
            cid,
            get_record=lambda mid: stored.get(mid),
            brain_dir=self.brain_dir,
            conv_client=self.conv_client if self.conv_client.is_configured else None,
            known_records=stored,
        )
        if root_id and (root_id in discovered or root_id in stored):
            return root_id
        return cid

    def get_active_conversation_id(self) -> str | None:
        """识别当前最活跃根会话 ID（环境变量 -> 运行中会话 -> 最新 Hook 活动 -> 最新 transcript mtime -> 缓存最新）。"""
        discovered = self._discover_transcript_files()
        stored = self.store.list_all_sessions()
        rpc_map = self._get_rpc_meta_map()

        # 1) 宿主环境变量
        env_cid = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
        if env_cid and (env_cid in discovered or env_cid in stored):
            return env_cid

        # 2) ConversationService 实时运行中（RUN_STATE_RUNNING）会话，优先回溯根会话
        if rpc_map:
            running = [
                m
                for m in rpc_map.values()
                if "RUNNING" in str(m.run_state or "").upper()
                and (m.id in discovered or m.id in stored)
            ]
            if running:
                running.sort(
                    key=lambda m: (0 if not m.parent_conversation_id else 1, str(m.update_time or "")),
                    reverse=False,
                )
                # 同优先级内按 update_time 降序
                top_level_running = [m for m in running if not m.parent_conversation_id]
                if top_level_running:
                    top_level_running.sort(key=lambda m: str(m.update_time or ""), reverse=True)
                    return top_level_running[0].id
                running.sort(key=lambda m: str(m.update_time or ""), reverse=True)
                return self._resolve_root_for_active(running[0].id, stored, discovered, rpc_map)

        # 3) 最近 Hook 活动（子智能体自动回溯至根会话）
        hook_activity = self._latest_hook_activity()
        for cid, _ts in sorted(hook_activity, key=lambda kv: kv[1], reverse=True):
            if cid in discovered or cid in stored:
                return self._resolve_root_for_active(cid, stored, discovered, rpc_map)

        # 4) 最新修改的 transcript.jsonl（子智能体自动回溯至根会话）
        if discovered:
            for cid, (_tp, _sz, _mt) in sorted(discovered.items(), key=lambda kv: kv[1][2], reverse=True):
                return self._resolve_root_for_active(cid, stored, discovered, rpc_map)

        # 5) 缓存中最新 updatedAt（跳过已删除会话）
        best_cid: str | None = None
        best_updated = ""
        for cid, rec in stored.items():
            if not isinstance(rec, dict) or not isinstance(rec.get("head"), dict):
                continue
            if rec["head"].get("isDeleted") or self._is_deleted_brain_record(cid, rec, discovered):
                continue
            upd = str(rec["head"].get("updatedAt") or "")
            if best_cid is None or upd > best_updated:
                best_cid = cid
                best_updated = upd
        return self._resolve_root_for_active(best_cid, stored, discovered, rpc_map) if best_cid else None

    def _build_explicit_parent_map(self, records: dict[str, dict[str, Any]]) -> dict[str, str]:
        """基于显式元数据、子轨迹列表、subagents/*.json 与 swarm/members.json 构建父子映射。"""
        parent_map: dict[str, str] = {}
        for cid, rec in records.items():
            head = rec.get("head")
            if not isinstance(head, dict):
                continue
            p = head.get("parentConversationId")
            if isinstance(p, str) and p and p != cid:
                # 若为已推断的分支问题且原父记录已不存在，则稍后重算而非保留悬空指针
                if not head.get("isSideQuestion") or p in records:
                    parent_map[cid] = p
            for ch in rec.get("childIds") or []:
                if isinstance(ch, str) and ch and ch != cid:
                    parent_map.setdefault(ch, cid)

        for cid in list(records.keys()):
            sub_dir = self.brain_dir / cid / ".system_generated" / "subagents"
            if sub_dir.is_dir():
                try:
                    for p in sub_dir.iterdir():
                        if p.suffix.lower() == ".json" and p.stem != cid:
                            parent_map.setdefault(p.stem, cid)
                except OSError:
                    pass
            sw_file = self.brain_dir / cid / ".system_generated" / "swarm" / "members.json"
            if sw_file.is_file():
                try:
                    import json

                    with sw_file.open("r", encoding="utf-8") as fh:
                        sw_data = json.load(fh)
                    if isinstance(sw_data, dict) and isinstance(sw_data.get("members"), dict):
                        for info in sw_data["members"].values():
                            if isinstance(info, dict):
                                mcid = info.get("conversation_id") or info.get("conversationId")
                                if isinstance(mcid, str) and mcid and mcid != cid:
                                    parent_map.setdefault(mcid, cid)
                except Exception:
                    pass
        return parent_map

    def _resolve_side_questions(
        self,
        records: dict[str, dict[str, Any]],
        discovered: dict[str, tuple[Path, int, int]],
        parent_map: dict[str, str],
        *,
        target_root_id: str | None = None,
    ) -> None:
        """发现并归属 Antigravity 分支问题（CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION）至所属父会话。"""
        rpc_map = self._get_rpc_meta_map()

        # 1) 先叠加 RPC 元数据，避免把真实独立会话或已声明子智能体误识别为分支问题
        for cid, rec in list(records.items()):
            if rec.get("head", {}).get("isDeleted"):
                continue
            meta = rpc_map.get(cid)
            if meta is not None and self._overlay_rpc_meta(rec, meta):
                self.store.put_session(cid, rec)
                if meta.parent_conversation_id and meta.parent_conversation_id != cid:
                    parent_map[cid] = meta.parent_conversation_id

        # 2) 按需发现/刷新分支问题轨迹：未索引目录仅 O(1) 窥视首行 step_index > 0 才刷新
        sq_refresh_targets: list[str] = []
        for cid, (tp, fsize, fmtime) in discovered.items():
            rec = records.get(cid)
            if rec is None:
                if cid in rpc_map:
                    continue
                first_step = peek_transcript_first_step(tp)
                if first_step is not None and first_step > 0:
                    sq_refresh_targets.append(cid)
            elif isinstance(rec.get("head"), dict):
                head = rec["head"]
                is_tracked_sq = (
                    bool(head.get("isSideQuestion", False))
                    or int(head.get("firstStepIndex") if isinstance(head.get("firstStepIndex"), int) else -1) > 0
                    or (target_root_id is not None and head.get("parentConversationId") == target_root_id)
                )
                if is_tracked_sq and self._needs_transcript_refresh(rec, fsize, fmtime):
                    sq_refresh_targets.append(cid)

        for cid in sq_refresh_targets:
            rec, _rej = self.refresh_session(
                cid,
                priority="foreground",
                allow_individual_rpc=False,
            )
            if rec is not None and isinstance(rec.get("head"), dict):
                records[cid] = rec

        # 3) 若从单会话视图冷启动且存在待归属分支问题，补齐同 projectId 顶层根会话以防竞态误归
        candidates: list[str] = []
        for cid, rec in list(records.items()):
            if rec.get("head", {}).get("isDeleted"):
                continue
            if not is_side_question_candidate(cid, rec, parent_map, rpc_map):
                continue
            head = rec["head"]
            if (
                not head.get("isSideQuestion")
                and self.conv_client.is_configured
                and cid not in self._probed_non_sq_cids
            ):
                meta, is_sq = self.conv_client.probe_side_question(cid)
                if meta is not None:
                    self._overlay_rpc_meta(rec, meta)
                    rpc_map[cid] = meta
                    self._rpc_cache_map[cid] = meta
                    self.store.put_session(cid, rec)
                    if meta.parent_conversation_id and meta.parent_conversation_id != cid:
                        parent_map[cid] = meta.parent_conversation_id
                    continue
                if is_sq:
                    head["isSideQuestion"] = True
                    self.store.put_session(cid, rec)
                else:
                    self._probed_non_sq_cids.add(cid)
            candidates.append(cid)

        if not candidates:
            return

        if target_root_id is not None and rpc_map:
            target_meta = rpc_map.get(target_root_id)
            target_proj_id = target_meta.project_id if target_meta is not None else None
            for rcid, rmeta in rpc_map.items():
                if rmeta.parent_conversation_id or rcid in records or rcid not in discovered:
                    continue
                if target_proj_id and rmeta.project_id and rmeta.project_id != target_proj_id:
                    continue
                rrec, _rej = self.refresh_session(
                    rcid,
                    priority="foreground",
                    allow_individual_rpc=False,
                )
                if rrec is not None and isinstance(rrec.get("head"), dict):
                    records[rcid] = rrec

        # 4) 精准匹配每个分支问题的所属父会话并持久化
        for sq_cid in candidates:
            sq_rec = records.get(sq_cid)
            if not isinstance(sq_rec, dict) or not isinstance(sq_rec.get("head"), dict):
                continue
            matched_parent = match_side_question_parent(sq_cid, sq_rec, records, parent_map, rpc_map)
            if not matched_parent or matched_parent == sq_cid:
                continue
            sq_head = sq_rec["head"]
            changed = False
            if sq_head.get("parentConversationId") != matched_parent:
                sq_head["parentConversationId"] = matched_parent
                changed = True
            if sq_head.get("rootConversationId") != matched_parent:
                sq_head["rootConversationId"] = matched_parent
                changed = True
            if not sq_head.get("isSideQuestion"):
                sq_head["isSideQuestion"] = True
                changed = True
            if sq_head.get("subagentTypeName") != "side_question":
                sq_head["subagentTypeName"] = "side_question"
                changed = True
            parent_head = records[matched_parent].get("head") if isinstance(records.get(matched_parent), dict) else None
            if isinstance(parent_head, dict) and not sq_head.get("workspacePath") and parent_head.get("workspacePath"):
                sq_head["workspacePath"] = parent_head["workspacePath"]
                sq_head["projectName"] = str(
                    parent_head.get("projectName") or derive_project_name(parent_head["workspacePath"])
                )
                changed = True
            if changed:
                self.store.put_session(sq_cid, sq_rec)
            parent_map[sq_cid] = matched_parent

    def list_session_options(self, limit: int = 50) -> list[dict[str, Any]]:
        """列出可供 Aux Pane 顶部下拉切换的会话选项（匹配 SessionOption）。"""
        discovered = self._discover_transcript_files()
        stored = self.store.list_all_sessions()

        # 对新发现但尚未建索引的前若干个最近会话做快速前台刷新
        unindexed = [
            (cid, meta[2])
            for cid, meta in discovered.items()
            if cid not in stored
        ]
        unindexed.sort(key=lambda kv: kv[1], reverse=True)
        for cid, _mt in unindexed[: min(limit, _FOREGROUND_OVERVIEW_BATCH)]:
            rec, _rej = self.refresh_session(
                cid,
                priority="foreground",
                allow_individual_rpc=False,
            )
            if rec is not None:
                stored[cid] = rec

        children_by_parent: dict[str, list[str]] = {}
        for cid, rec in stored.items():
            if not isinstance(rec, dict) or not isinstance(rec.get("head"), dict):
                continue
            pid = rec["head"].get("parentConversationId")
            if isinstance(pid, str) and pid and pid != cid:
                children_by_parent.setdefault(pid, []).append(cid)

        options: list[dict[str, Any]] = []
        for cid, rec in stored.items():
            if not isinstance(rec, dict) or not isinstance(rec.get("head"), dict):
                continue
            head = rec["head"]
            if head.get("isDeleted") or self._is_deleted_brain_record(cid, rec, discovered):
                continue
            fleet_cnt = self._quick_fleet_count(cid, rec, children_by_parent.get(cid))
            options.append(
                {
                    "conversationId": cid,
                    "title": str(head.get("title") or cid[:8]),
                    "projectName": str(head.get("projectName") or "未分组工作区"),
                    "updatedAt": str(head.get("updatedAt") or ""),
                    "currentModel": str(head.get("currentModel") or ""),
                    "totalBilledTokens": int(head.get("totalBilledTokens") or 0),
                    "currentContextTokens": int(head.get("currentContextTokens") or 0),
                    "runState": str(head.get("runState") or "RUN_STATE_IDLE"),
                    "isSubagent": bool(head.get("isSubagent", False)),
                    "hasFleet": fleet_cnt > 1,
                }
            )

        options.sort(key=lambda x: (x["updatedAt"], x["conversationId"]), reverse=True)
        return options[: max(1, int(limit))]

    def get_session_view(
        self,
        conversation_id: str | None = None,
        revision: str | None = None,
        event_kinds: list[str] | None = None,
        *,
        conversationId: str | None = None,
        eventKinds: list[str] | None = None,
    ) -> dict[str, Any]:
        """获取单会话 Aux Pane 视图（匹配 SessionViewResponse，支持 revision 短路与 eventKinds 筛选）。"""
        req_cid = conversation_id if conversation_id is not None else conversationId
        req_kinds = event_kinds if event_kinds is not None else eventKinds
        target_cid = req_cid or self.get_active_conversation_id()

        if not target_cid:
            rev = stable_revision(["session-empty"])
            if revision is not None and revision == rev:
                return {"revision": rev, "unchanged": True, "conversationId": None}
            return {
                "revision": rev,
                "unchanged": False,
                "conversationId": None,
                "sessions": [],
                "session": None,
            }

        record, _rejected = self.refresh_session(target_cid, priority="foreground")
        sessions = self.list_session_options(limit=50)

        if record is None or not isinstance(record.get("head"), dict):
            rev = stable_revision(["session-missing", target_cid, str(len(sessions))])
            if revision is not None and revision == rev:
                return {"revision": rev, "unchanged": True, "conversationId": target_cid}
            return {
                "revision": rev,
                "unchanged": False,
                "conversationId": target_cid,
                "sessions": sessions,
                "session": None,
            }

        head = record["head"]
        stored_children = [
            cid_k
            for cid_k, rec_v in self.store.list_all_sessions().items()
            if cid_k != target_cid
            and isinstance(rec_v, dict)
            and isinstance(rec_v.get("head"), dict)
            and rec_v["head"].get("parentConversationId") == target_cid
        ]
        fleet_cnt = self._quick_fleet_count(target_cid, record, stored_children)
        kinds_filter = sorted({str(k) for k in req_kinds if k}) if req_kinds else []
        today_key = self._today_fn().isoformat()

        rev = stable_revision(
            [
                "session",
                target_cid,
                today_key,
                str(head.get("detailRev") or ""),
                str(head.get("runState") or ""),
                str(head.get("title") or ""),
                str(head.get("projectName") or ""),
                ",".join(kinds_filter),
                str(fleet_cnt),
                str(len(sessions)),
                sessions[0]["updatedAt"] if sessions else "",
            ]
        )
        if revision is not None and revision == rev:
            return {"revision": rev, "unchanged": True, "conversationId": target_cid}

        in_t = int(head.get("totalInputTokens") or 0)
        cr_t = int(head.get("totalCacheReadTokens") or 0)
        cw_t = int(head.get("totalCacheWriteTokens") or 0)
        out_t = int(head.get("totalOutputTokens") or 0)
        billed_t = int(head.get("totalBilledTokens") or 0)
        days_map = record.get("days") if isinstance(record.get("days"), dict) else {}
        today_entry = days_map.get(today_key)
        today_billed_t = int(today_entry.get("tokens") or 0) if isinstance(today_entry, dict) else 0
        hit_rate = float(head.get("cacheHitRate") or calc_cache_hit_rate(in_t, cr_t, cw_t))
        billed_parts = normalize_token_parts(head.get("billedParts"))

        used_ctx = int(head.get("currentContextTokens") or 0)
        cur_model = str(head.get("currentModel") or "")
        if cur_model:
            ctx_win, comp_line = resolve_context_window(cur_model, used_ctx)
        else:
            ctx_win = max(1, int(head.get("contextWindow") or 200_000))
            comp_line = head.get("compactionLineTokens")
        ctx_pct = round(min(100.0, used_ctx * 100.0 / ctx_win), 2) if used_ctx > 0 else 0.0
        cur_parts = normalize_token_parts(head.get("currentBreakdown"))

        lat_total = int(head.get("modelLatencyTotalMs") or 0)
        lat_count = int(head.get("modelLatencyCount") or 0)
        lat_avg = round(lat_total / lat_count, 1) if lat_count > 0 else None
        lat_source = "hook_exact" if head.get("latencySource") == "hook_exact" else "none"

        all_events: list[dict[str, Any]] = list(record.get("events") or [])
        kind_counts: dict[str, int] = {}
        for ev in all_events:
            k = str(ev.get("kind") or "")
            if k:
                kind_counts[k] = kind_counts.get(k, 0) + 1
        if kinds_filter:
            allowed_kinds = set(kinds_filter)
            filtered_events = [e for e in all_events if str(e.get("kind") or "") in allowed_kinds]
        else:
            filtered_events = all_events

        all_cmds: list[dict[str, Any]] = list(record.get("commands") or [])
        failed_cnt = sum(
            1
            for c in all_cmds
            if c.get("status") in ("failed", "killed") or bool(c.get("isError", False))
        )
        running_cnt = sum(1 for c in all_cmds if c.get("status") == "running")
        recent_cmds = list(reversed(all_cmds[-20:]))

        view_data = {
            "head": head,
            "tokenStats": {
                "inputTokens": in_t,
                "cacheReadTokens": cr_t,
                "cacheWriteTokens": cw_t,
                "outputTokens": out_t,
                "billedTokens": billed_t,
                "todayBilledTokens": today_billed_t,
                "cacheHitRate": hit_rate,
                "billedParts": billed_parts,
            },
            "currentContext": {
                "usedTokens": used_ctx,
                "contextWindow": ctx_win,
                "percent": ctx_pct,
                "compactionLineTokens": comp_line,
                "parts": cur_parts,
            },
            "modelLatency": {
                "totalMs": lat_total,
                "avgMs": lat_avg,
                "count": lat_count,
                "source": lat_source,
            },
            "contextEvents": {
                "total": len(filtered_events),
                "kindCounts": kind_counts,
                "items": filtered_events,
            },
            "commandSummary": {
                "totalCount": len(all_cmds),
                "failedCount": failed_cnt,
                "runningCount": running_cnt,
                "programDistribution": _program_distribution(all_cmds),
                "recentItems": recent_cmds,
            },
            "hasFleet": fleet_cnt > 1,
            "fleetMemberCount": fleet_cnt,
        }

        return {
            "revision": rev,
            "unchanged": False,
            "conversationId": target_cid,
            "sessions": sessions,
            "session": view_data,
        }

    def get_commands_page(
        self,
        conversation_id: str | None = None,
        cursor: int | None = None,
        limit: int = 50,
        status: str | None = None,
        program: str | None = None,
        revision: str | None = None,
        *,
        conversationId: str | None = None,
    ) -> dict[str, Any]:
        """向后分页获取命令执行日志（匹配 CommandsPageResponse，支持状态/程序筛选与 revision 短路）。"""
        cid = conversation_id if conversation_id is not None else (conversationId or "")
        record, _rejected = self.refresh_session(cid, priority="foreground") if cid else (None, False)
        head = record.get("head") if isinstance(record, dict) and isinstance(record.get("head"), dict) else {}
        all_cmds: list[dict[str, Any]] = list(record.get("commands") or []) if isinstance(record, dict) else []
        prog_dist = _program_distribution(all_cmds)

        status_norm = (status or "").strip().lower()
        if status_norm == "all":
            status_norm = ""
        program_norm = (program or "").strip()
        if program_norm.lower() == "all":
            program_norm = ""

        filtered = all_cmds
        if status_norm:
            filtered = [c for c in filtered if str(c.get("status") or "").lower() == status_norm]
        if program_norm:
            filtered = [c for c in filtered if str(c.get("program") or "") == program_norm]

        # 按 seq 倒序（最新在前）向后分页；容错：cursor <= 0 按首页处理（等价 cursor=None）
        ordered = sorted(filtered, key=lambda c: int(c.get("seq") or 0), reverse=True)
        total = len(ordered)

        effective_cursor: int | None = None
        if cursor is not None:
            try:
                c_val = int(cursor)
                if c_val > 0:
                    effective_cursor = c_val
            except (TypeError, ValueError):
                effective_cursor = None

        rev = stable_revision(
            [
                "commands",
                cid,
                str(head.get("detailRev") or ""),
                str(effective_cursor),
                str(limit),
                status_norm,
                program_norm,
                str(total),
            ]
        )
        if revision is not None and revision == rev:
            return {
                "revision": rev,
                "unchanged": True,
                "conversationId": cid,
                "total": total,
                "items": [],
                "nextCursor": None,
                "programDistribution": prog_dist,
            }

        if effective_cursor is not None:
            after_cursor = [c for c in ordered if int(c.get("seq") or 0) < effective_cursor]
        else:
            after_cursor = ordered

        page_size = max(1, min(200, int(limit or 50)))
        page_items = after_cursor[:page_size]
        next_cursor: int | None = None
        if len(after_cursor) > page_size and page_items:
            next_cursor = int(page_items[-1].get("seq") or 0)

        return {
            "revision": rev,
            "unchanged": False,
            "conversationId": cid,
            "total": total,
            "items": page_items,
            "nextCursor": next_cursor,
            "programDistribution": prog_dist,
        }

    def get_fleet(
        self,
        conversation_id: str | None = None,
        mode: str = "summary",
        member_ids: list[str] | None = None,
        focus_member_id: str | None = None,
        revision: str | None = None,
        *,
        conversationId: str | None = None,
        memberIds: list[str] | None = None,
        focusMemberId: str | None = None,
    ) -> dict[str, Any]:
        """获取多 Agent Fleet 家族拓扑、协作泳道与无双计汇总（匹配 FleetResponse）。"""
        cid = conversation_id if conversation_id is not None else (conversationId or "")
        req_members = member_ids if member_ids is not None else memberIds
        req_focus = focus_member_id if focus_member_id is not None else focusMemberId
        if not cid:
            cid = self.get_active_conversation_id() or ""

        known_records = self.store.list_all_sessions()
        archived_deleted = self._load_deleted_sessions()
        for dcid, drec in archived_deleted.items():
            if dcid not in known_records:
                known_records[dcid] = drec
        discovered = self._discover_transcript_files()

        def _get_fresh(mid: str) -> dict[str, Any] | None:
            rec, _rej = self.refresh_session(mid, priority="foreground")
            if rec is not None:
                known_records[mid] = rec
                return rec
            return known_records.get(mid)

        if cid:
            rec_cid = _get_fresh(cid)
            eff_root = cid
            if isinstance(rec_cid, dict) and isinstance(rec_cid.get("head"), dict):
                eff_root = str(
                    rec_cid["head"].get("rootConversationId")
                    or rec_cid["head"].get("parentConversationId")
                    or cid
                )
            if eff_root != cid:
                _get_fresh(eff_root)
            explicit_parent_map = self._build_explicit_parent_map(known_records)
            self._resolve_side_questions(
                known_records,
                discovered,
                explicit_parent_map,
                target_root_id=eff_root,
            )

        today_key = self._today_fn().isoformat()
        snapshot = build_fleet_snapshot(
            cid,
            get_record=_get_fresh,
            brain_dir=self.brain_dir,
            conv_client=self.conv_client,
            known_records=known_records,
            focus_member_id=req_focus,
            member_ids=req_members if mode == "batch" else None,
            today_key=today_key,
        )

        rev_parts = [
            "fleet",
            today_key,
            snapshot.rootConversationId,
            mode,
            str(req_focus or ""),
            ",".join(sorted(req_members or [])),
            str(snapshot.swarmTitle or ""),
            snapshot.source,
            str(len(snapshot.edges)),
            str(len(snapshot.messages)),
            str(snapshot.familyTotals.get("totalBilledTokens", 0)),
            str(snapshot.familyTotals.get("todayBilledTokens", 0)),
        ]
        for m in snapshot.members:
            rev_parts.append(f"{m.conversationId}:{m.runState}:{m.steps}:{m.totalTokens}:{m.contextUsedTokens}")
        rev = stable_revision(rev_parts)

        if revision is not None and revision == rev:
            return {
                "revision": rev,
                "unchanged": True,
                "rootConversationId": snapshot.rootConversationId,
            }

        return {
            "revision": rev,
            "unchanged": False,
            "rootConversationId": snapshot.rootConversationId,
            "fleet": snapshot.to_dict(),
        }

    def get_overview(
        self,
        part: str = "full",
        range_preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        sort_by: str | None = None,
        group_by_project: bool = True,
        filter_skill: str | None = None,
        filter_tool: str | None = None,
        filter_command: str | None = None,
        cursor: int | None = None,
        limit: int = 50,
        revision: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """跨会话 Global 总览查询（匹配 OverviewResponse，严格无裁剪功能字段）。"""
        # 兼容 camelCase 关键字别名，确保与并行开发的 MCP Server 零摩擦对接
        if range_preset is None and "rangePreset" in kwargs:
            range_preset = kwargs["rangePreset"]
        if start_date is None and "startDate" in kwargs:
            start_date = kwargs["startDate"]
        if end_date is None and "endDate" in kwargs:
            end_date = kwargs["endDate"]
        if sort_by is None and "sortBy" in kwargs:
            sort_by = kwargs["sortBy"]
        if "groupByProject" in kwargs:
            group_by_project = bool(kwargs["groupByProject"])
        if filter_skill is None and "filterSkill" in kwargs:
            filter_skill = kwargs["filterSkill"]
        if filter_tool is None and "filterTool" in kwargs:
            filter_tool = kwargs["filterTool"]
        if filter_command is None and "filterCommand" in kwargs:
            filter_command = kwargs["filterCommand"]

        settings = self._load_settings()
        today = self._today_fn()

        eff_preset, d_start, d_end = _resolve_date_range(
            range_preset or settings.defaultOverviewRange,
            start_date,
            end_date,
            today,
        )
        start_str = d_start.isoformat()
        end_str = d_end.isoformat()

        eff_sort = sort_by or settings.defaultOverviewSort
        if eff_sort not in ("recent", "tokens", "context"):
            eff_sort = "recent"

        # 1) 发现并按需刷新会话（超量冷会话转入后台回填池）
        discovered = self._discover_transcript_files()
        stored = self.store.list_all_sessions()
        archived_deleted = self._load_deleted_sessions()
        uses_deleted_archive = self._supports_deleted_archive()
        deleted_archive_dirty = False

        # 若此前已归档的会话目录重新出现在磁盘上，自动从已删归档中恢复为活跃会话
        for cid in list(archived_deleted.keys()):
            if cid in discovered:
                archived_deleted.pop(cid, None)
                deleted_archive_dirty = True

        stale_cids: list[tuple[str, int]] = []
        for cid, (_tp, fsize, fmtime) in discovered.items():
            existing_rec = stored.get(cid)
            if isinstance(existing_rec, dict) and isinstance(existing_rec.get("head"), dict) and existing_rec["head"].get("isDeleted"):
                existing_rec["head"]["isDeleted"] = False
                try:
                    self.store.put_session(cid, existing_rec)
                except Exception:
                    pass
            if self._needs_transcript_refresh(existing_rec, fsize, fmtime):
                stale_cids.append((cid, fmtime))
        stale_cids.sort(key=lambda kv: kv[1], reverse=True)

        gate_rejected_any = False
        fg_targets = stale_cids[:_FOREGROUND_OVERVIEW_BATCH]
        bg_targets = [cid for cid, _mt in stale_cids[_FOREGROUND_OVERVIEW_BATCH:]]

        for cid, _mt in fg_targets:
            rec, rej = self.refresh_session(
                cid,
                priority="foreground",
                allow_individual_rpc=False,
            )
            if rej:
                gate_rejected_any = True
            if rec is not None:
                stored[cid] = rec

        if bg_targets:
            self.trigger_background_backfill(bg_targets)

        # 2) 构建家族归属关系：已从 brain 删除但存在消耗记录的会话转入精简归档保留用量（仅清理 0 消耗空幽灵）
        records: dict[str, dict[str, Any]] = {}
        moved_to_deleted_archive: list[str] = []
        for cid, rec in stored.items():
            if not (isinstance(rec, dict) and isinstance(rec.get("head"), dict)):
                continue
            head = rec["head"]
            is_deleted = bool(head.get("isDeleted", False)) or self._is_deleted_brain_record(cid, rec, discovered)
            if is_deleted:
                if not _record_has_token_usage(rec):
                    try:
                        self.store.delete_session(cid)
                    except Exception:
                        pass
                    continue
                compact_rec = _compact_deleted_record(rec)
                if uses_deleted_archive:
                    archived_deleted[cid] = compact_rec
                    deleted_archive_dirty = True
                    moved_to_deleted_archive.append(cid)
                else:
                    if (
                        not head.get("isDeleted")
                        or head.get("runState") != "RUN_STATE_IDLE"
                        or rec.get("events")
                        or rec.get("commands")
                    ):
                        try:
                            self.store.put_session(cid, compact_rec)
                        except Exception:
                            pass
                records[cid] = compact_rec
                continue
            records[cid] = rec

        # 先原子落盘已删除会话归档，确认成功后再从活跃索引分片移除，杜绝中途崩溃丢账
        if uses_deleted_archive and deleted_archive_dirty:
            if self._save_deleted_sessions(archived_deleted):
                for cid in moved_to_deleted_archive:
                    try:
                        self.store.delete_session(cid)
                    except Exception:
                        pass

        # 合并已归档的已删除会话用量记录（参与统计与热力图，不在会话列表中显示）
        for cid, drec in archived_deleted.items():
            if cid in records or not _record_has_token_usage(drec):
                continue
            records[cid] = _compact_deleted_record(drec)

        active_record_count = sum(1 for r in records.values() if not r["head"].get("isDeleted"))
        all_active_cids = set(discovered.keys()) | {
            cid for cid, r in records.items() if not r["head"].get("isDeleted")
        }

        # 先按显式元数据、childIds、subagents/*.json 与 swarm/members.json 建父子映射，再归属分支问题
        parent_map = self._build_explicit_parent_map(records)
        self._resolve_side_questions(records, discovered, parent_map)

        def _find_root(cid: str) -> str:
            curr = cid
            seen = {curr}
            while True:
                head_c = records[curr]["head"]
                explicit_root = head_c.get("rootConversationId")
                if (
                    isinstance(explicit_root, str)
                    and explicit_root
                    and explicit_root != curr
                    and explicit_root in records
                    and explicit_root not in seen
                ):
                    return explicit_root
                nxt = parent_map.get(curr)
                if not nxt or nxt in seen or nxt not in records:
                    break
                seen.add(nxt)
                curr = nxt
            return curr

        # 按根会话分组家族（每个唯一 cid 仅属于一个家族，绝无双计）
        families: dict[str, list[str]] = {}
        for cid in records:
            root_id = _find_root(cid)
            families.setdefault(root_id, []).append(cid)

        visible_families: dict[str, list[str]] = {
            root_id: sorted(set(members))
            for root_id, members in families.items()
        }

        # 2b) 跨会话补齐工作区（同 projectId、家族与外层工作区收敛）并持久化最新 RPC 元数据
        self._propagate_workspaces_and_rpc(records, visible_families)

        # 3) 计算稳定 revision 并尝试短路
        today_key = today.isoformat()
        rev_parts = [
            "overview",
            part,
            today_key,
            eff_preset,
            start_str,
            end_str,
            eff_sort,
            "1" if group_by_project else "0",
            str(filter_skill or ""),
            str(filter_tool or ""),
            str(filter_command or ""),
            str(cursor),
            str(limit),
            "1" if self.backfill_pool.is_active() else "0",
            "1" if gate_rejected_any else "0",
            str(len(all_active_cids)),
        ]
        for root_id in sorted(visible_families.keys()):
            for mid in visible_families[root_id]:
                h = records[mid]["head"]
                rev_parts.append(
                    f"{mid}:{h.get('detailRev', '')}:{h.get('runState', '')}:"
                    f"{h.get('projectName', '')}:{h.get('title', '')}:{'1' if h.get('isDeleted') else '0'}"
                )
        rev = stable_revision(rev_parts)

        if revision is not None and revision == rev:
            return {"revision": rev, "unchanged": True}

        # 4) 7 天趋势图（固定 7 天连续日历，纯 Token 无费用）
        anchor_day = d_end if eff_preset == "custom" else today
        day7_keys = [(anchor_day - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
        daily7_map: dict[str, dict[str, Any]] = {
            dk: {
                "dayKey": dk,
                "tokens": 0,
                "inputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "outputTokens": 0,
                "requests": 0,
                "turns": 0,
            }
            for dk in day7_keys
        }
        for members in visible_families.values():
            for mid in members:
                days_dict = records[mid].get("days") or {}
                for dk in day7_keys:
                    d_obj = days_dict.get(dk)
                    if not isinstance(d_obj, dict):
                        continue
                    pt = daily7_map[dk]
                    pt["tokens"] += int(d_obj.get("tokens") or 0)
                    pt["inputTokens"] += int(d_obj.get("inputTokens") or 0)
                    pt["cacheReadTokens"] += int(d_obj.get("cacheReadTokens") or 0)
                    pt["cacheWriteTokens"] += int(d_obj.get("cacheWriteTokens") or 0)
                    pt["outputTokens"] += int(d_obj.get("outputTokens") or 0)
                    pt["requests"] += int(d_obj.get("requests") or 0)
                    pt["turns"] += int(d_obj.get("turns") or 0)
        daily7d = [daily7_map[dk] for dk in day7_keys]

        # 4b) 今日消耗精确汇总（固定按本地 today 聚合，含已删除会话用量，不受时间范围/排序/排行筛选影响）
        today_billed = 0
        today_deleted_billed = 0
        today_in = 0
        today_cr = 0
        today_cw = 0
        today_out = 0
        today_turns = 0
        today_tool_calls = 0
        today_token_parts = empty_token_parts()
        today_project_acc: dict[str, dict[str, Any]] = {}
        today_sessions: list[dict[str, Any]] = []
        seen_today_mids: set[str] = set()

        for root_id, members in visible_families.items():
            fam_today_billed = 0
            fam_today_in = 0
            fam_today_cr = 0
            fam_today_cw = 0
            fam_today_out = 0
            fam_today_turns = 0
            fam_today_tool_calls = 0
            fam_today_parts = empty_token_parts()
            fam_latest_updated = ""

            for mid in members:
                if mid in seen_today_mids:
                    continue
                seen_today_mids.add(mid)
                rec = records[mid]
                mh = rec["head"]
                upd = str(mh.get("updatedAt") or "")
                if upd > fam_latest_updated:
                    fam_latest_updated = upd
                days_dict = rec.get("days")
                d_today = days_dict.get(today_key) if isinstance(days_dict, dict) else None
                if not isinstance(d_today, dict):
                    continue
                m_billed = max(0, int(d_today.get("tokens") or 0))
                m_in = max(0, int(d_today.get("inputTokens") or 0))
                m_cr = max(0, int(d_today.get("cacheReadTokens") or 0))
                m_cw = max(0, int(d_today.get("cacheWriteTokens") or 0))
                m_out = max(0, int(d_today.get("outputTokens") or 0))
                m_turns = max(0, int(d_today.get("turns") or 0))
                m_tool_calls = max(0, int(d_today.get("toolCalls") or 0))

                fam_today_billed += m_billed
                fam_today_in += m_in
                fam_today_cr += m_cr
                fam_today_cw += m_cw
                fam_today_out += m_out
                fam_today_turns += m_turns
                fam_today_tool_calls += m_tool_calls

                if m_billed > 0:
                    m_parts = normalize_token_parts(d_today.get("tokenParts"))
                    if sum(m_parts.values()) != m_billed:
                        m_parts = balance_token_totals(m_parts, m_billed)
                    add_token_parts(fam_today_parts, m_parts)

            today_billed += fam_today_billed
            today_in += fam_today_in
            today_cr += fam_today_cr
            today_cw += fam_today_cw
            today_out += fam_today_out
            today_turns += fam_today_turns
            today_tool_calls += fam_today_tool_calls
            add_token_parts(today_token_parts, fam_today_parts)

            if fam_today_billed > 0:
                root_head = records[root_id]["head"]
                root_is_deleted = bool(root_head.get("isDeleted", False))
                fam_project_name = str(
                    root_head.get("projectName") or derive_project_name(root_head.get("workspacePath"))
                )
                p_entry = today_project_acc.get(fam_project_name)
                if p_entry is None:
                    today_project_acc[fam_project_name] = {
                        "billedTokens": fam_today_billed,
                        "sessionCount": len(members),
                        "familyCount": 1,
                    }
                else:
                    p_entry["billedTokens"] += fam_today_billed
                    p_entry["sessionCount"] += len(members)
                    p_entry["familyCount"] += 1

                if root_is_deleted:
                    today_deleted_billed += fam_today_billed
                else:
                    today_ctx_used = int(root_head.get("currentContextTokens") or 0)
                    today_ctx_win = (
                        resolve_context_window(
                            str(root_head.get("currentModel") or ""),
                            today_ctx_used,
                        )[0]
                        if root_head.get("currentModel")
                        else int(root_head.get("contextWindow") or 200_000)
                    )
                    today_sessions.append(
                        {
                            "conversationId": root_id,
                            "title": str(root_head.get("title") or root_id[:8]),
                            "projectName": fam_project_name,
                            "currentModel": str(root_head.get("currentModel") or ""),
                            "updatedAt": fam_latest_updated or str(root_head.get("updatedAt") or ""),
                            "runState": str(root_head.get("runState") or "RUN_STATE_IDLE"),
                            "fleetMemberCount": len(members),
                            "todayBilledTokens": fam_today_billed,
                            "todayInputTokens": fam_today_in,
                            "todayCacheReadTokens": fam_today_cr,
                            "todayCacheWriteTokens": fam_today_cw,
                            "todayOutputTokens": fam_today_out,
                            "todayCacheHitRate": calc_cache_hit_rate(fam_today_in, fam_today_cr, fam_today_cw),
                            "todayTurns": fam_today_turns,
                            "todayToolCalls": fam_today_tool_calls,
                            "currentContextTokens": today_ctx_used,
                            "contextWindow": today_ctx_win,
                            "sharePercent": 0.0,
                        }
                    )

        for sess in today_sessions:
            sess["sharePercent"] = (
                round(int(sess["todayBilledTokens"]) * 100.0 / today_billed, 2)
                if today_billed > 0
                else 0.0
            )
        today_sessions.sort(
            key=lambda s: (s["todayBilledTokens"], s["updatedAt"], s["conversationId"]),
            reverse=True,
        )

        today_project_breakdown = [
            {
                "projectName": pname,
                "billedTokens": int(entry["billedTokens"]),
                "sessionCount": int(entry["sessionCount"]),
                "familyCount": int(entry["familyCount"]),
                "sharePercent": round(int(entry["billedTokens"]) * 100.0 / today_billed, 2) if today_billed > 0 else 0.0,
            }
            for pname, entry in sorted(
                today_project_acc.items(),
                key=lambda kv: (-int(kv[1]["billedTokens"]), kv[0]),
            )
        ]

        today_detail = {
            "dayKey": today_key,
            "totalBilledTokens": today_billed,
            "deletedBilledTokens": today_deleted_billed,
            "inputTokens": today_in,
            "cacheReadTokens": today_cr,
            "cacheWriteTokens": today_cw,
            "outputTokens": today_out,
            "cacheHitRate": calc_cache_hit_rate(today_in, today_cr, today_cw),
            "totalTurns": today_turns,
            "totalToolCalls": today_tool_calls,
            "tokenParts": today_token_parts,
            "projectBreakdown": today_project_breakdown,
            "sessions": today_sessions,
        }

        # 4c) 近一年每日 Token 消耗热力图（固定以 today 为终点回溯近一年并对齐周一，不受时间筛选影响，纯计费 Token）
        raw_hm_start = today - timedelta(days=364)
        hm_start = raw_hm_start - timedelta(days=raw_hm_start.weekday())
        hm_start_str = hm_start.isoformat()
        hm_end_str = today_key
        hm_acc: dict[str, dict[str, Any]] = {}
        seen_hm_mids: set[str] = set()
        for members in visible_families.values():
            for mid in members:
                if mid in seen_hm_mids:
                    continue
                seen_hm_mids.add(mid)
                days_dict = records[mid].get("days") or {}
                if not isinstance(days_dict, dict):
                    continue
                for dk, d_obj in days_dict.items():
                    if not isinstance(d_obj, dict):
                        continue
                    dk_str = str(dk)
                    if not (hm_start_str <= dk_str <= hm_end_str):
                        continue
                    pt = hm_acc.get(dk_str)
                    if pt is None:
                        pt = {
                            "dayKey": dk_str,
                            "tokens": 0,
                            "inputTokens": 0,
                            "cacheReadTokens": 0,
                            "cacheWriteTokens": 0,
                            "outputTokens": 0,
                            "turns": 0,
                        }
                        hm_acc[dk_str] = pt
                    pt["tokens"] += int(d_obj.get("tokens") or 0)
                    pt["inputTokens"] += int(d_obj.get("inputTokens") or 0)
                    pt["cacheReadTokens"] += int(d_obj.get("cacheReadTokens") or 0)
                    pt["cacheWriteTokens"] += int(d_obj.get("cacheWriteTokens") or 0)
                    pt["outputTokens"] += int(d_obj.get("outputTokens") or 0)
                    pt["turns"] += int(d_obj.get("turns") or 0)

        hm_days: list[dict[str, Any]] = []
        hm_max_tokens = 0
        hm_total_tokens = 0
        for dk in sorted(hm_acc.keys()):
            pt = hm_acc[dk]
            toks = int(pt["tokens"])
            if toks <= 0:
                continue
            if toks > hm_max_tokens:
                hm_max_tokens = toks
            hm_total_tokens += toks
            hm_days.append(pt)

        token_heatmap = {
            "startDate": hm_start_str,
            "endDate": hm_end_str,
            "maxDailyTokens": hm_max_tokens,
            "totalTokens": hm_total_tokens,
            "activeDays": len(hm_days),
            "days": hm_days,
        }

        # 5) 范围内家族合并统计、3 类排行与 7 桶汇总
        kpi_total_sessions = 0
        kpi_total_families = 0
        kpi_billed = 0
        kpi_in = 0
        kpi_cr = 0
        kpi_cw = 0
        kpi_out = 0
        kpi_turns = 0
        kpi_tool_calls = 0
        agg_token_parts = empty_token_parts()

        skill_rank_acc: dict[str, dict[str, Any]] = {}
        tool_rank_acc: dict[str, dict[str, Any]] = {}
        cmd_rank_acc: dict[str, dict[str, Any]] = {}
        project_acc: dict[str, dict[str, Any]] = {}

        cards: list[dict[str, Any]] = []

        for root_id, members in visible_families.items():
            fam_billed = 0
            fam_in = 0
            fam_cr = 0
            fam_cw = 0
            fam_out = 0
            fam_turns = 0
            fam_tools_calls = 0
            fam_parts = empty_token_parts()
            fam_skills: dict[str, dict[str, Any]] = {}
            fam_tools: dict[str, dict[str, Any]] = {}
            fam_cmds: dict[str, dict[str, Any]] = {}
            has_day_in_range = False
            latest_updated = ""

            for mid in members:
                rec = records[mid]
                mh = rec["head"]
                upd = str(mh.get("updatedAt") or "")
                if upd > latest_updated:
                    latest_updated = upd
                days_dict = rec.get("days") or {}
                for dk, d_obj in days_dict.items():
                    if not isinstance(d_obj, dict):
                        continue
                    if not (start_str <= str(dk) <= end_str):
                        continue
                    has_day_in_range = True
                    fam_billed += int(d_obj.get("tokens") or 0)
                    fam_in += int(d_obj.get("inputTokens") or 0)
                    fam_cr += int(d_obj.get("cacheReadTokens") or 0)
                    fam_cw += int(d_obj.get("cacheWriteTokens") or 0)
                    fam_out += int(d_obj.get("outputTokens") or 0)
                    fam_turns += int(d_obj.get("turns") or 0)
                    fam_tools_calls += int(d_obj.get("toolCalls") or 0)
                    add_token_parts(fam_parts, normalize_token_parts(d_obj.get("tokenParts")))
                    _merge_tally_map(fam_skills, d_obj.get("skills"))
                    _merge_tally_map(fam_tools, d_obj.get("tools"))
                    _merge_tally_map(fam_cmds, d_obj.get("cmds"))

            root_head = records[root_id]["head"]
            root_is_deleted = bool(root_head.get("isDeleted", False))
            if not has_day_in_range:
                if root_is_deleted:
                    continue
                # 兜底：若会话尚无 ActivityDay 但创建/更新时间落在范围内，也计入
                ref_day = to_local_day_key(root_head.get("updatedAt") or root_head.get("createdAt"))
                if not (records[root_id].get("days")) and (start_str <= ref_day <= end_str):
                    has_day_in_range = True
            if not has_day_in_range:
                continue

            # 合并至全局 KPI、7 桶环与 3 类排行（含已删除会话用量）
            kpi_total_families += 1
            kpi_total_sessions += len(members)
            kpi_billed += fam_billed
            kpi_in += fam_in
            kpi_cr += fam_cr
            kpi_cw += fam_cw
            kpi_out += fam_out
            kpi_turns += fam_turns
            kpi_tool_calls += fam_tools_calls
            add_token_parts(agg_token_parts, fam_parts)

            _accumulate_ranking(skill_rank_acc, fam_skills)
            _accumulate_ranking(tool_rank_acc, fam_tools)
            _accumulate_ranking(cmd_rank_acc, fam_cmds)

            fam_project_name = str(root_head.get("projectName") or derive_project_name(root_head.get("workspacePath")))
            p_entry = project_acc.get(fam_project_name)
            if p_entry is None:
                project_acc[fam_project_name] = {
                    "billedTokens": fam_billed,
                    "sessionCount": len(members),
                    "familyCount": 1,
                }
            else:
                p_entry["billedTokens"] += fam_billed
                p_entry["sessionCount"] += len(members)
                p_entry["familyCount"] += 1

            # 已删除会话不出现在下方会话总览列表中
            if root_is_deleted:
                continue

            # 点击排行项筛选会话卡片
            if filter_skill and filter_skill not in fam_skills:
                continue
            if filter_tool and filter_tool not in fam_tools:
                continue
            if filter_command and filter_command not in fam_cmds:
                continue

            cards.append(
                {
                    "conversationId": root_id,
                    "title": str(root_head.get("title") or root_id[:8]),
                    "projectName": str(root_head.get("projectName") or derive_project_name(root_head.get("workspacePath"))),
                    "workspacePath": root_head.get("workspacePath"),
                    "currentModel": str(root_head.get("currentModel") or ""),
                    "updatedAt": latest_updated or str(root_head.get("updatedAt") or ""),
                    "createdAt": str(root_head.get("createdAt") or ""),
                    "familyBilledTokens": fam_billed,
                    "familyTurns": fam_turns,
                    "familyToolCalls": fam_tools_calls,
                    "familyCacheHitRate": calc_cache_hit_rate(fam_in, fam_cr, fam_cw),
                    "currentContextTokens": int(root_head.get("currentContextTokens") or 0),
                    "contextWindow": (
                        resolve_context_window(
                            str(root_head.get("currentModel") or ""),
                            int(root_head.get("currentContextTokens") or 0),
                        )[0]
                        if root_head.get("currentModel")
                        else int(root_head.get("contextWindow") or 200_000)
                    ),
                    "fleetMemberCount": len(members),
                    "runState": str(root_head.get("runState") or "RUN_STATE_IDLE"),
                }
            )

        # 6) 排序与按项目分组
        def _sort_key(card: dict[str, Any]) -> tuple[Any, ...]:
            if eff_sort == "tokens":
                return (card["familyBilledTokens"], card["updatedAt"], card["conversationId"])
            if eff_sort == "context":
                return (card["currentContextTokens"], card["updatedAt"], card["conversationId"])
            return (card["updatedAt"], card["familyBilledTokens"], card["conversationId"])

        if group_by_project:
            by_project: dict[str, list[dict[str, Any]]] = {}
            for c in cards:
                by_project.setdefault(c["projectName"], []).append(c)
            for plist in by_project.values():
                plist.sort(key=_sort_key, reverse=True)
            ordered_groups = sorted(
                by_project.values(),
                key=lambda grp: _sort_key(grp[0]),
                reverse=True,
            )
            sorted_cards = [card for grp in ordered_groups for card in grp]
        else:
            sorted_cards = sorted(cards, key=_sort_key, reverse=True)

        total_cards = len(sorted_cards)
        start_idx = max(0, int(cursor or 0))
        page_size = max(1, min(200, int(limit or 50)))
        page_items = sorted_cards[start_idx : start_idx + page_size]
        next_cursor = start_idx + page_size if (start_idx + page_size) < total_cards else None

        coverage = {
            "indexedSessions": active_record_count,
            "totalSessions": len(all_active_cids),
            "backfilling": self.backfill_pool.is_active(),
            "stale": gate_rejected_any or bool(bg_targets),
        }
        range_info = {
            "preset": eff_preset,
            "startDate": start_str,
            "endDate": end_str,
        }
        kpi = {
            "totalSessions": kpi_total_sessions,
            "totalFamilies": kpi_total_families,
            "totalBilledTokens": kpi_billed,
            "totalInputTokens": kpi_in,
            "totalCacheReadTokens": kpi_cr,
            "totalCacheWriteTokens": kpi_cw,
            "totalOutputTokens": kpi_out,
            "cacheHitRate": calc_cache_hit_rate(kpi_in, kpi_cr, kpi_cw),
            "totalTurns": kpi_turns,
            "totalToolCalls": kpi_tool_calls,
            "todayBilledTokens": today_billed,
            "todayInputTokens": today_in,
            "todayCacheReadTokens": today_cr,
            "todayCacheWriteTokens": today_cw,
            "todayOutputTokens": today_out,
            "todayTurns": today_turns,
        }
        rankings = {
            "skills": _finalize_ranking(skill_rank_acc),
            "tools": _finalize_ranking(tool_rank_acc),
            "commands": _finalize_ranking(cmd_rank_acc),
        }
        project_breakdown = [
            {
                "projectName": pname,
                "billedTokens": int(entry["billedTokens"]),
                "sessionCount": int(entry["sessionCount"]),
                "familyCount": int(entry["familyCount"]),
                "sharePercent": round(int(entry["billedTokens"]) * 100.0 / kpi_billed, 2) if kpi_billed > 0 else 0.0,
            }
            for pname, entry in sorted(
                project_acc.items(),
                key=lambda kv: (-int(kv[1]["billedTokens"]), kv[0]),
            )
        ]
        sessions_page = {
            "total": total_cards,
            "nextCursor": next_cursor,
            "items": page_items,
            "groupByProject": bool(group_by_project),
            "sortBy": eff_sort,
        }

        resp: dict[str, Any] = {
            "revision": rev,
            "unchanged": False,
            "range": range_info,
            "coverage": coverage,
        }
        p_norm = (part or "full").lower()
        if p_norm == "summary":
            resp["kpi"] = kpi
            resp["tokenParts"] = agg_token_parts
            resp["projectBreakdown"] = project_breakdown
            resp["todayDetail"] = today_detail
        elif p_norm == "days":
            resp["daily7d"] = daily7d
            resp["tokenHeatmap"] = token_heatmap
        elif p_norm == "page":
            resp["sessionsPage"] = sessions_page
        elif p_norm == "tally":
            resp["rankings"] = rankings
        else:
            resp["kpi"] = kpi
            resp["daily7d"] = daily7d
            resp["tokenHeatmap"] = token_heatmap
            resp["tokenParts"] = agg_token_parts
            resp["projectBreakdown"] = project_breakdown
            resp["todayDetail"] = today_detail
            resp["rankings"] = rankings
            resp["sessionsPage"] = sessions_page
        return resp

    def trigger_background_backfill(self, conversation_ids: list[str] | None = None) -> int:
        """将未索引/陈旧历史会话提交至单线程后台回填池（低优先级 + 2,000 行切片）。"""
        if conversation_ids is None:
            discovered = self._discover_transcript_files()
            stored = self.store.list_all_sessions()
            targets = [
                cid
                for cid, (_tp, fsize, fmtime) in sorted(
                    discovered.items(), key=lambda kv: kv[1][2], reverse=True
                )
                if self._needs_transcript_refresh(stored.get(cid), fsize, fmtime)
            ]
        else:
            targets = list(conversation_ids)

        submitted = 0
        for cid in targets:
            def _make_job(target_cid: str) -> Callable[[], Any]:
                return lambda: self.refresh_session(
                    target_cid,
                    priority="background",
                    yield_between_chunks=True,
                    allow_individual_rpc=False,
                )

            fut = self.backfill_pool.submit(_make_job(cid), key=cid)
            if fut is not None:
                submitted += 1
        return submitted

    def invalidate_cache(self) -> None:
        """清空引擎内存态（供 app_clear_cache 后重建索引与 Hook 状态）。"""
        with self._lock:
            self._hook_runtime_states.clear()
            self._rpc_cache_map.clear()
            self._rpc_cache_ts = 0.0
            self._shared_meta_sig = None

    def shutdown(self) -> None:
        """优雅回收后台回填线程并刷盘挂起存储。"""
        self.backfill_pool.shutdown(wait=True)
        flush_fn = getattr(self.store, "flush", None)
        if callable(flush_fn):
            try:
                flush_fn()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 已删除会话用量归档与总览排行聚合辅助
# ---------------------------------------------------------------------------


def _record_has_token_usage(rec: dict[str, Any]) -> bool:
    """判断会话记录是否存在任何已消耗 Token（0 消耗空幽灵可直接清理）。"""
    head = rec.get("head")
    if isinstance(head, dict) and int(head.get("totalBilledTokens") or 0) > 0:
        return True
    days = rec.get("days")
    if isinstance(days, dict):
        for d_obj in days.values():
            if isinstance(d_obj, dict) and int(d_obj.get("tokens") or 0) > 0:
                return True
    return False


def _compact_deleted_record(rec: dict[str, Any]) -> dict[str, Any]:
    """裁剪已删除会话的重型明细数组，仅保留用于总览与热力图统计的精简用量账本。"""
    head = copy.deepcopy(rec.get("head") if isinstance(rec.get("head"), dict) else {})
    head["isDeleted"] = True
    head["runState"] = "RUN_STATE_IDLE"
    days = copy.deepcopy(rec.get("days") if isinstance(rec.get("days"), dict) else {})
    child_ids = [
        str(c) for c in (rec.get("childIds") or []) if isinstance(c, str) and c
    ]
    return {
        "head": head,
        "days": days,
        "events": [],
        "commands": [],
        "fleetEdges": [],
        "fleetMessages": [],
        "childIds": child_ids,
    }


def _merge_tally_map(target: dict[str, dict[str, Any]], source: Any) -> None:
    if not isinstance(source, dict):
        return
    for name, entry in source.items():
        if not isinstance(entry, dict):
            continue
        n = int(entry.get("n") or 0)
        if n <= 0:
            continue
        last = str(entry.get("last") or "")
        cur = target.get(name)
        if cur is None:
            target[name] = {"n": n, "last": last}
        else:
            cur["n"] += n
            if last > cur["last"]:
                cur["last"] = last


def _accumulate_ranking(acc: dict[str, dict[str, Any]], family_map: dict[str, dict[str, Any]]) -> None:
    for name, entry in family_map.items():
        n = int(entry.get("n") or 0)
        if n <= 0:
            continue
        last = str(entry.get("last") or "")
        cur = acc.get(name)
        if cur is None:
            acc[name] = {"name": name, "count": n, "sessionCount": 1, "lastUsed": last}
        else:
            cur["count"] += n
            cur["sessionCount"] += 1
            if last > cur["lastUsed"]:
                cur["lastUsed"] = last


def _finalize_ranking(acc: dict[str, dict[str, Any]], max_items: int = 50) -> list[dict[str, Any]]:
    items = list(acc.values())
    items.sort(key=lambda x: (-x["count"], -x["sessionCount"], x["name"]))
    return items[:max_items]
