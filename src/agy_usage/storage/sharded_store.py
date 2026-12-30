"""64 分片原子 JSON 存储、用户设置持久化与 Hook 增量尾读实现。

纯 Python 3.12 标准库、线程安全、零原生二进制依赖：
- index-cache.v1/shard-00.json ~ shard-63.json：FNV-1a 分片 + 2s 防抖合批 + 背压即时刷盘 + Overlay 读一致
- settings.json：用户显示偏好原子持久化
- events/<safeCid>.jsonl：只读增量尾读（防半行撕裂）与活跃度探测
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agy_usage.contracts import (
    CACHE_DEBOUNCE_SECONDS,
    MAX_PENDING_BYTES,
    MAX_PENDING_RECORDS,
    SCHEMA_VERSION,
    SHARD_COUNT,
    PluginSettings,
)
from agy_usage.storage.base import (
    SessionStore,
    sanitize_conversation_id,
    shard_index_for,
)

logger = logging.getLogger(__name__)

INDEX_CACHE_DIRNAME = "index-cache.v1"
SETTINGS_FILENAME = "settings.json"
CONVERSATION_META_FILENAME = "conversation-meta.v1.json"
DELETED_SESSIONS_FILENAME = "deleted-sessions.v1.json"
EVENTS_DIRNAME = "events"


def _replace_with_win_retry(src: Path, dst: Path) -> None:
    """调用 os.replace 原子替换目标文件；Windows 偶发共享锁冲突时做极短重试。"""
    max_attempts = 4 if os.name == "nt" else 1
    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            if os.name == "nt" and winerror in (5, 32) and attempt + 1 < max_attempts:
                time.sleep(0.005 * (attempt + 1))
                continue
            raise


def atomic_write_json(path: Path, data: Any) -> None:
    """原子写入 JSON 文件：写 .tmp.<pid>.<tid> → flush + fsync → os.replace。

    任何异常均自动清理临时文件并完整保留原目标文件，然后重新抛出异常。
    """
    target = Path(path)
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    payload_bytes = serialized.encode("utf-8")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")

    try:
        with open(tmp_path, "wb") as fp:
            fp.write(payload_bytes)
            fp.flush()
            os.fsync(fp.fileno())
        _replace_with_win_retry(tmp_path, target)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


@dataclass
class _WriteBatch:
    """单批待刷盘操作集合：cid -> (shard_idx, serialized_json | None[墓碑], byte_size)。"""

    ops: dict[str, tuple[int, str | None, int]] = field(default_factory=dict)
    total_bytes: int = 0


def _coerce_record_dict(record: Any) -> dict[str, Any]:
    if hasattr(record, "to_dict") and callable(record.to_dict):
        result = record.to_dict()
        if isinstance(result, dict):
            return result
    if isinstance(record, dict):
        return record
    raise TypeError(f"Expected dict or object with to_dict(), got {type(record).__name__}")


def _parse_settings_dict(raw: dict[str, Any]) -> PluginSettings:
    defaults = PluginSettings()
    default_range = raw.get("defaultOverviewRange", defaults.defaultOverviewRange)
    default_sort = raw.get("defaultOverviewSort", defaults.defaultOverviewSort)

    return PluginSettings(
        defaultOverviewRange=default_range,  # type: ignore[arg-type]
        defaultOverviewSort=default_sort,  # type: ignore[arg-type]
    ).normalized()


class ShardedJsonStore(SessionStore):
    """线程安全的 64 分片原子 JSON 存储实现。

    锁层级约定（杜绝死锁）：
    - _flush_lock 始终先于 _state_lock 获取；持有 _state_lock 时绝不获取 _flush_lock。
    - _meta_lock 独立保护 settings.json 读写，不与分片刷盘互锁。
    """

    def __init__(
        self,
        data_dir: str | Path,
        debounce_seconds: float = CACHE_DEBOUNCE_SECONDS,
        max_pending_records: int = MAX_PENDING_RECORDS,
        max_pending_bytes: int = MAX_PENDING_BYTES,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._index_dir = self._data_dir / INDEX_CACHE_DIRNAME
        self._settings_path = self._data_dir / SETTINGS_FILENAME
        self._conv_meta_path = self._data_dir / CONVERSATION_META_FILENAME
        self._deleted_sessions_path = self._data_dir / DELETED_SESSIONS_FILENAME
        self._events_dir = self._data_dir / EVENTS_DIRNAME

        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._max_pending_records = max(1, int(max_pending_records))
        self._max_pending_bytes = max(1, int(max_pending_bytes))

        self._state_lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._meta_lock = threading.RLock()

        self._pending = _WriteBatch()
        self._active: _WriteBatch | None = None
        self._batch_epoch = 0
        self._timer: threading.Timer | None = None
        self._closed = False

        self._flush_count = 0
        self._write_errors = 0
        self._corrupt_shards_skipped = 0

    def __enter__(self) -> ShardedJsonStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def index_dir(self) -> Path:
        return self._index_dir

    def shard_path(self, shard_idx: int) -> Path:
        if not 0 <= shard_idx < SHARD_COUNT:
            raise ValueError(f"Invalid shard index: {shard_idx}")
        return self._index_dir / f"shard-{shard_idx:02d}.json"

    # ------------------------------------------------------------------
    # 内部定时器与分片读写辅助
    # ------------------------------------------------------------------

    def _cancel_timer_locked(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_timer_locked(self) -> None:
        if self._closed or self._timer is not None or self._debounce_seconds <= 0.0:
            return
        timer = threading.Timer(self._debounce_seconds, self._on_debounce_timer)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _on_debounce_timer(self) -> None:
        with self._state_lock:
            self._timer = None
            if not self._pending.ops:
                return
        self.flush()

    def _read_shard_from_disk(self, shard_idx: int) -> dict[str, dict[str, Any]]:
        path = self.shard_path(shard_idx)
        if not path.exists():
            return {}
        try:
            raw_text = path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Skipping corrupt or unreadable shard %s: %s", path.name, exc)
            with self._state_lock:
                self._corrupt_shards_skipped += 1
            return {}

        if not isinstance(parsed, dict) or parsed.get("version") != SCHEMA_VERSION:
            logger.warning("Skipping shard %s with invalid schema/version", path.name)
            with self._state_lock:
                self._corrupt_shards_skipped += 1
            return {}

        raw_records = parsed.get("records")
        if not isinstance(raw_records, dict):
            logger.warning("Skipping shard %s with non-dict records", path.name)
            with self._state_lock:
                self._corrupt_shards_skipped += 1
            return {}

        cleaned: dict[str, dict[str, Any]] = {}
        for cid, rec in raw_records.items():
            if isinstance(cid, str) and cid and isinstance(rec, dict):
                cleaned[cid] = rec
        return cleaned

    def _write_shard(self, shard_idx: int, updates: dict[str, str | None]) -> bool:
        target = self.shard_path(shard_idx)
        existed = target.exists()
        records = self._read_shard_from_disk(shard_idx)
        for cid, raw_json in updates.items():
            if raw_json is None:
                records.pop(cid, None)
            else:
                records[cid] = json.loads(raw_json)

        if not existed and not records:
            return True

        payload = {
            "version": SCHEMA_VERSION,
            "savedAt": int(time.time() * 1000),
            "records": records,
        }
        try:
            atomic_write_json(target, payload)
            return True
        except OSError as exc:
            logger.warning("Failed to write shard %s atomically: %s", target.name, exc)
            with self._state_lock:
                self._write_errors += 1
            return False

    # ------------------------------------------------------------------
    # 会话 64 分片 CRUD + Overlay + 防抖背压刷盘
    # ------------------------------------------------------------------

    def get_session(self, cid: str) -> dict[str, Any] | None:
        if not isinstance(cid, str) or not cid:
            return None
        shard_idx = shard_index_for(cid)

        while True:
            with self._state_lock:
                if cid in self._pending.ops:
                    _, raw_json, _ = self._pending.ops[cid]
                    return None if raw_json is None else json.loads(raw_json)
                if self._active is not None and cid in self._active.ops:
                    _, raw_json, _ = self._active.ops[cid]
                    return None if raw_json is None else json.loads(raw_json)
                epoch = self._batch_epoch

            shard_records = self._read_shard_from_disk(shard_idx)

            with self._state_lock:
                if cid in self._pending.ops:
                    _, raw_json, _ = self._pending.ops[cid]
                    return None if raw_json is None else json.loads(raw_json)
                if self._active is not None and cid in self._active.ops:
                    _, raw_json, _ = self._active.ops[cid]
                    return None if raw_json is None else json.loads(raw_json)
                if epoch != self._batch_epoch:
                    continue
                rec = shard_records.get(cid)
                return copy.deepcopy(rec) if isinstance(rec, dict) else None

    def put_session(
        self,
        cid: str,
        record: dict[str, Any],
        immediate: bool = False,
    ) -> None:
        if not isinstance(cid, str) or not cid:
            raise ValueError("conversationId must be a non-empty string")
        record_dict = _coerce_record_dict(record)
        raw_json = json.dumps(record_dict, ensure_ascii=False, separators=(",", ":"))
        nbytes = len(raw_json.encode("utf-8"))
        shard_idx = shard_index_for(cid)

        need_flush = False
        with self._state_lock:
            if self._closed:
                raise RuntimeError("ShardedJsonStore is closed")
            prev = self._pending.ops.get(cid)
            if prev is not None:
                self._pending.total_bytes -= prev[2]
            self._pending.ops[cid] = (shard_idx, raw_json, nbytes)
            self._pending.total_bytes += nbytes

            over_limit = (
                len(self._pending.ops) >= self._max_pending_records
                or self._pending.total_bytes >= self._max_pending_bytes
            )
            need_flush = immediate or over_limit or self._debounce_seconds <= 0.0
            if need_flush:
                self._cancel_timer_locked()
            else:
                self._schedule_timer_locked()

        if need_flush:
            self.flush()

    def delete_session(self, cid: str) -> None:
        if not isinstance(cid, str) or not cid:
            return
        shard_idx = shard_index_for(cid)

        need_flush = False
        with self._state_lock:
            if self._closed:
                raise RuntimeError("ShardedJsonStore is closed")
            prev = self._pending.ops.get(cid)
            if prev is not None:
                self._pending.total_bytes -= prev[2]
            self._pending.ops[cid] = (shard_idx, None, 0)

            over_limit = len(self._pending.ops) >= self._max_pending_records
            need_flush = over_limit or self._debounce_seconds <= 0.0
            if need_flush:
                self._cancel_timer_locked()
            else:
                self._schedule_timer_locked()

        if need_flush:
            self.flush()

    def list_all_sessions(self) -> dict[str, dict[str, Any]]:
        while True:
            with self._state_lock:
                epoch = self._batch_epoch
                active_ops = dict(self._active.ops) if self._active is not None else None

            merged: dict[str, dict[str, Any]] = {}
            for shard_idx in range(SHARD_COUNT):
                shard_records = self._read_shard_from_disk(shard_idx)
                if shard_records:
                    merged.update(shard_records)

            with self._state_lock:
                if epoch != self._batch_epoch:
                    continue
                pending_ops = dict(self._pending.ops)

            if active_ops:
                for cid, (_, raw_json, _) in active_ops.items():
                    if raw_json is None:
                        merged.pop(cid, None)
                    else:
                        merged[cid] = json.loads(raw_json)

            for cid, (_, raw_json, _) in pending_ops.items():
                if raw_json is None:
                    merged.pop(cid, None)
                else:
                    merged[cid] = json.loads(raw_json)

            return merged

    def flush(self) -> None:
        with self._flush_lock:
            while True:
                with self._state_lock:
                    self._cancel_timer_locked()
                    if not self._pending.ops:
                        return
                    batch = self._pending
                    self._pending = _WriteBatch()
                    self._active = batch
                    self._batch_epoch += 1

                by_shard: dict[int, dict[str, str | None]] = {}
                for cid, (shard_idx, raw_json, _nbytes) in batch.ops.items():
                    by_shard.setdefault(shard_idx, {})[cid] = raw_json

                failed_ops: dict[str, tuple[int, str | None, int]] = {}
                for shard_idx in sorted(by_shard):
                    updates = by_shard[shard_idx]
                    if not self._write_shard(shard_idx, updates):
                        for cid in updates:
                            failed_ops[cid] = batch.ops[cid]

                with self._state_lock:
                    self._active = None
                    self._batch_epoch += 1
                    if failed_ops:
                        for cid, entry in failed_ops.items():
                            if cid not in self._pending.ops:
                                self._pending.ops[cid] = entry
                                self._pending.total_bytes += entry[2]
                        return
                    self._flush_count += 1
                    if not self._pending.ops:
                        return

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            self._cancel_timer_locked()
        self.flush()

    def clear_index(self) -> int:
        with self._flush_lock:
            with self._state_lock:
                self._cancel_timer_locked()
                self._pending = _WriteBatch()
                self._active = None
                self._batch_epoch += 1

            cleared = 0
            if self._index_dir.exists():
                for entry in list(self._index_dir.iterdir()):
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if name.startswith("shard-") and name.endswith(".json"):
                        try:
                            entry.unlink()
                            cleared += 1
                        except OSError:
                            pass
                    elif ".tmp." in name:
                        try:
                            entry.unlink()
                        except OSError:
                            pass
            return cleared

    # ------------------------------------------------------------------
    # 用户设置（settings.json）原子读写
    # ------------------------------------------------------------------

    def load_settings(self) -> PluginSettings:
        with self._meta_lock:
            if not self._settings_path.exists():
                return PluginSettings().normalized()
            try:
                raw = json.loads(self._settings_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return PluginSettings().normalized()
                return _parse_settings_dict(raw)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Failed to load settings.json, using defaults: %s", exc)
                return PluginSettings().normalized()

    def save_settings(self, settings: PluginSettings) -> PluginSettings:
        if isinstance(settings, dict):
            norm = _parse_settings_dict(settings)
        else:
            norm = settings.normalized()
        with self._meta_lock:
            atomic_write_json(self._settings_path, norm.to_dict())
        return norm

    # ------------------------------------------------------------------
    # 跨进程共享会话命名与元数据目录（conversation-meta.v1.json）
    # ------------------------------------------------------------------

    def conversation_meta_signature(self) -> tuple[int, int]:
        """返回 conversation-meta.v1.json 的 (mtime_ns, size) 指纹，缺失返回 (0, 0)。"""
        try:
            st = self._conv_meta_path.stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (0, 0)

    def load_conversation_meta(self) -> dict[str, dict[str, Any]]:
        """读取跨进程共享的权威会话命名与元数据映射（缺失或损坏时静默返回空字典）。"""
        with self._meta_lock:
            if not self._conv_meta_path.exists():
                return {}
            try:
                raw = json.loads(self._conv_meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Failed to load conversation-meta.v1.json: %s", exc)
                return {}
            if not isinstance(raw, dict):
                return {}
            items = raw.get("items")
            if not isinstance(items, dict):
                return {}
            cleaned: dict[str, dict[str, Any]] = {}
            for cid, entry in items.items():
                if isinstance(cid, str) and cid and isinstance(entry, dict):
                    cleaned[cid] = dict(entry)
            return cleaned

    def save_conversation_meta(self, items: dict[str, dict[str, Any]]) -> bool:
        """原子合并并持久化权威会话元数据；无实质变更时跳过写盘。"""
        if not isinstance(items, dict) or not items:
            return False
        with self._meta_lock:
            existing = self.load_conversation_meta()
            merged = dict(existing)
            changed = False
            for cid, entry in items.items():
                if not isinstance(cid, str) or not cid or not isinstance(entry, dict):
                    continue
                if merged.get(cid) != entry:
                    merged[cid] = dict(entry)
                    changed = True
            if not changed and self._conv_meta_path.exists():
                return False
            payload = {
                "version": 1,
                "savedAt": int(time.time() * 1000),
                "items": merged,
            }
            try:
                atomic_write_json(self._conv_meta_path, payload)
                return True
            except OSError as exc:
                logger.warning("Failed to save conversation-meta.v1.json: %s", exc)
                return False

    # ------------------------------------------------------------------
    # 已删除会话历史用量归档（deleted-sessions.v1.json，清空索引缓存时保留）
    # ------------------------------------------------------------------

    def load_deleted_sessions(self) -> dict[str, dict[str, Any]]:
        """读取已删除会话的精简用量归档（缺失或损坏时静默返回空字典）。"""
        with self._meta_lock:
            if not self._deleted_sessions_path.exists():
                return {}
            try:
                raw = json.loads(self._deleted_sessions_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Failed to load deleted-sessions.v1.json: %s", exc)
                return {}
            if not isinstance(raw, dict):
                return {}
            items = raw.get("items")
            if not isinstance(items, dict):
                return {}
            cleaned: dict[str, dict[str, Any]] = {}
            for cid, entry in items.items():
                if (
                    isinstance(cid, str)
                    and cid
                    and isinstance(entry, dict)
                    and isinstance(entry.get("head"), dict)
                ):
                    cleaned[cid] = copy.deepcopy(entry)
            return cleaned

    def save_deleted_sessions(self, items: dict[str, dict[str, Any]]) -> bool:
        """原子持久化已删除会话精简用量归档；返回是否写入成功。"""
        if not isinstance(items, dict):
            return False
        cleaned: dict[str, dict[str, Any]] = {}
        for cid, entry in items.items():
            if (
                isinstance(cid, str)
                and cid
                and isinstance(entry, dict)
                and isinstance(entry.get("head"), dict)
            ):
                cleaned[cid] = copy.deepcopy(entry)

        with self._meta_lock:
            existing = self.load_deleted_sessions()
            if existing == cleaned and (self._deleted_sessions_path.exists() or not cleaned):
                return True
            payload = {
                "version": 1,
                "savedAt": int(time.time() * 1000),
                "items": cleaned,
            }
            try:
                atomic_write_json(self._deleted_sessions_path, payload)
                return True
            except OSError as exc:
                logger.warning("Failed to save deleted-sessions.v1.json: %s", exc)
                return False

    # ------------------------------------------------------------------
    # Hook 事件增量尾读与活跃度探测
    # ------------------------------------------------------------------

    def events_dir(self) -> Path:
        return self._events_dir

    def read_hook_events(
        self,
        cid: str,
        byte_offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        offset = max(0, int(byte_offset))
        safe_cid = sanitize_conversation_id(cid)
        if not safe_cid:
            return [], offset

        resolved_dir = self._events_dir.resolve()
        target = (resolved_dir / f"{safe_cid}.jsonl").resolve()
        if target.parent != resolved_dir:
            return [], offset

        if not target.exists():
            return [], 0

        try:
            file_size = target.stat().st_size
            if offset > file_size:
                # 文件被截断或重建，自动从头重读
                offset = 0
            if offset == file_size:
                return [], offset

            with open(target, "rb") as fp:
                fp.seek(offset)
                chunk = fp.read()
        except OSError as exc:
            logger.warning("Failed to read hook events for %s: %s", safe_cid, exc)
            return [], offset

        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            # 尚无完整换行结尾行，保留旧偏移以防半行撕裂
            return [], offset

        complete_bytes = chunk[: last_nl + 1]
        new_offset = offset + last_nl + 1
        events: list[dict[str, Any]] = []

        for raw_line in complete_bytes.split(b"\n"):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(obj, dict):
                events.append(obj)

        return events, new_offset

    def latest_hook_activity(self) -> list[tuple[str, float]]:
        if not self._events_dir.exists():
            return []
        entries: list[tuple[str, float]] = []
        try:
            for item in self._events_dir.iterdir():
                if not item.is_file() or item.suffix != ".jsonl":
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                entries.append((item.stem, float(st.st_mtime)))
        except OSError:
            return []

        entries.sort(key=lambda pair: pair[1], reverse=True)
        return entries

    def clear_hook_events(self) -> int:
        if not self._events_dir.exists():
            return 0
        cleared = 0
        try:
            for item in list(self._events_dir.iterdir()):
                if not item.is_file() or item.suffix != ".jsonl":
                    continue
                try:
                    item.unlink()
                    cleared += 1
                except OSError:
                    pass
        except OSError:
            pass
        return cleared

    # ------------------------------------------------------------------
    # 存储层统计信息
    # ------------------------------------------------------------------

    def get_stats(self) -> dict[str, Any]:
        indexed_sessions = len(self.list_all_sessions())
        archived_deleted_sessions = len(self.load_deleted_sessions())
        shard_files = 0
        cache_bytes = 0

        if self._index_dir.exists():
            try:
                for entry in self._index_dir.iterdir():
                    if (
                        entry.is_file()
                        and entry.name.startswith("shard-")
                        and entry.name.endswith(".json")
                    ):
                        shard_files += 1
                        try:
                            cache_bytes += entry.stat().st_size
                        except OSError:
                            pass
            except OSError:
                pass

        event_files = 0
        if self._events_dir.exists():
            try:
                for entry in self._events_dir.iterdir():
                    if entry.is_file() and entry.suffix == ".jsonl":
                        event_files += 1
            except OSError:
                pass

        with self._state_lock:
            pending_records = len(self._pending.ops)
            pending_bytes = self._pending.total_bytes
            flush_count = self._flush_count
            write_errors = self._write_errors
            corrupt_skipped = self._corrupt_shards_skipped

        return {
            "dataDir": str(self._data_dir),
            "shardCount": shard_files,
            "totalShards": SHARD_COUNT,
            "indexedSessions": indexed_sessions,
            "archivedDeletedSessions": archived_deleted_sessions,
            "cacheBytes": cache_bytes,
            "pendingRecords": pending_records,
            "pendingBytes": pending_bytes,
            "flushCount": flush_count,
            "writeErrors": write_errors,
            "corruptShardsSkipped": corrupt_skipped,
            "eventFiles": event_files,
        }
