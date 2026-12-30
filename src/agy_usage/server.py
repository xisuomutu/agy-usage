"""Antigravity「用量统计（agy-usage）」本地 Stdio MCP Server（100% 纯本地离线）。

特性：
- 零模型上下文污染：入口工具 `open_usage_stats` 与全部 7 个 `app_*` 数据/设置工具
  均声明 `visibility: ["app"]`，对模型 `tools/list` 不可见。
- 注册 UI 资源 `ui://agy-usage/app.html`（MIME `text/html;profile=mcp-app`），
  优先读取 `AGY_USAGE_APP_HTML`，其次读取 `${PLUGIN_ROOT}/dist/app.html`，缺失时提供零外链内置占位页。
- 支持依赖注入 `create_server(data_dir, store, engine, html_path)`，便于解耦测试与无缝集成。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from mcp.server.fastmcp import Context, FastMCP

from agy_usage.contracts import (
    APP_RESOURCE_MIME,
    APP_RESOURCE_URI,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    SHARD_COUNT,
    PluginSettings,
)

# ---------------------------------------------------------------------------
# MCP App 元数据常量（严格遵循 SEP-1865 与 Antigravity 官方规范）
# ---------------------------------------------------------------------------

RESOURCE_META: dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
    }
}

ENTRYPOINT_META: dict[str, Any] = {
    "ui": {
        "resourceUri": APP_RESOURCE_URI,
        "visibility": ["app"],
    },
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "global",
                "title": PLUGIN_DISPLAY_NAME,
            },
        ]
    },
}

APP_ONLY_META: dict[str, Any] = {
    "ui": {
        "visibility": ["app"],
    }
}

_MAX_APP_HTML_BYTES = 10 * 1024 * 1024  # 10 MiB MCP App 上限
_CAMEL_TO_SNAKE_RE = re.compile(r"(?<!^)(?=[A-Z])")

_PLACEHOLDER_APP_HTML = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{PLUGIN_DISPLAY_NAME}</title>
  <style>
    :root {{
      color-scheme: light dark;
    }}
    body {{
      margin: 0;
      padding: 20px;
      background: var(--color-background-primary, #111318);
      color: var(--color-text-primary, #e6e8ec);
      font-family: var(--font-sans, system-ui, -apple-system, sans-serif);
      line-height: 1.6;
    }}
    .card {{
      max-width: 560px;
      margin: 24px auto;
      padding: 18px 20px;
      border-radius: 10px;
      background: var(--color-background-secondary, #1b1f27);
      border: 1px solid var(--color-border-primary, #2c3240);
    }}
    h1 {{
      margin: 0 0 8px 0;
      font-size: 16px;
      font-weight: 600;
    }}
    p {{
      margin: 6px 0;
      font-size: 13px;
      color: var(--color-text-secondary, #a8b0bd);
    }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      padding: 1px 5px;
      border-radius: 4px;
      background: var(--color-background-tertiary, #252b36);
      color: var(--color-text-primary, #e6e8ec);
    }}
  </style>
</head>
<body>
  <main class="card">
    <h1>{PLUGIN_DISPLAY_NAME}（{PLUGIN_NAME}）</h1>
    <p>前端单文件构建产物 <code>dist/app.html</code> 暂未生成，当前显示内置零外链占位页。</p>
    <p>请构建前端包或在环境中设置 <code>AGY_USAGE_APP_HTML</code> 指向已打包的 <code>app.html</code> 后重新打开面板。</p>
  </main>
</body>
</html>
"""


@dataclass
class ServerRuntime:
    """挂接在 FastMCP 实例上的后端运行时句柄，供优雅退出清理。"""

    data_dir: Path
    store: Any
    engine: Any


def _camel_to_snake(name: str) -> str:
    return _CAMEL_TO_SNAKE_RE.sub("_", name).lower()


def _extract_cid_from_mapping(obj: Any, depth: int = 0) -> str | None:
    """从 MCP 请求 _meta 字典或模型中提取宿主透传的当前会话 ID。"""
    if obj is None or depth > 3:
        return None
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        try:
            obj = obj.model_dump(exclude_none=True)
        except Exception:
            return None
    if not isinstance(obj, dict):
        return None
    for key in ("conversationId", "conversation_id", "cascadeId", "cascade_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for v in obj.values():
        if isinstance(v, dict):
            found = _extract_cid_from_mapping(v, depth + 1)
            if found:
                return found
    return None


def _extract_host_conversation_id(ctx: Context | None) -> str | None:
    if ctx is None:
        return None
    try:
        req_ctx = ctx.request_context
        meta = getattr(req_ctx, "meta", None) if req_ctx is not None else None
        return _extract_cid_from_mapping(meta)
    except Exception:
        return None


def _resolve_default_data_dir(data_dir: str | Path | None = None) -> Path:
    if data_dir:
        return Path(data_dir).expanduser()
    env_override = (os.environ.get("AGY_USAGE_DATA_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()

    canonical = Path.home() / ".gemini" / "antigravity" / "plugin-data" / PLUGIN_NAME
    env_plugin_data = (os.environ.get("PLUGIN_DATA") or "").strip()
    if env_plugin_data:
        p = Path(env_plugin_data).expanduser()
        if p.parent.name == "plugin_data" and not (p / "events").is_dir():
            return canonical
        return p
    return canonical


def _resolve_plugin_root() -> Path:
    env_root = os.environ.get("AGY_USAGE_PLUGIN_ROOT") or os.environ.get("PLUGIN_ROOT")
    if env_root:
        return Path(env_root).expanduser()
    # agy-usage/src/agy_usage/server.py -> parents[2] == agy-usage/
    return Path(__file__).resolve().parents[2]


def load_app_html(html_path: str | Path | None = None) -> str:
    """加载单文件 MCP App HTML（优先 AGY_USAGE_APP_HTML，其次显式参数/dist/app.html，最后内置占位页）。"""
    candidates: list[Path] = []
    env_html = os.environ.get("AGY_USAGE_APP_HTML")
    if env_html:
        candidates.append(Path(env_html).expanduser())
    if html_path is not None:
        candidates.append(Path(html_path).expanduser())
    candidates.append(_resolve_plugin_root() / "dist" / "app.html")

    for path in candidates:
        try:
            if path.is_file():
                raw_bytes = path.read_bytes()
                if 0 < len(raw_bytes) <= _MAX_APP_HTML_BYTES:
                    return raw_bytes.decode("utf-8", errors="replace")
        except OSError:
            continue

    return _PLACEHOLDER_APP_HTML


async def _call_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    result = await asyncio.to_thread(fn, *args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _invoke_compat(fn: Callable[..., Any], camel_kwargs: dict[str, Any]) -> Any:
    """按目标函数实际签名自动适配 camelCase / snake_case 参数名。"""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
    except (ValueError, TypeError):
        return await _call_maybe_async(fn, **camel_kwargs)

    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    bound: dict[str, Any] = {}
    for camel_key, value in camel_kwargs.items():
        if camel_key in params:
            bound[camel_key] = value
            continue
        snake_key = _camel_to_snake(camel_key)
        if snake_key in params:
            bound[snake_key] = value
            continue
        if has_var_kw:
            bound[camel_key] = value

    return await _call_maybe_async(fn, **bound)


def _coerce_settings(raw: Any) -> PluginSettings:
    if isinstance(raw, PluginSettings):
        return raw.normalized()
    if isinstance(raw, dict):
        allowed = {
            "defaultOverviewRange",
            "defaultOverviewSort",
        }
        return PluginSettings(**{k: v for k, v in raw.items() if k in allowed}).normalized()
    return PluginSettings().normalized()


async def _load_settings(store: Any) -> PluginSettings:
    if store is not None and hasattr(store, "load_settings"):
        raw = await _call_maybe_async(store.load_settings)
        return _coerce_settings(raw)
    return PluginSettings().normalized()


def _create_default_store(data_dir: Path) -> Any:
    from agy_usage.storage import ShardedJsonStore

    return ShardedJsonStore(data_dir)


def _create_default_engine(store: Any) -> Any:
    from agy_usage.core import UsageEngine

    return UsageEngine(store=store)


def create_server(
    data_dir: str | Path | None = None,
    store: Any = None,
    engine: Any = None,
    html_path: str | Path | None = None,
) -> FastMCP:
    """创建并注册全部资源与 `visibility: ["app"]` 工具的 FastMCP 服务实例。"""
    resolved_data_dir = _resolve_default_data_dir(data_dir)
    resolved_store = store if store is not None else _create_default_store(resolved_data_dir)
    resolved_engine = engine if engine is not None else _create_default_engine(resolved_store)

    mcp = FastMCP(name=PLUGIN_NAME)
    mcp._agy_runtime = ServerRuntime(  # type: ignore[attr-defined]
        data_dir=resolved_data_dir,
        store=resolved_store,
        engine=resolved_engine,
    )

    # -----------------------------------------------------------------------
    # UI 资源：ui://agy-usage/app.html
    # -----------------------------------------------------------------------

    @mcp.resource(
        APP_RESOURCE_URI,
        name=PLUGIN_DISPLAY_NAME,
        description="用量统计（agy-usage）单文件交互式 MCP App 面板",
        mime_type=APP_RESOURCE_MIME,
        meta=RESOURCE_META,
    )
    def app_html() -> str:
        return load_app_html(html_path=html_path)

    # -----------------------------------------------------------------------
    # 入口工具：open_usage_stats（Global 左侧栏全页入口；Aux Pane 由原生 Sidecar 提供）
    # -----------------------------------------------------------------------

    @mcp.tool(
        name="open_usage_stats",
        title=PLUGIN_DISPLAY_NAME,
        description="打开用量统计（Global 左侧栏全页总览）只读观测面板",
        meta=ENTRYPOINT_META,
        structured_output=True,
    )
    async def open_usage_stats(
        conversationId: str | None = None,
        view: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        settings = await _load_settings(resolved_store)
        settings_dict = settings.to_dict()

        active_cid = conversationId.strip() if isinstance(conversationId, str) and conversationId.strip() else None
        if active_cid is None:
            active_cid = _extract_host_conversation_id(ctx)
        if active_cid is None and hasattr(resolved_engine, "get_active_conversation_id"):
            active_cid = await _call_maybe_async(resolved_engine.get_active_conversation_id)

        recent_sessions: list[dict[str, Any]] = []
        if hasattr(resolved_engine, "list_session_options"):
            raw_options = await _invoke_compat(resolved_engine.list_session_options, {"limit": 50})
            if isinstance(raw_options, list):
                recent_sessions = raw_options[:50]

        if hasattr(resolved_engine, "trigger_background_backfill"):
            try:
                await _call_maybe_async(resolved_engine.trigger_background_backfill)
            except Exception:
                pass

        payload: dict[str, Any] = {
            "pluginName": PLUGIN_NAME,
            "displayName": PLUGIN_DISPLAY_NAME,
            "version": PLUGIN_VERSION,
            "activeConversationId": active_cid,
            "recentSessions": recent_sessions,
            "settings": settings_dict,
        }
        if view is not None:
            payload["view"] = view
        return payload

    # -----------------------------------------------------------------------
    # 7 个 visibility: ["app"] 数据与设置工具（对模型完全不可见）
    # -----------------------------------------------------------------------

    @mcp.tool(
        name="app_get_session_view",
        description="获取单会话用量统计、7 桶拆分、事件流与命令摘要（支持 revision 短路）",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_get_session_view(
        conversationId: str | None = None,
        revision: str | None = None,
        eventKinds: list[str] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        resolved_cid = (
            conversationId.strip()
            if isinstance(conversationId, str) and conversationId.strip()
            else _extract_host_conversation_id(ctx)
        )
        result = await _invoke_compat(
            resolved_engine.get_session_view,
            {
                "conversationId": resolved_cid,
                "revision": revision,
                "eventKinds": eventKinds,
            },
        )
        return dict(result)

    @mcp.tool(
        name="app_get_commands_page",
        description="分页获取单会话终端命令执行日志与程序分布（支持状态/程序筛选与 revision 短路）",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_get_commands_page(
        conversationId: str,
        cursor: int | None = None,
        limit: int = 50,
        status: str | None = None,
        program: str | None = None,
        revision: str | None = None,
    ) -> dict[str, Any]:
        clamped_limit = max(1, min(200, int(limit)))
        result = await _invoke_compat(
            resolved_engine.get_commands_page,
            {
                "conversationId": conversationId,
                "cursor": cursor,
                "limit": clamped_limit,
                "status": status,
                "program": program,
                "revision": revision,
            },
        )
        return dict(result)

    @mcp.tool(
        name="app_get_fleet",
        description="获取当前会话所属多 Agent 编队（Fleet）拓扑、协作泳道与家族合并统计",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_get_fleet(
        conversationId: str | None = None,
        mode: str = "summary",
        memberIds: list[str] | None = None,
        focusMemberId: str | None = None,
        revision: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        resolved_cid = (
            conversationId.strip()
            if isinstance(conversationId, str) and conversationId.strip()
            else _extract_host_conversation_id(ctx)
        )
        result = await _invoke_compat(
            resolved_engine.get_fleet,
            {
                "conversationId": resolved_cid,
                "mode": mode,
                "memberIds": memberIds,
                "focusMemberId": focusMemberId,
                "revision": revision,
            },
        )
        return dict(result)

    @mcp.tool(
        name="app_get_overview",
        description="获取跨会话 Global 总览 KPI、7 天趋势、三类排行、7 桶组成与会话卡片分页",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_get_overview(
        part: str = "full",
        rangePreset: str | None = None,
        startDate: str | None = None,
        endDate: str | None = None,
        sortBy: str | None = None,
        groupByProject: bool = True,
        filterSkill: str | None = None,
        filterTool: str | None = None,
        filterCommand: str | None = None,
        cursor: int | None = None,
        limit: int = 50,
        revision: str | None = None,
    ) -> dict[str, Any]:
        clamped_limit = max(1, min(200, int(limit)))
        result = await _invoke_compat(
            resolved_engine.get_overview,
            {
                "part": part,
                "rangePreset": rangePreset,
                "startDate": startDate,
                "endDate": endDate,
                "sortBy": sortBy,
                "groupByProject": bool(groupByProject),
                "filterSkill": filterSkill,
                "filterTool": filterTool,
                "filterCommand": filterCommand,
                "cursor": cursor,
                "limit": clamped_limit,
                "revision": revision,
            },
        )
        return dict(result)

    @mcp.tool(
        name="app_get_settings",
        description="获取用户显示偏好与本地索引存储统计",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_get_settings() -> dict[str, Any]:
        settings = await _load_settings(resolved_store)
        raw_stats: dict[str, Any] = {}
        if hasattr(resolved_store, "get_stats"):
            maybe_stats = await _call_maybe_async(resolved_store.get_stats)
            if isinstance(maybe_stats, dict):
                raw_stats = maybe_stats

        storage_stats = {
            "dataDir": str(raw_stats.get("dataDir") or raw_stats.get("data_dir") or resolved_data_dir),
            "shardCount": int(raw_stats.get("shardCount", raw_stats.get("shard_count", SHARD_COUNT))),
            "indexedSessions": int(raw_stats.get("indexedSessions", raw_stats.get("indexed_sessions", 0))),
            "archivedDeletedSessions": int(
                raw_stats.get("archivedDeletedSessions", raw_stats.get("archived_deleted_sessions", 0))
            ),
            "cacheBytes": int(raw_stats.get("cacheBytes", raw_stats.get("cache_bytes", 0))),
        }
        return {
            "settings": settings.to_dict(),
            "storageStats": storage_stats,
        }

    @mcp.tool(
        name="app_save_settings",
        description="原子持久化用户总览显示偏好设置",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_save_settings(
        defaultOverviewRange: str | None = None,
        defaultOverviewSort: str | None = None,
    ) -> dict[str, Any]:
        cur = await _load_settings(resolved_store)
        merged = PluginSettings(
            defaultOverviewRange=(
                defaultOverviewRange if defaultOverviewRange is not None else cur.defaultOverviewRange  # type: ignore[arg-type]
            ),
            defaultOverviewSort=(
                defaultOverviewSort if defaultOverviewSort is not None else cur.defaultOverviewSort  # type: ignore[arg-type]
            ),
        ).normalized()

        saved: PluginSettings = merged
        if hasattr(resolved_store, "save_settings"):
            raw_saved = await _call_maybe_async(resolved_store.save_settings, merged)
            if raw_saved is not None:
                saved = _coerce_settings(raw_saved)

        return {
            "ok": True,
            "settings": saved.to_dict(),
        }

    @mcp.tool(
        name="app_clear_cache",
        description="一键清空本地分片索引缓存（可选同时清理 Hook 事件日志）",
        meta=APP_ONLY_META,
        structured_output=True,
    )
    async def app_clear_cache(
        clearHookEvents: bool = False,
    ) -> dict[str, Any]:
        cleared_shards = 0
        if hasattr(resolved_store, "clear_index"):
            cleared_shards = int(await _call_maybe_async(resolved_store.clear_index))

        cleared_events = 0
        if clearHookEvents and hasattr(resolved_store, "clear_hook_events"):
            cleared_events = int(await _call_maybe_async(resolved_store.clear_hook_events))

        if hasattr(resolved_engine, "invalidate_cache"):
            try:
                await _call_maybe_async(resolved_engine.invalidate_cache)
            except Exception:
                pass

        return {
            "ok": True,
            "clearedShards": cleared_shards,
            "clearedEvents": cleared_events,
        }

    return mcp


def shutdown_server(mcp: FastMCP) -> None:
    """按顺序优雅关闭 Core Engine 后台线程与存储句柄。"""
    runtime: ServerRuntime | None = getattr(mcp, "_agy_runtime", None)
    if runtime is None:
        return

    engine = runtime.engine
    if engine is not None and hasattr(engine, "shutdown"):
        try:
            engine.shutdown()
        except Exception as exc:
            print(f"[agy-usage] engine shutdown warning: {exc}", file=sys.stderr)

    store = runtime.store
    if store is not None and hasattr(store, "close"):
        try:
            store.close()
        except Exception as exc:
            print(f"[agy-usage] store close warning: {exc}", file=sys.stderr)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PLUGIN_NAME,
        description="Antigravity 用量统计（agy-usage）本地 Stdio MCP Server",
    )
    parser.add_argument(
        "--data-dir",
        "--data_dir",
        dest="data_dir",
        default=None,
        help="插件持久化数据目录（默认读取 AGY_USAGE_DATA_DIR 或 PLUGIN_DATA）",
    )
    parser.add_argument(
        "--html-path",
        "--html_path",
        dest="html_path",
        default=None,
        help="可选覆盖单文件 MCP App HTML 路径",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """解析启动参数、运行 Stdio MCP Server 并在退出时优雅释放资源。"""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    mcp = create_server(data_dir=args.data_dir, html_path=args.html_path)
    try:
        mcp.run(transport="stdio")
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_server(mcp)


if __name__ == "__main__":
    main()
