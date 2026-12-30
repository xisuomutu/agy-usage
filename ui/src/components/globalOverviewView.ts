import type {
  OverviewRangePreset,
  OverviewSessionCard,
  OverviewSortMode,
  ProjectTokenShare,
} from '../contracts';
import type { AppStore, OverviewState } from '../state/store';
import { clamp, esc, escAttr } from '../utils/dom';
import {
  formatDateTime,
  formatExactInt,
  formatPercent,
  formatRangeLabel,
  formatRunState,
  formatSortLabel,
  formatTokens,
  todayIsoDate,
} from '../utils/format';
import { renderDaily7dBarChart, renderProjectDonutSvg, renderTokenDonutSvg } from './charts';
import { computeActivityStats, renderTokenHeatmap } from './heatmap';
import { renderLocalCacheCard } from './settingsView';
import { renderTodaySection } from './todaySection';

const KPI_ICONS = {
  tokens: `<svg class="kpi-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.25 13.5 5.25 8 8.25 2.5 5.25 8 2.25Z" /><path d="M2.5 8.25 8 11.25 13.5 8.25" /><path d="M2.5 11 8 14 13.5 11" /></svg>`,
  today: `<svg class="kpi-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 1.75 3.5 9h4.25L7 14.25 12.5 7H8.25L9 1.75Z" /></svg>`,
  cache: `<svg class="kpi-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.25 11.75a5.5 5.5 0 1 1 9.5 0" /><path d="M8 9.25 10.6 6.4" /><circle cx="8" cy="9.25" r="0.9" fill="currentColor" stroke="none" /></svg>`,
  activity: `<svg class="kpi-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.25" y="3.25" width="11.5" height="10.5" rx="2" /><path d="M5.25 1.75v2.5" /><path d="M10.75 1.75v2.5" /><path d="M2.25 6.75h11.5" /><path d="m6 10.25 1.4 1.35L10.25 8.8" /></svg>`,
} as const;

function deriveProjectBreakdown(data: OverviewState): ProjectTokenShare[] {
  if (Array.isArray(data.projectBreakdown) && data.projectBreakdown.length > 0) {
    return data.projectBreakdown;
  }
  const items = data.sessionsPage?.items ?? [];
  if (items.length === 0) return [];
  const acc = new Map<string, { billedTokens: number; sessionCount: number; familyCount: number }>();
  for (const card of items) {
    const pname = card.projectName || '未分组项目';
    const prev = acc.get(pname);
    const sessions = Math.max(1, card.fleetMemberCount || 1);
    if (!prev) {
      acc.set(pname, { billedTokens: card.familyBilledTokens, sessionCount: sessions, familyCount: 1 });
    } else {
      prev.billedTokens += card.familyBilledTokens;
      prev.sessionCount += sessions;
      prev.familyCount += 1;
    }
  }
  const total = [...acc.values()].reduce((s, v) => s + v.billedTokens, 0);
  return [...acc.entries()]
    .map(([projectName, v]) => ({
      projectName,
      billedTokens: v.billedTokens,
      sessionCount: v.sessionCount,
      familyCount: v.familyCount,
      sharePercent: total > 0 ? Number(((v.billedTokens * 100) / total).toFixed(2)) : 0,
    }))
    .sort((a, b) => b.billedTokens - a.billedTokens || a.projectName.localeCompare(b.projectName));
}

function renderSessionCard(card: OverviewSessionCard, enterIndex: number): string {
  const runInfo = formatRunState(card.runState);
  const safeWin = card.contextWindow > 0 ? card.contextWindow : 200_000;
  const ctxPct = clamp((card.currentContextTokens / safeWin) * 100, 0, 100);
  const barTone = ctxPct >= 85 ? 'is-danger' : ctxPct >= 75 ? 'is-warning' : 'is-ok';

  // Note: Per design section 0.2, session cards are strictly read-only summary cards
  // with NO conversation:// navigation jump!
  return `<article class="session-card" style="--enter-i:${Math.min(enterIndex, 7)}" aria-label="${escAttr(card.title || '未命名会话')}">
    <div class="session-card-top">
      <div class="session-card-title-row">
        <span class="state-dot-inline tone-${escAttr(runInfo.tone)}" aria-label="${escAttr(runInfo.label)}"></span>
        <h4 class="session-card-title">${esc(card.title || '未命名会话')}</h4>
      </div>
      <span class="meta-subtle">${esc(formatDateTime(card.updatedAt))}</span>
    </div>
    <div class="session-card-tags">
      <span class="model-label-mono">${esc(card.currentModel || '未知模型')}</span>
      ${
        card.fleetMemberCount > 1
          ? `<span class="badge badge-teal">团队 ${esc(card.fleetMemberCount)} 成员</span>`
          : ''
      }
    </div>
    <div class="session-card-metrics">
      <div class="sc-metric">
        <span class="sc-metric-label">${card.fleetMemberCount > 1 ? '团队 Token' : '总 Token'}</span>
        <strong>${esc(formatTokens(card.familyBilledTokens))}</strong>
      </div>
      <div class="sc-metric">
        <span class="sc-metric-label">缓存命中</span>
        <strong class="is-emerald">${esc(formatPercent(card.familyCacheHitRate))}</strong>
      </div>
      <div class="sc-metric">
        <span class="sc-metric-label">轮次</span>
        <strong>${esc(formatExactInt(card.familyTurns))}</strong>
      </div>
      <div class="sc-metric">
        <span class="sc-metric-label">工具调用</span>
        <strong>${esc(formatExactInt(card.familyToolCalls))}</strong>
      </div>
    </div>
    <div class="session-card-ctx">
      <div class="mini-progress-track">
        <div class="mini-progress-fill ${barTone}" style="width:${ctxPct.toFixed(1)}%"></div>
      </div>
      <span class="sc-ctx-text">上下文 ${esc(formatTokens(card.currentContextTokens))} / ${esc(formatTokens(safeWin))} (${esc(formatPercent(ctxPct, true))})</span>
    </div>
  </article>`;
}

function renderSessionList(store: AppStore, overview: OverviewState): string {
  const page = overview.sessionsPage;
  const items = page?.items ?? [];
  const total = page?.total ?? items.length;
  const nextCursor = page?.nextCursor ?? null;

  const sortOptions: OverviewSortMode[] = ['recent', 'tokens'];
  const sortButtons = sortOptions
    .map(
      (mode) =>
        `<button type="button" class="seg-btn${store.sortBy === mode ? ' is-active' : ''}" data-action="set-overview-sort" data-sort="${escAttr(mode)}">${esc(formatSortLabel(mode))}</button>`,
    )
    .join('');

  let cardsHtml = '';
  if (items.length === 0) {
    cardsHtml = `<div class="empty-block">当前时间范围内暂无会话记录。</div>`;
  } else {
    const groups = new Map<string, OverviewSessionCard[]>();
    for (const card of items) {
      const pname = card.projectName || '未分组项目';
      const arr = groups.get(pname) ?? [];
      arr.push(card);
      groups.set(pname, arr);
    }

    let cardSeq = 0;
    cardsHtml = [...groups.entries()]
      .map(([projectName, groupCards]) => {
        const isCollapsed = store.collapsedProjects.has(projectName);
        const groupTokens = groupCards.reduce((sum, c) => sum + c.familyBilledTokens, 0);
        return `<div class="project-group">
          <button type="button" class="project-group-header" data-action="toggle-project-group" data-project="${escAttr(projectName)}" aria-expanded="${isCollapsed ? 'false' : 'true'}">
            <div class="project-group-left">
              <span class="project-chevron" aria-hidden="true">${isCollapsed ? '▸' : '▾'}</span>
              <strong class="project-group-name">${esc(projectName)}</strong>
              <span class="badge badge-muted">${esc(groupCards.length)} 会话</span>
            </div>
            <span class="meta-subtle">合计 ${esc(formatTokens(groupTokens))}</span>
          </button>
          ${
            isCollapsed
              ? ''
              : `<div class="session-cards-grid">${groupCards.map((c) => renderSessionCard(c, cardSeq++)).join('')}</div>`
          }
        </div>`;
      })
      .join('');
  }

  const loadMoreHtml =
    nextCursor !== null
      ? `<div class="load-more-row">
          <button type="button" class="btn btn-sm btn-secondary" data-action="load-more-overview" ${store.overviewLoadingMore ? 'disabled' : ''}>
            ${store.overviewLoadingMore ? '正在加载更多…' : `加载更多会话（已显示 ${items.length} / ${total}）`}
          </button>
        </div>`
      : '';

  return `<section class="card" aria-label="会话总览">
    <div class="card-header card-header-wrap">
      <div class="card-title-group">
        <h2 class="card-title">会话总览</h2>
      </div>
      <div class="session-list-controls">
        <div class="seg-group" data-seg-id="overview-sort" role="group" aria-label="排序方式">
          <span class="seg-slider" aria-hidden="true"></span>${sortButtons}
        </div>
      </div>
    </div>
    <div class="card-body" data-anim-scope="sessions">
      ${cardsHtml}
      ${loadMoreHtml}
    </div>
  </section>`;
}

export function renderGlobalOverviewView(store: AppStore): string {
  const key = store.overviewKey();
  const painted = store.overviewRes.getPainted(key);
  const data = painted.data;

  const rangePresets: OverviewRangePreset[] = ['7d', '30d', '1y'];
  const rangeBtns = rangePresets
    .map(
      (preset) =>
        `<button type="button" class="seg-btn${store.rangePreset === preset ? ' is-active' : ''}" data-action="set-overview-range" data-range="${escAttr(preset)}">${esc(formatRangeLabel(preset))}</button>`,
    )
    .join('');

  const rangeToolbar = `<div class="overview-toolbar">
    <div class="overview-toolbar-left">
      <div class="seg-group" data-seg-id="overview-range" role="group" aria-label="统计时间范围">
        <span class="seg-slider" aria-hidden="true"></span>${rangeBtns}
      </div>
    </div>
    <div class="overview-toolbar-right">
      <button type="button" class="btn btn-xs btn-secondary" data-action="refresh-overview" ${painted.manualPending ? 'disabled' : ''}>
        ${painted.manualPending ? '刷新中…' : '刷新总览'}
      </button>
    </div>
  </div>`;

  const staleHtml = painted.error
    ? `<div class="stale-banner" role="status">
          <div class="stale-banner-text">
            <strong>总览数据刷新失败</strong>
            <span>${esc(painted.errorMessage || '已保留最近成功快照，未清空界面')}</span>
          </div>
          <button type="button" class="btn btn-xs btn-secondary" data-action="refresh-overview">重试</button>
        </div>`
    : '';

  if (!data) {
    const emptyOrLoading = painted.pending
      ? `<div class="card"><div class="loading-block"><span class="inline-spinner"></span> 正在汇总跨会话统计数据…</div></div>`
      : `<div class="card"><div class="empty-block">暂无跨会话统计数据，请稍后刷新重试。</div></div>`;
    return `<div class="view-stack">
      ${rangeToolbar}
      ${staleHtml}
      ${emptyOrLoading}
      ${renderLocalCacheCard(store)}
    </div>`;
  }

  const kpi = data.kpi;
  const projectBreakdown = deriveProjectBreakdown(data);
  const todayPoint = (data.daily7d ?? []).find((p) => p.dayKey === todayIsoDate());
  const todayBilled = kpi?.todayBilledTokens ?? todayPoint?.tokens ?? 0;
  const todayIn = kpi?.todayInputTokens ?? todayPoint?.inputTokens ?? 0;
  const todayCr = kpi?.todayCacheReadTokens ?? todayPoint?.cacheReadTokens ?? 0;
  const todayOut = kpi?.todayOutputTokens ?? todayPoint?.outputTokens ?? 0;
  const todaySubText =
    todayBilled > 0
      ? `输入 ${formatTokens(todayIn)} · 缓存读 ${formatTokens(todayCr)} · 输出 ${formatTokens(todayOut)}`
      : '今日暂无模型调用';

  const activityStats = computeActivityStats(
    data.tokenHeatmap,
    data.range?.startDate,
    data.range?.endDate,
  );
  const streakBadgeHtml =
    activityStats.currentStreak > 0
      ? `<span class="badge ${activityStats.activeToday ? 'badge-success' : 'badge-muted'}">连续 ${esc(formatExactInt(activityStats.currentStreak))} 天</span>`
      : '';
  const activitySubText =
    activityStats.yearActiveDays > 0
      ? store.rangePreset === '1y'
        ? `近一年最长连续 ${formatExactInt(activityStats.longestStreak)} 天`
        : `最长连续 ${formatExactInt(activityStats.longestStreak)} 天 · 近一年活跃 ${formatExactInt(activityStats.yearActiveDays)} 天`
      : '近一年暂无活跃记录';

  const billedInputTotal = (kpi?.totalInputTokens ?? 0) + (kpi?.totalCacheWriteTokens ?? 0);
  const billedCacheTotal = kpi?.totalCacheReadTokens ?? 0;
  const billedOutputTotal = kpi?.totalOutputTokens ?? 0;
  const triParts = [
    { key: 'input', label: '输入', value: billedInputTotal, color: '#5b8def' },
    { key: 'cache', label: '缓存读', value: billedCacheTotal, color: '#34b37e' },
    { key: 'output', label: '输出', value: billedOutputTotal, color: '#9b7bf7' },
  ] as const;
  const triSum = Math.max(0, billedInputTotal + billedCacheTotal + billedOutputTotal);
  const triSegsHtml =
    triSum > 0
      ? triParts
          .map((seg) => {
            if (seg.value <= 0) return '';
            const pct = (seg.value / triSum) * 100;
            return `<span class="kpi-tri-seg" data-hl-trigger="" data-hl-item="" data-hl-key="${escAttr(seg.key)}" style="width:${pct.toFixed(2)}%;background:${seg.color};--hl-color:${seg.color}"></span>`;
          })
          .join('')
      : '';
  const triLegendHtml = triParts
    .map(
      (seg) => `<span class="kpi-tri-item${seg.value === 0 ? ' is-zero' : ''}" data-hl-item="" data-hl-key="${escAttr(seg.key)}" style="--hl-color:${seg.color}">
        <span class="kpi-tri-dot" style="background:${seg.color}"></span>
        <span class="kpi-tri-name">${esc(seg.label)}</span>
        <strong class="kpi-tri-val">${esc(formatTokens(seg.value))}</strong>
      </span>`,
    )
    .join('');

  const kpiHtml = kpi
    ? `<section class="kpi-grid" aria-label="核心 KPI 汇总">
        <div class="kpi-card is-accent is-hero-kpi" style="--enter-i:0">
          <div class="kpi-head">
            ${KPI_ICONS.tokens}
            <span class="kpi-label">总计费 Token</span>
            <span class="kpi-label-note">(含删除会话)</span>
          </div>
          <div class="kpi-value" data-count-up="">${esc(formatTokens(kpi.totalBilledTokens))}</div>
          <div class="kpi-tri-wrap" data-hl-scope="kpi-billed">
            <div class="kpi-tri-bar${triSum <= 0 ? ' is-empty' : ''}" role="img" aria-label="输入、缓存读、输出三段比例条">
              <div class="kpi-tri-bar-inner">${triSegsHtml}</div>
            </div>
            <div class="kpi-tri-legend">${triLegendHtml}</div>
          </div>
        </div>
        <div class="kpi-card is-accent" style="--enter-i:1">
          <div class="kpi-head">
            ${KPI_ICONS.today}
            <span class="kpi-label">今日消耗 Token</span>
            <span class="kpi-label-note">(含删除会话)</span>
          </div>
          <div class="kpi-value" data-count-up="">${esc(formatTokens(todayBilled))}</div>
          <div class="kpi-sub">${esc(todaySubText)}</div>
        </div>
        <div class="kpi-card" style="--enter-i:2">
          <div class="kpi-head">
            ${KPI_ICONS.cache}
            <span class="kpi-label">平均缓存命中率</span>
          </div>
          <div class="kpi-value is-emerald" data-count-up="">${esc(formatPercent(kpi.cacheHitRate))}</div>
          <div class="kpi-sub">基于实付输入 + 缓存读口径</div>
        </div>
        <div class="kpi-card" style="--enter-i:3">
          <div class="kpi-head">
            ${KPI_ICONS.activity}
            <span class="kpi-label">活跃天数</span>
          </div>
          <div class="kpi-value-row">
            <div class="kpi-value"><span data-count-up="">${esc(formatExactInt(activityStats.activeDaysInRange))}</span><span class="kpi-unit">天</span></div>
            ${streakBadgeHtml}
          </div>
          <div class="kpi-sub">${esc(activitySubText)}</div>
        </div>
      </section>`
    : '';

  const isProjectMode = store.tokenShareMode === 'project';
  const shareTitle = 'Token 占比(估算)';
  const shareBodyHtml = isProjectMode
    ? renderProjectDonutSvg(projectBreakdown, kpi?.totalBilledTokens ?? 0)
    : renderTokenDonutSvg(data.tokenParts, kpi?.totalBilledTokens ?? 0);

  const chartsGrid = `<div class="overview-charts-grid">
    <section class="card" aria-label="7 天 Token 趋势图">
      <div class="card-header">
        <div class="card-title-group">
          <h2 class="card-title">近 7 天 Token 趋势</h2>
        </div>
        <span class="meta-subtle">纯计费 Token</span>
      </div>
      <div class="card-body">
        ${renderDaily7dBarChart(data.daily7d, store.selectedTrendDay)}
      </div>
    </section>
    <section class="card" aria-label="${escAttr(shareTitle)}">
      <div class="card-header">
        <div class="card-title-group">
          <h2 class="card-title">${esc(shareTitle)}</h2>
        </div>
        <div class="seg-group" data-seg-id="overview-share" role="group" aria-label="占比统计维度">
          <span class="seg-slider" aria-hidden="true"></span>
          <button type="button" class="seg-btn${!isProjectMode ? ' is-active' : ''}" data-action="set-token-share-mode" data-mode="type">按类型</button>
          <button type="button" class="seg-btn${isProjectMode ? ' is-active' : ''}" data-action="set-token-share-mode" data-mode="project">按项目</button>
        </div>
      </div>
      <div class="card-body" data-anim-scope="share">
        ${shareBodyHtml}
      </div>
    </section>
  </div>`;

  const heatmapCard = `<section class="card heatmap-card" aria-label="Token 消耗热力图">
    <div class="card-header card-header-wrap">
      <div class="card-title-group heatmap-title-group">
        <h2 class="card-title">Token 消耗热力图</h2>
        <span class="heatmap-subtitle">近一年每日 Token 消耗分布(含删除会话)</span>
      </div>
      <div class="heatmap-header-right">
        <div class="heatmap-legend" aria-label="消耗强度图例">
          <span class="heatmap-legend-text">少</span>
          <span class="heatmap-legend-swatch hm-lv-0"></span>
          <span class="heatmap-legend-swatch hm-lv-1"></span>
          <span class="heatmap-legend-swatch hm-lv-2"></span>
          <span class="heatmap-legend-swatch hm-lv-3"></span>
          <span class="heatmap-legend-swatch hm-lv-4"></span>
          <span class="heatmap-legend-text">多</span>
        </div>
      </div>
    </div>
    <div class="card-body">
      ${renderTokenHeatmap(data.tokenHeatmap)}
    </div>
  </section>`;

  return `<div class="view-stack${painted.error ? ' is-stale-surface' : ''}">
    ${rangeToolbar}
    ${staleHtml}
    <div class="overview-data-region" data-anim-scope="overview">
      ${kpiHtml}
      ${heatmapCard}
      ${chartsGrid}
      ${renderTodaySection(store, data)}
      ${renderSessionList(store, data)}
    </div>
    ${renderLocalCacheCard(store)}
  </div>`;
}
