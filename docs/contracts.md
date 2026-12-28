# 「用量统计（`agy-usage`）」架构与数据契约规范

> **代码事实源**：`src/agy_usage/contracts.py` · `ui/src/contracts.ts`

---

## 1. Token 计费公式与 7 桶守恒口径

Antigravity 轨迹中的 `input_tokens` 为未命中缓存的新增输入，不包含 `cache_read_tokens`：

- **单步上下文窗口占用**：`contextTokens = inputTokens + cacheReadTokens + cacheWriteTokens`
- **单步实付计费总 Token**：`billedTokens = inputTokens + cacheReadTokens + cacheWriteTokens + outputTokens`
- **缓存命中率**：`cacheHitRate = cacheReadTokens / contextTokens`（分母 ≤ 0 时为 `0.0`）
- **7 桶严格守恒**：`base + user + skill_inject + tool_calls + thinking + answers + unattributed === billedTokens`（零偏差、零负值）
- **`CHECKPOINT` 原生压缩步**：
  - 每次 `CHECKPOINT` 步产出 `suspected_compaction` 事件（`name="checkpoint"`）；
  - 若 `CHECKPOINT` 含 `input_tokens / cache_read_tokens / output_tokens`，其 Token 计入总计费账本（归入 `unattributed`），但不增加 `totalSteps`、不覆写 `currentContextTokens`；
  - 兜底压缩检测：相邻 `PLANNER_RESPONSE` 的 `contextTokens` 在上步 `≥ 30,000` 时骤降超过 30% 时记 `suspected_compaction`。
- **家族 Token 与分支问题合并**：
  - 默认 `invoke_subagent` 与 `swarm` 子会话均从独立上下文启动，总览与 Fleet 直接累加根会话与全部子孙会话实付 Token，无父子重叠双计；
  - **分支问题（`CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION`）**：通过 `ConversationService` 探测与起始步号 / 上下文锚点 / 工作区多信号匹配自动归入所属父会话家族（排除独立 `/fork` 会话），在右侧辅助面板与左侧全局总览中统一汇总且零双计。

---

## 2. Hook 探针 JSONL 落盘契约（`${PLUGIN_DATA}/events/<conversationId>.jsonl`）

由 `hooks/probe.cjs`（纯 Node.js CJS、零外部依赖、仅 `fs.appendFileSync`、始终输出 `{}` 且退出码 `0`）在生命周期触发时追加单行紧凑 JSON：

```json
{
  "tsMs": 1766376000123,
  "event": "PreInvocation",
  "conversationId": "uuid",
  "workspacePaths": ["/path/to/workspace"],
  "transcriptPath": "/path/to/transcript.jsonl",
  "modelName": "gemini-4-neon-xhigh",
  "cwd": "/path/to/workspace",
  "invocationNum": 0,
  "initialNumSteps": 10,
  "stepIdx": 19,
  "toolCall": { "id": "toolu_01", "name": "run_command", "args": { "CommandLine": "..." } },
  "error": "",
  "terminationReason": "NO_TOOL_CALL"
}
```

- 仅对 `SessionStart`、`PreInvocation`、`PostInvocation`、`Stop` 全量触发，对 `PreToolUse` / `PostToolUse` 仅配置 `"matcher": "run_command"` 降低同步开销。
- `conversationId` 会做严格安全文件名白名单过滤（`[^a-zA-Z0-9._-]` 替换）防止路径穿越。
- 同步写盘失败或 stdin 异常时静默吞错（fail-open），永远输出 `{}` 并退出码 `0`。

---

## 3. 64 分片原子存储与抽象接口契约（`src/agy_usage/storage/`）

所有插件数据均存放于 `${PLUGIN_DATA}`（默认 `~/.gemini/antigravity/plugin-data/agy-usage`）：
- `events/<conversationId>.jsonl`：Hook 探针唯一写点。
- `index-cache.v1/shard-00.json` ~ `shard-63.json`：按 `fnv1a_32(conversationId) & 63` 分片，结构 `{"version": 1, "records": {"<cid>": StoredSessionRecord}}`（当前索引 Schema 版本 `SCHEMA_VERSION = 5`，升级时自动增量重建）。
  - 支持防抖合批、Overlay 读一致（`disk + active + pending`）、背压保护（256 条 / 8 MiB）、`.tmp` → `os.replace` 原子落盘（异常自动清理 `.tmp` 保护旧分片）。
- `settings.json`：原子持久化 `PluginSettings`（`defaultOverviewRange`、`defaultOverviewSort`）。

抽象协议 `SessionStore`（位于 `src/agy_usage/storage/base.py`），由 `ShardedJsonStore` 实现：
- `get_session(cid: str) -> dict | None`
- `put_session(cid: str, record: dict, immediate: bool = False) -> None`
- `delete_session(cid: str) -> None`
- `list_all_sessions() -> dict[str, dict]`
- `flush() -> None`
- `clear_index() -> int`
- `load_settings() -> PluginSettings` / `save_settings(settings: PluginSettings) -> PluginSettings`
- `clear_hook_events() -> int`
- `get_stats() -> dict`

---

## 4. 双入口架构契约（Sidecar `Aux Pane` + MCP App `Global`，100% 纯本地离线）

- **右侧辅助面板（`Aux Pane`）— 原生只读 Sidecar（`sidecars/usage_pane/sidecar.json`）**：
  - 启动 `agy_usage.sidecar_server`（仅绑定 `127.0.0.1`，`has_web_ui: true`，`allows_user_interactions: false`），注册 `SIDECAR_UI_ENTRYPOINT_AUX_PANE`（`title: "用量统计"`）；
  - 前端产物 `dist/sidecar.html` 加载官方 `/preload.js` 读取 `window.sidecar.conversationId`，确保打开任意会话均严格隔离展示当前会话统计与智能体团队统计；
  - 提供回环只读查询接口 `GET /api/{session,commands,fleet,overview,settings}` 与受 `x-sidecar-token` 保护的 `POST /api/{settings,clear-cache}`；
  - 零后台定时轮询，仅在页面重新进入、获焦或手动点击刷新时按需同步。
- **左侧栏全页视图（`Global`）— MCP Server（8 个 `visibility: ["app"]` 工具 + 1 个资源）**：
  - **UI 资源**：`ui://agy-usage/app.html`，MIME `text/html;profile=mcp-app`，`meta={"ui": {"prefersBorder": False}}`；支持环境变量 `AGY_USAGE_APP_HTML` 覆写路径便于调试，默认读取 `${PLUGIN_ROOT}/dist/app.html`。
  - **入口工具**：
    - `open_usage_stats(conversationId: str | None = None, view: str | None = None)`
    - `meta = {"ui": {"resourceUri": "ui://agy-usage/app.html", "visibility": ["app"]}, "com.google.antigravity/ui": {"entrypoints": [{"type": "global", "title": "用量统计"}]}}`（仅声明 `global`，避免与 Sidecar 在右侧 `+` 菜单重复）
    - 返回 `EntrypointPayload`。
  - **7 个 `visibility: ["app"]` 数据与设置工具**（对模型完全不可见）：
    1. `app_get_session_view(conversationId: str | None = None, revision: str | None = None, eventKinds: list[str] | None = None) -> SessionViewResponse`
    2. `app_get_commands_page(conversationId: str, cursor: int | None = None, limit: int = 50, status: str | None = None, program: str | None = None, revision: str | None = None) -> CommandsPageResponse`
    3. `app_get_fleet(conversationId: str | None = None, mode: str = "summary", memberIds: list[str] | None = None, focusMemberId: str | None = None, revision: str | None = None) -> FleetResponse`
    4. `app_get_overview(part: str = "full", rangePreset: str | None = None, startDate: str | None = None, endDate: str | None = None, sortBy: str | None = None, groupByProject: bool = True, filterSkill: str | None = None, filterTool: str | None = None, filterCommand: str | None = None, cursor: int | None = None, limit: int = 50, revision: str | None = None) -> OverviewResponse`
    5. `app_get_settings() -> SettingsResponse`
    6. `app_save_settings(defaultOverviewRange?: str, defaultOverviewSort?: str) -> {ok: true, settings: PluginSettings}`
    7. `app_clear_cache(clearHookEvents: bool = False) -> ClearCacheResponse`

---

## 5. 纯本地离线与合规边界

- 100% 纯本地离线运行，零外部网络请求、零模型额度/外部 CLI 调用、零前端外部资源引用、零浏览器持久化存储 API；
- 仅调用官方文档化的本机只读 `ConversationService`（`ListConversations` / `GetConversation`），严禁扫描端口、严禁探测未文档化接口、严禁读写 `~/.gemini/config/config.json`。
