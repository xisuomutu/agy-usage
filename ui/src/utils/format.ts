import type {
  CommandStatus,
  ContextEventKind,
  FleetMessageKind,
  OverviewRangePreset,
  OverviewSortMode,
  TokenBucketKey,
} from '../contracts';

export interface BucketMeta {
  key: TokenBucketKey;
  label: string;
  shortLabel: string;
  color: string;
}

export const BUCKET_META: readonly BucketMeta[] = [
  { key: 'base', label: '系统基座', shortLabel: '基座', color: '#6b7c93' },
  { key: 'user', label: '用户消息', shortLabel: '用户', color: '#5b8def' },
  { key: 'skill_inject', label: '技能注入', shortLabel: '技能/注入', color: '#9b7bf7' },
  { key: 'tool_calls', label: '工具调用', shortLabel: '工具', color: '#e59a3c' },
  { key: 'thinking', label: '思考', shortLabel: '思考', color: '#2fb3a7' },
  { key: 'answers', label: '回答', shortLabel: '回答', color: '#34b37e' },
  { key: 'unattributed', label: '未归因', shortLabel: '未归因', color: '#9ca8b8' },
] as const;

export const EVENT_KIND_META: Record<ContextEventKind, { label: string; short: string; tone: string }> = {
  model_switch: { label: '模型切换', short: '模型切换', tone: 'info' },
  skill_load: { label: '技能加载', short: '技能加载', tone: 'purple' },
  subagent_spawn: { label: '子智能体派发', short: '派发子体', tone: 'teal' },
  subagent_msg: { label: '子智能体通信', short: '成员通信', tone: 'info' },
  step_plan_update: { label: '步骤计划', short: '步骤计划', tone: 'neutral' },
  ask_user: { label: '向用户提问', short: '用户提问', tone: 'amber' },
  stop_event: { label: '停止 / 报错', short: '停止报错', tone: 'danger' },
  suspected_compaction: { label: '压缩拐点', short: '压缩拐点', tone: 'warning' },
};

export const EVENT_KIND_ORDER: readonly ContextEventKind[] = [
  'model_switch',
  'skill_load',
  'subagent_spawn',
  'subagent_msg',
  'step_plan_update',
  'ask_user',
  'stop_event',
  'suspected_compaction',
];

export const FLEET_MSG_META: Record<FleetMessageKind, { label: string; tone: string }> = {
  invoke: { label: '任务派发', tone: 'teal' },
  swarm_brief: { label: '编队简报', tone: 'purple' },
  send_message: { label: '成员通信', tone: 'info' },
  subagent_reply: { label: '执行回报', tone: 'success' },
};

export const FLEET_LANE_COLORS = [
  '#34b37e',
  '#5b8def',
  '#9b7bf7',
  '#e59a3c',
  '#df6d9b',
  '#38a8c7',
  '#e07a52',
  '#8eb84e',
] as const;

export function laneColorAt(index: number): string {
  return FLEET_LANE_COLORS[Math.abs(index) % FLEET_LANE_COLORS.length] ?? '#34b37e';
}

export function formatTokens(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return '0';
  const abs = Math.abs(n);
  const sign = n < 0 ? '-' : '';
  if (abs >= 1_000_000_000) {
    const millions = abs / 1_000_000;
    return `${sign}${millions.toLocaleString('en-US', {
      minimumFractionDigits: 1,
      maximumFractionDigits: 1,
    })}M`;
  }
  if (abs >= 1_000_000) return `${sign}${(abs / 1_000_000).toFixed(2)}M`;
  if (abs >= 10_000) return `${sign}${(abs / 1_000).toFixed(1)}K`;
  if (abs >= 1_000) return `${sign}${(abs / 1_000).toFixed(2)}K`;
  return `${sign}${Math.round(abs).toLocaleString('en-US')}`;
}

export function formatExactInt(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return '0';
  return Math.round(n).toLocaleString('en-US');
}

export function formatPercent(ratio: number | null | undefined, isAlreadyPct = false): string {
  if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return '0%';
  const pct = isAlreadyPct ? ratio : ratio * 100;
  if (pct <= 0) return '0%';
  if (pct >= 100) return '100%';
  if (pct < 1) return `${pct.toFixed(1)}%`;
  return `${pct.toFixed(1)}%`;
}

export function formatWholePercent(pct: number | null | undefined): string {
  if (pct === null || pct === undefined || !Number.isFinite(pct)) return '0%';
  return `${Math.round(Math.min(100, Math.max(0, pct)))}%`;
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(sec >= 10 ? 1 : 2)}s`;
  const m = Math.floor(sec / 60);
  const remSec = Math.round(sec % 60);
  if (m < 60) return remSec > 0 ? `${m}m ${remSec}s` : `${m}m`;
  const h = Math.floor(m / 60);
  const remM = m % 60;
  return `${h}h ${remM}m`;
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const mon = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `${mon}-${day} ${hh}:${mm}`;
}

export function formatRelativeTime(iso: string | null | undefined, nowMs = Date.now()): string {
  if (!iso) return '未知';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return iso;
  const diffSec = Math.round((nowMs - t) / 1000);
  if (diffSec < 15) return '刚刚';
  if (diffSec < 60) return `${diffSec} 秒前`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} 分钟前`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr} 小时前`;
  const diffDay = Math.floor(diffHr / 24);
  if (diffDay < 30) return `${diffDay} 天前`;
  return formatDateTime(iso);
}

export function formatRunState(runState: string, killed = false): { label: string; tone: 'running' | 'idle' | 'ended' | 'error' } {
  if (killed) return { label: '已终止', tone: 'ended' };
  const s = (runState || '').toUpperCase();
  if (s.includes('RUNNING') || s.includes('WORKING') || s.includes('ALIVE')) {
    return { label: '运行中', tone: 'running' };
  }
  if (s.includes('ERROR') || s.includes('FAIL')) {
    return { label: '异常', tone: 'error' };
  }
  if (s.includes('CANCEL') || s.includes('STOP') || s.includes('DONE') || s.includes('KILL')) {
    return { label: '已结束', tone: 'ended' };
  }
  return { label: '空闲', tone: 'idle' };
}

export function formatTerminationReason(reason: string | null | undefined): string {
  const raw = (reason || '').trim();
  if (!raw) return '';
  const upper = raw.toUpperCase();
  switch (upper) {
    case 'NO_TOOL_CALL':
    case 'END_TURN':
    case 'STOP':
    case 'STOP_SEQUENCE':
    case 'COMPLETED':
    case 'DONE':
      return '正常结束';
    case 'CANCELED':
    case 'CANCELLED':
    case 'USER_CANCEL':
    case 'USER_CANCELED':
    case 'USER_INTERRUPT':
    case 'ABORTED':
      return '已取消';
    case 'MAX_TURNS':
    case 'MAX_STEPS':
    case 'MAX_TOKENS':
    case 'LENGTH':
      return '达到上限';
    case 'ERROR':
    case 'FAILED':
    case 'MODEL_ERROR':
    case 'TOOL_ERROR':
    case 'INTERNAL_ERROR':
      return '异常停止';
    case 'TIMEOUT':
    case 'DEADLINE_EXCEEDED':
      return '超时停止';
    case 'PAUSED':
    case 'WAITING':
    case 'WAIT':
      return '等待中';
    default:
      if (/^[A-Z0-9_]+$/.test(upper)) {
        return '已停止';
      }
      return raw;
  }
}

export function formatWorkspaceMode(mode: string | null | undefined): string {
  const m = (mode || '').trim().toLowerCase();
  if (m === 'share') return '共享副本';
  if (m === 'branch') return '独立分支';
  return mode || '';
}

export function formatCommandStatus(status: CommandStatus): { label: string; tone: string } {
  switch (status) {
    case 'completed':
      return { label: '成功', tone: 'success' };
    case 'failed':
      return { label: '失败', tone: 'danger' };
    case 'running':
      return { label: '运行中', tone: 'info' };
    case 'killed':
      return { label: '已终止', tone: 'warning' };
    default:
      return { label: status, tone: 'neutral' };
  }
}

export function formatRangeLabel(preset: OverviewRangePreset): string {
  switch (preset) {
    case 'today':
      return '今天';
    case '7d':
      return '近 7 天';
    case '30d':
      return '近 30 天';
    case '1y':
      return '近一年';
    case 'custom':
      return '自定义';
  }
}

export function formatSortLabel(sort: OverviewSortMode): string {
  switch (sort) {
    case 'recent':
      return '最近使用';
    case 'tokens':
      return 'Token 总量';
    case 'context':
      return '最近使用';
  }
}

export function formatDayShort(dayKey: string): string {
  const m = /^\d{4}-(\d{2})-(\d{2})$/.exec(dayKey);
  if (m) return `${m[1]}-${m[2]}`;
  return dayKey;
}

export function todayIsoDate(): string {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

export function daysAgoIsoDate(days: number): string {
  const now = new Date();
  const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - days);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

export function shortId(id: string): string {
  if (!id) return '';
  return id.length > 8 ? id.slice(0, 8) : id;
}
