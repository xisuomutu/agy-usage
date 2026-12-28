import type { DailyTokenPoint, ProjectTokenShare, TokenParts7 } from '../contracts';
import { clamp, esc, escAttr } from '../utils/dom';
import { BUCKET_META, formatDayShort, formatExactInt, formatPercent, formatTokens, laneColorAt } from '../utils/format';

/**
 * 7-Bucket Horizontal Stacked Proportion Bar + clear Chinese Legend.
 */
export function renderTokenPartsBar(
  parts: TokenParts7 | null | undefined,
  options: { compact?: boolean; totalOverride?: number } = {},
): string {
  if (!parts) {
    return `<div class="empty-inline">暂无占比数据</div>`;
  }
  const sum = BUCKET_META.reduce((acc, b) => acc + Math.max(0, parts[b.key] ?? 0), 0);
  const denom = options.totalOverride && options.totalOverride > 0 ? options.totalOverride : sum;

  if (denom <= 0) {
    return `<div class="stacked-bar-wrap">
      <div class="stacked-bar stacked-bar-empty"></div>
      <div class="empty-inline">当前无 Token 分布数据</div>
    </div>`;
  }

  const segments = BUCKET_META.map((b) => {
    const val = Math.max(0, parts[b.key] ?? 0);
    const pct = (val / denom) * 100;
    if (pct <= 0.15) return '';
    return `<div class="stacked-seg" data-hl-trigger="" data-hl-item="" data-hl-key="${escAttr(b.key)}" style="width:${pct.toFixed(2)}%;background:${b.color};--hl-color:${b.color}"></div>`;
  }).join('');

  const legend = BUCKET_META.map((b, idx) => {
    const val = Math.max(0, parts[b.key] ?? 0);
    const pct = denom > 0 ? (val / denom) * 100 : 0;
    const zeroClass = val === 0 ? ' is-zero' : '';
    return `<div class="bucket-legend-item${zeroClass}" data-hl-item="" data-hl-key="${escAttr(b.key)}" style="--hl-color:${b.color};--enter-i:${idx}">
      <span class="bucket-dot" style="background:${b.color}"></span>
      <span class="bucket-name">${esc(options.compact ? b.shortLabel : b.label)}</span>
      <span class="bucket-val">${esc(formatTokens(val))}</span>
      <span class="bucket-pct">${esc(formatPercent(pct, true))}</span>
    </div>`;
  }).join('');

  return `<div class="stacked-bar-wrap${options.compact ? ' is-compact' : ''}" data-hl-scope="buckets">
    <div class="stacked-bar" role="img" aria-label="Token 占比条"><div class="stacked-bar-inner">${segments}</div></div>
    <div class="bucket-legend">${legend}</div>
  </div>`;
}

/**
 * Context Window Progress Bar with optional 512K auto-compaction threshold tick marker.
 */
export function renderContextWindowBar(
  usedTokens: number,
  contextWindow: number,
  compactionLineTokens: number | null,
): string {
  const safeWindow = contextWindow > 0 ? contextWindow : 200_000;
  const pct = clamp((usedTokens / safeWindow) * 100, 0, 100);
  let fillTone = 'is-ok';
  if (pct >= 85) fillTone = 'is-danger';
  else if (pct >= 75) fillTone = 'is-warning';

  let markerHtml = '';
  if (compactionLineTokens && compactionLineTokens > 0 && compactionLineTokens < safeWindow) {
    const markerPct = clamp((compactionLineTokens / safeWindow) * 100, 4, 96);
    markerHtml = `<div class="compaction-marker" style="left:${markerPct.toFixed(2)}%">
      <span class="compaction-label">压缩线 ~${esc(formatTokens(compactionLineTokens))}</span>
    </div>`;
  }

  return `<div class="ctx-bar-wrap${markerHtml ? ' has-marker' : ''}">
    <div class="ctx-bar-track">
      <div class="ctx-bar-fill ${fillTone}" style="width:${pct.toFixed(2)}%"></div>
      ${markerHtml}
    </div>
  </div>`;
}

/**
 * Pure SVG responsive 7-day Token Trend Bar Chart (Tokens only — strictly no cost).
 */
export function renderDaily7dBarChart(
  points: DailyTokenPoint[] | undefined,
  selectedDay: string | null,
): string {
  if (!points || points.length === 0) {
    return `<div class="empty-block">近 7 天暂无计费 Token 趋势数据</div>`;
  }

  const maxTokens = Math.max(1, ...points.map((p) => p.tokens));
  const svgW = 560;
  const svgH = 176;
  const padTop = 24;
  const padBottom = 28;
  const padLeft = 10;
  const padRight = 10;
  const plotW = svgW - padLeft - padRight;
  const plotH = svgH - padTop - padBottom;
  const count = points.length;
  const slotW = plotW / count;
  const barW = Math.min(44, Math.max(18, slotW * 0.56));

  const gridLines = [0.25, 0.5, 0.75, 1].map((frac) => {
    const y = padTop + plotH * (1 - frac);
    return `<line class="trend-grid-line" x1="${padLeft}" y1="${y.toFixed(1)}" x2="${svgW - padRight}" y2="${y.toFixed(1)}" />`;
  }).join('');

  const activePoint =
    (selectedDay ? points.find((p) => p.dayKey === selectedDay) : null) ??
    [...points].reverse().find((p) => p.tokens > 0) ??
    points[points.length - 1] ??
    null;

  const bars = points.map((pt, idx) => {
    const xCenter = padLeft + slotW * idx + slotW / 2;
    const x = xCenter - barW / 2;
    const h = pt.tokens > 0 ? Math.max(4, (pt.tokens / maxTokens) * plotH) : 2;
    const y = padTop + plotH - h;
    const isSelected = activePoint?.dayKey === pt.dayKey;

    // Subtle visual split inside bar: cache read vs uncached input + output
    const cacheRatio = pt.tokens > 0 ? clamp(pt.cacheReadTokens / pt.tokens, 0, 1) : 0;
    const cacheH = h * cacheRatio;
    const cacheY = padTop + plotH - cacheH;

    const tip = `${pt.dayKey}：总计费 ${formatExactInt(pt.tokens)}（输入 ${formatTokens(pt.inputTokens)} / 缓存读 ${formatTokens(pt.cacheReadTokens)} / 输出 ${formatTokens(pt.outputTokens)}，${pt.turns} 轮）`;
    const baselineOrigin = `${xCenter.toFixed(1)}px ${(padTop + plotH).toFixed(1)}px`;

    return `<g class="trend-bar-group${isSelected ? ' is-selected' : ''}" data-action="select-trend-day" data-day="${escAttr(pt.dayKey)}" tabindex="0" role="button" aria-label="${escAttr(tip)}">
      <rect class="trend-bar-hit" x="${(padLeft + slotW * idx).toFixed(1)}" y="0" width="${slotW.toFixed(1)}" height="${svgH}" fill="transparent" />
      <rect class="trend-bar-total" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="5" fill="url(#trendGradTotal)" style="fill:url(#trendGradTotal);transform-origin:${baselineOrigin};--enter-i:${idx}" />
      ${
        cacheH >= 2
          ? `<rect class="trend-bar-cache" x="${x.toFixed(1)}" y="${cacheY.toFixed(1)}" width="${barW.toFixed(1)}" height="${cacheH.toFixed(1)}" rx="${cacheRatio >= 0.92 ? 5 : 4}" fill="url(#trendGradCache)" style="fill:url(#trendGradCache);transform-origin:${baselineOrigin};--enter-i:${idx}" />`
          : ''
      }
      <text class="trend-bar-val" x="${xCenter.toFixed(1)}" y="${Math.max(12, y - 6).toFixed(1)}" text-anchor="middle" style="--enter-i:${idx}">${esc(pt.tokens > 0 ? formatTokens(pt.tokens) : '0')}</text>
      <text class="trend-bar-day" x="${xCenter.toFixed(1)}" y="${svgH - 8}" text-anchor="middle">${esc(formatDayShort(pt.dayKey))}</text>
    </g>`;
  }).join('');

  const detailHtml = activePoint
    ? `<div class="trend-detail-strip">
        <span class="trend-detail-date">${esc(activePoint.dayKey)}</span>
        <span class="trend-detail-chip"><span class="trend-detail-label">总计费</span> <strong>${esc(formatTokens(activePoint.tokens))}</strong></span>
        <span class="trend-detail-chip"><span class="trend-detail-label">实付输入</span> <strong>${esc(formatTokens(activePoint.inputTokens))}</strong></span>
        <span class="trend-detail-chip"><span class="trend-detail-label">缓存读</span> <strong>${esc(formatTokens(activePoint.cacheReadTokens))}</strong></span>
        <span class="trend-detail-chip"><span class="trend-detail-label">输出</span> <strong>${esc(formatTokens(activePoint.outputTokens))}</strong></span>
        <span class="trend-detail-chip"><span class="trend-detail-label">轮次</span> <strong>${esc(formatExactInt(activePoint.turns))}</strong></span>
      </div>`
    : '';

  return `<div class="trend-chart-wrap">
    <svg class="trend-svg" viewBox="0 0 ${svgW} ${svgH}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="近 7 天计费 Token 趋势柱状图">
      <defs>
        <linearGradient id="trendGradTotal" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--trend-total-top, #7aa6f7)" style="stop-color:var(--trend-total-top, #7aa6f7)" stop-opacity="0.98" />
          <stop offset="100%" stop-color="var(--trend-total-bottom, #5b8def)" style="stop-color:var(--trend-total-bottom, #5b8def)" stop-opacity="0.86" />
        </linearGradient>
        <linearGradient id="trendGradCache" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--trend-cache-top, #4cc994)" style="stop-color:var(--trend-cache-top, #4cc994)" stop-opacity="0.98" />
          <stop offset="100%" stop-color="var(--trend-cache-bottom, #34b37e)" style="stop-color:var(--trend-cache-bottom, #34b37e)" stop-opacity="0.88" />
        </linearGradient>
      </defs>
      ${gridLines}
      ${bars}
    </svg>
    <div class="trend-legend-row">
      <span class="trend-leg-item"><span class="trend-leg-swatch swatch-total"></span>新增输入与输出</span>
      <span class="trend-leg-item"><span class="trend-leg-swatch swatch-cache"></span>缓存读取</span>
      <span class="trend-leg-hint">点击柱条查看当日详情</span>
    </div>
    ${detailHtml}
  </div>`;
}

export interface DonutChartOptions {
  size?: number;
  strokeWidth?: number;
  scope?: string;
  emptyText?: string;
}

export interface BillingSplitDonutStats {
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens?: number;
  outputTokens: number;
  totalTokens?: number;
}

/**
 * Pure SVG 7-Bucket Composition Donut Chart + Legend.
 */
export function renderTokenDonutSvg(
  parts: TokenParts7 | undefined,
  totalTokens: number,
  options?: DonutChartOptions,
): string {
  const emptyText = options?.emptyText ?? '暂无 Token 组成数据';
  if (!parts) {
    return `<div class="empty-block">${esc(emptyText)}</div>`;
  }
  const sum = BUCKET_META.reduce((acc, b) => acc + Math.max(0, parts[b.key] ?? 0), 0);
  const denom = sum > 0 ? sum : totalTokens;

  const size = options?.size ?? 152;
  const strokeWidth = options?.strokeWidth ?? 18;
  const scope = options?.scope ?? 'donut';
  const cx = size / 2;
  const cy = size / 2;
  const r = (size - strokeWidth) / 2;
  const circumference = 2 * Math.PI * r;
  const numDy = size < 136 ? 6 : 7;
  const subDy = size < 136 ? 12 : 13;
  const positiveCount = BUCKET_META.reduce((acc, b) => acc + (Math.max(0, parts[b.key] ?? 0) > 0 ? 1 : 0), 0);

  let offset = 0;
  const arcs =
    denom > 0
      ? BUCKET_META.map((b) => {
          const val = Math.max(0, parts[b.key] ?? 0);
          if (val <= 0) return '';
          const frac = val / denom;
          const startFrac = offset / circumference;
          const len = frac * circumference;
          const endFrac = Math.min(1, (offset + len) / circumference);
          const gap = positiveCount > 1 && len > 2.5 ? 1.5 : 0;
          const dashLen = Math.max(0.5, len - gap);
          const seg = `<circle class="donut-seg" data-hl-trigger="" data-hl-item="" data-hl-key="${escAttr(b.key)}" data-arc-start="${startFrac.toFixed(4)}" data-arc-end="${endFrac.toFixed(4)}" data-arc-dash="${dashLen.toFixed(2)}" data-arc-circ="${circumference.toFixed(2)}" style="--hl-color:${b.color}" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${b.color}" stroke-width="${strokeWidth}"
            stroke-dasharray="${dashLen.toFixed(2)} ${circumference.toFixed(2)}"
            stroke-dashoffset="${(-offset).toFixed(2)}"
            transform="rotate(-90 ${cx} ${cy})" />`;
          offset += len;
          return seg;
        }).join('')
      : '';

  const legend = BUCKET_META.map((b, idx) => {
    const val = Math.max(0, parts[b.key] ?? 0);
    const pct = denom > 0 ? clamp((val / denom) * 100, 0, 100) : 0;
    return `<div class="donut-legend-row${val === 0 ? ' is-zero' : ''}" data-hl-item="" data-hl-key="${escAttr(b.key)}" style="--hl-color:${b.color};--enter-i:${idx}">
      <div class="donut-legend-main">
        <span class="bucket-dot" style="background:${b.color}"></span>
        <span class="donut-legend-name">${esc(b.label)}</span>
        <span class="donut-legend-val">${esc(formatTokens(val))}</span>
        <span class="donut-legend-pct">${esc(formatPercent(pct, true))}</span>
      </div>
      <div class="donut-legend-bar" aria-hidden="true">
        <span class="donut-legend-bar-fill" style="width:${pct.toFixed(1)}%;background:${b.color}"></span>
      </div>
    </div>`;
  }).join('');

  return `<div class="donut-layout" data-hl-scope="${escAttr(scope)}">
    <div class="donut-visual">
      <svg class="donut-svg" width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" role="img" aria-label="Token 占比(估算)">
        <circle class="donut-ring-track" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke-width="${strokeWidth}" />
        ${arcs}
        <text x="${cx}" y="${cy - numDy}" text-anchor="middle" dominant-baseline="central" class="donut-center-num" data-count-up="">${esc(formatTokens(denom))}</text>
        <text x="${cx}" y="${cy + subDy}" text-anchor="middle" dominant-baseline="central" class="donut-center-sub">总计 Token</text>
      </svg>
    </div>
    <div class="donut-legend">${legend}</div>
  </div>`;
}

/**
 * Pure SVG Per-Project Token Share Donut Chart + Legend (exact billed tokens per project).
 */
export function renderProjectDonutSvg(
  projects: ProjectTokenShare[] | undefined,
  totalTokens: number,
  options?: DonutChartOptions,
): string {
  const emptyText = options?.emptyText ?? '暂无项目 Token 占比数据';
  const positive = (projects ?? []).filter((p) => (p.billedTokens ?? 0) > 0);
  if (positive.length === 0) {
    return `<div class="empty-block">${esc(emptyText)}</div>`;
  }

  const ordered = [...positive].sort((a, b) => b.billedTokens - a.billedTokens || a.projectName.localeCompare(b.projectName));
  const MAX_SLICES = 7;
  const slices: Array<{ key: string; label: string; value: number; color: string }> = [];

  if (ordered.length <= MAX_SLICES) {
    ordered.forEach((p, idx) => {
      slices.push({
        key: `proj:${idx}:${p.projectName}`,
        label: p.projectName || '未分组项目',
        value: p.billedTokens,
        color: laneColorAt(idx),
      });
    });
  } else {
    ordered.slice(0, MAX_SLICES - 1).forEach((p, idx) => {
      slices.push({
        key: `proj:${idx}:${p.projectName}`,
        label: p.projectName || '未分组项目',
        value: p.billedTokens,
        color: laneColorAt(idx),
      });
    });
    const otherTokens = ordered.slice(MAX_SLICES - 1).reduce((acc, p) => acc + p.billedTokens, 0);
    if (otherTokens > 0) {
      slices.push({
        key: 'proj:__others__',
        label: `其他项目（${ordered.length - (MAX_SLICES - 1)}）`,
        value: otherTokens,
        color: '#6b7c93',
      });
    }
  }

  const sum = slices.reduce((acc, s) => acc + s.value, 0);
  const denom = sum > 0 ? sum : totalTokens;

  const size = options?.size ?? 152;
  const strokeWidth = options?.strokeWidth ?? 18;
  const scope = options?.scope ?? 'donut-project';
  const cx = size / 2;
  const cy = size / 2;
  const r = (size - strokeWidth) / 2;
  const circumference = 2 * Math.PI * r;
  const numDy = size < 136 ? 6 : 7;
  const subDy = size < 136 ? 12 : 13;

  let offset = 0;
  const arcs =
    denom > 0
      ? slices
          .map((s) => {
            if (s.value <= 0) return '';
            const frac = s.value / denom;
            const startFrac = offset / circumference;
            const len = frac * circumference;
            const endFrac = Math.min(1, (offset + len) / circumference);
            const gap = slices.length > 1 && len > 2.5 ? 1.5 : 0;
            const dashLen = Math.max(0.5, len - gap);
            const seg = `<circle class="donut-seg" data-hl-trigger="" data-hl-item="" data-hl-key="${escAttr(s.key)}" data-arc-start="${startFrac.toFixed(4)}" data-arc-end="${endFrac.toFixed(4)}" data-arc-dash="${dashLen.toFixed(2)}" data-arc-circ="${circumference.toFixed(2)}" style="--hl-color:${s.color}" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${s.color}" stroke-width="${strokeWidth}"
              stroke-dasharray="${dashLen.toFixed(2)} ${circumference.toFixed(2)}"
              stroke-dashoffset="${(-offset).toFixed(2)}"
              transform="rotate(-90 ${cx} ${cy})" />`;
            offset += len;
            return seg;
          })
          .join('')
      : '';

  const legend = slices
    .map((s, idx) => {
      const pct = denom > 0 ? clamp((s.value / denom) * 100, 0, 100) : 0;
      return `<div class="donut-legend-row" data-hl-item="" data-hl-key="${escAttr(s.key)}" style="--hl-color:${s.color};--enter-i:${idx}">
        <div class="donut-legend-main">
          <span class="bucket-dot" style="background:${s.color}"></span>
          <span class="donut-legend-name">${esc(s.label)}</span>
          <span class="donut-legend-val">${esc(formatTokens(s.value))}</span>
          <span class="donut-legend-pct">${esc(formatPercent(pct, true))}</span>
        </div>
        <div class="donut-legend-bar" aria-hidden="true">
          <span class="donut-legend-bar-fill" style="width:${pct.toFixed(1)}%;background:${s.color}"></span>
        </div>
      </div>`;
    })
    .join('');

  return `<div class="donut-layout" data-hl-scope="${escAttr(scope)}">
    <div class="donut-visual">
      <svg class="donut-svg" width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" role="img" aria-label="不同项目 Token 占比">
        <circle class="donut-ring-track" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke-width="${strokeWidth}" />
        ${arcs}
        <text x="${cx}" y="${cy - numDy}" text-anchor="middle" dominant-baseline="central" class="donut-center-num" data-count-up="">${esc(formatTokens(denom))}</text>
        <text x="${cx}" y="${cy + subDy}" text-anchor="middle" dominant-baseline="central" class="donut-center-sub">总计 Token</text>
      </svg>
    </div>
    <div class="donut-legend">${legend}</div>
  </div>`;
}

/**
 * Pure SVG 3-Segment Billing Split Donut Chart (实付输入 / 命中缓存输入 / 模型输出) + Legend.
 */
export function renderBillingSplitDonutSvg(
  stats: BillingSplitDonutStats,
  options?: DonutChartOptions,
): string {
  const paidInput = Math.max(0, stats.inputTokens || 0) + Math.max(0, stats.cacheWriteTokens ?? 0);
  const cacheRead = Math.max(0, stats.cacheReadTokens || 0);
  const output = Math.max(0, stats.outputTokens || 0);

  const slices = [
    { key: 'input', label: '实付输入', value: paidInput, color: '#5b8def' },
    { key: 'cache', label: '命中缓存输入', value: cacheRead, color: '#34b37e' },
    { key: 'output', label: '模型输出', value: output, color: '#9b7bf7' },
  ] as const;

  const sum = slices.reduce((acc, s) => acc + s.value, 0);
  const denom = sum > 0 ? sum : Math.max(0, stats.totalTokens ?? 0);

  if (denom <= 0) {
    const emptyText = options?.emptyText ?? '暂无输入 / 缓存 / 输出占比数据';
    return `<div class="empty-block">${esc(emptyText)}</div>`;
  }

  const size = options?.size ?? 152;
  const strokeWidth = options?.strokeWidth ?? 18;
  const scope = options?.scope ?? 'donut-billing';
  const cx = size / 2;
  const cy = size / 2;
  const r = (size - strokeWidth) / 2;
  const circumference = 2 * Math.PI * r;
  const numDy = size < 136 ? 6 : 7;
  const subDy = size < 136 ? 12 : 13;
  const positiveCount = slices.reduce((acc, s) => acc + (s.value > 0 ? 1 : 0), 0);

  let offset = 0;
  const arcs = slices
    .map((s) => {
      if (s.value <= 0) return '';
      const frac = s.value / denom;
      const startFrac = offset / circumference;
      const len = frac * circumference;
      const endFrac = Math.min(1, (offset + len) / circumference);
      const gap = positiveCount > 1 && len > 2.5 ? 1.5 : 0;
      const dashLen = Math.max(0.5, len - gap);
      const seg = `<circle class="donut-seg" data-hl-trigger="" data-hl-item="" data-hl-key="${escAttr(s.key)}" data-arc-start="${startFrac.toFixed(4)}" data-arc-end="${endFrac.toFixed(4)}" data-arc-dash="${dashLen.toFixed(2)}" data-arc-circ="${circumference.toFixed(2)}" style="--hl-color:${s.color}" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${s.color}" stroke-width="${strokeWidth}"
        stroke-dasharray="${dashLen.toFixed(2)} ${circumference.toFixed(2)}"
        stroke-dashoffset="${(-offset).toFixed(2)}"
        transform="rotate(-90 ${cx} ${cy})" />`;
      offset += len;
      return seg;
    })
    .join('');

  const legend = slices
    .map((s, idx) => {
      const pct = denom > 0 ? clamp((s.value / denom) * 100, 0, 100) : 0;
      return `<div class="donut-legend-row${s.value === 0 ? ' is-zero' : ''}" data-hl-item="" data-hl-key="${escAttr(s.key)}" style="--hl-color:${s.color};--enter-i:${idx}">
        <div class="donut-legend-main">
          <span class="bucket-dot" style="background:${s.color}"></span>
          <span class="donut-legend-name">${esc(s.label)}</span>
          <span class="donut-legend-val">${esc(formatTokens(s.value))}</span>
          <span class="donut-legend-pct">${esc(formatPercent(pct, true))}</span>
        </div>
        <div class="donut-legend-bar" aria-hidden="true">
          <span class="donut-legend-bar-fill" style="width:${pct.toFixed(1)}%;background:${s.color}"></span>
        </div>
      </div>`;
    })
    .join('');

  return `<div class="donut-layout" data-hl-scope="${escAttr(scope)}">
    <div class="donut-visual">
      <svg class="donut-svg" width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" role="img" aria-label="输入、命中缓存输入与模型输出占比">
        <circle class="donut-ring-track" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke-width="${strokeWidth}" />
        ${arcs}
        <text x="${cx}" y="${cy - numDy}" text-anchor="middle" dominant-baseline="central" class="donut-center-num" data-count-up="">${esc(formatTokens(denom))}</text>
        <text x="${cx}" y="${cy + subDy}" text-anchor="middle" dominant-baseline="central" class="donut-center-sub">总计 Token</text>
      </svg>
    </div>
    <div class="donut-legend">${legend}</div>
  </div>`;
}
