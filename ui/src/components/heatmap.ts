import type { HeatmapDayPoint, TokenHeatmapData } from '../contracts';
import { escAttr } from '../utils/dom';
import { formatTokens, todayIsoDate } from '../utils/format';

const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'] as const;
const MAX_HEATMAP_DAYS = 400;

interface HeatmapGridDayCell {
  dayKey: string;
  date: Date;
  weekdayText: string;
  isFuture: boolean;
  tokens: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  turns: number;
}

interface MonthLabelSpec {
  colIndex: number;
  year: number;
  month: number;
}

export interface ActivityStreakStats {
  activeDaysInRange: number;
  yearActiveDays: number;
  currentStreak: number;
  longestStreak: number;
  activeToday: boolean;
}

/**
 * 基于近一年热力图按日数据统计范围活跃天数、当前连续活跃天数与最长连续天数。
 */
export function computeActivityStats(
  heatmap: TokenHeatmapData | undefined,
  rangeStart?: string,
  rangeEnd?: string,
): ActivityStreakStats {
  const activeSet = new Set<string>();
  const activeDates: Date[] = [];

  for (const pt of heatmap?.days ?? []) {
    if (!pt || !pt.dayKey || !(pt.tokens > 0)) continue;
    if (activeSet.has(pt.dayKey)) continue;
    const parsed = parseLocalIsoDate(pt.dayKey);
    if (!parsed) continue;
    activeSet.add(pt.dayKey);
    activeDates.push(parsed);
  }

  activeDates.sort((a, b) => a.getTime() - b.getTime());

  let activeDaysInRange = activeDates.length;
  if (rangeStart && rangeEnd) {
    activeDaysInRange = 0;
    for (const key of activeSet) {
      if (key >= rangeStart && key <= rangeEnd) {
        activeDaysInRange += 1;
      }
    }
  }

  // 最长连续活跃天数（按本地自然日递推，无 UTC/夏令时偏移）
  let longestStreak = 0;
  let run = 0;
  let prevKey: string | null = null;
  for (const d of activeDates) {
    const key = formatLocalIsoDate(d);
    if (prevKey !== null && formatLocalIsoDate(addLocalDays(d, -1)) === prevKey) {
      run += 1;
    } else {
      run = 1;
    }
    if (run > longestStreak) {
      longestStreak = run;
    }
    prevKey = key;
  }

  // 当前连续活跃天数：今日已活跃从今日起算；否则若昨日活跃则顺延至昨日（避免零点刚过误归零）
  const anchorKey = heatmap?.endDate || todayIsoDate();
  const anchorDate = parseLocalIsoDate(anchorKey) ?? normalizeLocalMidnight(new Date());
  const todayKey = formatLocalIsoDate(anchorDate);
  const yesterdayDate = addLocalDays(anchorDate, -1);
  const yesterdayKey = formatLocalIsoDate(yesterdayDate);
  const activeToday = activeSet.has(todayKey);

  let currentStreak = 0;
  let cursor: Date | null = activeToday
    ? anchorDate
    : activeSet.has(yesterdayKey)
      ? yesterdayDate
      : null;

  while (cursor !== null && activeSet.has(formatLocalIsoDate(cursor))) {
    currentStreak += 1;
    cursor = addLocalDays(cursor, -1);
  }

  return {
    activeDaysInRange,
    yearActiveDays: activeDates.length,
    currentStreak,
    longestStreak,
    activeToday,
  };
}

function parseLocalIsoDate(iso: string | undefined): Date | null {
  if (!iso) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso.trim());
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (!Number.isInteger(year) || !Number.isInteger(month) || !Number.isInteger(day)) {
    return null;
  }
  const d = new Date(year, month - 1, day);
  if (d.getFullYear() !== year || d.getMonth() !== month - 1 || d.getDate() !== day) {
    return null;
  }
  return d;
}

function formatLocalIsoDate(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function addLocalDays(d: Date, delta: number): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + delta);
}

function normalizeLocalMidnight(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

function quantileSorted(sorted: readonly number[], q: number): number {
  const n = sorted.length;
  if (n === 0) return 0;
  if (n === 1) return sorted[0] ?? 0;
  const pos = (n - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  const loVal = sorted[lo] ?? 0;
  const hiVal = sorted[hi] ?? loVal;
  if (lo === hi) return loVal;
  return loVal + (hiVal - loVal) * (pos - lo);
}

function createLevelClassifier(positiveValues: readonly number[]): (tokens: number) => 0 | 1 | 2 | 3 | 4 {
  const count = positiveValues.length;
  if (count === 0) {
    return () => 0;
  }

  const sorted = [...positiveValues].sort((a, b) => a - b);
  const minVal = sorted[0] ?? 0;
  const maxVal = sorted[count - 1] ?? 0;

  if (count === 1) {
    return (tokens: number) => (tokens > 0 ? 4 : 0);
  }

  if (maxVal <= minVal) {
    return (tokens: number) => (tokens > 0 ? 3 : 0);
  }

  if (count >= 4) {
    const p25 = quantileSorted(sorted, 0.25);
    const p50 = quantileSorted(sorted, 0.5);
    const p75 = quantileSorted(sorted, 0.75);
    return (tokens: number) => {
      if (tokens <= 0) return 0;
      if (tokens <= p25) return 1;
      if (tokens <= p50) return 2;
      if (tokens <= p75) return 3;
      return 4;
    };
  }

  return (tokens: number) => {
    if (tokens <= 0) return 0;
    const ratio = Math.sqrt(tokens / maxVal);
    if (ratio <= 0.25) return 1;
    if (ratio <= 0.52) return 2;
    if (ratio <= 0.78) return 3;
    return 4;
  };
}

function buildMonthLabels(weeks: readonly (readonly HeatmapGridDayCell[])[]): MonthLabelSpec[] {
  const candidates: MonthLabelSpec[] = [];

  for (let colIdx = 0; colIdx < weeks.length; colIdx += 1) {
    const col = weeks[colIdx];
    if (!col) continue;
    for (const cell of col) {
      if (!cell.isFuture && cell.date.getDate() === 1) {
        candidates.push({
          colIndex: colIdx,
          year: cell.date.getFullYear(),
          month: cell.date.getMonth() + 1,
        });
        break;
      }
    }
  }

  const firstCol = weeks[0];
  if (firstCol) {
    const firstValidCell = firstCol.find((cell) => !cell.isFuture);
    const firstCandidate = candidates[0];
    if (firstValidCell && (!firstCandidate || firstCandidate.colIndex >= 3)) {
      candidates.unshift({
        colIndex: 0,
        year: firstValidCell.date.getFullYear(),
        month: firstValidCell.date.getMonth() + 1,
      });
    }
  }

  const placed: MonthLabelSpec[] = [];
  let lastCol = -999;
  for (const item of candidates) {
    if (item.colIndex - lastCol >= 2) {
      placed.push(item);
      lastCol = item.colIndex;
    }
  }
  return placed;
}

/**
 * 日历形态近一年每日计费 Token 消耗热力图（纯计费 Token，不含费用或活跃时长）。
 */
export function renderTokenHeatmap(heatmap: TokenHeatmapData | undefined): string {
  const todayKey = todayIsoDate();
  const todayDate = parseLocalIsoDate(todayKey) ?? normalizeLocalMidnight(new Date());

  const parsedEnd = parseLocalIsoDate(heatmap?.endDate);
  const endDate = parsedEnd ?? todayDate;

  const parsedStart = parseLocalIsoDate(heatmap?.startDate);
  let rawStart = parsedStart && parsedStart.getTime() <= endDate.getTime()
    ? parsedStart
    : addLocalDays(endDate, -364);

  const spanDays = Math.round((endDate.getTime() - rawStart.getTime()) / 86_400_000);
  if (spanDays < 0 || spanDays > MAX_HEATMAP_DAYS) {
    rawStart = addLocalDays(endDate, -364);
  }

  // 起点对齐至周一，终点补全至当周周日，使未到日期也完整呈现在日历网格中
  const mondayIndex = (rawStart.getDay() + 6) % 7;
  const gridStart = addLocalDays(rawStart, -mondayIndex);
  const endMondayIndex = (endDate.getDay() + 6) % 7;
  const gridEnd = addLocalDays(endDate, 6 - endMondayIndex);

  const dayMap = new Map<string, HeatmapDayPoint>();
  for (const pt of heatmap?.days ?? []) {
    if (pt && typeof pt.dayKey === 'string') {
      dayMap.set(pt.dayKey, pt);
    }
  }

  const weeks: HeatmapGridDayCell[][] = [];
  const positiveTokens: number[] = [];
  let currentWeek: HeatmapGridDayCell[] = [];
  let cursor = gridStart;

  while (cursor.getTime() <= gridEnd.getTime()) {
    const dayKey = formatLocalIsoDate(cursor);
    const rowIdx = currentWeek.length;
    const weekdayText = WEEKDAY_LABELS[rowIdx] ?? '周一';
    const isFuture = cursor.getTime() > endDate.getTime();
    const point = isFuture ? undefined : dayMap.get(dayKey);
    const tokens = Math.max(0, point?.tokens ?? 0);

    if (tokens > 0) {
      positiveTokens.push(tokens);
    }

    currentWeek.push({
      dayKey,
      date: cursor,
      weekdayText,
      isFuture,
      tokens,
      inputTokens: Math.max(0, point?.inputTokens ?? 0),
      cacheReadTokens: Math.max(0, point?.cacheReadTokens ?? 0),
      cacheWriteTokens: Math.max(0, point?.cacheWriteTokens ?? 0),
      outputTokens: Math.max(0, point?.outputTokens ?? 0),
      turns: Math.max(0, point?.turns ?? 0),
    });

    if (currentWeek.length === 7) {
      weeks.push(currentWeek);
      currentWeek = [];
    }

    cursor = addLocalDays(cursor, 1);
  }

  const classifyLevel = createLevelClassifier(positiveTokens);
  const totalCols = weeks.length;
  const monthLabels = buildMonthLabels(weeks);

  const monthsHtml = monthLabels
    .map(({ colIndex, year, month }, idx) => {
      // 跨入新年份的 1 月显示完整「YYYY年1月」，避免首尾两个「1月」混淆
      const isYearRollover =
        month === 1 &&
        idx > 0 &&
        monthLabels.slice(0, idx).some((prev) => prev.year < year);
      const labelText = isYearRollover ? `${year}年1月` : `${month}月`;
      const neededCols = isYearRollover ? 4 : 2;
      const isEndAligned = colIndex + neededCols > totalCols;
      const gridColStyle = isEndAligned
        ? `${Math.max(1, totalCols - neededCols + 1)} / -1`
        : `${colIndex + 1} / span ${Math.min(neededCols, Math.max(1, totalCols - colIndex))}`;
      const cls = `heatmap-month-label${isYearRollover ? ' is-year-mark' : ''}${isEndAligned ? ' is-end-aligned' : ''}`;
      return `<span class="${cls}" style="grid-column:${gridColStyle}">${labelText}</span>`;
    })
    .join('');

  const colsHtml = weeks
    .map((week, colIdx) => {
      const cellsHtml = week
        .map((cell) => {
          const level = cell.isFuture ? 0 : classifyLevel(cell.tokens);
          const isToday = !cell.isFuture && cell.dayKey === todayKey;
          const ariaLabel = cell.isFuture
            ? `${cell.dayKey} ${cell.weekdayText}，尚未到达`
            : cell.tokens > 0
              ? `${cell.dayKey} ${cell.weekdayText}，Token 消耗 ${formatTokens(cell.tokens)}`
              : `${cell.dayKey} ${cell.weekdayText}，Token 消耗 0`;
          const futureClass = cell.isFuture ? ' is-future' : '';
          const todayClass = isToday ? ' is-today' : '';
          const futureAttr = cell.isFuture ? ' data-hm-future="1"' : '';
          return `<span class="heatmap-cell hm-lv-${level}${futureClass}${todayClass}" tabindex="0" role="gridcell" aria-label="${escAttr(ariaLabel)}" data-hm-cell=""${futureAttr} data-hm-date="${escAttr(cell.dayKey)}" data-hm-weekday="${escAttr(cell.weekdayText)}" data-hm-level="${level}" data-hm-tokens="${cell.tokens}"></span>`;
        })
        .join('');
      return `<div class="heatmap-col" style="--col-i:${colIdx}">${cellsHtml}</div>`;
    })
    .join('');

  return `<div class="heatmap-scroll" style="--hm-cols:${totalCols}">
    <div class="heatmap-board">
      <div class="heatmap-months" aria-hidden="true">${monthsHtml}</div>
      <div class="heatmap-grid" role="grid" aria-label="近一年每日 Token 消耗热力图">${colsHtml}</div>
    </div>
  </div>`;
}
