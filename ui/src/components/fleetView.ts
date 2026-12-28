import type { FleetEdge, FleetMember, FleetSnapshot } from '../contracts';
import { clamp, esc, escAttr } from '../utils/dom';
import {
  formatExactInt,
  formatPercent,
  formatRunState,
  formatTokens,
  formatWorkspaceMode,
  laneColorAt,
  shortId,
} from '../utils/format';

interface TreeNode {
  member: FleetMember;
  color: string;
  sharePercent: number;
  children: TreeNode[];
  spawnEdge: FleetEdge | null;
}

function memberDisplayName(m: FleetMember): string {
  if (m.role && m.role.trim()) return m.role.trim();
  if (m.isRoot) return '主会话';
  if (m.typeName && m.typeName.trim()) return `${m.typeName.trim()} (${shortId(m.conversationId)})`;
  return `子智能体 ${shortId(m.conversationId)}`;
}

function buildFleetTree(
  fleet: FleetSnapshot,
  colorById: Map<string, string>,
  shareById: Map<string, number>,
): TreeNode[] {
  const edgeByTo = new Map<string, FleetEdge>();
  for (const e of fleet.edges) {
    if (!edgeByTo.has(e.toId)) edgeByTo.set(e.toId, e);
  }

  const nodeMap = new Map<string, TreeNode>();
  for (const m of fleet.members) {
    nodeMap.set(m.conversationId, {
      member: m,
      color: colorById.get(m.conversationId) ?? '#34b37e',
      sharePercent: shareById.get(m.conversationId) ?? 0,
      children: [],
      spawnEdge: edgeByTo.get(m.conversationId) ?? null,
    });
  }

  const roots: TreeNode[] = [];
  const rootId = fleet.rootConversationId;

  for (const m of fleet.members) {
    const node = nodeMap.get(m.conversationId);
    if (!node) continue;
    const parentId = m.parentId ?? edgeByTo.get(m.conversationId)?.fromId ?? null;
    if (parentId && parentId !== m.conversationId && nodeMap.has(parentId)) {
      nodeMap.get(parentId)!.children.push(node);
    } else if (m.isRoot || m.conversationId === rootId) {
      roots.unshift(node);
    } else if (rootId && nodeMap.has(rootId) && m.conversationId !== rootId) {
      nodeMap.get(rootId)!.children.push(node);
    } else {
      roots.push(node);
    }
  }

  // 子节点按计费 Token 从高到低排序，与顶部堆叠占比条顺序对齐
  const sortChildren = (nodes: TreeNode[], visited: Set<string>): void => {
    nodes.sort((a, b) => b.member.totalTokens - a.member.totalTokens);
    for (const n of nodes) {
      if (visited.has(n.member.conversationId)) continue;
      visited.add(n.member.conversationId);
      if (n.children.length > 1) {
        sortChildren(n.children, visited);
      }
    }
  };
  const sortVisited = new Set<string>();
  for (const r of roots) {
    sortVisited.add(r.member.conversationId);
    if (r.children.length > 1) {
      sortChildren(r.children, sortVisited);
    }
  }

  return roots;
}

function renderTreeBranch(
  node: TreeNode,
  depth: number,
  visited: Set<string>,
  seq: { value: number },
): string {
  if (visited.has(node.member.conversationId)) return '';
  visited.add(node.member.conversationId);
  const enterIdx = Math.min(seq.value++, 7);

  const m = node.member;
  const runInfo = formatRunState(m.runState, m.killed);
  const safeWin = m.contextWindow > 0 ? m.contextWindow : 200_000;
  const ctxPct = clamp((m.contextUsedTokens / safeWin) * 100, 0, 100);
  const barTone = ctxPct >= 85 ? 'is-danger' : ctxPct >= 75 ? 'is-warning' : 'is-ok';
  const isSideQuestion = m.typeName === 'side_question';
  const wsBadge =
    !isSideQuestion && m.workspaceMode && m.workspaceMode !== 'inherit'
      ? `<span class="badge badge-purple">${esc(formatWorkspaceMode(m.workspaceMode))}</span>`
      : '';
  const sideQuestionBadge = isSideQuestion
    ? '<span class="badge badge-purple">分支问题</span>'
    : '';

  const childrenHtml =
    node.children.length > 0
      ? `<ul class="fleet-tree-children">
          ${node.children.map((ch) => renderTreeBranch(ch, depth + 1, visited, seq)).join('')}
        </ul>`
      : '';

  return `<li class="fleet-tree-item${depth === 0 ? ' is-root-item' : ''}">
    <div class="fleet-node-card is-static" data-hl-item="" data-hl-key="${escAttr(m.conversationId)}" style="--lane-color:${node.color};--hl-color:${node.color};--enter-i:${enterIdx}">
      <div class="fleet-node-top">
        <div class="fleet-node-identity">
          <span class="fleet-lane-dot" style="background:${node.color}"></span>
          <strong class="fleet-node-role">${esc(memberDisplayName(m))}</strong>
          ${m.isRoot ? '<span class="badge badge-info">主控</span>' : ''}
          ${sideQuestionBadge}
          ${wsBadge}
        </div>
        <span class="state-pill tone-${escAttr(runInfo.tone)}">
          <span class="state-dot"></span>${esc(runInfo.label)}
        </span>
      </div>
      <div class="fleet-node-meta">
        <span class="model-label-mono">${esc(m.model || '未知模型')}</span>
        <span class="meta-subtle fleet-node-billed">计费 <strong>${esc(formatTokens(m.totalTokens))}</strong> <span class="fleet-node-share">(${esc(formatPercent(node.sharePercent, true))})</span></span>
        <span class="meta-subtle">${esc(formatExactInt(m.steps))} 步</span>
        <span class="meta-subtle">缓存 ${esc(formatPercent(m.cacheHitRate))}</span>
      </div>
      <div class="fleet-node-ctx">
        <div class="mini-progress-track">
          <div class="mini-progress-fill ${barTone}" style="width:${ctxPct.toFixed(1)}%"></div>
        </div>
        <span class="fleet-node-ctx-text">${esc(formatTokens(m.contextUsedTokens))} / ${esc(formatTokens(safeWin))} (${esc(formatPercent(ctxPct, true))})</span>
      </div>
    </div>
    ${childrenHtml}
  </li>`;
}

/**
 * 单卡片融合展示编队成员消耗堆叠占比条 + 拓扑树（含每成员 Token 与占比）；纯单会话自动隐藏。
 */
export function renderFleetSection(fleet: FleetSnapshot | null): string {
  if (!fleet || fleet.members.length <= 1) {
    return '';
  }

  const ft = fleet.familyTotals;
  const totalBilled = ft.totalBilledTokens > 0
    ? ft.totalBilledTokens
    : fleet.members.reduce((sum, m) => sum + m.totalTokens, 0);

  const shareById = new Map<string, number>();
  for (const s of ft.memberShares ?? []) {
    shareById.set(s.conversationId, s.sharePercent);
  }
  for (const m of fleet.members) {
    if (!shareById.has(m.conversationId)) {
      shareById.set(m.conversationId, totalBilled > 0 ? (m.totalTokens / totalBilled) * 100 : 0);
    }
  }

  // 按消耗占比降序分配稳定色道，顶部堆叠条与树节点颜色一一对应
  const orderedForColors = [...fleet.members].sort((a, b) => {
    if (a.isRoot !== b.isRoot) return a.isRoot ? -1 : 1;
    return b.totalTokens - a.totalTokens;
  });
  const colorById = new Map<string, string>();
  orderedForColors.forEach((m, idx) => {
    colorById.set(m.conversationId, laneColorAt(idx));
  });

  const orderedShares = [...fleet.members]
    .sort((a, b) => b.totalTokens - a.totalTokens)
    .map((m) => ({
      conversationId: m.conversationId,
      role: memberDisplayName(m),
      totalTokens: m.totalTokens,
      sharePercent: shareById.get(m.conversationId) ?? 0,
    }));

  const shareBarHtml =
    totalBilled > 0
      ? `<div class="stacked-bar fleet-merged-bar" role="img" aria-label="各成员消耗占比条">
          <div class="stacked-bar-inner">
          ${orderedShares
            .map((s) => {
              const pct = clamp(s.sharePercent, 0, 100);
              if (pct <= 0.15) return '';
              const color = colorById.get(s.conversationId) ?? '#34b37e';
              return `<div class="stacked-seg"
                data-hl-trigger=""
                data-hl-item=""
                data-hl-key="${escAttr(s.conversationId)}"
                style="width:${pct.toFixed(2)}%;background:${color};--hl-color:${color}"></div>`;
            })
            .join('')}
          </div>
        </div>`
      : '';

  const roots = buildFleetTree(fleet, colorById, shareById);
  const visited = new Set<string>();
  const seq = { value: 0 };
  const treeHtml = `<ul class="fleet-tree-root">
    ${roots.map((r) => renderTreeBranch(r, 0, visited, seq)).join('')}
  </ul>`;

  const sideQuestionCount = fleet.members.filter((m) => m.typeName === 'side_question').length;
  const agentMemberCount = fleet.members.length - sideQuestionCount;
  const headerBadges: string[] = [];
  if (agentMemberCount > 1) {
    headerBadges.push(`<span class="badge badge-info">${esc(agentMemberCount)} 成员</span>`);
  }
  if (sideQuestionCount > 0) {
    headerBadges.push(`<span class="badge badge-purple">${esc(sideQuestionCount)} 分支问题</span>`);
  }
  if (headerBadges.length === 0) {
    headerBadges.push(`<span class="badge badge-info">${esc(fleet.members.length)} 成员</span>`);
  }

  return `<section class="card" aria-label="智能体团队统计">
    <div class="card-header">
      <div class="card-title-group">
        <h2 class="card-title">智能体团队统计</h2>
        ${headerBadges.join('')}
      </div>
    </div>
    <div class="card-body" data-hl-scope="fleet">
      ${shareBarHtml}
      <div class="fleet-tree-wrap">${treeHtml}</div>
    </div>
  </section>`;
}
