import {
  extractConversationIdFromUnknown,
  type ContextBridge,
  type EntrypointInputHint,
  type SurfaceMode,
} from '../api/bridge';
import type {
  ClearCacheResponse,
  EntrypointPayload,
  FleetSnapshot,
  OverviewRangePreset,
  OverviewResponse,
  OverviewSessionCard,
  OverviewSortMode,
  SessionOption,
  SessionViewData,
  SettingsResponse,
} from '../contracts';
import { daysAgoIsoDate, todayIsoDate } from '../utils/format';
import { BoundedCache, disposeAllRetention, makeRetentionCache } from './retention';

const FOCUS_DEBOUNCE_MS = 1_500;
const COVERAGE_REFRESH_MS = 1_000;
const COVERAGE_REFRESH_MAX_MS = 15_000;
const COVERAGE_REFRESH_ATTEMPTS = 10;

export interface HeldEntry<T> {
  key: string;
  revision: string;
  value: T;
}

export interface PaintedResource<T> {
  data: T | null;
  pending: boolean;
  manualPending: boolean;
  stale: boolean;
  error: boolean;
  errorMessage: string | null;
  revision: string | null;
}

export interface FetchResult<T> {
  revision: string;
  unchanged: boolean;
  value?: T | null;
}

/**
 * heldRef + stale 保旧状态机：
 * - 携带 revision 发起增量拉取，unchanged: true 零重绘；
 * - 任何请求失败/异常绝不清空 held，仅标记 stale + error；
 * - inFlight 并发防重入，自动合并后续触发队列；
 * - 配合 BoundedCache 缓存多会话/多筛选键的最近快照。
 */
export class HeldResource<T> {
  private held: HeldEntry<T> | null = null;
  private pending = false;
  private manualPending = false;
  private didPaintPending = false;
  private stale = false;
  private error = false;
  private errorMessage: string | null = null;
  private inFlight = false;
  private queued: {
    key: string;
    fetcher: (revision: string | undefined) => Promise<FetchResult<T> | null>;
    silent: boolean;
    force: boolean;
    manual: boolean;
  } | null = null;

  constructor(
    private readonly cache: BoundedCache<string, { revision: string; value: T }>,
    private readonly onNotify: () => void,
  ) {}

  getPainted(activeKey: string): PaintedResource<T> {
    if (this.pending || this.manualPending) {
      this.didPaintPending = true;
    }
    const exact = this.held?.key === activeKey ? this.held : null;
    if (exact) {
      return {
        data: exact.value,
        pending: this.pending,
        manualPending: this.manualPending,
        stale: this.stale,
        error: this.error,
        errorMessage: this.errorMessage,
        revision: exact.revision,
      };
    }
    const cached = this.cache.get(activeKey);
    if (cached) {
      return {
        data: cached.value,
        pending: this.pending,
        manualPending: this.manualPending,
        stale: this.stale,
        error: this.error,
        errorMessage: this.errorMessage,
        revision: cached.revision,
      };
    }
    const fallback = !this.error ? this.held : null;
    return {
      data: fallback ? fallback.value : null,
      pending: this.pending,
      manualPending: this.manualPending,
      stale: this.stale || fallback !== null,
      error: this.error,
      errorMessage: this.errorMessage,
      revision: null,
    };
  }

  getCurrentHeld(activeKey: string): HeldEntry<T> | null {
    if (this.held?.key === activeKey) return this.held;
    const cached = this.cache.get(activeKey);
    if (cached) {
      this.held = { key: activeKey, revision: cached.revision, value: cached.value };
      return this.held;
    }
    return null;
  }

  seed(key: string, revision: string, value: T): void {
    this.held = { key, revision, value };
    this.cache.set(key, { revision, value });
    this.error = false;
    this.stale = false;
    this.errorMessage = null;
  }

  invalidateAll(): void {
    this.cache.clear();
    if (this.held) {
      this.held = { ...this.held, revision: '' };
    }
  }

  async load(
    key: string,
    fetcher: (revision: string | undefined) => Promise<FetchResult<T> | null>,
    options: { silent?: boolean; force?: boolean; manual?: boolean } = {},
  ): Promise<boolean> {
    const silent = options.silent ?? false;
    const force = options.force ?? false;
    const manual = options.manual ?? false;

    if (this.inFlight) {
      this.queued = {
        key,
        fetcher,
        silent: this.queued ? this.queued.silent && silent : silent,
        force: Boolean(this.queued?.force || force),
        manual: Boolean(this.queued?.manual || manual),
      };
      if (manual && !this.manualPending) {
        this.manualPending = true;
        this.onNotify();
      }
      return false;
    }

    this.inFlight = true;
    const existing = this.getCurrentHeld(key);
    const shouldPaintPending = !silent && (existing === null || manual);
    this.pending = true;
    this.manualPending = manual;
    if (shouldPaintPending) {
      this.onNotify();
    }

    let didUpdate = false;
    try {
      const reqRevision = force ? undefined : existing?.revision || undefined;
      const res = await fetcher(reqRevision);
      if (res === null) {
        this.error = true;
        this.stale = true;
        this.errorMessage = '数据返回为空，已保留旧快照';
        didUpdate = true;
        return false;
      }

      if (res.unchanged) {
        const hadIssue = this.error || this.stale;
        this.error = false;
        this.stale = false;
        this.errorMessage = null;
        if (hadIssue) {
          didUpdate = true;
        }
        return false;
      }

      this.error = false;
      this.stale = false;
      this.errorMessage = null;
      if (res.value !== undefined && res.value !== null) {
        this.held = { key, revision: res.revision, value: res.value };
        this.cache.set(key, { revision: res.revision, value: res.value });
        didUpdate = true;
      } else if (res.value === null) {
        // Explicit empty result (e.g., no session yet)
        if (this.held?.key === key) {
          this.held = null;
        }
        didUpdate = true;
      }
      return didUpdate;
    } catch (err) {
      this.error = true;
      this.stale = true;
      this.errorMessage = err instanceof Error ? err.message : String(err);
      didUpdate = true;
      return false;
    } finally {
      const next = this.queued;
      this.queued = null;
      this.inFlight = false;
      this.pending = false;
      this.manualPending = false;
      if (next) {
        // 若仍有后续排队请求，保留 didPaintPending 标记直到整条链彻底完成，杜绝按钮卡在「刷新中…」
        if (didUpdate) {
          this.onNotify();
        }
        void this.load(next.key, next.fetcher, {
          silent: next.silent,
          force: next.force,
          manual: next.manual,
        });
      } else {
        const mustNotify = didUpdate || shouldPaintPending || this.didPaintPending;
        this.didPaintPending = false;
        if (mustNotify) {
          this.onNotify();
        }
      }
    }
  }
}

export interface OverviewState {
  range: OverviewResponse['range'];
  coverage: OverviewResponse['coverage'];
  kpi: OverviewResponse['kpi'];
  daily7d: OverviewResponse['daily7d'];
  tokenHeatmap: OverviewResponse['tokenHeatmap'];
  tokenParts: OverviewResponse['tokenParts'];
  projectBreakdown: OverviewResponse['projectBreakdown'];
  todayDetail: OverviewResponse['todayDetail'];
  rankings: OverviewResponse['rankings'];
  sessionsPage: OverviewResponse['sessionsPage'];
}

export type TokenShareMode = 'type' | 'project';

export class AppStore {
  readonly bridge: ContextBridge;

  // Shell state
  connected = false;
  booting = true;
  connectionError: string | null = null;
  surface: SurfaceMode = 'aux';

  // Local index cache storage state
  storageStats: SettingsResponse['storageStats'] | null = null;
  settingsFeedback: { text: string; tone: 'success' | 'danger' } | null = null;
  clearConfirmPending = false;
  clearOptions = { clearHookEvents: false };
  clearingCache = false;
  clearResult: ClearCacheResponse | null = null;

  // Aux Pane state（单页合并展示当前会话总计与编队拓扑）
  sessions: SessionOption[] = [];
  hostPinnedConversationId: string | null = null;
  activeConversationId: string | null = null;

  // Global Overview state（固定默认「近 7 天」+「最近使用」）
  rangePreset: OverviewRangePreset = '7d';
  sortBy: OverviewSortMode = 'recent';
  readonly groupByProject = true;
  tokenShareMode: TokenShareMode = 'type';
  overviewLoadingMore = false;
  selectedTrendDay: string | null = null;
  collapsedProjects = new Set<string>();
  expandedTodayProjects = new Set<string>();

  // Bounded caches & held resources
  readonly sessionRes: HeldResource<SessionViewData>;
  readonly fleetRes: HeldResource<FleetSnapshot>;
  readonly overviewRes: HeldResource<OverviewState>;

  private readonly listeners = new Set<() => void>();
  private readonly reopenListeners = new Set<() => void>();
  private notifyBatchDepth = 0;
  private notifyDirty = false;
  private coverageTimer: ReturnType<typeof setTimeout> | null = null;
  private feedbackTimer: ReturnType<typeof setTimeout> | null = null;
  private fallbackBootTimer: ReturnType<typeof setTimeout> | null = null;
  private coverageAttempts = 0;
  private lastFocusPollAt = 0;
  private didReceiveEntrypoint = false;

  constructor(bridge: ContextBridge) {
    this.bridge = bridge;
    this.surface = bridge.isSidecar ? 'aux' : 'global';
    const notify = () => this.notify();
    this.sessionRes = new HeldResource<SessionViewData>(makeRetentionCache('sessionViews'), notify);
    this.fleetRes = new HeldResource<FleetSnapshot>(makeRetentionCache('fleetSnapshots'), notify);
    this.overviewRes = new HeldResource<OverviewState>(makeRetentionCache('overviewSnapshots'), notify);
  }

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  subscribeEntrypointReopen(listener: () => void): () => void {
    this.reopenListeners.add(listener);
    return () => this.reopenListeners.delete(listener);
  }

  notify(): void {
    if (this.notifyBatchDepth > 0) {
      this.notifyDirty = true;
      return;
    }
    this.flushListeners();
  }

  private flushListeners(): void {
    for (const fn of this.listeners) {
      fn();
    }
  }

  private async runBatched<T>(fn: () => Promise<T>): Promise<T> {
    this.notifyBatchDepth += 1;
    try {
      return await fn();
    } finally {
      this.notifyBatchDepth -= 1;
      if (this.notifyBatchDepth === 0 && this.notifyDirty) {
        this.notifyDirty = false;
        this.flushListeners();
      }
    }
  }

  async start(): Promise<void> {
    const outcome = await this.bridge.connect({
      onToolInput: (hint) => this.handleToolInput(hint),
      onToolResult: (payload) => this.handleToolResult(payload),
      onHostContextChanged: (ctx) => {
        const nextHostCid = extractConversationIdFromUnknown(ctx);
        if (nextHostCid && nextHostCid !== this.hostPinnedConversationId) {
          this.hostPinnedConversationId = nextHostCid;
          this.switchDisplayedConversation(nextHostCid);
          if (this.connected && this.surface === 'aux') {
            void this.loadActiveSurface(false);
          }
        }
      },
    });

    this.connected = outcome.connected;
    this.booting = false;

    if (!outcome.connected) {
      this.connectionError = outcome.errorMessage || '无法与 Antigravity MCP App 宿主建立连接';
      this.notify();
      return;
    }

    const liveCid = outcome.hostConversationId ?? this.bridge.getCurrentConversationId();
    if (liveCid && !this.hostPinnedConversationId) {
      this.hostPinnedConversationId = liveCid;
      this.activeConversationId = liveCid;
    }
    // 严格固定视图归属：右侧栏 Sidecar 仅显示当前会话（aux），左侧栏 MCP App 仅显示全局总览（global）
    this.surface = this.bridge.isSidecar ? 'aux' : 'global';
    this.setupTimers();
    this.notify();

    if (this.bridge.isSidecar) {
      // Sidecar 模式不经过 MCP ontoolresult，连接后立即拉取当前会话统计
      void this.loadActiveSurface(false);
      return;
    }

    // If entrypoint ontoolresult doesn't arrive quickly (e.g. host reloaded frame), bootstrap autonomously
    this.fallbackBootTimer = setTimeout(() => {
      this.fallbackBootTimer = null;
      if (!this.didReceiveEntrypoint) {
        void this.bootstrapWithoutEntrypoint();
      }
    }, 180);
  }

  dispose(): void {
    if (this.coverageTimer) clearTimeout(this.coverageTimer);
    if (this.feedbackTimer) clearTimeout(this.feedbackTimer);
    if (this.fallbackBootTimer) clearTimeout(this.fallbackBootTimer);
    disposeAllRetention();
  }

  private handleToolInput(hint: EntrypointInputHint): void {
    if (hint.conversationId) {
      this.hostPinnedConversationId = hint.conversationId;
      this.switchDisplayedConversation(hint.conversationId);
    }
    this.notify();
  }

  private handleToolResult(payload: EntrypointPayload | null): void {
    const isReopen = this.didReceiveEntrypoint;
    this.didReceiveEntrypoint = true;
    if (this.fallbackBootTimer) {
      clearTimeout(this.fallbackBootTimer);
      this.fallbackBootTimer = null;
    }

    if (payload) {
      if (Array.isArray(payload.recentSessions) && payload.recentSessions.length > 0) {
        this.sessions = payload.recentSessions;
      }
      const nextCid =
        this.hostPinnedConversationId ??
        payload.activeConversationId ??
        payload.recentSessions?.[0]?.conversationId ??
        null;
      if (nextCid) {
        this.switchDisplayedConversation(nextCid);
      }
    }

    if (isReopen) {
      for (const fn of this.reopenListeners) {
        fn();
      }
    }

    this.notify();
    void this.loadActiveSurface(false);
  }

  private async bootstrapWithoutEntrypoint(): Promise<void> {
    await this.loadActiveSurface(false);
  }

  private setupTimers(): void {
    // 无定时轮询：仅在切回可见或窗口重新聚焦时按需做一次轻量增量 revision 校验
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
          this.lastFocusPollAt = Date.now();
          void this.refreshVisibleView();
        }
      });
    }

    if (typeof window !== 'undefined') {
      window.addEventListener('focus', () => {
        const now = Date.now();
        if (now - this.lastFocusPollAt < FOCUS_DEBOUNCE_MS) {
          return;
        }
        this.lastFocusPollAt = now;
        void this.refreshVisibleView();
      });
    }
  }

  async refreshVisibleView(): Promise<void> {
    if (!this.connected) return;
    if (this.surface === 'aux') {
      await this.loadAuxView(true, false);
    } else {
      await this.loadOverview(true);
    }
  }

  // ---- Navigation & Surface Controls ----

  async loadActiveSurface(silent: boolean): Promise<void> {
    if (!this.connected) return;
    if (this.surface === 'aux') {
      await this.loadAuxView(silent, false);
    } else {
      await this.loadGlobalView(silent, false, false);
    }
  }

  async loadGlobalView(silent = false, force = false, manual = false): Promise<void> {
    if (!this.connected) return;
    await this.runBatched(async () => {
      const pOverview = this.loadOverview(silent, force, manual);
      const pStorage = this.loadStorageStats(true);
      if (this.notifyDirty) {
        this.notifyDirty = false;
        this.flushListeners();
      }
      await Promise.all([pOverview, pStorage]);
    });
  }

  async loadAuxView(silent = false, force = false, manual = false): Promise<void> {
    if (!this.connected) return;
    await this.runBatched(async () => {
      const pSession = this.loadSessionView(silent, force, manual);
      const pFleet = this.loadFleet(silent, force, manual);
      // 同步刷新一次加载态，避免首屏短暂闪烁空提示，随后合并等待两者一起原子重绘
      if (this.notifyDirty) {
        this.notifyDirty = false;
        this.flushListeners();
      }
      await Promise.all([pSession, pFleet]);
    });
  }

  // ---- Aux Pane: Unified Session + Fleet View（自动跟随当前会话） ----

  private resolvePinnedConversationId(): string | null {
    const liveCid = this.bridge.getCurrentConversationId();
    if (liveCid && liveCid !== this.hostPinnedConversationId) {
      this.hostPinnedConversationId = liveCid;
      this.switchDisplayedConversation(liveCid);
    }
    return this.hostPinnedConversationId;
  }

  sessionKey(): string {
    return this.resolvePinnedConversationId() ?? '__current__';
  }

  private switchDisplayedConversation(conversationId: string): boolean {
    if (!conversationId || conversationId === this.activeConversationId) return false;
    this.activeConversationId = conversationId;
    return true;
  }

  async loadSessionView(silent = false, force = false, manual = false): Promise<void> {
    if (!this.connected) return;
    const pinnedCid = this.resolvePinnedConversationId();
    const requestedKey = pinnedCid ?? '__current__';
    await this.sessionRes.load(
      requestedKey,
      async (revision) => {
        const res = await this.bridge.getSessionView({
          conversationId: pinnedCid ?? undefined,
          revision,
        });
        if (Array.isArray(res.sessions)) {
          this.sessions = res.sessions;
        }
        if (res.conversationId) {
          this.switchDisplayedConversation(res.conversationId);
        }
        if (res.unchanged) {
          return { revision: res.revision, unchanged: true };
        }
        if (res.session) {
          const cid = res.session.head.conversationId;
          if (cid) {
            this.switchDisplayedConversation(cid);
          }
        }
        return {
          revision: res.revision,
          unchanged: false,
          value: res.session ?? null,
        };
      },
      { silent, force, manual },
    );
  }

  // ---- Aux Pane: Fleet Data（并入单页展示） ----

  fleetKey(): string {
    return this.resolvePinnedConversationId() ?? '__current__';
  }

  async loadFleet(silent = false, force = false, manual = false): Promise<void> {
    if (!this.connected) return;
    const pinnedCid = this.resolvePinnedConversationId();
    const key = pinnedCid ?? '__current__';

    await this.fleetRes.load(
      key,
      async (revision) => {
        const res = await this.bridge.getFleet({
          conversationId: pinnedCid ?? undefined,
          mode: 'summary',
          revision,
        });
        if (res.rootConversationId && !pinnedCid) {
          this.switchDisplayedConversation(res.rootConversationId);
        }
        if (res.unchanged) {
          return { revision: res.revision, unchanged: true };
        }
        return {
          revision: res.revision,
          unchanged: false,
          value: res.fleet ?? null,
        };
      },
      { silent, force, manual },
    );
  }

  // ---- Global Overview ----

  overviewKey(): string {
    return JSON.stringify({
      rangePreset: this.rangePreset,
      sortBy: this.sortBy,
      groupByProject: true,
    });
  }

  setOverviewRange(preset: OverviewRangePreset): void {
    this.rangePreset = preset;
    this.selectedTrendDay = null;
    this.notify();
    void this.loadOverview(false);
  }

  setOverviewSort(sortBy: OverviewSortMode): void {
    const nextSort: OverviewSortMode = sortBy === 'tokens' ? 'tokens' : 'recent';
    if (this.sortBy === nextSort) return;
    this.sortBy = nextSort;
    this.notify();
    void this.loadOverview(false);
  }

  setTokenShareMode(mode: TokenShareMode): void {
    if (this.tokenShareMode === mode) return;
    this.tokenShareMode = mode;
    this.notify();
  }

  selectTrendDay(dayKey: string | null): void {
    if (!dayKey || this.selectedTrendDay === dayKey) return;
    this.selectedTrendDay = dayKey;
    this.notify();
  }

  toggleProjectCollapsed(projectName: string): void {
    if (this.collapsedProjects.has(projectName)) {
      this.collapsedProjects.delete(projectName);
    } else {
      this.collapsedProjects.add(projectName);
    }
    this.notify();
  }

  toggleTodayProjectExpanded(projectName: string): void {
    if (this.expandedTodayProjects.has(projectName)) {
      this.expandedTodayProjects.delete(projectName);
    } else {
      this.expandedTodayProjects.add(projectName);
    }
    this.notify();
  }

  async loadOverview(silent = false, force = false, manual = false): Promise<void> {
    if (!this.connected) return;
    const key = this.overviewKey();
    await this.overviewRes.load(
      key,
      async (revision) => {
        const isOneYear = this.rangePreset === '1y';
        const res = await this.bridge.getOverview({
          part: 'full',
          // 对近一年显式传递起止日期（custom 365 天窗口），兼容未重启的旧后端进程避免回退到 7d
          rangePreset: isOneYear ? 'custom' : this.rangePreset,
          startDate: isOneYear ? daysAgoIsoDate(364) : undefined,
          endDate: isOneYear ? todayIsoDate() : undefined,
          sortBy: this.sortBy,
          groupByProject: true,
          cursor: 0,
          limit: 50,
          revision,
        });
        if (res.unchanged) {
          return { revision: res.revision, unchanged: true };
        }
        const value: OverviewState = {
          range: res.range,
          coverage: res.coverage,
          kpi: res.kpi,
          daily7d: res.daily7d,
          tokenHeatmap: res.tokenHeatmap,
          tokenParts: res.tokenParts,
          projectBreakdown: res.projectBreakdown,
          todayDetail: res.todayDetail,
          rankings: res.rankings,
          sessionsPage: res.sessionsPage,
        };
        this.scheduleCoverageBackoffIfNeeded(res.coverage);
        return {
          revision: res.revision,
          unchanged: false,
          value,
        };
      },
      { silent, force, manual },
    );
  }

  private scheduleCoverageBackoffIfNeeded(coverage: OverviewResponse['coverage']): void {
    if (this.coverageTimer) {
      clearTimeout(this.coverageTimer);
      this.coverageTimer = null;
    }
    if (!coverage || !coverage.backfilling) {
      this.coverageAttempts = 0;
      return;
    }
    if (this.coverageAttempts >= COVERAGE_REFRESH_ATTEMPTS) return;
    const delay = Math.min(COVERAGE_REFRESH_MAX_MS, COVERAGE_REFRESH_MS * 2 ** this.coverageAttempts);
    this.coverageAttempts += 1;
    this.coverageTimer = setTimeout(() => {
      this.coverageTimer = null;
      if (
        this.surface === 'global' &&
        (typeof document === 'undefined' || document.visibilityState === 'visible')
      ) {
        void this.loadOverview(true);
      }
    }, delay);
  }

  async loadMoreOverviewSessions(): Promise<void> {
    if (!this.connected || this.overviewLoadingMore) return;
    const key = this.overviewKey();
    const current = this.overviewRes.getPainted(key).data;
    const nextCursor = current?.sessionsPage?.nextCursor ?? null;
    if (!current || !current.sessionsPage || nextCursor === null) return;

    this.overviewLoadingMore = true;
    this.notify();
    try {
      const isOneYear = this.rangePreset === '1y';
      const res = await this.bridge.getOverview({
        part: 'page',
        rangePreset: isOneYear ? 'custom' : this.rangePreset,
        startDate: isOneYear ? daysAgoIsoDate(364) : undefined,
        endDate: isOneYear ? todayIsoDate() : undefined,
        sortBy: this.sortBy,
        groupByProject: true,
        cursor: nextCursor,
        limit: 50,
      });
      if (res.sessionsPage) {
        const seen = new Set(current.sessionsPage.items.map((c) => c.conversationId));
        const merged: OverviewSessionCard[] = [...current.sessionsPage.items];
        for (const item of res.sessionsPage.items) {
          if (!seen.has(item.conversationId)) {
            seen.add(item.conversationId);
            merged.push(item);
          }
        }
        this.overviewRes.seed(key, res.revision, {
          ...current,
          sessionsPage: {
            ...res.sessionsPage,
            items: merged,
          },
        });
      }
    } catch {
      // Preserve loaded cards on error
    } finally {
      this.overviewLoadingMore = false;
      this.notify();
    }
  }

  // ---- Local Index Cache Storage ----

  async loadStorageStats(silent = false): Promise<void> {
    if (!this.connected) return;
    try {
      const res = await this.bridge.getSettings();
      this.storageStats = res.storageStats ?? null;
      this.notify();
    } catch (err) {
      if (!silent) {
        this.showSettingsFeedback(
          `读取缓存状态失败：${err instanceof Error ? err.message : String(err)}`,
          'danger',
        );
      }
    }
  }

  private showSettingsFeedback(text: string, tone: 'success' | 'danger'): void {
    this.settingsFeedback = { text, tone };
    if (this.feedbackTimer) clearTimeout(this.feedbackTimer);
    this.feedbackTimer = setTimeout(() => {
      this.settingsFeedback = null;
      this.feedbackTimer = null;
      this.notify();
    }, 3_500);
    this.notify();
  }

  setClearOption(field: 'clearHookEvents', value: boolean): void {
    this.clearOptions = { ...this.clearOptions, [field]: value };
    this.notify();
  }

  setClearConfirmPending(pending: boolean): void {
    this.clearConfirmPending = pending;
    this.notify();
  }

  async executeClearCache(): Promise<void> {
    if (!this.connected || this.clearingCache) return;
    this.clearingCache = true;
    this.clearConfirmPending = false;
    this.notify();

    try {
      const res = await this.bridge.clearCache({
        clearHookEvents: this.clearOptions.clearHookEvents,
      });
      this.clearResult = res;
      this.sessionRes.invalidateAll();
      this.fleetRes.invalidateAll();
      this.overviewRes.invalidateAll();
      this.showSettingsFeedback(
        `缓存清理完成：${res.clearedShards} 个分片${res.clearedEvents > 0 ? `、${res.clearedEvents} 个计时日志` : ''}`,
        'success',
      );
      await this.loadGlobalView(false, true, false);
    } catch (err) {
      this.showSettingsFeedback(
        `清理缓存失败：${err instanceof Error ? err.message : String(err)}`,
        'danger',
      );
    } finally {
      this.clearingCache = false;
      this.notify();
    }
  }
}
