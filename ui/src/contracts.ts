/**
 * 前后端共享数据契约（与 src/agy_usage/contracts.py 1:1 严格对齐）。
 * 严禁引入已裁剪功能字段（费用/单价/汇率、活跃时长/工具耗时、搜索框、归档筛选、会话跳转）；
 * 日历热力图仅统计纯计费 Token 消耗分布（不含费用、不含活跃时长）。
 */

export const PLUGIN_NAME = 'agy-usage';
export const PLUGIN_DISPLAY_NAME = '用量统计';
export const APP_RESOURCE_URI = 'ui://agy-usage/app.html';

export const TOKEN_BUCKETS = [
  'base',
  'user',
  'skill_inject',
  'tool_calls',
  'thinking',
  'answers',
  'unattributed',
] as const;

export type TokenBucketKey = (typeof TOKEN_BUCKETS)[number];
export type TokenParts7 = Record<TokenBucketKey, number>;

export type ContextEventKind =
  | 'model_switch'
  | 'skill_load'
  | 'subagent_spawn'
  | 'subagent_msg'
  | 'step_plan_update'
  | 'ask_user'
  | 'stop_event'
  | 'suspected_compaction';

export type CommandStatus = 'running' | 'completed' | 'failed' | 'killed';
export type FleetMessageKind = 'invoke' | 'send_message' | 'swarm_brief' | 'subagent_reply';

export type DefaultRangePreset = 'today' | '7d' | '30d' | '1y';
export type OverviewRangePreset = DefaultRangePreset | 'custom';
export type OverviewSortMode = 'recent' | 'tokens' | 'context';

export interface PluginSettings {
  defaultOverviewRange: DefaultRangePreset;
  defaultOverviewSort: OverviewSortMode;
}

export interface SessionHead {
  conversationId: string;
  parentConversationId: string | null;
  rootConversationId: string | null;
  projectId: string | null;
  workspacePath: string | null;
  projectName: string;
  title: string;
  runState: string;
  createdAt: string;
  updatedAt: string;
  transcriptPath: string;
  fileSizeBytes: number;
  fileMtimeMs: number;
  parsedByteOffset: number;
  firstStepIndex?: number;
  lastStepIndex: number;
  hookByteOffset: number;
  detailRev: string;
  schemaVersion: number;
  currentModel: string;
  contextWindow: number;
  compactionLineTokens: number | null;
  firstContextTokens?: number;
  currentContextTokens: number;
  estBaseOverheadTokens: number;
  currentBreakdown: TokenParts7;
  billedParts: TokenParts7;
  totalSteps: number;
  totalTurns: number;
  humanInputs: number;
  toolCalls: number;
  totalInputTokens: number;
  totalCacheReadTokens: number;
  totalCacheWriteTokens: number;
  totalOutputTokens: number;
  totalBilledTokens: number;
  cacheHitRate: number;
  modelLatencyTotalMs: number;
  modelLatencyCount: number;
  latencySource: 'hook_exact' | 'none';
  lastTerminationReason: string | null;
  isSubagent: boolean;
  isForkedSubagent: boolean;
  isSideQuestion?: boolean;
  isDeleted?: boolean;
  subagentRole: string | null;
  subagentTypeName: string | null;
  workspaceMode: string | null;
}

export interface SessionOption {
  conversationId: string;
  title: string;
  projectName: string;
  updatedAt: string;
  currentModel: string;
  totalBilledTokens: number;
  currentContextTokens: number;
  runState: string;
  isSubagent: boolean;
  hasFleet: boolean;
}

export interface ContextEvent {
  seq: number;
  stepIndex: number;
  time: string;
  kind: ContextEventKind;
  name: string;
  deltaTokens: number | null;
  count: number;
  detail: string;
}

export interface CommandExecution {
  seq: number;
  stepIndex: number;
  toolCallId: string;
  tool: string;
  cmd: string;
  program: string;
  startedAt: string;
  endedAt: string | null;
  durationMs: number | null;
  status: CommandStatus;
  exitCode: number | null;
  bypassSandbox: boolean;
  isDaemon: boolean;
  isError: boolean;
}

export interface ProgramCount {
  program: string;
  count: number;
}

export interface SessionViewData {
  head: SessionHead;
  tokenStats: {
    inputTokens: number;
    cacheReadTokens: number;
    cacheWriteTokens: number;
    outputTokens: number;
    billedTokens: number;
    todayBilledTokens?: number;
    cacheHitRate: number;
    billedParts: TokenParts7;
  };
  currentContext: {
    usedTokens: number;
    contextWindow: number;
    percent: number;
    compactionLineTokens: number | null;
    parts: TokenParts7;
  };
  modelLatency: {
    totalMs: number;
    avgMs: number | null;
    count: number;
    source: 'hook_exact' | 'none';
  };
  contextEvents: {
    total: number;
    kindCounts: Record<string, number>;
    items: ContextEvent[];
  };
  commandSummary: {
    totalCount: number;
    failedCount: number;
    runningCount: number;
    programDistribution: ProgramCount[];
    recentItems: CommandExecution[];
  };
  hasFleet: boolean;
  fleetMemberCount: number;
}

export interface SessionViewResponse {
  revision: string;
  unchanged: boolean;
  conversationId: string | null;
  sessions?: SessionOption[];
  session?: SessionViewData | null;
}

export interface CommandsPageResponse {
  revision: string;
  unchanged: boolean;
  conversationId: string;
  total: number;
  items: CommandExecution[];
  nextCursor: number | null;
  programDistribution: ProgramCount[];
}

export interface FleetMember {
  conversationId: string;
  parentId: string | null;
  role: string;
  typeName: string;
  model: string;
  workspaceMode: string;
  runState: string;
  steps: number;
  contextUsedTokens: number;
  contextWindow: number;
  totalTokens: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  cacheHitRate: number;
  modelLatencyTotalMs: number;
  modelLatencyCount: number;
  isRoot: boolean;
  killed: boolean;
}

export interface FleetEdge {
  fromId: string;
  toId: string;
  spawnStepIndex: number;
  spawnTime: string;
  role: string;
  promptPreview: string;
}

export interface FleetMessage {
  seq: number;
  time: string;
  fromId: string;
  toId: string;
  kind: FleetMessageKind;
  previewText: string;
  fromRole: string;
  toRole: string;
}

export interface FleetMemberShare {
  conversationId: string;
  role: string;
  totalTokens: number;
  sharePercent: number;
}

export interface FleetFamilyTotals {
  totalBilledTokens: number;
  todayBilledTokens?: number;
  totalInputTokens: number;
  totalCacheReadTokens: number;
  totalCacheWriteTokens: number;
  totalOutputTokens: number;
  cacheHitRate: number;
  billedParts?: TokenParts7;
  totalTurns?: number;
  totalSteps?: number;
  humanInputs?: number;
  toolCalls?: number;
  modelLatencyTotalMs?: number;
  modelLatencyCount?: number;
  memberShares: FleetMemberShare[];
}

export interface FleetSnapshot {
  rootConversationId: string;
  swarmTitle: string | null;
  source: 'conversation_service' | 'local_files' | 'hybrid';
  members: FleetMember[];
  edges: FleetEdge[];
  messages: FleetMessage[];
  familyTotals: FleetFamilyTotals;
}

export interface FleetResponse {
  revision: string;
  unchanged: boolean;
  rootConversationId: string;
  fleet?: FleetSnapshot;
}

export interface OverviewKpi {
  totalSessions: number;
  totalFamilies: number;
  totalBilledTokens: number;
  totalInputTokens: number;
  totalCacheReadTokens: number;
  totalCacheWriteTokens: number;
  totalOutputTokens: number;
  cacheHitRate: number;
  totalTurns: number;
  totalToolCalls: number;
  todayBilledTokens?: number;
  todayInputTokens?: number;
  todayCacheReadTokens?: number;
  todayCacheWriteTokens?: number;
  todayOutputTokens?: number;
  todayTurns?: number;
}

export interface DailyTokenPoint {
  dayKey: string;
  tokens: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  requests: number;
  turns: number;
}

export interface HeatmapDayPoint {
  dayKey: string;
  tokens: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  turns: number;
}

export interface TokenHeatmapData {
  startDate: string;
  endDate: string;
  maxDailyTokens: number;
  totalTokens: number;
  activeDays: number;
  days: HeatmapDayPoint[];
}

export interface RankingItem {
  name: string;
  count: number;
  sessionCount: number;
  lastUsed: string;
}

export interface ProjectTokenShare {
  projectName: string;
  billedTokens: number;
  sessionCount: number;
  familyCount: number;
  sharePercent: number;
}

export interface OverviewSessionCard {
  conversationId: string;
  title: string;
  projectName: string;
  workspacePath: string | null;
  currentModel: string;
  updatedAt: string;
  createdAt: string;
  familyBilledTokens: number;
  familyTurns: number;
  familyToolCalls: number;
  familyCacheHitRate: number;
  currentContextTokens: number;
  contextWindow: number;
  fleetMemberCount: number;
  runState: string;
}

export interface TodaySessionItem {
  conversationId: string;
  title: string;
  projectName: string;
  currentModel: string;
  updatedAt: string;
  runState: string;
  fleetMemberCount: number;
  todayBilledTokens: number;
  todayInputTokens: number;
  todayCacheReadTokens: number;
  todayCacheWriteTokens: number;
  todayOutputTokens: number;
  todayCacheHitRate: number;
  todayTurns: number;
  todayToolCalls: number;
  currentContextTokens?: number;
  contextWindow?: number;
  sharePercent: number;
}

export interface TodayDetailData {
  dayKey: string;
  totalBilledTokens: number;
  deletedBilledTokens?: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  cacheHitRate: number;
  totalTurns: number;
  totalToolCalls: number;
  tokenParts: TokenParts7;
  projectBreakdown: ProjectTokenShare[];
  sessions: TodaySessionItem[];
}

export interface OverviewResponse {
  revision: string;
  unchanged: boolean;
  range?: {
    preset: OverviewRangePreset;
    startDate: string;
    endDate: string;
  };
  coverage?: {
    indexedSessions: number;
    totalSessions: number;
    backfilling: boolean;
    stale: boolean;
  };
  kpi?: OverviewKpi;
  daily7d?: DailyTokenPoint[];
  tokenHeatmap?: TokenHeatmapData;
  tokenParts?: TokenParts7;
  projectBreakdown?: ProjectTokenShare[];
  todayDetail?: TodayDetailData;
  rankings?: {
    skills: RankingItem[];
    tools: RankingItem[];
    commands: RankingItem[];
  };
  sessionsPage?: {
    total: number;
    nextCursor: number | null;
    items: OverviewSessionCard[];
    groupByProject: boolean;
    sortBy: OverviewSortMode;
  };
}

export interface EntrypointPayload {
  pluginName: string;
  displayName: string;
  version: string;
  activeConversationId: string | null;
  recentSessions: SessionOption[];
  settings: PluginSettings;
}

export interface SettingsResponse {
  settings: PluginSettings;
  storageStats: {
    dataDir: string;
    shardCount: number;
    indexedSessions: number;
    archivedDeletedSessions?: number;
    cacheBytes: number;
  };
}

export interface ClearCacheResponse {
  ok: boolean;
  clearedShards: number;
  clearedEvents: number;
}
