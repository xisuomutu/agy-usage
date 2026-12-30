import type { AppStore } from '../state/store';
import { esc, escAttr } from '../utils/dom';
import { formatBytes, formatExactInt } from '../utils/format';

/**
 * 本地索引缓存管理卡片（直接合并至左侧全局主界面底部）。
 */
export function renderLocalCacheCard(store: AppStore): string {
  const stats = store.storageStats;

  const feedbackHtml = store.settingsFeedback
    ? `<div class="feedback-toast cache-feedback-toast tone-${escAttr(store.settingsFeedback.tone)}" role="status">
        ${esc(store.settingsFeedback.text)}
      </div>`
    : '';

  const storageGridHtml = stats
    ? `<div class="storage-stats-grid">
        <div class="storage-stat-item">
          <span class="meta-subtle">数据目录</span>
          <code class="storage-path">${esc(stats.dataDir)}</code>
        </div>
        <div class="storage-stat-item">
          <span class="meta-subtle">分片 / 已索引会话</span>
          <strong>${esc(formatExactInt(stats.shardCount))} 分片 · ${esc(formatExactInt(stats.indexedSessions))} 会话${
            (stats.archivedDeletedSessions ?? 0) > 0
              ? `（另归档 ${esc(formatExactInt(stats.archivedDeletedSessions!))} 已删会话）`
              : ''
          }</strong>
        </div>
        <div class="storage-stat-item">
          <span class="meta-subtle">缓存占用</span>
          <strong>${esc(formatBytes(stats.cacheBytes))}</strong>
        </div>
      </div>`
    : `<div class="meta-subtle">正在读取本地缓存存储统计…</div>`;

  const actionAreaHtml = store.clearConfirmPending
    ? `<div class="confirm-inline">
        <span class="confirm-warning">确认清空本地索引缓存？此操作不会删除任何 Antigravity 原始对话轨迹，且保留已删除会话的历史用量归档。</span>
        <div class="confirm-actions">
          <button type="button" class="btn btn-xs btn-danger" data-action="confirm-clear-cache" ${store.clearingCache ? 'disabled' : ''}>
            ${store.clearingCache ? '清理中…' : '确认清空'}
          </button>
          <button type="button" class="btn btn-xs btn-secondary" data-action="cancel-clear-cache" ${store.clearingCache ? 'disabled' : ''}>取消</button>
        </div>
      </div>`
    : `<div class="cache-footer-row">
        <label class="checkbox-label">
          <input type="checkbox" data-action="toggle-clear-events" ${store.clearOptions.clearHookEvents ? 'checked' : ''} />
          <span>同时清空本地计时日志</span>
        </label>
        <button type="button" class="btn btn-sm btn-danger-outline" data-action="request-clear-cache" ${store.clearingCache ? 'disabled' : ''}>
          清空本地索引缓存
        </button>
      </div>`;

  const clearResultHtml = store.clearResult
    ? `<div class="clear-result-note">
        上次清理：已移除 <strong>${esc(store.clearResult.clearedShards)}</strong> 个索引分片${store.clearResult.clearedEvents > 0 ? `，清空 <strong>${esc(store.clearResult.clearedEvents)}</strong> 个计时日志` : ''}。
      </div>`
    : '';

  return `<section class="card" aria-label="本地索引缓存管理">
    <div class="card-header">
      <div class="card-title-group">
        <h2 class="card-title">本地索引缓存管理</h2>
      </div>
      <button type="button" class="btn btn-xs btn-ghost" data-action="refresh-settings">刷新状态</button>
    </div>
    <div class="card-body">
      ${feedbackHtml}
      ${storageGridHtml}
      ${actionAreaHtml}
      ${clearResultHtml}
    </div>
  </section>`;
}
