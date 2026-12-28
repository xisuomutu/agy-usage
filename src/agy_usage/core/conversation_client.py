"""Antigravity ConversationService 严格只读 HTTP 客户端（纯 Python 3.12 标准库）。

合规红线：
- 仅调用官方文档化只读端点：
  1. POST /product.v1.ConversationService/ListConversations
  2. POST /product.v1.ConversationService/GetConversation
- 使用 x-antigravity-csrf-token 请求头，兼容 GetConversation 扁平响应与外层 conversation 包装响应；
- 严禁扫描端口、严禁探测未文档化接口、严禁读取 ~/.gemini/config/config.json；
- 无环境变量或 RPC 不可达时静默降级返回 None / []。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

_LIST_PATH = "/product.v1.ConversationService/ListConversations"
_GET_PATH = "/product.v1.ConversationService/GetConversation"
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass(frozen=True)
class ConversationMeta:
    """ConversationService 返回的规范化会话元数据。"""

    id: str
    title: str = ""
    summary: str = ""
    project_id: str | None = None
    parent_conversation_id: str | None = None
    root_conversation_id: str | None = None
    run_state: str = "RUN_STATE_IDLE"
    create_time: str = ""
    update_time: str = ""
    archived: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "projectId": self.project_id,
            "parentConversationId": self.parent_conversation_id,
            "rootConversationId": self.root_conversation_id,
            "runState": self.run_state,
            "createTime": self.create_time,
            "updateTime": self.update_time,
            "archived": self.archived,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ConversationMeta | None:
        if not isinstance(raw, dict):
            return None
        cid = raw.get("id")
        if not isinstance(cid, str) or not cid.strip():
            return None
        title = raw.get("title") if isinstance(raw.get("title"), str) else ""
        summary = raw.get("summary") if isinstance(raw.get("summary"), str) else ""
        return cls(
            id=cid.strip(),
            title=title.strip() or summary.strip(),
            summary=summary.strip(),
            project_id=raw.get("projectId") if isinstance(raw.get("projectId"), str) and raw.get("projectId") else None,
            parent_conversation_id=(
                raw.get("parentConversationId")
                if isinstance(raw.get("parentConversationId"), str) and raw.get("parentConversationId")
                else None
            ),
            root_conversation_id=(
                raw.get("rootConversationId")
                if isinstance(raw.get("rootConversationId"), str) and raw.get("rootConversationId")
                else None
            ),
            run_state=(
                raw.get("runState")
                if isinstance(raw.get("runState"), str) and raw.get("runState")
                else "RUN_STATE_IDLE"
            ),
            create_time=raw.get("createTime") if isinstance(raw.get("createTime"), str) else "",
            update_time=raw.get("updateTime") if isinstance(raw.get("updateTime"), str) else "",
            archived=bool(raw.get("archived", False)),
        )


def parse_conversation_meta(raw: Any) -> ConversationMeta | None:
    """解析 Conversation 对象（兼容扁平响应与 {"conversation": {...}} 包装响应）。"""
    if not isinstance(raw, dict):
        return None
    obj = raw.get("conversation") if isinstance(raw.get("conversation"), dict) else raw
    cid = obj.get("id")
    if not isinstance(cid, str) or not cid.strip():
        return None

    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    annotations = obj.get("annotations") if isinstance(obj.get("annotations"), dict) else {}
    state = obj.get("state") if isinstance(obj.get("state"), dict) else {}

    title = annotations.get("title") if isinstance(annotations.get("title"), str) else ""
    summary = state.get("summary") if isinstance(state.get("summary"), str) else ""
    effective_title = title.strip() or summary.strip()

    project_id = metadata.get("projectId") if isinstance(metadata.get("projectId"), str) else None
    parent_id = (
        metadata.get("parentConversationId")
        if isinstance(metadata.get("parentConversationId"), str)
        else None
    )
    root_id = (
        metadata.get("rootConversationId")
        if isinstance(metadata.get("rootConversationId"), str)
        else None
    )
    run_state = (
        state.get("runState")
        if isinstance(state.get("runState"), str) and state.get("runState")
        else "RUN_STATE_IDLE"
    )
    create_time = metadata.get("createTime") if isinstance(metadata.get("createTime"), str) else ""
    update_time = state.get("updateTime") if isinstance(state.get("updateTime"), str) else ""
    archived = bool(annotations.get("archived", False))

    return ConversationMeta(
        id=cid.strip(),
        title=effective_title,
        summary=summary.strip(),
        project_id=project_id or None,
        parent_conversation_id=parent_id or None,
        root_conversation_id=root_id or None,
        run_state=run_state,
        create_time=create_time,
        update_time=update_time,
        archived=archived,
    )


class ConversationClient:
    """官方 ConversationService 只读客户端（支持测试注入 transport）。"""

    def __init__(
        self,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        timeout: float = 2.0,
        transport: Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any] | None] | None = None,
        prefer_ipv4_localhost: bool | None = None,
    ) -> None:
        addr = (ls_address or "").strip().rstrip("/")
        if addr and not addr.startswith(("http://", "https://")):
            addr = f"http://{addr}"
        self._base_url = addr
        self._csrf_token = (csrf_token or "").strip()
        self._timeout = max(0.2, float(timeout))
        self._transport = transport
        self._prefer_ipv4 = sys.platform == "win32" if prefer_ipv4_localhost is None else bool(prefer_ipv4_localhost)
        self._lock = threading.Lock()
        self._candidate_urls = self._build_candidate_urls(addr, self._prefer_ipv4)
        self._preferred_base_url: str | None = None
        self._side_question_ids: set[str] = set()

    @staticmethod
    def _build_candidate_urls(base_url: str, prefer_ipv4: bool) -> list[str]:
        """仅针对环境变量给定的 localhost:<port> 构造 127.0.0.1 同端口优先候选（严禁端口扫描）。"""
        if not base_url:
            return []
        if not prefer_ipv4:
            return [base_url]
        try:
            parsed = urllib.parse.urlsplit(base_url)
            if (parsed.hostname or "").lower() != "localhost":
                return [base_url]
            netloc = f"127.0.0.1:{parsed.port}" if parsed.port is not None else "127.0.0.1"
            ipv4_url = urllib.parse.urlunsplit(
                (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
            ).rstrip("/")
            if ipv4_url and ipv4_url != base_url:
                return [ipv4_url, base_url]
        except ValueError:
            pass
        return [base_url]

    @classmethod
    def from_env(cls, timeout: float = 2.0) -> ConversationClient:
        """从宿主环境变量构造客户端（缺失时处于静默降级态）。"""
        return cls(
            ls_address=os.environ.get("ANTIGRAVITY_LS_ADDRESS"),
            csrf_token=os.environ.get("ANTIGRAVITY_CSRF_TOKEN"),
            timeout=timeout,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self._base_url and self._csrf_token)

    def _ordered_base_urls(self) -> list[str]:
        with self._lock:
            pref = self._preferred_base_url
            candidates = list(self._candidate_urls)
        if pref and pref in candidates:
            return [pref] + [u for u in candidates if u != pref]
        return candidates

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.is_configured:
            return None
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self._csrf_token,
        }
        body: bytes | None = None

        for base_url in self._ordered_base_urls():
            url = f"{base_url}{path}"
            try:
                if self._transport is not None:
                    res = self._transport(url, payload, headers, self._timeout)
                    if isinstance(res, dict):
                        with self._lock:
                            self._preferred_base_url = base_url
                        if (
                            path == _GET_PATH
                            and "CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION" in str(res.get("message") or "")
                        ):
                            cid_val = str(payload.get("conversationId") or "").strip()
                            if cid_val:
                                with self._lock:
                                    self._side_question_ids.add(cid_val)
                            return None
                        return res
                    return None

                if body is None:
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with _DIRECT_OPENER.open(req, timeout=self._timeout) as resp:
                    status = getattr(resp, "status", 200)
                    with self._lock:
                        self._preferred_base_url = base_url
                    if status != 200:
                        return None
                    raw = resp.read()
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                return parsed if isinstance(parsed, dict) else None
            except urllib.error.HTTPError as exc:
                # 服务端已可达并返回 HTTP 错误状态，记住地址且无需回退重试
                err_text = ""
                try:
                    raw_err = exc.read(4096)
                    if isinstance(raw_err, (bytes, bytearray)):
                        err_text = raw_err.decode("utf-8", errors="replace")
                except Exception:
                    err_text = ""
                with self._lock:
                    self._preferred_base_url = base_url
                    if (
                        path == _GET_PATH
                        and "CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION" in err_text
                    ):
                        cid_val = str(payload.get("conversationId") or "").strip()
                        if cid_val:
                            self._side_question_ids.add(cid_val)
                return None
            except (urllib.error.URLError, TimeoutError, OSError):
                # 连接超时或不可达时尝试下一候选地址（如 127.0.0.1 失败则回退原 localhost）
                continue
            except (ValueError, Exception):
                return None
        return None

    def is_side_question(self, conversation_id: str) -> bool:
        """查询该 trajectory ID 是否已由 GetConversation 确认为分支问题（SIDE_QUESTION）。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            return cid in self._side_question_ids

    def probe_side_question(self, conversation_id: str) -> tuple[ConversationMeta | None, bool]:
        """探测单条轨迹元数据；返回 (ConversationMeta | None, is_side_question)。"""
        cid = (conversation_id or "").strip()
        if not cid or not self.is_configured:
            return (None, False)
        with self._lock:
            if cid in self._side_question_ids:
                return (None, True)
        meta = self.get_conversation(cid)
        return (meta, self.is_side_question(cid))

    def get_conversation(self, conversation_id: str) -> ConversationMeta | None:
        """只读调用 GetConversation，失败或未配置静默返回 None。"""
        cid = (conversation_id or "").strip()
        if not cid or not self.is_configured:
            return None
        data = self._post_json(_GET_PATH, {"conversationId": cid})
        if data is None:
            return None
        return parse_conversation_meta(data)

    def list_conversations(
        self,
        *,
        page_size: int = 50,
        parent_conversation_id: str | None = None,
        include_archived: bool = False,
        max_pages: int = 5,
    ) -> list[ConversationMeta]:
        """只读调用 ListConversations（支持按 parentConversationId 查询子会话），失败静默返回 []。"""
        if not self.is_configured:
            return []
        results: list[ConversationMeta] = []
        seen_ids: set[str] = set()
        page_token: str | None = None
        clamped_size = max(1, min(100, int(page_size)))
        pages = max(1, min(20, int(max_pages)))

        for _ in range(pages):
            payload: dict[str, Any] = {
                "pageSize": clamped_size,
                "includeArchived": bool(include_archived),
            }
            if parent_conversation_id:
                payload["parentConversationId"] = parent_conversation_id
            if page_token:
                payload["pageToken"] = page_token

            data = self._post_json(_LIST_PATH, payload)
            if data is None:
                break
            items = data.get("conversations")
            if not isinstance(items, list):
                break
            for item in items:
                meta = parse_conversation_meta(item)
                if meta is not None and meta.id not in seen_ids:
                    seen_ids.add(meta.id)
                    results.append(meta)

            next_token = data.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token or next_token == page_token:
                break
            page_token = next_token

        return results
