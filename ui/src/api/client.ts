import {
  App,
  applyDocumentTheme,
  applyHostFonts,
  applyHostStyleVariables,
  type McpUiHostCapabilities,
  type McpUiHostContext,
} from '@modelcontextprotocol/ext-apps';
import {
  PLUGIN_NAME,
  type ClearCacheResponse,
  type CommandsPageResponse,
  type ContextEventKind,
  type EntrypointPayload,
  type FleetResponse,
  type OverviewRangePreset,
  type OverviewResponse,
  type OverviewSortMode,
  type PluginSettings,
  type SessionViewResponse,
  type SettingsResponse,
} from '../contracts';

import {
  extractConversationIdFromUnknown,
  type BridgeCallbacks,
  type ConnectOutcome,
  type ContextBridge,
  type EntrypointInputHint,
  type SurfaceMode,
} from './bridge';

export {
  extractConversationIdFromUnknown,
  type BridgeCallbacks,
  type ConnectOutcome,
  type ContextBridge,
  type EntrypointInputHint,
  type SurfaceMode,
};

function extractConversationIdFromLocation(): string | null {
  if (typeof window === 'undefined' || !window.location?.search) return null;
  try {
    const params = new URLSearchParams(window.location.search);
    for (const key of ['conversationId', 'conversation_id', 'cascadeId', 'cascade_id']) {
      const val = params.get(key);
      if (val && val.trim()) return val.trim();
    }
  } catch {
    // ignore
  }
  return null;
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function stripUndefined(obj: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (v !== undefined) {
      out[k] = v;
    }
  }
  return out;
}

function extractTextFromContent(content: unknown): string {
  if (!Array.isArray(content)) return '';
  const pieces: string[] = [];
  for (const block of content) {
    if (isPlainRecord(block) && block.type === 'text' && typeof block.text === 'string') {
      pieces.push(block.text);
    }
  }
  return pieces.join('\n').trim();
}

function extractPayload<T>(raw: unknown): T | null {
  if (!isPlainRecord(raw)) return null;

  if (isPlainRecord(raw.structuredContent)) {
    const sc = raw.structuredContent;
    const keys = Object.keys(sc);
    if (keys.length === 1 && keys[0] === 'result' && isPlainRecord(sc.result)) {
      return sc.result as T;
    }
    return sc as T;
  }

  const text = extractTextFromContent(raw.content);
  if (text) {
    try {
      const parsed: unknown = JSON.parse(text);
      if (isPlainRecord(parsed)) {
        return parsed as T;
      }
    } catch {
      // ignore non-JSON text fallback
    }
  }
  return null;
}

export function applyThemeFromHostContext(ctx: McpUiHostContext | undefined): void {
  if (!ctx) return;
  if (ctx.theme === 'dark' || ctx.theme === 'light') {
    applyDocumentTheme(ctx.theme);
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
  if (ctx.styles?.css?.fonts) {
    applyHostFonts(ctx.styles.css.fonts);
  }
}

export function applySystemFallbackTheme(): void {
  const prefersLight =
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-color-scheme: light)').matches;
  applyDocumentTheme(prefersLight ? 'light' : 'dark');
}

export class McpBridge implements ContextBridge {
  private readonly app: App;
  private connected = false;
  private hostCapabilities: McpUiHostCapabilities | undefined;

  constructor() {
    this.app = new App(
      { name: PLUGIN_NAME, version: '0.1.0' },
      {},
      { autoResize: true, allowUnsafeEval: false },
    );
  }

  get isConnected(): boolean {
    return this.connected;
  }

  get isSidecar(): boolean {
    return false;
  }

  getCurrentConversationId(): string | null {
    return null;
  }

  get capabilities(): McpUiHostCapabilities | undefined {
    return this.hostCapabilities;
  }

  async connect(callbacks: BridgeCallbacks): Promise<ConnectOutcome> {
    applySystemFallbackTheme();

    // CRITICAL: register all notification handlers BEFORE await app.connect()
    this.app.ontoolinput = (params) => {
      const args = isPlainRecord(params?.arguments) ? params.arguments : {};
      const hint: EntrypointInputHint = {};
      if (typeof args.conversationId === 'string' && args.conversationId.trim()) {
        hint.conversationId = args.conversationId.trim();
      }
      if (typeof args.view === 'string' && args.view.trim()) {
        hint.view = args.view.trim().toLowerCase();
      }
      callbacks.onToolInput(hint);
    };

    this.app.ontoolresult = (result) => {
      if (result?.isError) {
        callbacks.onToolResult(null);
        return;
      }
      const payload = extractPayload<EntrypointPayload>(result);
      callbacks.onToolResult(payload);
    };

    this.app.ontoolcancelled = () => {
      // Keep existing UI state intact on tool cancellation
    };

    this.app.onhostcontextchanged = (ctx) => {
      applyThemeFromHostContext(ctx);
      callbacks.onHostContextChanged(ctx);
    };

    try {
      await this.app.connect();
      this.connected = true;
      this.hostCapabilities = this.app.getHostCapabilities();
      const hostContext = this.app.getHostContext();
      applyThemeFromHostContext(hostContext);

      // Surface detection per MCP Apps spec:
      // Global view has no conversation, so neither `message` nor `updateModelContext` is offered.
      const hasConversationCapabilities = Boolean(
        this.hostCapabilities?.message || this.hostCapabilities?.updateModelContext,
      );
      const detectedSurface: SurfaceMode = hasConversationCapabilities ? 'aux' : 'global';

      const hostConversationId =
        extractConversationIdFromUnknown(hostContext) ?? extractConversationIdFromLocation();

      return {
        connected: true,
        detectedSurface,
        hostConversationId,
        hostCapabilities: this.hostCapabilities,
        hostContext,
      };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return {
        connected: false,
        detectedSurface: 'aux',
        hostConversationId: null,
        hostCapabilities: undefined,
        hostContext: undefined,
        errorMessage: message,
      };
    }
  }

  private async callTool<T>(name: string, args: Record<string, unknown> = {}): Promise<T> {
    if (!this.connected) {
      throw new Error('MCP App 尚未连接到宿主服务');
    }
    const cleanArgs = stripUndefined(args);
    let timeoutId: ReturnType<typeof setTimeout> | null = null;
    const timeoutPromise = new Promise<never>((_, reject) => {
      timeoutId = setTimeout(() => {
        reject(new Error(`工具 ${name} 请求超时，请重试`));
      }, 20_000);
    });
    const result = await Promise.race([
      this.app.callServerTool({
        name,
        arguments: cleanArgs,
      }),
      timeoutPromise,
    ]).finally(() => {
      if (timeoutId !== null) clearTimeout(timeoutId);
    });
    if (result.isError) {
      const errText = extractTextFromContent(result.content) || `工具 ${name} 调用返回错误`;
      throw new Error(errText);
    }
    const payload = extractPayload<T>(result);
    if (payload === null) {
      throw new Error(`工具 ${name} 返回格式无法解析`);
    }
    return payload;
  }

  async getSessionView(params: {
    conversationId?: string | null;
    revision?: string | null;
    eventKinds?: ContextEventKind[];
  }): Promise<SessionViewResponse> {
    return this.callTool<SessionViewResponse>('app_get_session_view', {
      conversationId: params.conversationId ?? undefined,
      revision: params.revision ?? undefined,
      eventKinds: params.eventKinds && params.eventKinds.length > 0 ? params.eventKinds : undefined,
    });
  }

  async getCommandsPage(params: {
    conversationId: string;
    cursor?: number | null;
    limit?: number;
    status?: string | null;
    program?: string | null;
    revision?: string | null;
  }): Promise<CommandsPageResponse> {
    return this.callTool<CommandsPageResponse>('app_get_commands_page', {
      conversationId: params.conversationId,
      cursor: params.cursor ?? undefined,
      limit: params.limit ?? 50,
      status: params.status ?? undefined,
      program: params.program ?? undefined,
      revision: params.revision ?? undefined,
    });
  }

  async getFleet(params: {
    conversationId?: string | null;
    mode?: 'summary' | 'batch';
    memberIds?: string[];
    focusMemberId?: string | null;
    revision?: string | null;
  }): Promise<FleetResponse> {
    return this.callTool<FleetResponse>('app_get_fleet', {
      conversationId: params.conversationId ?? undefined,
      mode: params.mode ?? 'summary',
      memberIds: params.memberIds && params.memberIds.length > 0 ? params.memberIds : undefined,
      focusMemberId: params.focusMemberId ?? undefined,
      revision: params.revision ?? undefined,
    });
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
    return this.callTool<OverviewResponse>('app_get_overview', {
      part: params.part ?? 'full',
      rangePreset: params.rangePreset,
      startDate: params.startDate,
      endDate: params.endDate,
      sortBy: params.sortBy,
      groupByProject: params.groupByProject,
      filterSkill: params.filterSkill ?? undefined,
      filterTool: params.filterTool ?? undefined,
      filterCommand: params.filterCommand ?? undefined,
      cursor: params.cursor ?? undefined,
      limit: params.limit ?? 50,
      revision: params.revision ?? undefined,
    });
  }

  async getSettings(): Promise<SettingsResponse> {
    return this.callTool<SettingsResponse>('app_get_settings', {});
  }

  async saveSettings(patch: Partial<PluginSettings>): Promise<{ ok: boolean; settings: PluginSettings }> {
    return this.callTool<{ ok: boolean; settings: PluginSettings }>('app_save_settings', {
      ...patch,
    });
  }

  async clearCache(params: {
    clearHookEvents?: boolean;
  }): Promise<ClearCacheResponse> {
    return this.callTool<ClearCacheResponse>('app_clear_cache', {
      clearHookEvents: Boolean(params.clearHookEvents),
    });
  }
}
