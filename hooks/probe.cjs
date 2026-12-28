'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const RESERVED_WIN_RE = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)/i;
const MAX_CID_LEN = 128;

/**
 * Sanitize conversationId into a safe single filename component.
 * Must stay 1:1 identical with agy_usage.storage.base.sanitize_conversation_id.
 *
 * @param {unknown} cid
 * @returns {string}
 */
function sanitizeConversationId(cid) {
  if (typeof cid !== 'string') return '';
  let safe = cid.trim();
  if (!safe) return '';
  safe = safe.replace(/[^A-Za-z0-9._-]/g, '_');
  safe = safe.replace(/\.{2,}/g, '_');
  safe = safe.replace(/^\.+|\.+$/g, '_');
  if (RESERVED_WIN_RE.test(safe)) {
    safe = '_' + safe;
  }
  if (safe.length > MAX_CID_LEN) {
    safe = safe.slice(0, MAX_CID_LEN);
  }
  return safe;
}

/**
 * Resolve plugin data directory:
 * 1) PLUGIN_DATA
 * 2) AGY_USAGE_DATA_DIR
 * 3) ~/.gemini/antigravity/plugin-data/agy-usage
 *
 * @returns {string}
 */
function resolveDataDir() {
  const envData = process.env.PLUGIN_DATA || process.env.AGY_USAGE_DATA_DIR || '';
  const trimmed = envData.trim();
  if (trimmed) {
    return trimmed;
  }
  const home = os.homedir();
  if (!home) {
    return '';
  }
  return path.join(home, '.gemini', 'antigravity', 'plugin-data', 'agy-usage');
}

/**
 * Read stdin synchronously with fail-open semantics.
 *
 * @returns {string}
 */
function readStdinSafe() {
  try {
    return fs.readFileSync(0, 'utf8');
  } catch {
    return '';
  }
}

/**
 * Extract only allowed observation fields (zero stripped features).
 *
 * @param {Record<string, unknown>} payload
 * @param {string} rawCid
 * @returns {Record<string, unknown>}
 */
function buildEventRecord(payload, rawCid) {
  const eventName =
    typeof payload.hookEventName === 'string' && payload.hookEventName
      ? payload.hookEventName
      : typeof payload.event === 'string'
        ? payload.event
        : '';

  const record = {
    tsMs: Date.now(),
    event: eventName,
    conversationId: rawCid,
  };

  if (typeof payload.parentConversationId === 'string' && payload.parentConversationId.trim().length > 0) {
    record.parentConversationId = payload.parentConversationId.trim();
  }

  if (typeof payload.rootConversationId === 'string' && payload.rootConversationId.trim().length > 0) {
    record.rootConversationId = payload.rootConversationId.trim();
  }

  if (typeof payload.trajectoryType === 'string' && payload.trajectoryType.trim().length > 0) {
    record.trajectoryType = payload.trajectoryType.trim();
  }

  if (Array.isArray(payload.workspacePaths)) {
    const ws = [];
    for (let i = 0; i < payload.workspacePaths.length; i++) {
      const item = payload.workspacePaths[i];
      if (typeof item === 'string' && item.length > 0) {
        ws.push(item);
      }
    }
    if (ws.length > 0) {
      record.workspacePaths = ws;
    }
  }

  if (typeof payload.transcriptPath === 'string' && payload.transcriptPath.length > 0) {
    record.transcriptPath = payload.transcriptPath;
  }

  if (typeof payload.modelName === 'string' && payload.modelName.length > 0) {
    record.modelName = payload.modelName;
  }

  if (typeof payload.cwd === 'string' && payload.cwd.length > 0) {
    record.cwd = payload.cwd;
  }

  if (typeof payload.invocationNum === 'number' && Number.isFinite(payload.invocationNum)) {
    record.invocationNum = payload.invocationNum;
  }

  if (typeof payload.initialNumSteps === 'number' && Number.isFinite(payload.initialNumSteps)) {
    record.initialNumSteps = payload.initialNumSteps;
  }

  if (typeof payload.stepIdx === 'number' && Number.isFinite(payload.stepIdx)) {
    record.stepIdx = payload.stepIdx;
  }

  if (payload.toolCall && typeof payload.toolCall === 'object' && !Array.isArray(payload.toolCall)) {
    const tc = {};
    if (typeof payload.toolCall.id === 'string') {
      tc.id = payload.toolCall.id;
    }
    if (typeof payload.toolCall.name === 'string') {
      tc.name = payload.toolCall.name;
    }
    if (
      payload.toolCall.args &&
      typeof payload.toolCall.args === 'object' &&
      !Array.isArray(payload.toolCall.args)
    ) {
      tc.args = payload.toolCall.args;
    }
    if (Object.keys(tc).length > 0) {
      record.toolCall = tc;
    }
  }

  if (typeof payload.error === 'string' && payload.error.length > 0) {
    record.error = payload.error;
  }

  if (typeof payload.terminationReason === 'string' && payload.terminationReason.length > 0) {
    record.terminationReason = payload.terminationReason;
  }

  return record;
}

/**
 * Append a single compact JSON line in O(1) to <dataDir>/events/<safeCid>.jsonl.
 */
function runProbe() {
  const rawInput = readStdinSafe();
  if (!rawInput || !rawInput.trim()) {
    return;
  }

  const payload = JSON.parse(rawInput);
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return;
  }

  const rawCid = typeof payload.conversationId === 'string' ? payload.conversationId.trim() : '';
  if (!rawCid) {
    return;
  }

  const safeCid = sanitizeConversationId(rawCid);
  if (!safeCid) {
    return;
  }

  const dataDir = resolveDataDir();
  if (!dataDir) {
    return;
  }

  const eventsDir = path.resolve(dataDir, 'events');
  const targetPath = path.resolve(eventsDir, `${safeCid}.jsonl`);

  // Belt-and-suspenders containment check against path traversal
  if (path.dirname(targetPath) !== eventsDir) {
    return;
  }

  const record = buildEventRecord(payload, rawCid);
  const line = JSON.stringify(record) + '\n';

  try {
    fs.appendFileSync(targetPath, line, 'utf8');
  } catch (err) {
    if (err && err.code === 'ENOENT') {
      fs.mkdirSync(eventsDir, { recursive: true });
      fs.appendFileSync(targetPath, line, 'utf8');
    } else {
      throw err;
    }
  }
}

function main() {
  try {
    runProbe();
  } catch {
    // Strictly fail-open: never block the agent loop or emit stderr noise
  } finally {
    try {
      process.stdout.write('{}\n');
    } catch {
      // Ignore stdout write errors
    }
    process.exitCode = 0;
  }
}

if (require.main === module) {
  main();
}

module.exports = {
  sanitizeConversationId,
  resolveDataDir,
  buildEventRecord,
};
