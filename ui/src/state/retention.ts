/**
 * 有界缓存（BoundedCache）与客户端缓存保留策略（RETENTION）。
 * 支持 maxEntries / maxBytes / maxWeight / minEntries 四维 LRU 淘汰与单定时器 TTL 回收。
 */

export type EvictReason = 'replace' | 'delete' | 'trim' | 'ttl' | 'clear' | 'dispose';

export interface BoundedCacheOptions<K, V> {
  maxEntries: number;
  maxBytes?: number;
  maxWeight?: number;
  minEntries?: number;
  ttlMs?: number;
  now?: () => number;
  sizeOf?: (value: V, key: K) => number;
  weightOf?: (value: V, key: K) => number;
  evictable?: (value: V, key: K) => boolean;
  onEvict?: (value: V, key: K, reason: EvictReason) => void;
}

interface BoundedCacheTrim<K> {
  protect?: K;
  reserveWeight?: number;
}

interface CacheEntry<V> {
  value: V;
  expiresAt: number;
}

const NO_EXPIRY = Number.POSITIVE_INFINITY;
const NO_TIMER = Number.POSITIVE_INFINITY;

export function byteSizeOf(value: unknown): number {
  try {
    return JSON.stringify(value).length;
  } catch {
    return 0;
  }
}

export class BoundedCache<K, V> {
  private readonly store = new Map<K, CacheEntry<V>>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private timerAt = 0;

  constructor(private readonly options: BoundedCacheOptions<K, V>) {}

  get size(): number {
    return this.store.size;
  }

  get bytes(): number {
    let total = 0;
    for (const [key, entry] of this.store) {
      total += this.sizeOf(entry.value, key);
    }
    return total;
  }

  has(key: K): boolean {
    const entry = this.store.get(key);
    if (entry === undefined) return false;
    if (entry.expiresAt <= this.now()) {
      if (!this.evictableAt(entry.value, key)) return true;
      this.store.delete(key);
      this.options.onEvict?.(entry.value, key, 'ttl');
      this.schedule();
      return false;
    }
    return true;
  }

  get(key: K): V | undefined {
    const entry = this.store.get(key);
    if (entry === undefined) return undefined;
    if (entry.expiresAt <= this.now()) {
      if (!this.evictableAt(entry.value, key)) return entry.value;
      this.store.delete(key);
      this.options.onEvict?.(entry.value, key, 'ttl');
      this.schedule();
      return undefined;
    }
    // O(1) LRU touch via Map insertion order
    this.store.delete(key);
    this.store.set(key, entry);
    return entry.value;
  }

  set(key: K, value: V): void {
    const prev = this.store.get(key);
    if (prev !== undefined) {
      this.store.delete(key);
      this.options.onEvict?.(prev.value, key, 'replace');
    }
    this.store.set(key, { value, expiresAt: this.expiry() });
    this.trim({ protect: key });
    this.schedule();
  }

  delete(key: K): void {
    const entry = this.store.get(key);
    if (entry === undefined) return;
    this.store.delete(key);
    this.options.onEvict?.(entry.value, key, 'delete');
    this.schedule();
  }

  clear(): void {
    this.clearTimer();
    const entries = [...this.store];
    this.store.clear();
    for (const [key, entry] of entries) {
      this.options.onEvict?.(entry.value, key, 'clear');
    }
  }

  dispose(): void {
    this.clearTimer();
    const entries = [...this.store];
    this.store.clear();
    for (const [key, entry] of entries) {
      this.options.onEvict?.(entry.value, key, 'dispose');
    }
  }

  forEach(visit: (value: V, key: K) => void): void {
    for (const [key, entry] of this.store) {
      visit(entry.value, key);
    }
  }

  trim(options: BoundedCacheTrim<K> = {}): void {
    const maxEntries = this.options.maxEntries;
    const maxBytes = this.options.maxBytes ?? Number.POSITIVE_INFINITY;
    const maxWeight = this.options.maxWeight ?? Number.POSITIVE_INFINITY;
    const minEntries = this.options.minEntries ?? 0;

    let bytes = 0;
    let weight = 0;
    for (const [key, entry] of this.store) {
      bytes += this.sizeOf(entry.value, key);
      weight += this.weightOf(entry.value, key);
    }
    weight += options.reserveWeight ?? 0;

    for (const [key, entry] of this.store) {
      if (this.store.size <= minEntries) return;
      if (this.store.size <= maxEntries && bytes <= maxBytes && weight <= maxWeight) return;
      if (options.protect === key) continue;
      if (!this.evictableAt(entry.value, key)) continue;
      this.store.delete(key);
      bytes -= this.sizeOf(entry.value, key);
      weight -= this.weightOf(entry.value, key);
      this.options.onEvict?.(entry.value, key, 'trim');
    }
  }

  private now(): number {
    return this.options.now !== undefined ? this.options.now() : Date.now();
  }

  private expiry(): number {
    return this.options.ttlMs === undefined ? NO_EXPIRY : this.now() + this.options.ttlMs;
  }

  private evictableAt(value: V, key: K): boolean {
    return this.options.evictable === undefined ? true : this.options.evictable(value, key);
  }

  private sizeOf(value: V, key: K): number {
    return this.options.sizeOf !== undefined ? this.options.sizeOf(value, key) : 0;
  }

  private weightOf(value: V, key: K): number {
    return this.options.weightOf !== undefined ? this.options.weightOf(value, key) : 1;
  }

  private nextExpiry(): number {
    let next = NO_TIMER;
    for (const [key, entry] of this.store) {
      if (entry.expiresAt < next && this.evictableAt(entry.value, key)) {
        next = entry.expiresAt;
      }
    }
    return next;
  }

  private schedule(): void {
    if (this.options.ttlMs === undefined) return;
    const next = this.nextExpiry();
    if (next === NO_TIMER) {
      this.clearTimer();
      return;
    }
    if (this.timer !== null && this.timerAt <= next) return;
    this.clearTimer();
    this.timerAt = next;
    this.timer = setTimeout(() => {
      this.timer = null;
      this.expire();
    }, Math.max(0, next - this.now()));
  }

  private clearTimer(): void {
    if (this.timer === null) return;
    clearTimeout(this.timer);
    this.timer = null;
  }

  private expire(): void {
    const now = this.now();
    for (const [key, entry] of this.store) {
      if (entry.expiresAt > now) continue;
      if (!this.evictableAt(entry.value, key)) continue;
      this.store.delete(key);
      this.options.onEvict?.(entry.value, key, 'ttl');
    }
    this.schedule();
  }
}

export interface RetentionPolicy {
  maxEntries: number;
  maxBytes?: number;
  maxWeight?: number;
  minEntries?: number;
  ttlMs?: number;
}

const MIB = 1024 * 1024;
const MINUTE = 60_000;

export const RETENTION = {
  sessionViews: { maxEntries: 32, maxBytes: 4 * MIB, minEntries: 1, ttlMs: 10 * MINUTE },
  commandsPages: { maxEntries: 16, maxBytes: 2 * MIB, ttlMs: 5 * MINUTE },
  fleetSnapshots: { maxEntries: 24, maxBytes: 4 * MIB, minEntries: 1, ttlMs: 5 * MINUTE },
  overviewSnapshots: { maxEntries: 12, maxBytes: 4 * MIB, minEntries: 1, ttlMs: 5 * MINUTE },
  expandedItems: { maxEntries: 256 },
} as const satisfies Record<string, RetentionPolicy>;

export type RetentionName = keyof typeof RETENTION;

type RetentionHooks<K, V> = Partial<Pick<
  BoundedCacheOptions<K, V>,
  'sizeOf' | 'weightOf' | 'evictable' | 'onEvict' | 'now'
>>;

const cleanups = new Set<() => void>();

export function makeRetentionCache<K, V>(
  name: RetentionName,
  hooks: RetentionHooks<K, V> = {},
): BoundedCache<K, V> {
  const policy: RetentionPolicy = RETENTION[name];
  const cache = new BoundedCache<K, V>({
    maxEntries: policy.maxEntries,
    maxBytes: policy.maxBytes,
    maxWeight: policy.maxWeight,
    minEntries: policy.minEntries,
    ttlMs: policy.ttlMs,
    sizeOf: hooks.sizeOf ?? ((v) => byteSizeOf(v)),
    ...hooks,
  });
  cleanups.add(() => cache.dispose());
  return cache;
}

export function disposeAllRetention(): void {
  const list = [...cleanups];
  cleanups.clear();
  for (const fn of list) fn();
}
