"""共享数据契约、常量与锁定计费公式（纯标准库，零外部依赖）。

所有字段名在序列化输出到 MCP App 前端时统一使用 camelCase（与 ui/src/contracts.ts 1:1 对齐）。
严禁包含任何已裁剪功能字段（费用/单价/汇率、活跃时长、工具耗时、关键词搜索、归档筛选等）；
日历热力图仅统计纯计费 Token 分布。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

# ---------------------------------------------------------------------------
# 插件身份与 MCP App 常量
# ---------------------------------------------------------------------------

PLUGIN_NAME = "agy-usage"
PLUGIN_DISPLAY_NAME = "用量统计"
PLUGIN_VERSION = "0.1.3"
APP_RESOURCE_URI = "ui://agy-usage/app.html"
APP_RESOURCE_MIME = "text/html;profile=mcp-app"
SCHEMA_VERSION = 5

# ---------------------------------------------------------------------------
# 7 桶计费与上下文拆分常量
# ---------------------------------------------------------------------------

TOKEN_BUCKETS: tuple[str, ...] = (
    "base",
    "user",
    "skill_inject",
    "tool_calls",
    "thinking",
    "answers",
    "unattributed",
)

TokenBucketKey = Literal[
    "base",
    "user",
    "skill_inject",
    "tool_calls",
    "thinking",
    "answers",
    "unattributed",
]

# ---------------------------------------------------------------------------
# 有界容量与节流常量
# ---------------------------------------------------------------------------

SHARD_COUNT = 64
CACHE_DEBOUNCE_SECONDS = 2.0
MAX_PENDING_RECORDS = 256
MAX_PENDING_BYTES = 8 * 1024 * 1024  # 8 MiB

LEDGER_DAYS_MAX = 400
MAX_CONTEXT_EVENTS = 400
MAX_SKILLS_PER_DAY = 100
MAX_TOOLS_PER_DAY = 64
MAX_CMDS_PER_DAY = 64
MAX_COMMAND_CHARS = 4096
MAX_PREVIEW_CHARS = 400

COLD_READ_HIGH_WATER = 2.0 / 3.0
COLD_READ_MEM_LIMIT_BYTES = 256 * 1024 * 1024  # 256 MiB
COLD_READ_MAX_WAITING = 64
FOLD_WORKER_CHUNK_LINES = 2000
FOLD_WORKER_MAX_QUEUE = 32
FOLD_WORKER_IDLE_SECONDS = 20.0

# ---------------------------------------------------------------------------
# 阶段 1 实证锁定的 Token 计费公式（严禁更改语义）
# input_tokens 为 uncached input，不含 cache_read_tokens 与 cache_write_tokens
# ---------------------------------------------------------------------------


def calc_context_tokens(
    input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int = 0,
) -> int:
    """单步上下文窗口总输入 Token = input + cache_read + cache_write。"""
    return max(0, int(input_tokens)) + max(0, int(cache_read_tokens)) + max(0, int(cache_write_tokens))


def calc_billed_tokens(
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
) -> int:
    """单步实付计费总 Token = input + cache_read + cache_write + output。"""
    return calc_context_tokens(input_tokens, cache_read_tokens, cache_write_tokens) + max(0, int(output_tokens))


def calc_cache_hit_rate(
    input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int = 0,
) -> float:
    """缓存命中率 = cache_read / (input + cache_read + cache_write)，无输入返回 0.0。"""
    denom = calc_context_tokens(input_tokens, cache_read_tokens, cache_write_tokens)
    if denom <= 0:
        return 0.0
    return round(min(1.0, max(0.0, max(0, int(cache_read_tokens)) / denom)), 6)


def resolve_context_window(model: str | None, observed_tokens: int = 0) -> tuple[int, int | None]:
    """根据模型名返回实际可用的最大上下文窗口 (contextWindow, compactionLineTokens)。

    Antigravity 中 Gemini 4（Neon / Carbon / Hydrogen）实际有效上限约 512K 触发压缩，
    直接以 512,000 作为满额窗口展示；压缩临界瞬时小幅超出（<= 600K）不跳变至 1M。
    """
    m = (model or "").strip().lower()
    window = 200_000
    compaction_line: int | None = None

    if m.startswith("gemini-4-"):
        window = 512_000
    elif m.startswith("gemini-3") or m.startswith("gemini-2.5") or m.startswith("gemini-"):
        window = 1_000_000
    elif m.startswith("claude-"):
        window = 1_000_000 if "1m" in m else 200_000
    elif m.startswith("gpt-4.1"):
        window = 1_000_000
    elif m.startswith("gpt-4o"):
        window = 128_000
    elif m.startswith("gpt-5") or m.startswith("o3") or m.startswith("o4"):
        window = 200_000

    if observed_tokens > window:
        if window == 512_000 and observed_tokens <= 600_000:
            pass
        else:
            window = max(1_000_000, observed_tokens)
    return window, compaction_line


# ---------------------------------------------------------------------------
# 枚举与字面量类型
# ---------------------------------------------------------------------------

ContextEventKind = Literal[
    "model_switch",
    "skill_load",
    "subagent_spawn",
    "subagent_msg",
    "step_plan_update",
    "ask_user",
    "stop_event",
    "suspected_compaction",
]

CommandStatus = Literal["running", "completed", "failed", "killed"]

FleetMessageKind = Literal["invoke", "send_message", "swarm_brief", "subagent_reply"]

OverviewRangePreset = Literal["today", "7d", "30d", "1y", "custom"]
DefaultRangePreset = Literal["today", "7d", "30d", "1y"]
OverviewSortMode = Literal["recent", "tokens", "context"]


# ---------------------------------------------------------------------------
# 核心数据结构（5 个业务实体 + 1 个设置实体）
# ---------------------------------------------------------------------------


def empty_token_parts() -> dict[str, int]:
    """返回全 0 的 7 桶字典。"""
    return {k: 0 for k in TOKEN_BUCKETS}


@dataclass
class TallyEntry:
    n: int = 0
    last: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"n": self.n, "last": self.last}


@dataclass
class SessionHead:
    """实体 1：单会话头快照（持久化至 64 分片 JSON）。"""

    conversationId: str
    parentConversationId: str | None = None
    rootConversationId: str | None = None
    projectId: str | None = None
    workspacePath: str | None = None
    projectName: str = "未分组工作区"
    title: str = ""
    runState: str = "RUN_STATE_IDLE"
    createdAt: str = ""
    updatedAt: str = ""

    # 增量断点与文件指纹
    transcriptPath: str = ""
    fileSizeBytes: int = 0
    fileMtimeMs: int = 0
    parsedByteOffset: int = 0
    firstStepIndex: int = -1
    lastStepIndex: int = -1
    hookByteOffset: int = 0
    detailRev: str = "r1-0"
    schemaVersion: int = SCHEMA_VERSION

    # 上下文与累计指标
    currentModel: str = ""
    contextWindow: int = 200_000
    compactionLineTokens: int | None = None
    firstContextTokens: int = 0
    currentContextTokens: int = 0
    estBaseOverheadTokens: int = 0
    currentBreakdown: dict[str, int] = field(default_factory=empty_token_parts)
    billedParts: dict[str, int] = field(default_factory=empty_token_parts)

    totalSteps: int = 0
    totalTurns: int = 0
    humanInputs: int = 0
    toolCalls: int = 0
    totalInputTokens: int = 0
    totalCacheReadTokens: int = 0
    totalCacheWriteTokens: int = 0
    totalOutputTokens: int = 0
    totalBilledTokens: int = 0
    cacheHitRate: float = 0.0

    # 累计模型耗时（仅总计与计次；不含工具耗时、不含活跃时长）
    modelLatencyTotalMs: int = 0
    modelLatencyCount: int = 0
    latencySource: Literal["hook_exact", "none"] = "none"

    lastTerminationReason: str | None = None
    isSubagent: bool = False
    isForkedSubagent: bool = False
    isSideQuestion: bool = False
    isDeleted: bool = False
    subagentRole: str | None = None
    subagentTypeName: str | None = None
    workspaceMode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ActivityDay:
    """实体 2：按日活动账本（单会话最多 400 天，不含费用与活跃时长）。"""

    dayKey: str  # 本地时区 YYYY-MM-DD
    tokens: int = 0
    inputTokens: int = 0
    cacheReadTokens: int = 0
    cacheWriteTokens: int = 0
    outputTokens: int = 0
    requests: int = 0
    turns: int = 0
    toolCalls: int = 0
    tokenParts: dict[str, int] = field(default_factory=empty_token_parts)
    skills: dict[str, dict[str, Any]] = field(default_factory=dict)  # name -> {n, last}
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)   # name -> {n, last}
    cmds: dict[str, dict[str, Any]] = field(default_factory=dict)    # program -> {n, last}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ContextEvent:
    """实体 3：上下文事件记录（单会话上限 400 条）。"""

    seq: int
    stepIndex: int
    time: str
    kind: ContextEventKind
    name: str
    deltaTokens: int | None = None
    count: int = 1
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CommandExecution:
    """实体 4：终端命令执行记录。"""

    seq: int
    stepIndex: int
    toolCallId: str
    tool: str
    cmd: str
    program: str
    startedAt: str
    endedAt: str | None = None
    durationMs: int | None = None
    status: CommandStatus = "completed"
    exitCode: int | None = None
    bypassSandbox: bool = False
    isDaemon: bool = False
    isError: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FleetMember:
    """实体 5a：Fleet 家族成员节点。"""

    conversationId: str
    parentId: str | None
    role: str
    typeName: str
    model: str
    workspaceMode: str
    runState: str
    steps: int
    contextUsedTokens: int
    contextWindow: int
    totalTokens: int
    inputTokens: int
    cacheReadTokens: int
    cacheWriteTokens: int
    outputTokens: int
    cacheHitRate: float
    modelLatencyTotalMs: int
    modelLatencyCount: int
    isRoot: bool = False
    killed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FleetEdge:
    """实体 5b：Fleet 父子派生边。"""

    fromId: str
    toId: str
    spawnStepIndex: int
    spawnTime: str
    role: str
    promptPreview: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FleetMessage:
    """实体 5c：Fleet 跨 Agent 协作消息。"""

    seq: int
    time: str
    fromId: str
    toId: str
    kind: FleetMessageKind
    previewText: str
    fromRole: str = ""
    toRole: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FleetSnapshot:
    """实体 5：完整 Fleet 家族快照。"""

    rootConversationId: str
    swarmTitle: str | None = None
    source: Literal["conversation_service", "local_files", "hybrid"] = "local_files"
    members: list[FleetMember] = field(default_factory=list)
    edges: list[FleetEdge] = field(default_factory=list)
    messages: list[FleetMessage] = field(default_factory=list)
    familyTotals: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rootConversationId": self.rootConversationId,
            "swarmTitle": self.swarmTitle,
            "source": self.source,
            "members": [m.to_dict() for m in self.members],
            "edges": [e.to_dict() for e in self.edges],
            "messages": [msg.to_dict() for msg in self.messages],
            "familyTotals": self.familyTotals,
        }


@dataclass
class PluginSettings:
    """实体 6：用户显示偏好配置（落盘于 settings.json）。"""

    defaultOverviewRange: DefaultRangePreset = "7d"
    defaultOverviewSort: OverviewSortMode = "recent"

    def normalized(self) -> PluginSettings:
        rng: DefaultRangePreset = (
            self.defaultOverviewRange
            if self.defaultOverviewRange in ("today", "7d", "30d", "1y")
            else "7d"
        )
        srt: OverviewSortMode = (
            self.defaultOverviewSort
            if self.defaultOverviewSort in ("recent", "tokens", "context")
            else "recent"
        )
        return PluginSettings(
            defaultOverviewRange=rng,
            defaultOverviewSort=srt,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.normalized())


@dataclass
class StoredSessionRecord:
    """单会话写入 64 分片 JSON 的完整物化记录。"""

    head: SessionHead
    days: dict[str, ActivityDay] = field(default_factory=dict)
    events: list[ContextEvent] = field(default_factory=list)
    commands: list[CommandExecution] = field(default_factory=list)
    fleetEdges: list[FleetEdge] = field(default_factory=list)
    fleetMessages: list[FleetMessage] = field(default_factory=list)
    childIds: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "head": self.head.to_dict(),
            "days": {k: v.to_dict() for k, v in self.days.items()},
            "events": [e.to_dict() for e in self.events],
            "commands": [c.to_dict() for c in self.commands],
            "fleetEdges": [e.to_dict() for e in self.fleetEdges],
            "fleetMessages": [m.to_dict() for m in self.fleetMessages],
            "childIds": list(self.childIds),
        }
