import type {
  ClearCacheResponse,
  CommandsPageResponse,
  ContextEventKind,
  EntrypointPayload,
  FleetResponse,
  OverviewRangePreset,
  OverviewResponse,
  OverviewSortMode,
  PluginSettings,
  SessionViewResponse,
  SettingsResponse,
} from '../contracts';

export type SurfaceMode = 'aux' | 'global';

export interface EntrypointInputHint {
  conversationId?: string;
  view?: string;
}

export interface BridgeCallbacks {
  onToolInput: (hint: EntrypointInputHint) => void;
  onToolResult: (payload: EntrypointPayload | null) => void;
  onHostContextChanged: (ctx: unknown) => void;
}

export interface ConnectOutcome {
  connected: boolean;
  detectedSurface: SurfaceMode;
  hostConversationId: string | null;
  hostCapabilities?: unknown;
  hostContext?: unknown;
  errorMessage?: string;
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function extractConversationIdFromUnknown(value: unknown, depth = 0): string | null {
  if (!isPlainRecord(value) || depth > 3) return null;
  for (const key of ['conversationId', 'conversation_id', 'cascadeId', 'cascade_id']) {
    const raw = value[key];
    if (typeof raw === 'string' && raw.trim()) {
      return raw.trim();
    }
  }
  for (const nested of Object.values(value)) {
    if (isPlainRecord(nested)) {
      const found = extractConversationIdFromUnknown(nested, depth + 1);
      if (found) return found;
    }
  }
  return null;
}

export interface ContextBridge {
  readonly isConnected: boolean;
  readonly isSidecar: boolean;
  getCurrentConversationId(): string | null;
  connect(callbacks: BridgeCallbacks): Promise<ConnectOutcome>;
  getSessionView(params: {
    conversationId?: string | null;
    revision?: string | null;
    eventKinds?: ContextEventKind[];
  }): Promise<SessionViewResponse>;
  getCommandsPage(params: {
    conversationId: string;
    cursor?: number | null;
    limit?: number;
    status?: string | null;
    program?: string | null;
    revision?: string | null;
  }): Promise<CommandsPageResponse>;
  getFleet(params: {
    conversationId?: string | null;
    mode?: 'summary' | 'batch';
    memberIds?: string[];
    focusMemberId?: string | null;
    revision?: string | null;
  }): Promise<FleetResponse>;
  getOverview(params: {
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
  }): Promise<OverviewResponse>;
  getSettings(): Promise<SettingsResponse>;
  saveSettings(patch: Partial<PluginSettings>): Promise<{ ok: boolean; settings: PluginSettings }>;
  clearCache(params: { clearHookEvents?: boolean }): Promise<ClearCacheResponse>;
}
