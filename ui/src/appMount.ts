import type { ContextBridge } from './api/bridge';
import { renderAuxSessionView } from './components/auxSessionView';
import { renderGlobalOverviewView } from './components/globalOverviewView';
import {
  PLUGIN_DISPLAY_NAME,
  type OverviewRangePreset,
  type OverviewSortMode,
} from './contracts';
import { AppStore, type TokenShareMode } from './state/store';
import { clamp, esc, escAttr } from './utils/dom';
import { EntranceController } from './utils/entrance';
import { formatTokens } from './utils/format';

const HIDDEN_REENTRY_MS = 120;
const AUX_SPIN_CYCLE_MS = 600;

type ShellMode = 'boot' | 'disconnected' | 'aux' | 'global';

interface IntersectionObserverInitV2 extends IntersectionObserverInit {
  trackVisibility?: boolean;
  delay?: number;
}

interface IntersectionObserverEntryV2 extends IntersectionObserverEntry {
  readonly isVisible?: boolean;
}

function hasRenderedViewData(store: AppStore): boolean {
  if (store.booting || !store.connected) return false;
  if (store.surface === 'aux') {
    const painted = store.sessionRes.getPainted(store.sessionKey());
    return Boolean(painted.data) && !(painted.stale && painted.pending);
  }
  const painted = store.overviewRes.getPainted(store.overviewKey());
  return Boolean(painted.data) && !(painted.stale && painted.pending);
}

function getViewScopeKey(store: AppStore): string {
  if (store.surface === 'aux') {
    return `aux:${store.sessionKey()}`;
  }
  return 'global';
}

function getShellMode(store: AppStore): ShellMode {
  if (store.booting) return 'boot';
  if (!store.connected) return 'disconnected';
  return store.surface === 'aux' ? 'aux' : 'global';
}

function renderTopHeader(store: AppStore): string {
  const isAux = store.surface === 'aux';

  if (isAux) {
    const sessionPainted = store.sessionRes.getPainted(store.sessionKey());
    const activeSession = sessionPainted.data;

    const sessionTitle = activeSession?.head.title?.trim() || '当前会话';
    const projectName = activeSession?.head.projectName?.trim();
    const projectTag = projectName ? `<span class="session-caption-project">${esc(projectName)}</span>` : '';
    const refreshIcon = `<svg class="refresh-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.3 8A5.3 5.3 0 1 1 12.15 4.7" /><path d="M12.15 2.15v2.55H9.6" /></svg>`;

    return `<header class="app-header app-header-aux">
      <div class="session-caption">
        <h1 class="session-caption-text">${esc(sessionTitle)}</h1>
        ${projectTag}
      </div>
      <button type="button" class="btn btn-xs btn-secondary icon-refresh-btn" data-action="refresh-aux" aria-label="刷新当前会话统计">
        ${refreshIcon}<span>刷新</span>
      </button>
    </header>`;
  }

  // 全局主界面为单页形态，无需顶部标签切换栏
  return '';
}

function renderMainContent(store: AppStore): string {
  return store.surface === 'aux'
    ? renderAuxSessionView(store)
    : renderGlobalOverviewView(store);
}

function renderFullShell(store: AppStore): string {
  if (store.booting) {
    return `<div class="boot-screen">
      <div class="boot-spinner" aria-hidden="true"></div>
      <div class="boot-text">正在连接「${esc(PLUGIN_DISPLAY_NAME)}」服务…</div>
    </div>`;
  }

  if (!store.connected) {
    return `<header class="app-header">
      <div class="header-top-row">
        <div class="brand-lockup">
          <h1 class="brand-title">${esc(PLUGIN_DISPLAY_NAME)}</h1>
        </div>
      </div>
    </header>
    <main class="app-main">
      <div class="card">
        <div class="empty-block">
          <div class="empty-title">未连接到宿主服务</div>
          <div class="empty-desc">${esc(store.connectionError || '请在右侧辅助面板或左侧导航栏中打开「用量统计」。')}</div>
        </div>
      </div>
    </main>`;
  }

  return `${renderTopHeader(store)}
  <main class="app-main surface-${escAttr(store.surface)}">
    <div class="panel-container">${renderMainContent(store)}</div>
  </main>`;
}

function syncPersistentHeader(root: HTMLElement, store: AppStore): void {
  if (store.surface === 'aux') {
    const activeSession = store.sessionRes.getPainted(store.sessionKey()).data;
    const sessionTitle = activeSession?.head.title?.trim() || '当前会话';
    const projectName = activeSession?.head.projectName?.trim() || '';

    const titleEl = root.querySelector<HTMLElement>('.session-caption-text');
    if (titleEl && titleEl.textContent !== sessionTitle) {
      titleEl.textContent = sessionTitle;
    }

    const captionEl = root.querySelector<HTMLElement>('.session-caption');
    if (captionEl) {
      let projectEl = captionEl.querySelector<HTMLElement>('.session-caption-project');
      if (projectName) {
        if (!projectEl) {
          projectEl = document.createElement('span');
          projectEl.className = 'session-caption-project';
          captionEl.appendChild(projectEl);
        }
        if (projectEl.textContent !== projectName) {
          projectEl.textContent = projectName;
        }
      } else if (projectEl) {
        projectEl.remove();
      }
    }
  }
}

export function mountApp(bridge: ContextBridge): void {
  const root = document.getElementById('app');
  if (!root) return;

  const store = new AppStore(bridge);
  const entrance = new EntranceController();

  let rafPending = false;
  let deferredPaintPending = false;
  let lastShellMode: ShellMode | null = null;
  let lastScopeKey = getViewScopeKey(store);
  let lastPaintedHasData = false;
  let hiddenSince: number | null = null;

  let auxRefreshSpinAnim: Animation | null = null;
  let auxRefreshDone = true;
  let auxRefreshRunId = 0;

  let activeHlScope: HTMLElement | null = null;
  let activeHlKey: string | null = null;
  let activeHmCell: HTMLElement | null = null;

  interface SliderMetric {
    left: number;
    width: number;
  }

  interface ActiveSlideState {
    fromLeft: number;
    fromWidth: number;
    toLeft: number;
    toWidth: number;
    startedAt: number;
    duration: number;
  }

  const SLIDE_DURATION_MS = 280;
  const segMetrics = new Map<string, SliderMetric>();
  const pendingSlides = new Set<string>();
  const activeSlides = new Map<string, ActiveSlideState>();
  const sliderAnims = new WeakMap<HTMLElement, Animation>();

  const prefersReducedMotion = (): boolean =>
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  const measureSliderTarget = (group: HTMLElement): SliderMetric | null => {
    const activeBtn = group.querySelector<HTMLElement>('.seg-btn.is-active, .tab-btn.is-active');
    if (!activeBtn) return null;
    const isTabBar = group.classList.contains('tab-bar');
    const inset = isTabBar ? 8 : 0;
    const width = Math.max(0, activeBtn.offsetWidth - inset * 2);
    const left = activeBtn.offsetLeft + inset;
    if (width <= 0) return null;
    return { left, width };
  };

  const captureLiveSliderMetric = (group: HTMLElement): SliderMetric | null => {
    const slider = group.querySelector<HTMLElement>('.seg-slider, .tab-slider');
    if (slider) {
      const gRect = group.getBoundingClientRect();
      const sRect = slider.getBoundingClientRect();
      if (sRect.width > 0 && gRect.width > 0) {
        return {
          left: sRect.left - gRect.left - group.clientLeft,
          width: sRect.width,
        };
      }
    }
    return measureSliderTarget(group);
  };

  const syncSliders = (allowAnimate: boolean): void => {
    const now = performance.now();
    const reduced = prefersReducedMotion();

    if (!allowAnimate) {
      activeSlides.clear();
    }

    for (const group of root.querySelectorAll<HTMLElement>('[data-seg-id]')) {
      const segId = group.dataset.segId;
      if (!segId) continue;
      const slider = group.querySelector<HTMLElement>('.seg-slider, .tab-slider');
      if (!slider) continue;

      const target = measureSliderTarget(group);
      if (!target) {
        sliderAnims.get(slider)?.cancel();
        slider.style.opacity = '0';
        continue;
      }

      slider.style.opacity = '1';
      slider.style.width = `${target.width}px`;
      slider.style.transform = `translate3d(${target.left}px, 0, 0)`;

      const prev = segMetrics.get(segId);
      const shouldStartSlide =
        allowAnimate &&
        !reduced &&
        pendingSlides.has(segId) &&
        prev !== undefined &&
        (Math.abs(prev.left - target.left) > 0.5 || Math.abs(prev.width - target.width) > 0.5);

      if (shouldStartSlide && prev) {
        pendingSlides.delete(segId);
        sliderAnims.get(slider)?.cancel();
        activeSlides.set(segId, {
          fromLeft: prev.left,
          fromWidth: prev.width,
          toLeft: target.left,
          toWidth: target.width,
          startedAt: now,
          duration: SLIDE_DURATION_MS,
        });
      } else {
        pendingSlides.delete(segId);
      }

      segMetrics.set(segId, target);

      const running = activeSlides.get(segId);
      if (running && !reduced) {
        const elapsed = now - running.startedAt;
        if (elapsed >= running.duration) {
          activeSlides.delete(segId);
        } else if (typeof slider.animate === 'function') {
          const existingAnim = sliderAnims.get(slider);
          if (
            existingAnim &&
            existingAnim.playState === 'running' &&
            Math.abs(running.toLeft - target.left) <= 0.5 &&
            Math.abs(running.toWidth - target.width) <= 0.5
          ) {
            continue;
          }
          existingAnim?.cancel();
          try {
            const anim = slider.animate(
              [
                {
                  transform: `translate3d(${running.fromLeft}px, 0, 0)`,
                  width: `${running.fromWidth}px`,
                },
                {
                  transform: `translate3d(${target.left}px, 0, 0)`,
                  width: `${target.width}px`,
                },
              ],
              {
                duration: running.duration,
                easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
                fill: 'none',
              },
            );
            sliderAnims.set(slider, anim);
            if (elapsed > 0) {
              anim.currentTime = elapsed;
            }
          } catch {
            activeSlides.delete(segId);
          }
        }
      }
    }
  };

  interface HeatmapTooltipRefs {
    root: HTMLDivElement;
    dateEl: HTMLDivElement;
    dotEl: HTMLSpanElement;
    valEl: HTMLElement;
  }

  const createHeatmapTooltip = (): HeatmapTooltipRefs | null => {
    if (typeof document === 'undefined' || !document.body) return null;
    for (const stale of document.body.querySelectorAll('.heatmap-tooltip')) {
      stale.remove();
    }
    const el = document.createElement('div');
    el.className = 'heatmap-tooltip';
    el.setAttribute('role', 'tooltip');
    el.setAttribute('aria-hidden', 'true');

    const dateEl = document.createElement('div');
    dateEl.className = 'heatmap-tooltip-date';

    const mainEl = document.createElement('div');
    mainEl.className = 'heatmap-tooltip-main';

    const dotEl = document.createElement('span');
    dotEl.className = 'heatmap-tooltip-dot hm-lv-0';

    const labelEl = document.createElement('span');
    labelEl.className = 'heatmap-tooltip-label';
    labelEl.textContent = 'Token 消耗：';

    const valEl = document.createElement('strong');
    valEl.className = 'heatmap-tooltip-val';

    mainEl.append(dotEl, labelEl, valEl);

    el.append(dateEl, mainEl);
    document.body.appendChild(el);

    return { root: el, dateEl, dotEl, valEl };
  };

  const hmTooltip = createHeatmapTooltip();

  const hideHeatmapTooltip = (): void => {
    activeHmCell = null;
    if (!hmTooltip) return;
    if (!hmTooltip.root.classList.contains('is-visible')) return;
    hmTooltip.root.classList.remove('is-visible');
    hmTooltip.root.setAttribute('aria-hidden', 'true');
  };

  const showHeatmapTooltip = (cell: HTMLElement): void => {
    if (!hmTooltip) return;
    const date = cell.dataset.hmDate ?? '';
    if (!date) {
      hideHeatmapTooltip();
      return;
    }

    const weekday = cell.dataset.hmWeekday ?? '';
    const isFuture = cell.dataset.hmFuture === '1';
    const levelRaw = Number(cell.dataset.hmLevel ?? '0');
    const level = Number.isFinite(levelRaw) ? Math.min(4, Math.max(0, Math.round(levelRaw))) : 0;
    const tokens = Number(cell.dataset.hmTokens ?? '0');

    const baseDateText = weekday ? `${date} · ${weekday}` : date;
    hmTooltip.dateEl.textContent = isFuture ? `${baseDateText}（未到）` : baseDateText;
    hmTooltip.dotEl.className = `heatmap-tooltip-dot hm-lv-${level}`;
    hmTooltip.valEl.textContent = Number.isFinite(tokens) && tokens > 0 ? formatTokens(tokens) : '0';

    // 先归零定位再测量自然宽高，避免上次停靠在视口右边缘导致折行测算失真（同一同步帧内无中间绘制）
    hmTooltip.root.style.left = '0px';
    hmTooltip.root.style.top = '0px';

    const cellRect = cell.getBoundingClientRect();
    const tipRect = hmTooltip.root.getBoundingClientRect();
    const tipW = hmTooltip.root.offsetWidth || tipRect.width;
    const tipH = hmTooltip.root.offsetHeight || tipRect.height;
    const pad = 12;
    const gap = 8;
    const vw = window.innerWidth || document.documentElement.clientWidth || 1024;
    const vh = window.innerHeight || document.documentElement.clientHeight || 768;

    const maxLeft = Math.max(pad, vw - tipW - pad);
    const left = clamp(cellRect.left + cellRect.width / 2 - tipW / 2, pad, maxLeft);

    let top = cellRect.top - tipH - gap;
    if (top < pad) {
      top = cellRect.bottom + gap;
    }
    const maxTop = Math.max(pad, vh - tipH - pad);
    top = clamp(top, pad, maxTop);

    hmTooltip.root.style.left = `${Math.round(left)}px`;
    hmTooltip.root.style.top = `${Math.round(top)}px`;
    hmTooltip.root.classList.add('is-visible');
    hmTooltip.root.setAttribute('aria-hidden', 'false');
    activeHmCell = cell;
  };

  const clearHighlight = (): void => {
    if (!activeHlScope) return;
    activeHlScope.classList.remove('has-hl');
    for (const node of activeHlScope.querySelectorAll<Element>('[data-hl-item]')) {
      node.classList.remove('is-hl-match');
    }
    activeHlScope = null;
    activeHlKey = null;
  };

  const applyHighlight = (scope: HTMLElement, key: string): void => {
    if (activeHlScope === scope && activeHlKey === key) return;
    if (activeHlScope && activeHlScope !== scope) {
      clearHighlight();
    }
    activeHlScope = scope;
    activeHlKey = key;
    scope.classList.add('has-hl');
    for (const node of scope.querySelectorAll<Element>('[data-hl-item]')) {
      const matched = node.getAttribute('data-hl-key') === key;
      node.classList.toggle('is-hl-match', matched);
    }
  };

  const flushDeferredPaint = (): void => {
    if (!deferredPaintPending) return;
    deferredPaintPending = false;
    schedulePaint();
  };

  const paint = (): void => {
    rafPending = false;
    activeHlScope = null;
    activeHlKey = null;
    hideHeatmapTooltip();

    const nextShellMode = getShellMode(store);
    const nextScopeKey = getViewScopeKey(store);
    const hasDataNow = hasRenderedViewData(store);

    // 侧边栏切换到另一会话时，为新会话武装一次入场动效（主界面内切换子标签不触发）
    if (
      store.surface === 'aux' &&
      lastPaintedHasData &&
      nextScopeKey !== lastScopeKey &&
      nextScopeKey !== 'aux:__current__'
    ) {
      entrance.cancel(root);
      entrance.arm();
    } else if (entrance.isPlaying) {
      entrance.cancel(root);
    }

    const canPatchBodyInPlace =
      lastShellMode === nextShellMode &&
      (nextShellMode === 'aux' || nextShellMode === 'global');

    const panelContainer = canPatchBodyInPlace
      ? root.querySelector<HTMLElement>('.panel-container')
      : null;

    if (canPatchBodyInPlace && panelContainer) {
      // 保留持久 <header>，仅更新主内容区与标题文本，确保右侧「刷新」图标旋转零抖动
      syncPersistentHeader(root, store);
      panelContainer.innerHTML = renderMainContent(store);
    } else {
      const prevMain = root.querySelector('.app-main');
      const savedScrollTop = prevMain ? prevMain.scrollTop : 0;

      root.innerHTML = renderFullShell(store);

      const nextMain = root.querySelector('.app-main');
      if (nextMain && savedScrollTop > 0) {
        nextMain.scrollTop = savedScrollTop;
      }
    }

    lastShellMode = nextShellMode;
    lastScopeKey = nextScopeKey;
    lastPaintedHasData = hasDataNow;

    syncSliders(true);

    if (entrance.isArmed && hasDataNow) {
      entrance.consumeAndPlay(root, flushDeferredPaint);
    }
  };

  const schedulePaint = (): void => {
    // 若后台静默轮询恰好落在入场动效窗口内且视图未切换，延后至动效落位后静默应用
    if (
      entrance.isPlaying &&
      lastPaintedHasData &&
      hasRenderedViewData(store) &&
      getViewScopeKey(store) === lastScopeKey
    ) {
      deferredPaintPending = true;
      return;
    }
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(paint);
  };

  store.subscribe(schedulePaint);

  const replayEntranceNow = (): void => {
    if (hasRenderedViewData(store)) {
      if (deferredPaintPending) {
        deferredPaintPending = false;
        entrance.arm();
        schedulePaint();
      } else {
        entrance.replayOnCurrentDom(root, flushDeferredPaint);
      }
      // 每次切回界面顺带做一次按需静默增量校对（无变更零重绘）
      void store.refreshVisibleView();
    } else {
      entrance.arm();
    }
  };

  // 若宿主通过重新调用入口工具再次点进 MCP App，重播一次入场动效
  store.subscribeEntrypointReopen(() => {
    hiddenSince = null;
    replayEntranceNow();
  });

  // 多通道真实离场/再进入监测：兼容 visibilitychange、display:none、visibility:hidden、z-index 遮挡与 0×0 折叠
  let docVisible = typeof document === 'undefined' ? true : document.visibilityState !== 'hidden';
  const initRect = root.getBoundingClientRect();
  let boxVisible = initRect.width > 0 && initRect.height > 0;
  let ioVisible = true;

  const syncVisibilityState = (): void => {
    const visibleNow = docVisible && boxVisible && ioVisible;
    if (!visibleNow) {
      hideHeatmapTooltip();
      if (hiddenSince === null) {
        hiddenSince = Date.now();
      }
      if (entrance.isPlaying) {
        entrance.cancel(root);
      }
      return;
    }
    if (hiddenSince === null) return;
    const awayMs = Date.now() - hiddenSince;
    hiddenSince = null;
    if (awayMs < HIDDEN_REENTRY_MS) return;
    replayEntranceNow();
  };

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
      docVisible = document.visibilityState !== 'hidden';
      syncVisibilityState();
    });
  }

  if (typeof window !== 'undefined') {
    window.addEventListener('pageshow', (event) => {
      if (event.persisted) {
        hiddenSince = null;
        replayEntranceNow();
      }
    });
  }

  if (typeof ResizeObserver !== 'undefined' && typeof document !== 'undefined') {
    const ro = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      boxVisible = entry.contentRect.width > 0 && entry.contentRect.height > 0;
      syncVisibilityState();
      if (boxVisible) {
        syncSliders(false);
      }
    });
    ro.observe(document.documentElement);
  }

  if (typeof IntersectionObserver !== 'undefined' && typeof document !== 'undefined' && document.body) {
    const sentinel = document.createElement('div');
    sentinel.className = 'visibility-sentinel';
    sentinel.setAttribute('aria-hidden', 'true');
    document.body.appendChild(sentinel);

    let ioV2Trusted = false;
    const onIntersect: IntersectionObserverCallback = (entries) => {
      const entry = entries[entries.length - 1] as IntersectionObserverEntryV2 | undefined;
      if (!entry) return;
      if (entry.isVisible === true) {
        ioV2Trusted = true;
      }
      // 仅当宿主环境实证支持 isVisible === true 后才采信 IOv2 遮挡判断，防止祖先滤镜误伤首屏动效
      ioVisible = ioV2Trusted
        ? Boolean(entry.isIntersecting && entry.isVisible)
        : Boolean(entry.isIntersecting);
      syncVisibilityState();
    };

    try {
      const ioV2Options: IntersectionObserverInitV2 = {
        threshold: 0.01,
        trackVisibility: true,
        delay: 100,
      };
      const io = new IntersectionObserver(onIntersect, ioV2Options);
      io.observe(sentinel);
    } catch {
      const io = new IntersectionObserver(onIntersect, { threshold: 0.01 });
      io.observe(sentinel);
    }
  }

  // 仅在点击侧边栏「刷新」按钮时驱动持久 SVG 图标执行 GPU 顺滑整圈旋转（零重绘抖动）
  const triggerAuxRefresh = (): void => {
    const runId = ++auxRefreshRunId;
    auxRefreshDone = false;
    const iconEl = root.querySelector<SVGElement>('.icon-refresh-btn .refresh-icon');

    const runOneTurn = (): void => {
      if (runId !== auxRefreshRunId || !iconEl || !iconEl.isConnected) return;
      if (typeof iconEl.animate !== 'function') return;
      try {
        auxRefreshSpinAnim?.cancel();
        const anim = iconEl.animate(
          [
            { transform: 'rotate(0deg)' },
            { transform: 'rotate(360deg)' },
          ],
          {
            duration: AUX_SPIN_CYCLE_MS,
            easing: 'cubic-bezier(0.32, 0, 0.2, 1)',
            fill: 'none',
          },
        );
        auxRefreshSpinAnim = anim;
        anim.onfinish = () => {
          if (runId !== auxRefreshRunId) return;
          auxRefreshSpinAnim = null;
          if (!auxRefreshDone) {
            runOneTurn();
          }
        };
      } catch {
        // ignore animation error
      }
    };

    runOneTurn();

    void store.loadAuxView(false, true, true).finally(() => {
      if (runId === auxRefreshRunId) {
        auxRefreshDone = true;
      }
    });
  };

  // 零重绘单向联动高亮 + 热力图悬浮提示（事件委托）
  root.addEventListener('mouseover', (event) => {
    const target = event.target as Element | null;
    const trigger = target?.closest('[data-hl-trigger][data-hl-key]');
    const scope = trigger?.closest<HTMLElement>('[data-hl-scope]');
    const key = trigger?.getAttribute('data-hl-key');
    if (scope && key) {
      applyHighlight(scope, key);
    } else if (activeHlScope) {
      clearHighlight();
    }

    const hmCell = target?.closest<HTMLElement>('[data-hm-cell]');
    if (hmCell) {
      if (activeHmCell !== hmCell || !hmTooltip?.root.classList.contains('is-visible')) {
        showHeatmapTooltip(hmCell);
      }
    } else if (activeHmCell !== null) {
      hideHeatmapTooltip();
    }
  });

  root.addEventListener('mouseleave', () => {
    clearHighlight();
    hideHeatmapTooltip();
  });

  root.addEventListener('focusin', (event) => {
    const target = event.target as Element | null;
    const hmCell = target?.closest<HTMLElement>('[data-hm-cell]');
    if (hmCell) {
      showHeatmapTooltip(hmCell);
    }
  });

  root.addEventListener('focusout', (event) => {
    const nextTarget = event.relatedTarget as Element | null;
    if (!nextTarget?.closest('[data-hm-cell]')) {
      hideHeatmapTooltip();
    }
  });

  if (typeof document !== 'undefined') {
    document.addEventListener('scroll', hideHeatmapTooltip, { capture: true, passive: true });
  }

  if (typeof window !== 'undefined') {
    window.addEventListener('resize', hideHeatmapTooltip, { passive: true });
  }

  // Delegated click handler
  root.addEventListener('click', (event) => {
    const target = event.target as HTMLElement | null;
    const el = target?.closest<HTMLElement>('[data-action]');
    if (!el) return;

    const action = el.dataset.action;
    if (!action) return;

    // Checkbox / select / number input actions are handled on `change`
    if (el.tagName === 'INPUT' || el.tagName === 'SELECT') return;

    // 已处于目标态的重复点击（如双击切换按钮的第二下）直接忽略，绝不打断正在播放的切换动效
    if (
      (action === 'set-overview-range' && el.dataset.range === store.rangePreset) ||
      (action === 'set-token-share-mode' && el.dataset.mode === store.tokenShareMode) ||
      (action === 'set-overview-sort' && el.dataset.sort === store.sortBy) ||
      (action === 'select-trend-day' && Boolean(el.dataset.day) && el.dataset.day === store.selectedTrendDay)
    ) {
      return;
    }

    // 界面内发生新的有效交互时立即收敛旧动效，确保后续操作即时响应且不卡顿
    if (entrance.isPlaying) {
      entrance.cancel(root);
    }

    // 记录被点击的切换组当前实时视觉位置，供紧随其后的重绘驱动滑块顺滑平移
    const segGroupEl = el.closest<HTMLElement>('[data-seg-id]');
    const clickedSegId = segGroupEl?.dataset.segId;
    if (clickedSegId && segGroupEl) {
      const curMetric = captureLiveSliderMetric(segGroupEl);
      if (curMetric) {
        segMetrics.set(clickedSegId, curMetric);
      }
      pendingSlides.add(clickedSegId);
    }

    switch (action) {
      case 'refresh-aux': {
        triggerAuxRefresh();
        break;
      }
      case 'retry-session': {
        void store.loadAuxView(false, true, true);
        break;
      }
      case 'set-overview-range': {
        const preset = el.dataset.range as OverviewRangePreset | undefined;
        if (preset && preset !== store.rangePreset) {
          entrance.arm('overview');
          store.setOverviewRange(preset);
        }
        break;
      }
      case 'refresh-overview': {
        void store.loadGlobalView(false, true, true);
        break;
      }
      case 'select-trend-day': {
        const day = el.dataset.day || null;
        store.selectTrendDay(day);
        break;
      }
      case 'set-token-share-mode': {
        const mode = el.dataset.mode as TokenShareMode | undefined;
        if ((mode === 'type' || mode === 'project') && mode !== store.tokenShareMode) {
          entrance.arm('share');
          store.setTokenShareMode(mode);
        }
        break;
      }
      case 'set-overview-sort': {
        const sort = el.dataset.sort as OverviewSortMode | undefined;
        if (sort && sort !== store.sortBy) {
          entrance.arm('sessions');
          store.setOverviewSort(sort);
        }
        break;
      }
      case 'toggle-project-group': {
        const project = el.dataset.project;
        if (project) store.toggleProjectCollapsed(project);
        break;
      }
      case 'toggle-today-project-group': {
        const project = el.dataset.project;
        if (project) store.toggleTodayProjectExpanded(project);
        break;
      }
      case 'load-more-overview': {
        void store.loadMoreOverviewSessions();
        break;
      }
      case 'refresh-settings': {
        void store.loadStorageStats(false);
        break;
      }
      case 'request-clear-cache': {
        store.setClearConfirmPending(true);
        break;
      }
      case 'cancel-clear-cache': {
        store.setClearConfirmPending(false);
        break;
      }
      case 'confirm-clear-cache': {
        void store.executeClearCache();
        break;
      }
    }
  });

  // Delegated change handler for inputs & checkboxes
  root.addEventListener('change', (event) => {
    const el = event.target as HTMLInputElement | HTMLSelectElement | null;
    if (!el) return;
    const action = el.dataset.action;
    if (!action) return;

    if (entrance.isPlaying) {
      entrance.cancel(root);
    }

    switch (action) {
      case 'toggle-clear-events': {
        store.setClearOption('clearHookEvents', (el as HTMLInputElement).checked);
        break;
      }
    }
  });

  // Keyboard accessibility for Enter/Space on custom interactive elements
  root.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      hideHeatmapTooltip();
      return;
    }

    const target = event.target as HTMLElement | null;
    if (!target) return;

    if (event.key === 'Enter' || event.key === ' ') {
      const btnLike = target.closest<HTMLElement>('[role="button"][data-action]');
      if (btnLike && btnLike.tagName !== 'BUTTON') {
        event.preventDefault();
        btnLike.click();
      }
    }
  });

  paint();
  void store.start();
}
