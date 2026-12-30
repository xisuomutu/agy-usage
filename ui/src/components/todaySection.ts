import type { OverviewSessionCard, TodaySessionItem } from '../contracts';
import type { AppStore, OverviewState } from '../state/store';
import { clamp, esc, escAttr } from '../utils/dom';
import {
  formatDateTime,
  formatPercent,
  formatRunState,
  formatTokens,
  todayIsoDate,
} from '../utils/format';
import {
  renderBillingSplitDonutSvg,
  renderProjectDonutSvg,
  renderTokenDonutSvg,
} from './charts';

const COMPACT_DONUT_SIZE = 124;
const COMPACT_DONUT_STROKE = 15;
const FALLBACK_DETAIL_HINT = '重新启用插件后显示今日明细';

interface TodayProjectGroup {
  projectName: string;
  totalBilledTokens: number;
  sessions: TodaySessionItem[];
}

function groupTodaySessionsByProject(sessions: readonly TodaySessionItem[]): TodayProjectGroup[] {
  const byProject = new Map<string, TodaySessionItem[]>();
  for (const s of sessions) {
    const pname = s.projectName || '未分组项目';
    const arr = byProject.get(pname) ?? [];
    arr.push(s);
    byProject.set(pname, arr);
  }

  return [...byProject.entries()]
    .map(([projectName, list]) => {
      const sorted = [...list].sort(
        (a, b) =>
          b.todayBilledTokens - a.todayBilledTokens ||
          (b.updatedAt || '').localeCompare(a.updatedAt || '') ||
          a.conversationId.localeCompare(b.conversationId),
      );
      const totalBilledTokens = sorted.reduce((sum, item) => sum + item.todayBilledTokens, 0);
      return { projectName, totalBilledTokens, sessions: sorted };
    })
    .sort(
      (a, b) =>
        b.totalBilledTokens - a.totalBilledTokens ||
        a.projectName.localeCompare(b.projectName),
    );
}

function renderTodaySessionCard(
  session: TodaySessionItem,
  fallbackCard: OverviewSessionCard | undefined,
  enterIndex: number,
): string {
  const runInfo = formatRunState(session.runState);
  const titleText = session.title || '未命名会话';
  const ctxUsed = Math.max(
    0,
    session.currentContextTokens ?? fallbackCard?.currentContextTokens ?? 0,
  );
  const rawWin = session.contextWindow ?? fallbackCard?.contextWindow ?? 200_000;
  const safeWin = rawWin > 0 ? rawWin : 200_000;
  const ctxPct = clamp((ctxUsed / safeWin) * 100, 0, 100);
  const barTone = ctxPct >= 85 ? 'is-danger' : ctxPct >= 75 ? 'is-warning' : 'is-ok';

  return `<article class="session-card today-session-card" style="--enter-i:${Math.min(enterIndex, 7)}" aria-label="${escAttr(titleText)}">
    <div class="session-card-top">
      <div class="session-card-title-row">
        <span class="state-dot-inline tone-${escAttr(runInfo.tone)}" aria-label="${escAttr(runInfo.label)}"></span>
        <h4 class="session-card-title">${esc(titleText)}</h4>
      </div>
      <span class="meta-subtle">${esc(formatDateTime(session.updatedAt))}</span>
    </div>
    <div class="today-card-metrics">
      <div class="sc-metric">
        <span class="sc-metric-label">今日消耗</span>
        <strong>${esc(formatTokens(session.todayBilledTokens))}</strong>
      </div>
      <div class="sc-metric">
        <span class="sc-metric-label">缓存命中</span>
        <strong class="is-emerald">${esc(formatPercent(session.todayCacheHitRate))}</strong>
      </div>
    </div>
    <div class="session-card-ctx">
      <div class="mini-progress-track">
        <div class="mini-progress-fill ${barTone}" style="width:${ctxPct.toFixed(1)}%"></div>
      </div>
      <span class="sc-ctx-text">上下文 ${esc(formatTokens(ctxUsed))} / ${esc(formatTokens(safeWin))} (${esc(formatPercent(ctxPct, true))})</span>
    </div>
  </article>`;
}

function renderTodayProjectGroups(
  store: AppStore,
  sessions: readonly TodaySessionItem[],
  overviewCards: readonly OverviewSessionCard[],
): string {
  const cardById = new Map<string, OverviewSessionCard>();
  for (const card of overviewCards) {
    cardById.set(card.conversationId, card);
  }

  const groups = groupTodaySessionsByProject(sessions);
  let cardSeq = 0;

  return `<div class="today-project-list">${groups
    .map((group, idx) => {
      const isExpanded = store.expandedTodayProjects.has(group.projectName);
      return `<div class="today-project-group" style="--enter-i:${Math.min(idx, 7)}">
        <button type="button" class="project-group-header" data-action="toggle-today-project-group" data-project="${escAttr(group.projectName)}" aria-expanded="${isExpanded ? 'true' : 'false'}">
          <div class="project-group-left">
            <span class="project-chevron" aria-hidden="true">${isExpanded ? '▾' : '▸'}</span>
            <strong class="project-group-name">${esc(group.projectName)}</strong>
            <span class="badge badge-muted">${esc(group.sessions.length)} 会话</span>
          </div>
          <span class="meta-subtle">合计 ${esc(formatTokens(group.totalBilledTokens))}</span>
        </button>
        ${
          isExpanded
            ? `<div class="session-cards-grid today-cards-grid">${group.sessions
                .map((s) => renderTodaySessionCard(s, cardById.get(s.conversationId), cardSeq++))
                .join('')}</div>`
            : ''
        }
      </div>`;
    })
    .join('')}</div>`;
}

/**
 * 左侧全局总览页独占一行的「今日 Token 消耗」专栏：
 * - 上层：3 个独立环形占比图（输入/缓存/输出占比、按类型占比、按项目占比）
 * - 下层：按今日 Token 用量降序排列的可折叠「项目与会话消耗」卡片块
 */
export function renderTodaySection(store: AppStore, data: OverviewState): string {
  const detail = data.todayDetail;
  const hasDetail = Boolean(detail);
  const fallbackDayKey = todayIsoDate();
  const todayPoint = (data.daily7d ?? []).find((p) => p.dayKey === fallbackDayKey);

  const inputTokens = Math.max(
    0,
    detail ? detail.inputTokens : (data.kpi?.todayInputTokens ?? todayPoint?.inputTokens ?? 0),
  );
  const cacheReadTokens = Math.max(
    0,
    detail ? detail.cacheReadTokens : (data.kpi?.todayCacheReadTokens ?? todayPoint?.cacheReadTokens ?? 0),
  );
  const cacheWriteTokens = Math.max(
    0,
    detail ? detail.cacheWriteTokens : (data.kpi?.todayCacheWriteTokens ?? todayPoint?.cacheWriteTokens ?? 0),
  );
  const outputTokens = Math.max(
    0,
    detail ? detail.outputTokens : (data.kpi?.todayOutputTokens ?? todayPoint?.outputTokens ?? 0),
  );
  const totalBilled = Math.max(
    0,
    detail
      ? detail.totalBilledTokens
      : (data.kpi?.todayBilledTokens ??
          todayPoint?.tokens ??
          inputTokens + cacheReadTokens + cacheWriteTokens + outputTokens),
  );

  const sessions = detail?.sessions ?? [];
  const deletedBilled = Math.max(0, detail?.deletedBilledTokens ?? 0);
  const isEmpty = totalBilled <= 0 && sessions.length === 0;

  const headerMetaHtml = isEmpty
    ? `合计 <strong>0</strong>`
    : `合计 <strong>${esc(formatTokens(totalBilled))}</strong>`;

  if (isEmpty) {
    return `<section class="card today-card" aria-label="今日 Token 消耗">
      <div class="card-header card-header-wrap">
        <div class="card-title-group">
          <h2 class="card-title">今日 Token 消耗</h2>
          <span class="card-title-note">(含删除会话)</span>
        </div>
        <div class="today-header-meta">${headerMetaHtml}</div>
      </div>
      <div class="card-body">
        <div class="empty-block">今日暂无模型调用与 Token 消耗记录。</div>
      </div>
    </section>`;
  }

  const billingDonutHtml = renderBillingSplitDonutSvg(
    {
      inputTokens,
      cacheReadTokens,
      cacheWriteTokens,
      outputTokens,
      totalTokens: totalBilled,
    },
    {
      size: COMPACT_DONUT_SIZE,
      strokeWidth: COMPACT_DONUT_STROKE,
      scope: 'today-io',
    },
  );

  const typeDonutHtml = detail
    ? renderTokenDonutSvg(detail.tokenParts, totalBilled, {
        size: COMPACT_DONUT_SIZE,
        strokeWidth: COMPACT_DONUT_STROKE,
        scope: 'today-type',
        emptyText: '今日暂无类型占比数据',
      })
    : `<div class="empty-block">${FALLBACK_DETAIL_HINT}</div>`;

  const projectDonutHtml = detail
    ? renderProjectDonutSvg(detail.projectBreakdown, totalBilled, {
        size: COMPACT_DONUT_SIZE,
        strokeWidth: COMPACT_DONUT_STROKE,
        scope: 'today-project',
        emptyText: '今日暂无项目占比数据',
      })
    : `<div class="empty-block">${FALLBACK_DETAIL_HINT}</div>`;

  const deletedNoteHtml =
    deletedBilled > 0
      ? `<div class="today-deleted-note">另含已删除会话今日消耗 <strong>${esc(formatTokens(deletedBilled))}</strong>，已计入上方合计与占比。</div>`
      : '';

  const sessionsBodyHtml = !hasDetail
    ? `<div class="empty-block">${FALLBACK_DETAIL_HINT}</div>`
    : sessions.length === 0
      ? deletedBilled > 0
        ? `<div class="empty-block">今日涉及会话均已删除，其消耗（${esc(formatTokens(deletedBilled))}）已计入上方统计。</div>`
        : `<div class="empty-block">今日暂无涉及会话明细。</div>`
      : `${renderTodayProjectGroups(store, sessions, data.sessionsPage?.items ?? [])}${deletedNoteHtml}`;

  return `<section class="card today-card" aria-label="今日 Token 消耗">
    <div class="card-header card-header-wrap">
      <div class="card-title-group">
        <h2 class="card-title">今日 Token 消耗</h2>
        <span class="card-title-note">(含删除会话)</span>
      </div>
      <div class="today-header-meta">${headerMetaHtml}</div>
    </div>
    <div class="card-body">
      <div class="today-donuts-grid">
        <div class="today-subpanel" style="--enter-i:0">
          <div class="today-subpanel-head">
            <h3 class="today-subpanel-title">输入 / 缓存 / 输出占比</h3>
          </div>
          ${billingDonutHtml}
        </div>
        <div class="today-subpanel" style="--enter-i:1">
          <div class="today-subpanel-head">
            <h3 class="today-subpanel-title">按类型占比(估算)</h3>
          </div>
          ${typeDonutHtml}
        </div>
        <div class="today-subpanel" style="--enter-i:2">
          <div class="today-subpanel-head">
            <h3 class="today-subpanel-title">按项目占比</h3>
          </div>
          ${projectDonutHtml}
        </div>
      </div>
      <div class="today-sessions-section">
        <div class="today-sessions-head">
          <h3 class="today-sessions-title">项目与会话消耗</h3>
          <span class="meta-subtle">Token用量 ↓</span>
        </div>
        ${sessionsBodyHtml}
      </div>
    </div>
  </section>`;
}
