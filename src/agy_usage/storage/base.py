"""存储层基础哈希、路径安全工具与抽象接口协议（纯标准库，零外部依赖）。"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agy_usage.contracts import PluginSettings, SHARD_COUNT

FNV1A_32_OFFSET = 0x811C9DC5
FNV1A_32_PRIME = 0x01000193
UINT32_MASK = 0xFFFFFFFF
FNV1A_PART_SEP = 0x1D

_BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_INVALID_CID_RE = re.compile(r"[^A-Za-z0-9._-]")
_MULTI_DOT_RE = re.compile(r"\.{2,}")
_EDGE_DOT_RE = re.compile(r"^\.+|\.+$")
_RESERVED_WIN_RE = re.compile(
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)",
    re.IGNORECASE,
)
_MAX_CID_LEN = 128


def fnv1a_32(parts: Sequence[str]) -> int:
    """计算 32 位无符号 FNV-1a 哈希（与 core/ledger.py 逐位一致）。

    算法规范：
    - 初值：0x811c9dc5
    - 质数乘子：0x01000193
    - 无符号 32 位截断掩码：0xFFFFFFFF
    - 每个段结束后追加分组分隔符 0x1d
    """
    h = FNV1A_32_OFFSET
    for part in parts:
        for ch in part:
            h ^= ord(ch)
            h = (h * FNV1A_32_PRIME) & UINT32_MASK
        h ^= FNV1A_PART_SEP
        h = (h * FNV1A_32_PRIME) & UINT32_MASK
    return h


def _to_base36(value: int) -> str:
    n = int(value) & UINT32_MASK
    if n == 0:
        return "0"
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n, 36)
        chars.append(_BASE36_DIGITS[rem])
    chars.reverse()
    return "".join(chars)


def stable_revision(parts: Sequence[str]) -> str:
    """基于 FNV-1a 32-bit 哈希生成稳定版本戳（格式：r1-<base36>）。"""
    return f"r1-{_to_base36(fnv1a_32(parts))}"


def shard_index_for(cid: str) -> int:
    """将 conversationId 均匀散列至 [0, 63] 分片槽位。"""
    return fnv1a_32((cid,)) & (SHARD_COUNT - 1)


def sanitize_conversation_id(cid: str) -> str:
    """将 conversationId 过滤为安全文件名片段，防止路径穿越与 Windows 保留名冲突。

    与 hooks/probe.cjs 中的 sanitizeConversationId 保持 1:1 严格一致。
    """
    if not isinstance(cid, str):
        return ""
    safe = cid.strip()
    if not safe:
        return ""
    safe = _INVALID_CID_RE.sub("_", safe)
    safe = _MULTI_DOT_RE.sub("_", safe)
    safe = _EDGE_DOT_RE.sub("_", safe)
    if _RESERVED_WIN_RE.match(safe):
        safe = f"_{safe}"
    if len(safe) > _MAX_CID_LEN:
        safe = safe[:_MAX_CID_LEN]
    return safe


class SessionStore(ABC):
    """会话索引、用户设置与 Hook 原始事件存储抽象接口。"""

    @abstractmethod
    def get_session(self, cid: str) -> dict[str, Any] | None:
        """读取单个会话的物化记录（含内存未落盘 Overlay 视图）。"""

    @abstractmethod
    def put_session(
        self,
        cid: str,
        record: dict[str, Any],
        immediate: bool = False,
    ) -> None:
        """写入或更新单个会话记录，默认走防抖合批，immediate=True 或触发背压时即时落盘。"""

    @abstractmethod
    def delete_session(self, cid: str) -> None:
        """删除单个会话记录（Overlay 立即不可见，随批或刷盘同步移除）。"""

    @abstractmethod
    def list_all_sessions(self) -> dict[str, dict[str, Any]]:
        """返回全部已索引会话记录（合并磁盘分片、正在刷盘批、待写批与删除墓碑）。"""

    @abstractmethod
    def flush(self) -> None:
        """将当前所有待写与待删变更立即原子刷盘。"""

    @abstractmethod
    def close(self) -> None:
        """取消后台防抖定时器并将未落盘变更安全刷盘后关闭存储。"""

    @abstractmethod
    def clear_index(self) -> int:
        """清空全部分片索引文件与待写队列，返回清理的磁盘分片文件数量。"""

    @abstractmethod
    def load_settings(self) -> PluginSettings:
        """读取并归一化用户设置（settings.json），缺失或损坏时返回默认配置。"""

    @abstractmethod
    def save_settings(self, settings: PluginSettings) -> PluginSettings:
        """原子持久化用户设置（settings.json），返回归一化后的设置对象。"""

    @abstractmethod
    def events_dir(self) -> Path:
        """返回 Hook 原始事件 JSONL 目录路径（${PLUGIN_DATA}/events）。"""

    @abstractmethod
    def read_hook_events(
        self,
        cid: str,
        byte_offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """从 byte_offset 起增量尾读单会话 Hook 事件，仅消费以换行符完整结束的行。"""

    @abstractmethod
    def latest_hook_activity(self) -> list[tuple[str, float]]:
        """列出存在 Hook 日志的会话及其最近修改时间戳（秒），按最新活跃时间降序排列。"""

    @abstractmethod
    def clear_hook_events(self) -> int:
        """清理所有 Hook 原始事件日志文件，返回删除的文件数量。"""

    @abstractmethod
    def get_stats(self) -> dict[str, Any]:
        """返回存储层统计信息（含 dataDir、shardCount、indexedSessions、cacheBytes）。"""
