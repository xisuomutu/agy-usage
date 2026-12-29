import type { FleetSnapshot, SessionViewData } from '../contracts';
import type { AppStore } from '../state/store';
import { esc, escAttr } from '../utils/dom';
import {
  formatDurationMs,
  formatExactInt,
  formatPercent,
  formatRunState,
  formatTerminationReason,
  formatTokens,
  todayIsoDate,
} from '../utils/format';
import { renderContextWindowBar, renderTokenPartsBar } from './charts';
import { renderFleetSection } from './fleetView';

function renderStaleBanner(errorMessage: string | null, retryAction: string): string {
  return `<div class="stale-banner" role="status">
    <div class="stale-banner-text">
      <strong>数据刷新失败</strong>
      <span>${esc(errorMessage || '已保留最近成功快照，界面未清空')}</span>
    </div>
    <button type="button" class="btn btn-xs btn-secondary" data-action="${escAttr(retryAction)}">重试</button>
  </div>`;
}

function localDayOfIso(iso: string | null | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function renderContextStatsSection(session: SessionViewData, fleet: FleetSnapshot | null): string {
  const { head, tokenStats, modelLatency } = session;
  const runInfo = formatRunState(head.runState);
  const hasFleet = Boolean(fleet && fleet.members.length > 1);
  const ft = hasFleet ? fleet!.familyTotals : null;

  const totalBilledTokens = ft ? ft.totalBilledTokens : tokenStats.billedTokens;
  const toolCalls = ft?.toolCalls !== undefined ? ft.toolCalls : head.toolCalls;
  const cacheHitRate = ft ? ft.cacheHitRate : tokenStats.cacheHitRate;

  let todayBilledDisplay = '—';
  let todayMutedClass = '';
  const rawToday = ft ? ft.todayBilledTokens : tokenStats.todayBilledTokens;
  if (typeof rawToday === 'number' && Number.isFinite(rawToday)) {
    todayBilledDisplay = formatTokens(rawToday);
  } else {
    // 兼容旧版尚未重启的 Sidecar 后端：仅当会话明确属于今日或明确早于今日时兜底，避免跨天会话误估
    const today = todayIsoDate();
    const createdDay = localDayOfIso(head.createdAt);
    const updatedDay = localDayOfIso(head.updatedAt);
    if (updatedDay && updatedDay < today) {
      todayBilledDisplay = '0';
    } else if (createdDay && createdDay === today) {
      todayBilledDisplay = formatTokens(totalBilledTokens);
    } else {
      todayMutedClass = ' is-muted';
    }
  }

  let latencyPrimary = '—';
  let latencySub = '历史会话暂无耗时记录';
  let latencyClass = ' is-muted';
  if (ft && (ft.modelLatencyCount ?? 0) > 0 && (ft.modelLatencyTotalMs ?? 0) > 0) {
    const cnt = ft.modelLatencyCount!;
    const totalMs = ft.modelLatencyTotalMs!;
    latencyPrimary = formatDurationMs(totalMs);
    latencySub = `均值 ${formatDurationMs(totalMs / cnt)} · ${formatExactInt(cnt)} 次`;
    latencyClass = '';
  } else if (modelLatency.source === 'hook_exact' && modelLatency.count > 0) {
    latencyPrimary = formatDurationMs(modelLatency.totalMs);
    latencySub = `均值 ${formatDurationMs(modelLatency.avgMs)} · ${formatExactInt(modelLatency.count)} 次`;
    latencyClass = '';
  }

  const termLabel = formatTerminationReason(head.lastTerminationReason);
  let termBadge = '';
  if (runInfo.tone !== 'running' && termLabel && termLabel !== '正常结束') {
    const termClass =
      termLabel === '异常停止' || termLabel === '超时停止'
        ? 'badge-danger'
        : termLabel === '已取消' || termLabel === '达到上限'
          ? 'badge-warning'
          : 'badge-muted';
    termBadge = `<span class="badge ${termClass}">${esc(termLabel)}</span>`;
  }
  const sideQuestionCount = fleet
    ? fleet.members.filter((m) => m.typeName === 'side_question').length
    : 0;
  const agentMemberCount = fleet ? fleet.members.length - sideQuestionCount : 0;
  const fleetBadges: string[] = [];
  if (agentMemberCount > 1) {
    fleetBadges.push(`<span class="badge badge-teal">团队 ${esc(agentMemberCount)} 成员</span>`);
  }
  if (sideQuestionCount > 0) {
    fleetBadges.push(`<span class="badge badge-purple">分支问题 ${esc(sideQuestionCount)}</span>`);
  }
  const fleetBadge = fleetBadges.join('');

  return `<section class="card" aria-label="核心指标">
    <div class="card-header card-header-wrap">
      <div class="card-title-group">
        <h2 class="card-title">核心指标</h2>
        <span class="state-pill tone-${escAttr(runInfo.tone)}">
          <span class="state-dot"></span>${esc(runInfo.label)}
        </span>
        ${termBadge}
        ${fleetBadge}
      </div>
      <span class="model-label-mono">${esc(head.currentModel || '未知模型')}</span>
    </div>
    <div class="card-body">
      <div class="stat-grid stat-grid-5">
        <div class="stat-tile stat-tile-half is-hero" style="--enter-i:0">
          <div class="stat-label">总消耗 Token</div>
          <div class="stat-value" data-count-up="">${esc(formatTokens(totalBilledTokens))}</div>
        </div>
        <div class="stat-tile stat-tile-half is-hero${todayMutedClass}" style="--enter-i:1">
          <div class="stat-label">今日消耗 Token</div>
          <div class="stat-value" data-count-up="">${esc(todayBilledDisplay)}</div>
        </div>
        <div class="stat-tile stat-tile-third is-compact" style="--enter-i:2">
          <div class="stat-label">工具调用</div>
          <div class="stat-value" data-count-up="">${esc(formatExactInt(toolCalls))}</div>
        </div>
        <div class="stat-tile stat-tile-third is-compact" style="--enter-i:3">
          <div class="stat-label">缓存命中率</div>
          <div class="stat-value is-emerald" data-count-up="">${esc(formatPercent(cacheHitRate))}</div>
        </div>
        <div class="stat-tile stat-tile-third is-compact stat-tile-wide${latencyClass}" style="--enter-i:4">
          <div class="stat-label">累计模型耗时</div>
          <div class="stat-value">${esc(latencyPrimary)}</div>
          <div class="stat-sub">${esc(latencySub)}</div>
        </div>
      </div>
    </div>
  </section>`;
}

function renderTokenStatsSection(session: SessionViewData, fleet: FleetSnapshot | null): string {
  const hasFleet = Boolean(fleet && fleet.members.length > 1);
  const ft = hasFleet ? fleet!.familyTotals : null;

  const billedTokens = ft ? ft.totalBilledTokens : session.tokenStats.billedTokens;
  const inputTokens = ft ? ft.totalInputTokens : session.tokenStats.inputTokens;
  const cacheReadTokens = ft ? ft.totalCacheReadTokens : session.tokenStats.cacheReadTokens;
  const cacheWriteTokens = ft ? ft.totalCacheWriteTokens : session.tokenStats.cacheWriteTokens;
  const outputTokens = ft ? ft.totalOutputTokens : session.tokenStats.outputTokens;
  const billedParts = ft?.billedParts ?? session.tokenStats.billedParts;

  return `<section class="card" aria-label="Token 组成">
    <div class="card-header">
      <div class="card-title-group">
        <h2 class="card-title">Token 组成</h2>
      </div>
    </div>
    <div class="card-body">
      <div class="token-kv-row">
        <div class="token-kv" style="--enter-i:0">
          <span class="token-kv-label">实付新增输入</span>
          <strong class="token-kv-val" data-count-up="">${esc(formatTokens(inputTokens))}</strong>
        </div>
        <div class="token-kv" style="--enter-i:1">
          <span class="token-kv-label">缓存读取</span>
          <strong class="token-kv-val is-emerald" data-count-up="">${esc(formatTokens(cacheReadTokens))}</strong>
        </div>
        ${
          cacheWriteTokens > 0
            ? `<div class="token-kv" style="--enter-i:2">
                <span class="token-kv-label">缓存写入</span>
                <strong class="token-kv-val" data-count-up="">${esc(formatTokens(cacheWriteTokens))}</strong>
              </div>`
            : ''
        }
        <div class="token-kv" style="--enter-i:${cacheWriteTokens > 0 ? 3 : 2}">
          <span class="token-kv-label">模型输出</span>
          <strong class="token-kv-val" data-count-up="">${esc(formatTokens(outputTokens))}</strong>
        </div>
      </div>
      ${renderTokenPartsBar(billedParts, { totalOverride: billedTokens })}
    </div>
  </section>`;
}

function renderCurrentContextSection(session: SessionViewData): string {
  const c = session.currentContext;
  const pct = c.contextWindow > 0 ? (c.usedTokens / c.contextWindow) * 100 : c.percent;
  const ctxTone = pct >= 85 ? 'is-danger' : pct >= 75 ? 'is-warning' : 'is-ok';
  const baseOverhead = session.head.estBaseOverheadTokens;

  return `<section class="card" aria-label="当前上下文窗口">
    <div class="card-header card-header-wrap">
      <div class="card-title-group">
        <h2 class="card-title">当前上下文窗口</h2>
      </div>
      <div class="ctx-ratio-badge">
        <strong data-count-up="">${esc(formatTokens(c.usedTokens))}</strong>
        <span class="meta-subtle">/ ${esc(formatTokens(c.contextWindow))}</span>
        <span class="ctx-pct-pill ${ctxTone}" data-count-up="">${esc(formatPercent(pct, true))}</span>
      </div>
    </div>
    <div class="card-body">
      ${renderContextWindowBar(c.usedTokens, c.contextWindow, c.compactionLineTokens)}
      ${
        baseOverhead > 0
          ? `<div class="meta-hint">首轮静态基座估算（系统提示词与工具定义）：约 ${esc(formatTokens(baseOverhead))}</div>`
          : ''
      }
      <div class="sub-section-label">上下文占比(估算)</div>
      ${renderTokenPartsBar(c.parts, { compact: true, totalOverride: c.usedTokens })}
    </div>
  </section>`;
}

export function renderAuxSessionView(store: AppStore): string {
  const key = store.sessionKey();
  const painted = store.sessionRes.getPainted(key);
  const fleetPainted = store.fleetRes.getPainted(store.fleetKey());

  if (!painted.data) {
    if (painted.pending) {
      return `<div class="card"><div class="loading-block"><span class="inline-spinner"></span> 正在加载当前会话统计…</div></div>`;
    }
    if (painted.error) {
      return `${renderStaleBanner(painted.errorMessage, 'retry-session')}
      <div class="card"><div class="empty-block">无法加载会话统计数据，请检查本地轨迹目录或点击重试。</div></div>`;
    }
    return `<div class="card">
      <div class="empty-block">
        <div class="empty-title">暂未发现可观测会话</div>
        <div class="empty-desc">在 Antigravity 中开始对话后，本面板将自动展示该会话的 Token、当前上下文窗口与编队统计。</div>
      </div>
    </div>`;
  }

  const session = painted.data;
  const fleet = fleetPainted.data && fleetPainted.data.members.length > 1 ? fleetPainted.data : null;
  const staleHtml = painted.error ? renderStaleBanner(painted.errorMessage, 'retry-session') : '';

  return `<div class="view-stack${painted.error ? ' is-stale-surface' : ''}">
    ${staleHtml}
    ${renderContextStatsSection(session, fleet)}
    ${renderTokenStatsSection(session, fleet)}
    ${renderCurrentContextSection(session)}
    ${renderFleetSection(fleet)}
  </div>`;
}
