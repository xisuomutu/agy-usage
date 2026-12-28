"""增量轨迹解析器与 Hook 事件对齐（纯 Python 3.12 标准库）。

处理阶段 1 探针实证的全部真实 Antigravity transcript.jsonl 陷阱：
1. 按 parsedByteOffset 增量尾读；检测文件截断/同长替换则自动从 0 重解析；半行不撕裂；每行 try/except Total Fold 不崩溃。
2. PLANNER_RESPONSE.tool_calls[].args 100% 为 JSON 编码字符串，逐值防御性 json.loads 解码。
3. 紧随的 GENERIC 结果无 tool_call_id/tool_name，按序与前序 tool_calls 一一配对。
4. CHECKPOINT 步发射 suspected_compaction（name="checkpoint"）；带 token 时计入总计费账本（归 unattributed），不增 totalSteps、不覆写 currentContextTokens；兜底按 contextTokens（非裸 input_tokens）上步 >= 30,000 且骤降 > 30% 标 suspected_compaction。
5. run_command 同步失败看 exit_code != 0 或 status == "ERROR"；异步转后台提取 task-<step>，后续 SYSTEM_MESSAGE 匹配 finished with result 回填 status/exitCode/durationMs（跨重启增量亦可回填）。
6. read_file/view_file 匹配 SKILL.md 记 skill_load 与按日技能排行。
7. Hook 事件对齐：同 invocationNum 下首个 PreToolUse 或 PostInvocation 减 PreInvocation 毫秒差计入 modelLatencyTotalMs/Count（latencySource="hook_exact"）；对齐 workspacePaths、run_command 精确起止/error 及 Stop 的 terminationReason。
8. 严格有界：ActivityDay <= 400 天、skills <= 100/日、tools <= 64/日、cmds <= 64/日、ContextEvent <= 400 条。
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ..contracts import (
    FOLD_WORKER_CHUNK_LINES,
    LEDGER_DAYS_MAX,
    MAX_CMDS_PER_DAY,
    MAX_CONTEXT_EVENTS,
    MAX_PREVIEW_CHARS,
    MAX_SKILLS_PER_DAY,
    MAX_TOOLS_PER_DAY,
    SCHEMA_VERSION,
    ActivityDay,
    CommandExecution,
    ContextEvent,
    FleetEdge,
    FleetMessage,
    SessionHead,
    StoredSessionRecord,
    calc_billed_tokens,
    calc_cache_hit_rate,
    calc_context_tokens,
    empty_token_parts,
    resolve_context_window,
)
from .commands import extract_program, truncate_command
from .ledger import (
    PROMPT_BUCKETS,
    add_token_parts,
    compute_step_ledger,
    estimate_json_tokens,
    estimate_text_tokens,
    normalize_token_parts,
    record_tally,
    stable_revision,
    trim_activity_days,
)

# ---------------------------------------------------------------------------
# 正则常量
# ---------------------------------------------------------------------------

_RE_NANO_FRAC = re.compile(r"(\.\d{6})\d+")
_RE_SKILL_MD = re.compile(r"(?:^|[/\\])([^/\\]+)[/\\]SKILL\.md$", re.IGNORECASE)
_RE_GENERIC_CREATED = re.compile(r"^Created At:\s*(\S+)", re.MULTILINE)
_RE_GENERIC_COMPLETED = re.compile(r"^Completed At:\s*(\S+)", re.MULTILINE)
_RE_BG_TASK_ID = re.compile(r"background task with task id:\s*([^\s\r\n]+)", re.IGNORECASE)
_RE_TASK_TOKEN = re.compile(r"(task-\d+)", re.IGNORECASE)
_RE_TASK_FINISHED = re.compile(
    r'Task id\s+["\'](?:[^"\'/]+/)?(task-\d+)["\']\s+finished with result:',
    re.IGNORECASE,
)
_RE_TASK_SENDER = re.compile(r"sender=(?:[^/\s]+/)?(task-\d+)\b", re.IGNORECASE)
_RE_DURATION_LINE = re.compile(r"Duration:\s*([^\r\n]+)", re.IGNORECASE)
_RE_EXIT_CODE = re.compile(r"(?:Command exited with code|exit code[:\s]+)\s*(-?\d+)", re.IGNORECASE)
_RE_KILLED_TEXT = re.compile(r"\b(?:killed by signal|terminated by signal|command was killed|killed)\b", re.IGNORECASE)
_RE_STILL_RUNNING = re.compile(r"Background command is still running", re.IGNORECASE)
_RE_MSG_SENDER = re.compile(r"\bsender=([0-9a-fA-F]{8}-[0-9a-fA-F-]{27})\b")
_RE_MSG_CONTENT = re.compile(r"\bcontent=(.*)$", re.DOTALL)
_RE_CONV_ID_JSON = re.compile(r'"(?:conversationId|conversation_id)"\s*:\s*"([^"]+)"')
_RE_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)\b", re.IGNORECASE)

_MAX_REASONABLE_LATENCY_MS = 600_000  # 10 分钟防时钟跳变保护


# ---------------------------------------------------------------------------
# 时间与字符串工具
# ---------------------------------------------------------------------------


def parse_iso_datetime(ts: str | None) -> datetime | None:
    """宽容解析 RFC3339 / ISO-8601 时间戳（支持 9 位纳秒与 Z 后缀）。"""
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _RE_NANO_FRAC.sub(r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def ms_to_iso(ts_ms: int | float) -> str:
    """将毫秒时间戳转为 UTC ISO-8601 字符串。"""
    try:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc)
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return ""


def iso_diff_ms(start_iso: str | None, end_iso: str | None) -> int | None:
    """计算两个 ISO 时间戳之差（毫秒），无效或负值返回 None。"""
    dt_a = parse_iso_datetime(start_iso)
    dt_b = parse_iso_datetime(end_iso)
    if dt_a is None or dt_b is None:
        return None
    diff = int(round((dt_b - dt_a).total_seconds() * 1000.0))
    return diff if diff >= 0 else None


def to_local_day_key(ts: str | None) -> str:
    """将时间戳转为本地时区 YYYY-MM-DD 键。"""
    dt = parse_iso_datetime(ts)
    if dt is None:
        return datetime.now().astimezone().strftime("%Y-%m-%d")
    return dt.astimezone().strftime("%Y-%m-%d")


def truncate_preview(text: Any, max_chars: int = MAX_PREVIEW_CHARS) -> str:
    """截断预览文本至 max_chars（默认 400）。"""
    if not isinstance(text, str):
        return ""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars]


def derive_project_name(workspace_path: str | None) -> str:
    """从工作区路径提取末级目录名（兼容 Windows 反斜杠与 POSIX 斜杠）。"""
    if not isinstance(workspace_path, str) or not workspace_path.strip():
        return "未分组工作区"
    cleaned = workspace_path.strip().replace("\\", "/").rstrip("/")
    if not cleaned:
        return "未分组工作区"
    parts = [p for p in cleaned.split("/") if p]
    if not parts:
        return "未分组工作区"
    return parts[-1]


_RE_WIN_DRIVE_URI = re.compile(r"^/([A-Za-z]:/.*)$")
_RE_WIN_DRIVE_PATH = re.compile(r"^([A-Za-z]):(/.*)?$")
_PROJECT_ROOT_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "plugin.json",
)
_IGNORED_PATH_MARKERS = (
    "/.gemini/",
    "/appdata/",
    "/program files/",
    "/program files (x86)/",
    "/windows/",
    "/node_modules/",
    "/.cache/",
    "/uv-cache/",
    "/temp/",
    "/tmp/",
)


def file_uri_to_path(raw: str | None) -> str | None:
    """将 file:/// URI 或本机路径规范化为统一 POSIX 斜杠路径（如 D:/work/demo-app）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.lower().startswith("file://"):
        try:
            parsed = urlsplit(s)
            path_part = unquote(parsed.path or "")
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                path_part = f"//{parsed.netloc}{path_part}"
            else:
                m_win = _RE_WIN_DRIVE_URI.match(path_part)
                if m_win is not None:
                    path_part = m_win.group(1)
            s = path_part
        except ValueError:
            return None
    s = s.replace("\\", "/").rstrip("/")
    m_drv = _RE_WIN_DRIVE_PATH.match(s)
    if m_drv is not None:
        rest = m_drv.group(2) or ""
        s = f"{m_drv.group(1).upper()}:{rest}"
    return s or None


def _is_system_or_ignored_path(norm_path: str) -> bool:
    """过滤非工程工作区的系统/缓存/相对路径。"""
    if not norm_path:
        return True
    is_win_abs = bool(_RE_WIN_DRIVE_PATH.match(norm_path))
    is_posix_abs = norm_path.startswith("/")
    if not (is_win_abs or is_posix_abs):
        return True
    low = f"{norm_path.lower()}/"
    for marker in _IGNORED_PATH_MARKERS:
        if marker in low:
            return True
    if low.startswith(("/usr/", "/etc/", "/var/", "/proc/", "/sys/", "/dev/")):
        return True
    return False


def _is_too_shallow_workspace(norm_path: str) -> bool:
    """防止推断结果退化为盘符根目录或用户主目录（如 D:/ 或 C:/Users/alice）。"""
    cleaned = norm_path.rstrip("/")
    if not cleaned:
        return True
    parts = [p for p in cleaned.split("/") if p]
    if not parts:
        return True
    is_win = bool(_RE_WIN_DRIVE_PATH.match(cleaned))
    if is_win:
        # 仅盘符 "D:" -> 太浅；"C:/Users" 或 "C:/Users/<user>" -> 太浅
        if len(parts) < 2:
            return True
        if parts[1].lower() in ("users", "windows", "programdata"):
            if len(parts) <= 3:
                return True
    else:
        if len(parts) < 2:
            return True
        if parts[0].lower() in ("home", "users") and len(parts) <= 2:
            return True
    try:
        home_norm = file_uri_to_path(str(Path.home()))
        if home_norm and _normalize_path_cmp(cleaned) == _normalize_path_cmp(home_norm):
            return True
    except Exception:
        pass
    return False


def _extract_workspace_from_local_subagents(transcript_path: Path) -> str | None:
    """Tier 2：从同会话 .system_generated/subagents/*.json 中读取官方记录的 workspaceUris。"""
    try:
        logs_dir = transcript_path.parent
        sys_gen = logs_dir.parent
        if logs_dir.name != "logs" or sys_gen.name != ".system_generated":
            return None
        sub_dir = sys_gen / "subagents"
        if not sub_dir.is_dir():
            return None
        for idx, entry in enumerate(sorted(sub_dir.iterdir())):
            if idx >= 16:
                break
            if entry.suffix.lower() != ".json":
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            uris = data.get("workspaceUris")
            if isinstance(uris, list):
                for raw_uri in uris:
                    converted = file_uri_to_path(raw_uri)
                    if converted and not _is_too_shallow_workspace(converted):
                        return converted
    except OSError:
        pass
    return None


def infer_workspace_from_dirs(dirs: list[str]) -> str | None:
    """Tier 4：当冷历史会话无 Hook 与子代理记录时，从工具访问的非系统目录中推断所属工作区。"""
    cleaned: list[str] = []
    for raw in dirs:
        norm = file_uri_to_path(raw)
        if not norm or _is_system_or_ignored_path(norm) or _is_too_shallow_workspace(norm):
            continue
        cleaned.append(norm)
    if not cleaned:
        return None

    # 按根前缀（盘符+首目录，或 POSIX 前两段）分组，取命中频次最高的主工程簇
    clusters: dict[str, list[list[str]]] = {}
    is_win_cluster: dict[str, bool] = {}
    for p in cleaned:
        is_win = bool(_RE_WIN_DRIVE_PATH.match(p))
        segs = [s for s in p.split("/") if s]
        if len(segs) < 2:
            continue
        key_segs = segs[:2]
        ckey = "/".join(s.lower() if is_win else s for s in key_segs)
        clusters.setdefault(ckey, []).append(segs)
        is_win_cluster[ckey] = is_win

    if not clusters:
        return None

    best_key = max(clusters.keys(), key=lambda k: (len(clusters[k]), -len(k)))
    group = clusters[best_key]
    is_win = is_win_cluster[best_key]

    # 计算主工程簇的最长公共目录前缀
    common: list[str] = list(group[0])
    for segs in group[1:]:
        limit = min(len(common), len(segs))
        matched = 0
        while matched < limit:
            a = common[matched].lower() if is_win else common[matched]
            b = segs[matched].lower() if is_win else segs[matched]
            if a != b:
                break
            matched += 1
        common = common[:matched]
        if not common:
            break

    if not common:
        return None

    candidate = "/".join(common) if is_win else ("/" + "/".join(common))
    if _is_too_shallow_workspace(candidate):
        return None

    # 若候选路径落在工程深层子目录（如 .../src/rag/api），向上查找最近项目标记根目录
    try:
        cur = Path(candidate)
        if cur.is_dir():
            if not any((cur / mk).exists() for mk in _PROJECT_ROOT_MARKERS):
                probe = cur
                for _ in range(5):
                    parent = probe.parent
                    if parent == probe:
                        break
                    parent_norm = file_uri_to_path(str(parent))
                    if not parent_norm or _is_too_shallow_workspace(parent_norm):
                        break
                    if any((parent / mk).exists() for mk in _PROJECT_ROOT_MARKERS):
                        return parent_norm
                    probe = parent
    except OSError:
        pass

    return candidate


_TOOL_DIR_KEYS = ("Cwd", "DirectoryPath", "SearchPath", "SearchDirectory", "cwd")
_TOOL_FILE_KEYS = ("Path", "TargetFile", "AbsolutePath", "ScriptPath", "path")
_RE_FILE_URI = re.compile(r"file:///[^\s)\"'<>#]+", re.IGNORECASE)


def _collect_text_file_uri_hints(state: _SessionFoldState, text: Any) -> None:
    if not isinstance(text, str) or "file:///" not in text or len(state.observed_text_dirs) >= 32:
        return
    for match in _RE_FILE_URI.finditer(text):
        norm = file_uri_to_path(match.group(0))
        if not norm or _is_system_or_ignored_path(norm):
            continue
        idx = norm.rfind("/")
        if idx > 0:
            parent = norm[:idx]
            if not _is_system_or_ignored_path(parent):
                state.observed_text_dirs.append(parent)
                if len(state.observed_text_dirs) >= 32:
                    return


def _collect_tool_dir_hints(state: _SessionFoldState, args: dict[str, Any]) -> None:
    if len(state.observed_tool_dirs) >= 64:
        return
    for k in _TOOL_DIR_KEYS:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            norm = file_uri_to_path(val)
            if norm and not _is_system_or_ignored_path(norm):
                state.observed_tool_dirs.append(norm)
                if len(state.observed_tool_dirs) >= 64:
                    return
    for k in _TOOL_FILE_KEYS:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            norm = file_uri_to_path(val)
            if norm and not _is_system_or_ignored_path(norm):
                idx = norm.rfind("/")
                if idx > 0:
                    parent = norm[:idx]
                    if not _is_system_or_ignored_path(parent):
                        state.observed_tool_dirs.append(parent)
                        if len(state.observed_tool_dirs) >= 64:
                            return


def _normalize_path_cmp(p: str) -> str:
    s = p.strip().replace("\\", "/")
    return s.lower() if os.name == "nt" else s


def _parse_duration_ms(text: str) -> int | None:
    """解析后台命令完成消息中的 Duration 字符串（如 12.34s、500ms、1m30s）。"""
    m_line = _RE_DURATION_LINE.search(text)
    if m_line is None:
        return None
    raw = m_line.group(1).strip()
    total_ms = 0.0
    matched = False
    for m in _RE_DURATION_PART.finditer(raw):
        matched = True
        val = float(m.group(1))
        unit = m.group(2).lower()
        if unit == "ms":
            total_ms += val
        elif unit == "s":
            total_ms += val * 1000.0
        elif unit == "m":
            total_ms += val * 60_000.0
        elif unit == "h":
            total_ms += val * 3_600_000.0
    if not matched:
        return None
    return max(0, int(round(total_ms)))


def decode_tool_args(raw_args: Any) -> dict[str, Any]:
    """防御性解码 PLANNER_RESPONSE.tool_calls[].args（100% 字段值为 JSON 编码字符串）。"""
    if isinstance(raw_args, str):
        try:
            loaded = json.loads(raw_args)
            if isinstance(loaded, dict):
                raw_args = loaded
            else:
                return {}
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw_args, dict):
        return {}

    decoded: dict[str, Any] = {}
    for key, val in raw_args.items():
        if isinstance(val, str):
            s = val.strip()
            if s:
                try:
                    decoded[key] = json.loads(s)
                    continue
                except (ValueError, TypeError):
                    pass
            decoded[key] = val
        else:
            decoded[key] = val
    return decoded


def _as_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    if isinstance(val, (int, float)):
        return val != 0
    return False


def _as_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _extract_title_from_user_input(content: str) -> str:
    if not isinstance(content, str):
        return ""
    for line in content.splitlines():
        s = line.strip()
        if not s:
            continue
        if re.fullmatch(r"</?[A-Z][A-Z0-9_]*(?:\s+[^>]*)?>", s):
            continue
        if s.startswith("<SYSTEM_MESSAGE") or s.startswith("</SYSTEM_MESSAGE"):
            continue
        s = re.sub(r"^<USER_REQUEST>\s*", "", s)
        s = re.sub(r"\s*</USER_REQUEST>$", "", s).strip()
        if not s:
            continue
        return s[:80]
    return ""


def _extract_subagent_ids_from_generic(tool_name: str, content: str, args: dict[str, Any]) -> list[tuple[str, str, str]]:
    """从 invoke_subagent / swarm(add) 的 GENERIC 返回内容提取 [(child_id, role, model), ...]。"""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    default_role = str(
        args.get("Role")
        or args.get("name")
        or args.get("TypeName")
        or ("worker" if tool_name == "swarm" else "subagent")
    )
    default_model = str(args.get("Model") or args.get("model") or "")

    # 尝试解析内容中的 JSON 片段
    for start_ch, end_ch in (("{", "}"), ("[", "]")):
        idx = content.find(start_ch)
        if idx >= 0:
            ridx = content.rfind(end_ch)
            if ridx > idx:
                snippet = content[idx : ridx + 1]
                try:
                    parsed = json.loads(snippet)
                    objs = parsed if isinstance(parsed, list) else [parsed]
                    if isinstance(parsed, dict) and isinstance(parsed.get("workers"), list):
                        objs = parsed["workers"]
                    for item in objs:
                        if not isinstance(item, dict):
                            continue
                        cid = item.get("conversationId") or item.get("conversation_id")
                        if isinstance(cid, str) and cid and cid not in seen:
                            seen.add(cid)
                            role = str(item.get("name") or item.get("role") or default_role)
                            model = str(item.get("model") or default_model)
                            found.append((cid, role, model))
                except (ValueError, TypeError):
                    pass
    if found:
        return found

    for m in _RE_CONV_ID_JSON.finditer(content):
        cid = m.group(1).strip()
        if cid and cid not in seen:
            seen.add(cid)
            found.append((cid, default_role, default_model))
    return found


# ---------------------------------------------------------------------------
# 内部可变折叠状态
# ---------------------------------------------------------------------------


@dataclass
class _PendingToolCall:
    tool_name: str
    args: dict[str, Any]
    step_index: int
    time: str
    call_index: int
    is_skill: bool = False
    cmd_truncated: str = ""
    cmd_program: str = ""
    bypass_sandbox: bool = False
    is_daemon: bool = False


class _SessionFoldState:
    def __init__(self, cid: str, transcript_path: str) -> None:
        self.head = SessionHead(conversationId=cid, transcriptPath=transcript_path)
        self.days: dict[str, ActivityDay] = {}
        self.events: list[ContextEvent] = []
        self.commands: list[CommandExecution] = []
        self.fleet_edges: list[FleetEdge] = []
        self.fleet_messages: list[FleetMessage] = []
        self.child_ids: list[str] = []

        self.raw_context: dict[str, int] = {k: 0 for k in PROMPT_BUCKETS}
        self.pending_tool_calls: deque[_PendingToolCall] = deque()
        self.running_tasks: dict[str, int] = {}  # "task-<step>" -> commands index
        self.prev_context_tokens: int = 0
        self.just_checkpointed: bool = False
        self.next_event_seq: int = 1
        self.next_cmd_seq: int = 1
        self.next_fleet_msg_seq: int = 1
        self.observed_tool_dirs: list[str] = []
        self.observed_text_dirs: list[str] = []

    @classmethod
    def from_record(cls, cid: str, transcript_path: str, record: dict[str, Any]) -> _SessionFoldState:
        st = cls(cid, transcript_path)
        head_raw = record.get("head") if isinstance(record.get("head"), dict) else {}
        h = st.head
        h.parentConversationId = head_raw.get("parentConversationId")
        h.rootConversationId = head_raw.get("rootConversationId")
        h.projectId = head_raw.get("projectId")
        h.workspacePath = head_raw.get("workspacePath")
        h.projectName = str(head_raw.get("projectName") or derive_project_name(h.workspacePath))
        h.title = str(head_raw.get("title") or "")
        h.runState = str(head_raw.get("runState") or "RUN_STATE_IDLE")
        h.createdAt = str(head_raw.get("createdAt") or "")
        h.updatedAt = str(head_raw.get("updatedAt") or "")
        h.transcriptPath = str(head_raw.get("transcriptPath") or transcript_path)
        h.fileSizeBytes = _as_int(head_raw.get("fileSizeBytes"))
        h.fileMtimeMs = _as_int(head_raw.get("fileMtimeMs"))
        h.parsedByteOffset = _as_int(head_raw.get("parsedByteOffset"))
        h.firstStepIndex = _as_int(head_raw.get("firstStepIndex"), -1)
        h.lastStepIndex = _as_int(head_raw.get("lastStepIndex"), -1)
        h.hookByteOffset = _as_int(head_raw.get("hookByteOffset"))
        h.detailRev = str(head_raw.get("detailRev") or "r1-0")
        h.schemaVersion = _as_int(head_raw.get("schemaVersion"), SCHEMA_VERSION)

        h.currentModel = str(head_raw.get("currentModel") or "")
        h.contextWindow = _as_int(head_raw.get("contextWindow"), 200_000)
        h.compactionLineTokens = (
            _as_int(head_raw["compactionLineTokens"])
            if head_raw.get("compactionLineTokens") is not None
            else None
        )
        h.firstContextTokens = _as_int(head_raw.get("firstContextTokens"))
        h.currentContextTokens = _as_int(head_raw.get("currentContextTokens"))
        h.estBaseOverheadTokens = _as_int(head_raw.get("estBaseOverheadTokens"))
        h.currentBreakdown = normalize_token_parts(head_raw.get("currentBreakdown"))
        h.billedParts = normalize_token_parts(head_raw.get("billedParts"))

        h.totalSteps = _as_int(head_raw.get("totalSteps"))
        h.totalTurns = _as_int(head_raw.get("totalTurns"))
        h.humanInputs = _as_int(head_raw.get("humanInputs"))
        h.toolCalls = _as_int(head_raw.get("toolCalls"))
        h.totalInputTokens = _as_int(head_raw.get("totalInputTokens"))
        h.totalCacheReadTokens = _as_int(head_raw.get("totalCacheReadTokens"))
        h.totalCacheWriteTokens = _as_int(head_raw.get("totalCacheWriteTokens"))
        h.totalOutputTokens = _as_int(head_raw.get("totalOutputTokens"))
        h.totalBilledTokens = _as_int(head_raw.get("totalBilledTokens"))
        h.cacheHitRate = float(head_raw.get("cacheHitRate") or 0.0)

        h.modelLatencyTotalMs = _as_int(head_raw.get("modelLatencyTotalMs"))
        h.modelLatencyCount = _as_int(head_raw.get("modelLatencyCount"))
        lat_src = head_raw.get("latencySource")
        h.latencySource = "hook_exact" if lat_src == "hook_exact" else "none"
        h.lastTerminationReason = head_raw.get("lastTerminationReason")
        h.isSubagent = bool(head_raw.get("isSubagent", False))
        h.isForkedSubagent = bool(head_raw.get("isForkedSubagent", False))
        h.isSideQuestion = bool(head_raw.get("isSideQuestion", False))
        h.subagentRole = head_raw.get("subagentRole")
        h.subagentTypeName = head_raw.get("subagentTypeName")
        h.workspaceMode = head_raw.get("workspaceMode")

        # 恢复 ActivityDay
        days_raw = record.get("days") if isinstance(record.get("days"), dict) else {}
        for day_key, day_val in days_raw.items():
            if not isinstance(day_val, dict):
                continue
            st.days[str(day_key)] = ActivityDay(
                dayKey=str(day_val.get("dayKey") or day_key),
                tokens=_as_int(day_val.get("tokens")),
                inputTokens=_as_int(day_val.get("inputTokens")),
                cacheReadTokens=_as_int(day_val.get("cacheReadTokens")),
                cacheWriteTokens=_as_int(day_val.get("cacheWriteTokens")),
                outputTokens=_as_int(day_val.get("outputTokens")),
                requests=_as_int(day_val.get("requests")),
                turns=_as_int(day_val.get("turns")),
                toolCalls=_as_int(day_val.get("toolCalls")),
                tokenParts=normalize_token_parts(day_val.get("tokenParts")),
                skills={
                    str(k): {"n": _as_int(v.get("n")), "last": str(v.get("last") or "")}
                    for k, v in (day_val.get("skills") or {}).items()
                    if isinstance(v, dict)
                },
                tools={
                    str(k): {"n": _as_int(v.get("n")), "last": str(v.get("last") or "")}
                    for k, v in (day_val.get("tools") or {}).items()
                    if isinstance(v, dict)
                },
                cmds={
                    str(k): {"n": _as_int(v.get("n")), "last": str(v.get("last") or "")}
                    for k, v in (day_val.get("cmds") or {}).items()
                    if isinstance(v, dict)
                },
            )

        # 恢复 ContextEvent
        for item in record.get("events") or []:
            if not isinstance(item, dict):
                continue
            ev = ContextEvent(
                seq=_as_int(item.get("seq"), st.next_event_seq),
                stepIndex=_as_int(item.get("stepIndex")),
                time=str(item.get("time") or ""),
                kind=item.get("kind") or "stop_event",
                name=str(item.get("name") or ""),
                deltaTokens=_as_int(item["deltaTokens"]) if item.get("deltaTokens") is not None else None,
                count=_as_int(item.get("count"), 1),
                detail=str(item.get("detail") or ""),
            )
            st.events.append(ev)
            st.next_event_seq = max(st.next_event_seq, ev.seq + 1)

        # 恢复 CommandExecution 及后台运行任务索引
        for item in record.get("commands") or []:
            if not isinstance(item, dict):
                continue
            cmd = CommandExecution(
                seq=_as_int(item.get("seq"), st.next_cmd_seq),
                stepIndex=_as_int(item.get("stepIndex")),
                toolCallId=str(item.get("toolCallId") or ""),
                tool=str(item.get("tool") or "run_command"),
                cmd=str(item.get("cmd") or ""),
                program=str(item.get("program") or "shell"),
                startedAt=str(item.get("startedAt") or ""),
                endedAt=item.get("endedAt"),
                durationMs=_as_int(item["durationMs"]) if item.get("durationMs") is not None else None,
                status=item.get("status") or "completed",
                exitCode=_as_int(item["exitCode"]) if item.get("exitCode") is not None else None,
                bypassSandbox=bool(item.get("bypassSandbox", False)),
                isDaemon=bool(item.get("isDaemon", False)),
                isError=bool(item.get("isError", False)),
            )
            idx = len(st.commands)
            st.commands.append(cmd)
            st.next_cmd_seq = max(st.next_cmd_seq, cmd.seq + 1)
            if cmd.status == "running":
                m_tok = _RE_TASK_TOKEN.search(cmd.toolCallId)
                if m_tok:
                    st.running_tasks[m_tok.group(1).lower()] = idx
                st.running_tasks[f"task-{cmd.stepIndex}"] = idx

        # 恢复 FleetEdge / FleetMessage / childIds
        for item in record.get("fleetEdges") or []:
            if isinstance(item, dict):
                st.fleet_edges.append(
                    FleetEdge(
                        fromId=str(item.get("fromId") or cid),
                        toId=str(item.get("toId") or ""),
                        spawnStepIndex=_as_int(item.get("spawnStepIndex")),
                        spawnTime=str(item.get("spawnTime") or ""),
                        role=str(item.get("role") or ""),
                        promptPreview=str(item.get("promptPreview") or ""),
                    )
                )

        for item in record.get("fleetMessages") or []:
            if isinstance(item, dict):
                fm = FleetMessage(
                    seq=_as_int(item.get("seq"), st.next_fleet_msg_seq),
                    time=str(item.get("time") or ""),
                    fromId=str(item.get("fromId") or ""),
                    toId=str(item.get("toId") or ""),
                    kind=item.get("kind") or "send_message",
                    previewText=str(item.get("previewText") or ""),
                    fromRole=str(item.get("fromRole") or ""),
                    toRole=str(item.get("toRole") or ""),
                )
                st.fleet_messages.append(fm)
                st.next_fleet_msg_seq = max(st.next_fleet_msg_seq, fm.seq + 1)

        seen_children: set[str] = set()
        for child_id in record.get("childIds") or []:
            if isinstance(child_id, str) and child_id and child_id not in seen_children:
                seen_children.add(child_id)
                st.child_ids.append(child_id)

        # 用已持久化的 currentBreakdown 初始化增量估算上下文
        for k in PROMPT_BUCKETS:
            st.raw_context[k] = max(0, int(h.currentBreakdown.get(k, 0)))
        if h.estBaseOverheadTokens > 0 and st.raw_context["base"] == 0:
            st.raw_context["base"] = h.estBaseOverheadTokens
        st.prev_context_tokens = h.currentContextTokens
        if st.events and st.events[-1].kind == "suspected_compaction" and st.events[-1].name == "checkpoint":
            if st.events[-1].stepIndex >= h.lastStepIndex:
                st.just_checkpointed = True
        return st

    def get_day(self, day_key: str) -> ActivityDay:
        day = self.days.get(day_key)
        if day is None:
            day = ActivityDay(dayKey=day_key)
            self.days[day_key] = day
        return day

    def touch_time(self, ts: str) -> None:
        if not ts:
            return
        if not self.head.createdAt or ts < self.head.createdAt:
            self.head.createdAt = ts
        if not self.head.updatedAt or ts > self.head.updatedAt:
            self.head.updatedAt = ts

    def add_event(
        self,
        *,
        step_index: int,
        ts: str,
        kind: Any,
        name: str,
        delta_tokens: int | None = None,
        count: int = 1,
        detail: str = "",
    ) -> None:
        ev = ContextEvent(
            seq=self.next_event_seq,
            stepIndex=step_index,
            time=ts,
            kind=kind,
            name=name,
            deltaTokens=delta_tokens,
            count=count,
            detail=truncate_preview(detail),
        )
        self.next_event_seq += 1
        self.events.append(ev)
        if len(self.events) > MAX_CONTEXT_EVENTS:
            del self.events[: len(self.events) - MAX_CONTEXT_EVENTS]

    def add_child(self, child_id: str) -> None:
        if child_id and child_id != self.head.conversationId and child_id not in self.child_ids:
            self.child_ids.append(child_id)

    def add_fleet_edge(self, to_id: str, step_index: int, ts: str, role: str, prompt: str) -> None:
        if not to_id or to_id == self.head.conversationId:
            return
        for existing in self.fleet_edges:
            if existing.fromId == self.head.conversationId and existing.toId == to_id:
                return
        self.fleet_edges.append(
            FleetEdge(
                fromId=self.head.conversationId,
                toId=to_id,
                spawnStepIndex=step_index,
                spawnTime=ts,
                role=role,
                promptPreview=truncate_preview(prompt),
            )
        )

    def add_fleet_message(
        self,
        *,
        ts: str,
        from_id: str,
        to_id: str,
        kind: Any,
        preview: str,
        from_role: str = "",
        to_role: str = "",
    ) -> None:
        fm = FleetMessage(
            seq=self.next_fleet_msg_seq,
            time=ts,
            fromId=from_id,
            toId=to_id,
            kind=kind,
            previewText=truncate_preview(preview),
            fromRole=from_role,
            toRole=to_role,
        )
        self.next_fleet_msg_seq += 1
        self.fleet_messages.append(fm)

    def finalize_record(self) -> dict[str, Any]:
        # 子会话无显式 USER_INPUT 但有步骤时，确保 totalTurns 至少为 1
        if self.head.totalSteps > 0 and self.head.totalTurns == 0:
            self.head.totalTurns = 1
            if self.days:
                first_day_key = sorted(self.days.keys())[0]
                if self.days[first_day_key].turns == 0:
                    self.days[first_day_key].turns = 1

        self.days = trim_activity_days(self.days, LEDGER_DAYS_MAX)
        if len(self.events) > MAX_CONTEXT_EVENTS:
            self.events = self.events[-MAX_CONTEXT_EVENTS:]

        self.head.schemaVersion = SCHEMA_VERSION
        self.head.cacheHitRate = calc_cache_hit_rate(
            self.head.totalInputTokens,
            self.head.totalCacheReadTokens,
            self.head.totalCacheWriteTokens,
        )
        self.head.detailRev = stable_revision(
            [
                self.head.conversationId,
                str(self.head.parsedByteOffset),
                str(self.head.hookByteOffset),
                str(self.head.totalSteps),
                str(self.head.totalBilledTokens),
                str(len(self.events)),
                str(len(self.commands)),
                str(self.head.modelLatencyTotalMs),
                str(self.head.modelLatencyCount),
                str(self.head.lastTerminationReason or ""),
                str(self.head.workspacePath or ""),
                str(len(self.child_ids)),
            ]
        )
        rec = StoredSessionRecord(
            head=self.head,
            days=self.days,
            events=self.events,
            commands=self.commands,
            fleetEdges=self.fleet_edges,
            fleetMessages=self.fleet_messages,
            childIds=self.child_ids,
        )
        return rec.to_dict()


# ---------------------------------------------------------------------------
# 单行轨迹折叠逻辑（外层由 Total Fold try/except 保护）
# ---------------------------------------------------------------------------


def _apply_transcript_entry(state: _SessionFoldState, obj: dict[str, Any]) -> None:
    step_type = str(obj.get("type") or "").upper()
    step_index = _as_int(obj.get("step_index"), state.head.lastStepIndex + 1)
    created_at = str(obj.get("created_at") or "")
    if state.head.firstStepIndex < 0:
        state.head.firstStepIndex = step_index
    if step_index > state.head.lastStepIndex:
        state.head.lastStepIndex = step_index
    state.touch_time(created_at)
    day_key = to_local_day_key(created_at)

    if step_type == "USER_INPUT":
        state.pending_tool_calls.clear()
        source = str(obj.get("source") or "USER_EXPLICIT").upper()
        content = str(obj.get("content") or "")
        _collect_text_file_uri_hints(state, content)
        if source == "USER_EXPLICIT":
            state.head.humanInputs += 1
            state.head.totalTurns += 1
            state.get_day(day_key).turns += 1
        if not state.head.title:
            title = _extract_title_from_user_input(content)
            if title:
                state.head.title = title
        est = estimate_text_tokens(content)
        media = obj.get("media")
        if isinstance(media, list) and media:
            est += 256 * len(media)
        state.raw_context["user"] += est
        return

    if step_type == "CHECKPOINT":
        state.pending_tool_calls.clear()
        content = str(obj.get("content") or "")
        in_t = max(0, _as_int(obj.get("input_tokens")))
        cr_t = max(0, _as_int(obj.get("cache_read_tokens")))
        cw_t = max(0, _as_int(obj.get("cache_write_tokens")))
        out_t = max(0, _as_int(obj.get("output_tokens")))

        # 重置历史消息估算桶，保留静态基座，并按压缩摘要估算同步更新当前上下文窗口（解决 /compact 后未发新消息前窗口不回落）
        prev_ctx = state.head.currentContextTokens
        base_keep = state.head.estBaseOverheadTokens or state.raw_context.get("base", 0)
        summary_est = max(estimate_text_tokens(content), out_t)
        post_compact_ctx = max(0, base_keep + summary_est)

        for k in PROMPT_BUCKETS:
            state.raw_context[k] = 0
        state.raw_context["base"] = base_keep
        state.raw_context["skill_inject"] = summary_est

        if post_compact_ctx > 0:
            state.head.currentContextTokens = post_compact_ctx
            state.head.currentBreakdown = normalize_token_parts(
                {"base": base_keep, "skill_inject": summary_est}
            )
            state.prev_context_tokens = post_compact_ctx

        delta_tokens = (post_compact_ctx - prev_ctx) if (prev_ctx > 0 and post_compact_ctx > 0) else None
        state.add_event(
            step_index=step_index,
            ts=created_at,
            kind="suspected_compaction",
            name="checkpoint",
            delta_tokens=delta_tokens,
            detail=content[:MAX_PREVIEW_CHARS],
        )
        state.just_checkpointed = True

        # CHECKPOINT 自身携带 token 时计入总计费账本（归 unattributed），不增 totalSteps（下轮 PLANNER_RESPONSE 将回校精确窗口值）
        billed = calc_billed_tokens(in_t, cr_t, out_t, cw_t)
        if billed > 0:
            state.head.totalInputTokens += in_t
            state.head.totalCacheReadTokens += cr_t
            state.head.totalCacheWriteTokens += cw_t
            state.head.totalOutputTokens += out_t
            state.head.totalBilledTokens += billed
            state.head.billedParts["unattributed"] = state.head.billedParts.get("unattributed", 0) + billed

            day = state.get_day(day_key)
            day.inputTokens += in_t
            day.cacheReadTokens += cr_t
            day.cacheWriteTokens += cw_t
            day.outputTokens += out_t
            day.tokens += billed
            day.tokenParts["unattributed"] = day.tokenParts.get("unattributed", 0) + billed
        return

    if step_type == "ERROR_MESSAGE":
        state.pending_tool_calls.clear()
        err_text = str(obj.get("error") or obj.get("content") or "")
        err_code = obj.get("error_code")
        name = f"error_{err_code}" if err_code is not None else "error"
        state.head.lastTerminationReason = name.upper()
        state.add_event(
            step_index=step_index,
            ts=created_at,
            kind="stop_event",
            name=name,
            detail=err_text,
        )
        return

    if step_type == "SYSTEM_MESSAGE":
        content = str(obj.get("content") or "")
        state.raw_context["skill_inject"] += estimate_text_tokens(content)

        # 1) 后台命令完成回填（Task id ".../task-<step>" finished with result:）
        m_fin = _RE_TASK_FINISHED.search(content)
        m_sender_task = _RE_TASK_SENDER.search(content)
        task_token = (
            m_fin.group(1).lower()
            if m_fin is not None
            else (m_sender_task.group(1).lower() if m_sender_task is not None else None)
        )
        if task_token is not None and not _RE_STILL_RUNNING.search(content):
            if m_fin is not None or _RE_EXIT_CODE.search(content) or _RE_KILLED_TEXT.search(content):
                _backfill_background_command(state, task_token, content, created_at)
                return

        # 2) 跨 Agent 协作消息（sender=<uuid>）
        m_sender = _RE_MSG_SENDER.search(content)
        if m_sender is not None:
            sender_id = m_sender.group(1)
            m_body = _RE_MSG_CONTENT.search(content)
            body = m_body.group(1).strip() if m_body is not None else content
            state.add_event(
                step_index=step_index,
                ts=created_at,
                kind="subagent_msg",
                name=sender_id,
                detail=body,
            )
            state.add_fleet_message(
                ts=created_at,
                from_id=sender_id,
                to_id=state.head.conversationId,
                kind="subagent_reply",
                preview=body,
            )
        return

    if step_type == "PLANNER_RESPONSE":
        # 新的 PLANNER_RESPONSE 到来，清理之前未配对的悬空工具调用
        state.pending_tool_calls.clear()

        model = str(obj.get("model") or "").strip()
        status = str(obj.get("status") or "DONE").upper()
        in_t = max(0, _as_int(obj.get("input_tokens")))
        cr_t = max(0, _as_int(obj.get("cache_read_tokens")))
        cw_t = max(0, _as_int(obj.get("cache_write_tokens")))
        out_t = max(0, _as_int(obj.get("output_tokens")))
        context_tokens = calc_context_tokens(in_t, cr_t, cw_t)

        # 模型切换事件
        if model:
            if state.head.currentModel and state.head.currentModel != model:
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="model_switch",
                    name=model,
                    detail=f"{state.head.currentModel} -> {model}",
                )
            state.head.currentModel = model

        # 兜底压缩检测：严格基于 contextTokens（绝非裸 input_tokens）
        if not state.just_checkpointed and state.prev_context_tokens >= 30_000 and context_tokens > 0:
            drop_ratio = (state.prev_context_tokens - context_tokens) / float(state.prev_context_tokens)
            if drop_ratio > 0.30:
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="suspected_compaction",
                    name="context_drop",
                    delta_tokens=context_tokens - state.prev_context_tokens,
                    detail=f"{state.prev_context_tokens} -> {context_tokens}",
                )
        state.just_checkpointed = False

        # 本步生成内容估算（用于拆分 output_tokens）
        thinking = obj.get("thinking")
        answer_content = obj.get("content")
        _collect_text_file_uri_hints(state, answer_content)
        tool_calls = obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else []

        est_thinking = estimate_text_tokens(thinking)
        est_answers = estimate_text_tokens(answer_content)
        est_calls = estimate_json_tokens(tool_calls) if tool_calls else 0

        ledger = compute_step_ledger(
            state.raw_context,
            est_base_overhead=state.head.estBaseOverheadTokens,
            calibrate_base=(state.head.totalSteps == 0 and state.head.estBaseOverheadTokens == 0),
            input_tokens=in_t,
            cache_read_tokens=cr_t,
            cache_write_tokens=cw_t,
            output_tokens=out_t,
            est_thinking=est_thinking,
            est_answers=est_answers,
            est_calls=est_calls,
        )

        # 更新 SessionHead
        state.head.totalSteps += 1
        if state.head.firstContextTokens <= 0 and ledger.context_tokens > 0:
            state.head.firstContextTokens = ledger.context_tokens
        state.head.currentContextTokens = ledger.context_tokens
        state.head.estBaseOverheadTokens = ledger.est_base_overhead
        state.head.currentBreakdown = ledger.current_breakdown
        state.head.totalInputTokens += in_t
        state.head.totalCacheReadTokens += cr_t
        state.head.totalCacheWriteTokens += cw_t
        state.head.totalOutputTokens += out_t
        state.head.totalBilledTokens += ledger.billed_tokens
        add_token_parts(state.head.billedParts, ledger.billed_parts)
        win, comp_line = resolve_context_window(state.head.currentModel, ledger.context_tokens)
        state.head.contextWindow = win
        state.head.compactionLineTokens = comp_line
        state.prev_context_tokens = ledger.context_tokens

        # 更新 ActivityDay
        day = state.get_day(day_key)
        day.requests += 1
        day.inputTokens += in_t
        day.cacheReadTokens += cr_t
        day.cacheWriteTokens += cw_t
        day.outputTokens += out_t
        day.tokens += ledger.billed_tokens
        add_token_parts(day.tokenParts, ledger.billed_parts)

        # 将本步上下文锚定值 + 本步输出同步到下一轮运行估算
        for k in PROMPT_BUCKETS:
            state.raw_context[k] = ledger.current_breakdown.get(k, 0)
        state.raw_context["thinking"] += ledger.out_thinking
        state.raw_context["answers"] += ledger.out_answers
        state.raw_context["tool_calls"] += ledger.out_calls

        # 取消态
        if status == "CANCELED":
            state.head.lastTerminationReason = "CANCELED"
            state.add_event(
                step_index=step_index,
                ts=created_at,
                kind="stop_event",
                name="CANCELED",
                detail="PLANNER_RESPONSE canceled",
            )

        # 逐条解析 tool_calls（防御性解码 JSON 编码字符串 args）
        for call_idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            tool_name = str(tc.get("name") or "").strip()
            if not tool_name:
                continue
            args = decode_tool_args(tc.get("args"))
            _collect_tool_dir_hints(state, args)
            state.head.toolCalls += 1
            day.toolCalls += 1
            record_tally(day.tools, tool_name, created_at, MAX_TOOLS_PER_DAY)

            pending = _PendingToolCall(
                tool_name=tool_name,
                args=args,
                step_index=step_index,
                time=created_at,
                call_index=call_idx,
            )

            if tool_name in ("read_file", "view_file"):
                path_val = args.get("Path") or args.get("AbsolutePath") or args.get("path") or ""
                path_str = str(path_val)
                m_skill = _RE_SKILL_MD.search(path_str)
                if m_skill is not None:
                    skill_name = m_skill.group(1)
                    pending.is_skill = True
                    record_tally(day.skills, skill_name, created_at, MAX_SKILLS_PER_DAY)
                    state.add_event(
                        step_index=step_index,
                        ts=created_at,
                        kind="skill_load",
                        name=skill_name,
                        detail=path_str,
                    )
            elif tool_name == "update_steps":
                detail_str = str(args.get("summary") or args.get("steps") or "")
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="step_plan_update",
                    name="update_steps",
                    detail=detail_str,
                )
            elif tool_name in ("ask_user", "notify_user"):
                detail_str = str(args.get("Message") or args.get("Question") or args.get("message") or "")
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="ask_user",
                    name=tool_name,
                    detail=detail_str,
                )
            elif tool_name == "invoke_subagent":
                role = str(args.get("Role") or args.get("TypeName") or "subagent")
                prompt = str(args.get("Prompt") or "")
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="subagent_spawn",
                    name=role,
                    detail=prompt,
                )
            elif tool_name == "swarm":
                action = str(args.get("action") or "").lower()
                if action == "add":
                    name = str(args.get("name") or "worker")
                    brief = str(args.get("brief") or "")
                    state.add_event(
                        step_index=step_index,
                        ts=created_at,
                        kind="subagent_spawn",
                        name=name,
                        detail=brief,
                    )
            elif tool_name == "send_message":
                recipient = str(args.get("Recipient") or args.get("recipient") or "")
                msg_text = str(args.get("Message") or args.get("message") or "")
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="subagent_msg",
                    name=recipient or "send_message",
                    detail=msg_text,
                )
                if recipient:
                    state.add_fleet_message(
                        ts=created_at,
                        from_id=state.head.conversationId,
                        to_id=recipient,
                        kind="send_message",
                        preview=msg_text,
                    )
            elif tool_name == "post_message":
                text = str(args.get("text") or "")
                state.add_event(
                    step_index=step_index,
                    ts=created_at,
                    kind="subagent_msg",
                    name="post_message",
                    detail=text,
                )
            elif tool_name == "run_command":
                cmd_raw = args.get("CommandLine")
                if cmd_raw is None:
                    cmd_raw = args.get("command") or args.get("cmd") or ""
                cmd_str = truncate_command(str(cmd_raw))
                prog = extract_program(cmd_str) or "shell"
                pending.cmd_truncated = cmd_str
                pending.cmd_program = prog
                pending.bypass_sandbox = _as_bool(args.get("BypassSandbox"))
                pending.is_daemon = _as_bool(args.get("IsDaemon"))
                record_tally(day.cmds, prog, created_at, MAX_CMDS_PER_DAY)

            state.pending_tool_calls.append(pending)
        return

    if step_type == "GENERIC":
        content = str(obj.get("content") or "")
        pending = state.pending_tool_calls.popleft() if state.pending_tool_calls else None

        est = estimate_text_tokens(content)
        if pending is not None and pending.is_skill:
            state.raw_context["skill_inject"] += est
        else:
            state.raw_context["tool_calls"] += est

        if pending is None:
            return

        if pending.tool_name == "run_command":
            _record_run_command_result(state, pending, obj, step_index, created_at, content)
        elif pending.tool_name == "invoke_subagent":
            prompt = str(pending.args.get("Prompt") or "")
            for child_id, role, _model in _extract_subagent_ids_from_generic("invoke_subagent", content, pending.args):
                state.add_child(child_id)
                state.add_fleet_edge(child_id, pending.step_index, pending.time or created_at, role, prompt)
                state.add_fleet_message(
                    ts=pending.time or created_at,
                    from_id=state.head.conversationId,
                    to_id=child_id,
                    kind="invoke",
                    preview=prompt,
                    to_role=role,
                )
        elif pending.tool_name == "swarm" and str(pending.args.get("action") or "").lower() == "add":
            brief = str(pending.args.get("brief") or "")
            for child_id, role, _model in _extract_subagent_ids_from_generic("swarm", content, pending.args):
                state.add_child(child_id)
                state.add_fleet_edge(child_id, pending.step_index, pending.time or created_at, role, brief)
                state.add_fleet_message(
                    ts=pending.time or created_at,
                    from_id=state.head.conversationId,
                    to_id=child_id,
                    kind="swarm_brief",
                    preview=brief,
                    to_role=role,
                )


def _record_run_command_result(
    state: _SessionFoldState,
    pending: _PendingToolCall,
    obj: dict[str, Any],
    generic_step_index: int,
    created_at: str,
    content: str,
) -> None:
    m_cr = _RE_GENERIC_CREATED.search(content)
    m_cp = _RE_GENERIC_COMPLETED.search(content)
    started_at = m_cr.group(1) if m_cr is not None else (created_at or pending.time)
    completed_at = m_cp.group(1) if m_cp is not None else None

    raw_status = str(obj.get("status") or "DONE").upper()
    raw_exit = obj.get("exit_code")
    exit_code: int | None = None
    if raw_exit is not None and not isinstance(raw_exit, bool):
        try:
            exit_code = int(raw_exit)
        except (TypeError, ValueError):
            exit_code = None
    if exit_code is None:
        m_ec = _RE_EXIT_CODE.search(content)
        if m_ec is not None:
            exit_code = int(m_ec.group(1))

    err_val = obj.get("error")
    has_err_text = isinstance(err_val, str) and bool(err_val.strip())

    m_bg = _RE_BG_TASK_ID.search(content)
    bg_task_full = m_bg.group(1).strip() if m_bg is not None else ""
    bg_task_token = ""
    if bg_task_full:
        m_tok = _RE_TASK_TOKEN.search(bg_task_full)
        bg_task_token = m_tok.group(1).lower() if m_tok is not None else bg_task_full.lower()

    if raw_status == "RUNNING" or (bg_task_token and exit_code is None and raw_status != "ERROR"):
        cmd_status: Any = "running"
        is_error = False
        ended_at: str | None = None
        duration_ms: int | None = None
    elif raw_status == "ERROR" or has_err_text:
        cmd_status = "failed"
        is_error = True
        ended_at = completed_at or created_at or None
        duration_ms = iso_diff_ms(started_at, ended_at)
    elif exit_code is not None and exit_code != 0:
        cmd_status = "failed"
        is_error = True
        ended_at = completed_at or created_at or None
        duration_ms = iso_diff_ms(started_at, ended_at)
    else:
        cmd_status = "completed"
        is_error = False
        ended_at = completed_at or created_at or None
        duration_ms = iso_diff_ms(started_at, ended_at)

    tool_call_id = bg_task_token or f"step-{generic_step_index}"
    cmd_exec = CommandExecution(
        seq=state.next_cmd_seq,
        stepIndex=generic_step_index,
        toolCallId=tool_call_id,
        tool="run_command",
        cmd=pending.cmd_truncated,
        program=pending.cmd_program or "shell",
        startedAt=started_at,
        endedAt=ended_at,
        durationMs=duration_ms,
        status=cmd_status,
        exitCode=exit_code,
        bypassSandbox=pending.bypass_sandbox,
        isDaemon=pending.is_daemon,
        isError=is_error,
    )
    state.next_cmd_seq += 1
    cmd_idx = len(state.commands)
    state.commands.append(cmd_exec)
    if cmd_status == "running":
        if bg_task_token:
            state.running_tasks[bg_task_token] = cmd_idx
        state.running_tasks[f"task-{generic_step_index}"] = cmd_idx


def _backfill_background_command(
    state: _SessionFoldState,
    task_token: str,
    content: str,
    finished_at: str,
) -> None:
    token_low = task_token.lower()
    cmd_idx = state.running_tasks.get(token_low)
    if cmd_idx is None:
        # 跨重启兜底：按 toolCallId 或 task-<step> 对应的 stepIndex 逆向查找
        step_num: int | None = None
        if token_low.startswith("task-"):
            try:
                step_num = int(token_low[5:])
            except ValueError:
                step_num = None
        for idx in range(len(state.commands) - 1, -1, -1):
            c = state.commands[idx]
            if c.toolCallId.lower().endswith(token_low) or (
                step_num is not None and c.stepIndex == step_num and c.status == "running"
            ):
                cmd_idx = idx
                break
    if cmd_idx is None or cmd_idx < 0 or cmd_idx >= len(state.commands):
        return

    cmd = state.commands[cmd_idx]
    m_ec = _RE_EXIT_CODE.search(content)
    exit_code = int(m_ec.group(1)) if m_ec is not None else cmd.exitCode
    killed = _RE_KILLED_TEXT.search(content) is not None and exit_code is None
    dur_ms = _parse_duration_ms(content)
    if dur_ms is None and finished_at:
        dur_ms = iso_diff_ms(cmd.startedAt, finished_at)

    if killed:
        cmd.status = "killed"
        cmd.isError = True
    elif exit_code is not None and exit_code != 0:
        cmd.status = "failed"
        cmd.isError = True
    else:
        cmd.status = "completed"
        cmd.isError = False

    cmd.exitCode = exit_code
    cmd.endedAt = finished_at or cmd.endedAt
    if dur_ms is not None:
        cmd.durationMs = dur_ms

    state.running_tasks.pop(token_low, None)
    state.running_tasks.pop(f"task-{cmd.stepIndex}", None)


# ---------------------------------------------------------------------------
# Hook 事件对齐
# ---------------------------------------------------------------------------


def apply_hook_events(
    state: _SessionFoldState,
    hook_events: list[dict[str, Any]],
    *,
    hook_state: dict[str, Any] | None = None,
) -> None:
    """将 Hook 旁路事件对齐到会话折叠状态（精确模型耗时、工作区、命令起止、Stop 原因）。"""
    if not hook_events:
        return
    runtime = hook_state if hook_state is not None else {}
    open_invocations: dict[int, int] = runtime.setdefault("open_invocations", {})
    open_cmd_hooks: dict[str, tuple[int, int | None, str]] = runtime.setdefault("open_cmd_hooks", {})

    for raw in hook_events:
        if not isinstance(raw, dict):
            continue
        try:
            ev_name = str(raw.get("event") or raw.get("hookEventName") or "").strip()
            ts_ms_raw = raw.get("tsMs")
            ts_ms = int(ts_ms_raw) if isinstance(ts_ms_raw, (int, float)) else None
            ts_iso = ms_to_iso(ts_ms) if ts_ms is not None else ""
            if ts_iso:
                state.touch_time(ts_iso)

            # 0) 防御性补齐父子会话与轨迹类型（若宿主 Hook 透传）
            hook_parent = raw.get("parentConversationId")
            if (
                isinstance(hook_parent, str)
                and hook_parent.strip()
                and hook_parent.strip() != state.head.conversationId
                and not state.head.parentConversationId
            ):
                state.head.parentConversationId = hook_parent.strip()
            hook_root = raw.get("rootConversationId")
            if isinstance(hook_root, str) and hook_root.strip() and not state.head.rootConversationId:
                state.head.rootConversationId = hook_root.strip()
            hook_traj_type = raw.get("trajectoryType")
            if isinstance(hook_traj_type, str) and "SIDE_QUESTION" in hook_traj_type.upper():
                state.head.isSideQuestion = True

            # 1) 工作区与项目名补齐
            ws_paths = raw.get("workspacePaths")
            ws_candidate: str | None = None
            if isinstance(ws_paths, list):
                for p in ws_paths:
                    if isinstance(p, str) and p.strip():
                        ws_candidate = p.strip()
                        break
            if not ws_candidate:
                cwd_val = raw.get("cwd")
                if isinstance(cwd_val, str) and cwd_val.strip():
                    ws_candidate = cwd_val.strip()
            if ws_candidate:
                state.head.workspacePath = ws_candidate
                state.head.projectName = derive_project_name(ws_candidate)

            # 2) 模型名补齐
            model_name = raw.get("modelName")
            if isinstance(model_name, str) and model_name.strip() and not state.head.currentModel:
                state.head.currentModel = model_name.strip()
                win, comp_line = resolve_context_window(
                    state.head.currentModel, state.head.currentContextTokens
                )
                state.head.contextWindow = win
                state.head.compactionLineTokens = comp_line

            inv_raw = raw.get("invocationNum")
            inv_num = int(inv_raw) if isinstance(inv_raw, (int, float)) and not isinstance(inv_raw, bool) else None
            step_raw = raw.get("stepIdx")
            step_idx = int(step_raw) if isinstance(step_raw, (int, float)) and not isinstance(step_raw, bool) else None

            # 3) 精确模型耗时计算（PreInvocation -> 首个 PreToolUse 或 PostInvocation）
            if ev_name == "PreInvocation" and ts_ms is not None:
                key = inv_num if inv_num is not None else -1
                open_invocations[key] = ts_ms
                continue

            if ev_name == "PreToolUse":
                if ts_ms is not None:
                    start_ms = _consume_open_invocation(open_invocations, inv_num, ts_ms)
                    if start_ms is not None:
                        delta = ts_ms - start_ms
                        if 0 <= delta <= _MAX_REASONABLE_LATENCY_MS:
                            state.head.modelLatencyTotalMs += delta
                            state.head.modelLatencyCount += 1
                            state.head.latencySource = "hook_exact"
                # 对齐 run_command 开始时间
                tc = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
                if tc.get("name") == "run_command" and ts_ms is not None:
                    tc_id = str(tc.get("id") or "")
                    tc_args = decode_tool_args(tc.get("args"))
                    cmd_str = truncate_command(str(tc_args.get("CommandLine") or tc_args.get("command") or ""))
                    if tc_id:
                        open_cmd_hooks[tc_id] = (ts_ms, step_idx, cmd_str)
                    matched = _match_command_for_hook(state.commands, tc_id, step_idx, cmd_str)
                    if matched is not None:
                        if ts_iso:
                            matched.startedAt = ts_iso
                        if tc_id and not matched.toolCallId.lower().startswith("task-"):
                            matched.toolCallId = tc_id
                continue

            if ev_name == "PostToolUse":
                tc = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
                if tc.get("name") == "run_command":
                    tc_id = str(tc.get("id") or "")
                    tc_args = decode_tool_args(tc.get("args"))
                    cmd_str = truncate_command(str(tc_args.get("CommandLine") or tc_args.get("command") or ""))
                    err_str = str(raw.get("error") or "").strip()
                    pre_info = open_cmd_hooks.pop(tc_id, None) if tc_id else None
                    matched = _match_command_for_hook(state.commands, tc_id, step_idx, cmd_str)
                    if matched is not None:
                        if tc_id and not matched.toolCallId.lower().startswith("task-"):
                            matched.toolCallId = tc_id
                        if err_str:
                            matched.isError = True
                            matched.status = "failed"
                        if matched.status != "running":
                            if ts_iso:
                                matched.endedAt = ts_iso
                            if pre_info is not None and ts_ms is not None:
                                delta = ts_ms - pre_info[0]
                                if 0 <= delta <= 86_400_000:
                                    matched.durationMs = delta
                continue

            if ev_name == "PostInvocation" and ts_ms is not None:
                start_ms = _consume_open_invocation(open_invocations, inv_num, ts_ms)
                if start_ms is not None:
                    delta = ts_ms - start_ms
                    if 0 <= delta <= _MAX_REASONABLE_LATENCY_MS:
                        state.head.modelLatencyTotalMs += delta
                        state.head.modelLatencyCount += 1
                        state.head.latencySource = "hook_exact"
                continue

            if ev_name == "Stop":
                reason = str(raw.get("terminationReason") or "").strip()
                err_str = str(raw.get("error") or "").strip()
                if reason:
                    state.head.lastTerminationReason = reason
                    ev_step = step_idx if step_idx is not None else max(0, state.head.lastStepIndex)
                    # 去重避免与刚落盘的同步同原因 stop_event 重复
                    is_dup = any(
                        e.kind == "stop_event" and e.name == reason and e.stepIndex == ev_step
                        for e in state.events[-5:]
                    )
                    if not is_dup:
                        state.add_event(
                            step_index=ev_step,
                            ts=ts_iso or state.head.updatedAt,
                            kind="stop_event",
                            name=reason,
                            detail=err_str,
                        )
        except Exception:
            continue


def _consume_open_invocation(
    open_invocations: dict[int, int],
    inv_num: int | None,
    ts_ms: int,
) -> int | None:
    if inv_num is not None and inv_num in open_invocations:
        return open_invocations.pop(inv_num)
    if not open_invocations:
        return None
    # 当 PreToolUse 缺省 invocationNum 时，匹配最近一次不晚于当前时刻的 PreInvocation
    best_key: int | None = None
    best_ts = -1
    for k, start_ts in open_invocations.items():
        if start_ts <= ts_ms and start_ts > best_ts:
            best_ts = start_ts
            best_key = k
    if best_key is not None:
        return open_invocations.pop(best_key)
    return None


def _match_command_for_hook(
    commands: list[CommandExecution],
    tc_id: str,
    step_idx: int | None,
    cmd_str: str,
) -> CommandExecution | None:
    if not commands:
        return None
    if tc_id:
        for c in reversed(commands):
            if c.toolCallId == tc_id:
                return c
    if step_idx is not None:
        for c in reversed(commands):
            if c.stepIndex == step_idx and (not cmd_str or c.cmd == cmd_str):
                return c
    if cmd_str:
        for c in reversed(commands):
            if c.cmd == cmd_str:
                return c
    if step_idx is not None:
        for c in reversed(commands):
            if c.stepIndex == step_idx:
                return c
    return None


# ---------------------------------------------------------------------------
# 公开增量解析入口
# ---------------------------------------------------------------------------


def parse_session_incremental(
    conversation_id: str,
    transcript_path: str | Path,
    *,
    existing_record: dict[str, Any] | None = None,
    hook_events: list[dict[str, Any]] | None = None,
    new_hook_offset: int | None = None,
    hook_state: dict[str, Any] | None = None,
    chunk_lines: int = FOLD_WORKER_CHUNK_LINES,
    yield_between_chunks: bool = False,
) -> dict[str, Any]:
    """增量尾读 transcript.jsonl 并对齐 Hook 事件，产出完整 StoredSessionRecord 字典。

    - 若文件截断或同大小被替换（mtime 改变），自动从偏移 0 重解析；
    - 末尾遇到未落盘完整 JSON 的半行时不前进 parsedByteOffset，下次增量续读；
    - 单行畸形 JSON 经 Total Fold try/except 吞错跳过，永不崩溃。
    """
    path_obj = Path(transcript_path)
    path_str = str(path_obj)

    try:
        st_info = path_obj.stat()
        file_size = int(st_info.st_size)
        file_mtime_ms = int(st_info.st_mtime * 1000)
        file_exists = True
    except OSError:
        file_size = 0
        file_mtime_ms = 0
        file_exists = False

    can_resume = False
    if isinstance(existing_record, dict) and isinstance(existing_record.get("head"), dict):
        eh = existing_record["head"]
        prev_schema = _as_int(eh.get("schemaVersion"), 0)
        prev_offset = _as_int(eh.get("parsedByteOffset"), 0)
        prev_size = _as_int(eh.get("fileSizeBytes"), 0)
        prev_mtime = _as_int(eh.get("fileMtimeMs"), 0)
        prev_path = str(eh.get("transcriptPath") or "")
        same_path = (not prev_path) or (_normalize_path_cmp(prev_path) == _normalize_path_cmp(path_str))
        if prev_schema == SCHEMA_VERSION and same_path:
            if not file_exists:
                can_resume = True
            elif 0 <= prev_offset <= file_size:
                # 若文件长度未变但 mtime 变化且未处于末尾已完整一致状态，可能是原地覆盖替换 -> 重解析
                if file_size == prev_size and file_mtime_ms != prev_mtime and file_size > 0:
                    can_resume = False
                else:
                    can_resume = True

    if can_resume and existing_record is not None:
        state = _SessionFoldState.from_record(conversation_id, path_str, existing_record)
        start_offset = state.head.parsedByteOffset
    else:
        state = _SessionFoldState(conversation_id, path_str)
        # 若重解析但已有 Hook 工作区/元数据，在重新注入全部 Hook 前先保留不可丢的外部标注
        if isinstance(existing_record, dict) and isinstance(existing_record.get("head"), dict):
            eh = existing_record["head"]
            state.head.parentConversationId = eh.get("parentConversationId")
            state.head.rootConversationId = eh.get("rootConversationId")
            state.head.projectId = eh.get("projectId")
            if eh.get("workspacePath"):
                state.head.workspacePath = eh.get("workspacePath")
                state.head.projectName = derive_project_name(state.head.workspacePath)
            state.head.isSubagent = bool(eh.get("isSubagent", False))
            state.head.isSideQuestion = bool(eh.get("isSideQuestion", False))
            state.head.subagentRole = eh.get("subagentRole")
            state.head.subagentTypeName = eh.get("subagentTypeName")
            state.head.workspaceMode = eh.get("workspaceMode")
        start_offset = 0

    # 流式增量尾读 transcript.jsonl
    if file_exists and start_offset < file_size:
        step_chunk = max(1, int(chunk_lines))
        lines_read = 0
        current_offset = start_offset
        try:
            with path_obj.open("rb") as fh:
                fh.seek(start_offset)
                while True:
                    raw_line = fh.readline()
                    if not raw_line:
                        break
                    has_newline = raw_line.endswith(b"\n")
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        if has_newline:
                            current_offset += len(raw_line)
                        continue
                    try:
                        obj = json.loads(text)
                    except (ValueError, TypeError):
                        if not has_newline:
                            # EOF 半行撕裂：不推进 parsedByteOffset，等下一次增量读取
                            break
                        # 已换行的畸形行：Total Fold 跳过但推进偏移
                        current_offset += len(raw_line)
                        lines_read += 1
                        continue

                    current_offset += len(raw_line)
                    lines_read += 1
                    if isinstance(obj, dict):
                        try:
                            _apply_transcript_entry(state, obj)
                        except Exception:
                            pass
                    if yield_between_chunks and (lines_read % step_chunk == 0):
                        time.sleep(0)
        except OSError:
            pass
        state.head.parsedByteOffset = current_offset

    if file_exists:
        state.head.fileSizeBytes = file_size
        state.head.fileMtimeMs = file_mtime_ms
        state.head.transcriptPath = path_str

    # 对齐 Hook 事件
    if hook_events:
        apply_hook_events(state, hook_events, hook_state=hook_state)
    if new_hook_offset is not None and new_hook_offset >= state.head.hookByteOffset:
        state.head.hookByteOffset = int(new_hook_offset)

    # Tier 2 / Tier 4 本地工作区自动补齐（Hook 缺失的历史会话优先读 subagents/*.json，其次推断工程目录，最后回退文本 file:/// 引用）
    if not state.head.workspacePath:
        inferred_ws = _extract_workspace_from_local_subagents(path_obj)
        if not inferred_ws and state.observed_tool_dirs:
            inferred_ws = infer_workspace_from_dirs(state.observed_tool_dirs)
        if not inferred_ws and state.observed_text_dirs:
            inferred_ws = infer_workspace_from_dirs(state.observed_text_dirs)
        if inferred_ws:
            state.head.workspacePath = inferred_ws
            state.head.projectName = derive_project_name(inferred_ws)
    elif state.head.projectName in ("", "未分组工作区"):
        state.head.projectName = derive_project_name(state.head.workspacePath)

    # 若 transcript 尚无时间戳，用文件 mtime 兜底
    if file_exists and not state.head.updatedAt and file_mtime_ms > 0:
        iso_m = ms_to_iso(file_mtime_ms)
        state.head.updatedAt = iso_m
        if not state.head.createdAt:
            state.head.createdAt = iso_m

    return state.finalize_record()
