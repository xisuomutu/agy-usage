import type {
  ClearCacheResponse,
  CommandsPageResponse,
  ContextEventKind,
  FleetResponse,
  OverviewRangePreset,
  OverviewResponse,
  OverviewSortMode,
  PluginSettings,
  SessionViewResponse,
  SettingsResponse,
} from '../contracts';
import type { BridgeCallbacks, ConnectOutcome, ContextBridge } from './bridge';

declare global {
  interface Window {
    __ANTIGRAVITY_SIDECAR_SEARCH__?: string;
    __ANTIGRAVITY_SIDECAR_CONFIG__?: {
      conversationId?: string;
      token?: string;
      remoteHost?: boolean;
    };
    sidecar?: {
      conversationId?: string | null;
      fetch?: (url: string, init?: RequestInit) => Promise<Response>;
    };
  }
}

function readSidecarConversationId(): string | null {
  if (typeof window === 'undefined') return null;
  const fromObj = window.sidecar?.conversationId;
  if (typeof fromObj === 'string' && fromObj.trim()) {
    return fromObj.trim();
  }
  const fromCfg = window.__ANTIGRAVITY_SIDECAR_CONFIG__?.conversationId;
  if (typeof fromCfg === 'string' && fromCfg.trim()) {
    return fromCfg.trim();
  }
  const rawSearch =
    typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string'
      ? window.__ANTIGRAVITY_SIDECAR_SEARCH__
      : window.location.search;
  if (rawSearch) {
    try {
      const params = new URLSearchParams(rawSearch);
      const cid = params.get('conversationId') || params.get('conversation_id');
      if (cid && cid.trim()) return cid.trim();
    } catch {
      // ignore
    }
  }
  return null;
}

/**
 * 同步 Antigravity Sidecar preload.js 注入到 :root 的宿主主题色（与内置 Swarm 看板一致）。
 */
function syncSidecarThemeFromRoot(): void {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #111318)';
  root.appendChild(probe);
  const computed = getComputedStyle(probe).color;
  probe.remove();

  const nums = (computed.match(/[\d.]+/g) || []).map(Number);
  if (nums.length >= 3) {
    const scale = computed.startsWith('color(') ? 1 : 255;
    const r = (nums[0] ?? 0) / scale;
    const g = (nums[1] ?? 0) / scale;
    const b = (nums[2] ?? 0) / scale;
    const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    const theme = lum < 0.5 ? 'dark' : 'light';
    root.dataset.theme = theme;
    root.style.colorScheme = theme;
  }

  // 将 preload.js 注入的宿主变量映射至统一 --color-* 变量，保持与桌面端视觉融为一体
  const styles = getComputedStyle(root);
  const mappings: Array<[string, string]> = [
    ['--background', '--color-background-primary'],
    ['--card', '--color-background-secondary'],
    ['--muted', '--color-background-tertiary'],
    ['--foreground', '--color-text-primary'],
    ['--muted-foreground', '--color-text-secondary'],
    ['--border', '--color-border-primary'],
  ];
  for (const [srcVar, dstVar] of mappings) {
    const val = styles.getPropertyValue(srcVar).trim();
    if (val) {
      root.style.setProperty(dstVar, val);
    }
  }
}

function buildQuery(params: Record<string, string | number | boolean | string[] | null | undefined>): string {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue;
    if (Array.isArray(v)) {
      if (v.length > 0) qs.set(k, v.join(','));
    } else if (typeof v === 'boolean') {
      qs.set(k, v ? 'true' : 'false');
    } else {
      qs.set(k, String(v));
    }
  }
  const s = qs.toString();
  return s ? `?${s}` : '';
}

export class SidecarBridge implements ContextBridge {
  private connected = false;
  private themeObserver: MutationObserver | null = null;

  get isConnected(): boolean {
    return this.connected;
  }

  get isSidecar(): boolean {
    return true;
  }

  getCurrentConversationId(): string | null {
    return readSidecarConversationId();
  }

  async connect(callbacks: BridgeCallbacks): Promise<ConnectOutcome> {
    syncSidecarThemeFromRoot();
    if (typeof MutationObserver !== 'undefined' && typeof document !== 'undefined') {
      this.themeObserver = new MutationObserver(() => {
        syncSidecarThemeFromRoot();
        callbacks.onHostContextChanged({ conversationId: readSidecarConversationId() });
      });
      this.themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['style'],
      });
    }

    this.connected = true;
    const cid = readSidecarConversationId();
    return {
      connected: true,
      detectedSurface: 'aux',
      hostConversationId: cid,
    };
  }

  private async requestJson<T>(url: string, init: RequestInit = {}): Promise<T> {
    const fetcher =
      typeof window !== 'undefined' && window.sidecar?.fetch
        ? window.sidecar.fetch.bind(window.sidecar)
        : globalThis.fetch.bind(globalThis);
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timeoutId = setTimeout(() => {
      controller?.abort();
    }, 20_000);
    let resp: Response;
    try {
      resp = await fetcher(url, controller ? { ...init, signal: controller.signal } : init);
    } catch (err) {
      if (controller?.signal.aborted) {
        throw new Error(`接口 ${url} 请求超时，请重试`);
      }
      throw err;
    } finally {
      clearTimeout(timeoutId);
    }
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body = (await resp.json()) as { error?: string };
        if (body?.error) detail = body.error;
      } catch {
        // ignore
      }
      throw new Error(`接口 ${url} 请求失败：${detail}`);
    }
    return (await resp.json()) as T;
  }

  async getSessionView(params: {
    conversationId?: string | null;
    revision?: string | null;
    eventKinds?: ContextEventKind[];
  }): Promise<SessionViewResponse> {
    const cid = params.conversationId ?? readSidecarConversationId();
    const q = buildQuery({
      conversationId: cid,
      revision: params.revision,
      eventKinds: params.eventKinds,
    });
    return this.requestJson<SessionViewResponse>(`/api/session${q}`, { method: 'GET' });
  }

  async getCommandsPage(params: {
    conversationId: string;
    cursor?: number | null;
    limit?: number;
    status?: string | null;
    program?: string | null;
    revision?: string | null;
  }): Promise<CommandsPageResponse> {
    const cid = params.conversationId || readSidecarConversationId() || '';
    const q = buildQuery({
      conversationId: cid,
      cursor: params.cursor,
      limit: params.limit ?? 50,
      status: params.status,
      program: params.program,
      revision: params.revision,
    });
    return this.requestJson<CommandsPageResponse>(`/api/commands${q}`, { method: 'GET' });
  }

  async getFleet(params: {
    conversationId?: string | null;
    mode?: 'summary' | 'batch';
    memberIds?: string[];
    focusMemberId?: string | null;
    revision?: string | null;
  }): Promise<FleetResponse> {
    const cid = params.conversationId ?? readSidecarConversationId();
    const q = buildQuery({
      conversationId: cid,
      mode: params.mode ?? 'summary',
      memberIds: params.memberIds,
      focusMemberId: params.focusMemberId,
      revision: params.revision,
    });
    return this.requestJson<FleetResponse>(`/api/fleet${q}`, { method: 'GET' });
  }

  async getOverview(params: {
    part?: 'full' | 'summary' | 'days' | 'page' | 'tally';
    rangePreset?: OverviewRangePreset;
    startDate?: string;
    endDate?: string;
    sortBy?: OverviewSortMode;
    groupByProject?: boolean;
    filterSkill?: string | null;
    filterTool?: string | null;
    filterCommand?: string | null;
    cursor?: number | null;
    limit?: number;
    revision?: string | null;
  }): Promise<OverviewResponse> {
    const q = buildQuery({
      part: params.part ?? 'full',
      rangePreset: params.rangePreset,
      startDate: params.startDate,
      endDate: params.endDate,
      sortBy: params.sortBy,
      groupByProject: params.groupByProject,
      filterSkill: params.filterSkill,
      filterTool: params.filterTool,
      filterCommand: params.filterCommand,
      cursor: params.cursor,
      limit: params.limit ?? 50,
      revision: params.revision,
    });
    return this.requestJson<OverviewResponse>(`/api/overview${q}`, { method: 'GET' });
  }

  async getSettings(): Promise<SettingsResponse> {
    return this.requestJson<SettingsResponse>('/api/settings', { method: 'GET' });
  }

  async saveSettings(patch: Partial<PluginSettings>): Promise<{ ok: boolean; settings: PluginSettings }> {
    return this.requestJson<{ ok: boolean; settings: PluginSettings }>('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
  }

  async clearCache(params: { clearHookEvents?: boolean }): Promise<ClearCacheResponse> {
    return this.requestJson<ClearCacheResponse>('/api/clear-cache', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ clearHookEvents: Boolean(params.clearHookEvents) }),
    });
  }
}
