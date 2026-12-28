"""Antigravity「用量统计（agy-usage）」本地只读 Sidecar HTTP 服务。

专为 Antigravity 桌面端右侧辅助面板（SIDECAR_UI_ENTRYPOINT_AUX_PANE）提供按会话严格隔离的
用量统计与多 Agent 编队（Fleet）视图：
- 严格仅绑定 127.0.0.1 回环地址，绝不暴露至外部网络；
- 遵循官方 sidecar_sdk 协议：读取 ANTIGRAVITY_SIDECAR_WEB_PORT 与 ANTIGRAVITY_SIDECAR_UI_TOKEN，
  提供 /preload.js 与前端单文件 dist/sidecar.html，并对非 GET 请求校验 x-sidecar-token；
- 复用现有零依赖 Core Engine 与 64 分片原子存储，100% 纯本地离线只读。
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import signal
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from agy_usage.contracts import (
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    SHARD_COUNT,
    PluginSettings,
)
from agy_usage.core import UsageEngine
from agy_usage.storage import ShardedJsonStore

_BIND_HOST = "127.0.0.1"
_MAX_HTML_BYTES = 10 * 1024 * 1024
_MAX_BODY_BYTES = 1 * 1024 * 1024

_FALLBACK_PRELOAD_JS = """(function(){
  var cfg = window.__ANTIGRAVITY_SIDECAR_CONFIG__ || {};
  var rawSearch = typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string'
    ? window.__ANTIGRAVITY_SIDECAR_SEARCH__ : window.location.search;
  var params = new URLSearchParams(rawSearch || '');
  var cid = (typeof cfg.conversationId === 'string' && cfg.conversationId) || params.get('conversationId') || '';
  var tok = (typeof cfg.token === 'string' && cfg.token) || params.get('token') || '';
  window.sidecar = {
    conversationId: cid,
    fetch: function(url, options) {
      var opts = Object.assign({}, options || {});
      var headers = Object.assign({}, opts.headers || {});
      if (tok) headers['x-sidecar-token'] = tok;
      opts.headers = headers;
      return window.fetch(url, opts);
    }
  };
})();
"""

_PLACEHOLDER_SIDECAR_HTML = f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{PLUGIN_DISPLAY_NAME}</title>
  <script src="/preload.js"></script>
</head>
<body style="margin:0;padding:20px;font-family:system-ui,sans-serif;background:#111318;color:#e6e8ec;">
  <h1 style="font-size:16px;margin:0 0 8px 0;">{PLUGIN_DISPLAY_NAME}</h1>
  <p style="font-size:13px;color:#9aa3b2;">Sidecar 前端构建产物 <code>dist/sidecar.html</code> 尚未生成，请执行前端构建。</p>
</body>
</html>
"""


def _resolve_app_data_dir() -> Path:
    for key in (
        "ANTIGRAVITY_SIDECAR_APP_DATA_DIR",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_EXECUTABLE_DATA_DIR",
    ):
        val = (os.environ.get(key) or "").strip()
        if val:
            return Path(val).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def _resolve_data_dir(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_override = (os.environ.get("AGY_USAGE_DATA_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()

    canonical = _resolve_app_data_dir() / "plugin-data" / PLUGIN_NAME
    env_plugin_data = (os.environ.get("PLUGIN_DATA") or "").strip()
    if env_plugin_data:
        p = Path(env_plugin_data).expanduser()
        # Antigravity 向 Sidecar 注入的是 plugin_data（下划线），而 Hook 与 MCP Server 落盘在 plugin-data（连字符）。
        # 若 plugin_data 下无 events/ 目录，则统一收敛到 plugin-data，避免工作区、索引缓存与 Hook 耗时割裂。
        if p.parent.name == "plugin_data" and not (p / "events").is_dir():
            return canonical
        return p
    return canonical


def _resolve_plugin_root() -> Path:
    env_root = os.environ.get("AGY_USAGE_PLUGIN_ROOT") or os.environ.get("PLUGIN_ROOT")
    if env_root:
        return Path(env_root).expanduser()
    return Path(__file__).resolve().parents[2]


def load_preload_js() -> str:
    """定位 Antigravity 官方 sidecar_sdk/preload.js，不可用时回退内置轻量等价脚本。"""
    app_data = _resolve_app_data_dir()
    candidates = [
        app_data / "lib" / "node_modules" / "sidecar_sdk" / "preload.js",
        Path.home() / ".gemini" / "antigravity" / "lib" / "node_modules" / "sidecar_sdk" / "preload.js",
        Path.home() / ".gemini" / "config" / "node_modules" / "sidecar_sdk" / "preload.js",
    ]
    for path in candidates:
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except OSError:
            continue
    return _FALLBACK_PRELOAD_JS


def load_sidecar_html(html_path: str | Path | None = None) -> str:
    candidates: list[Path] = []
    env_html = os.environ.get("AGY_USAGE_SIDECAR_HTML")
    if env_html:
        candidates.append(Path(env_html).expanduser())
    if html_path is not None:
        candidates.append(Path(html_path).expanduser())
    candidates.append(_resolve_plugin_root() / "dist" / "sidecar.html")

    for path in candidates:
        try:
            if path.is_file():
                raw = path.read_bytes()
                if 0 < len(raw) <= _MAX_HTML_BYTES:
                    return raw.decode("utf-8", errors="replace")
        except OSError:
            continue
    return _PLACEHOLDER_SIDECAR_HTML


def _first_param(qs: dict[str, list[str]], *names: str) -> str | None:
    for name in names:
        vals = qs.get(name)
        if vals:
            v = vals[0].strip()
            if v:
                return v
    return None


def _int_param(qs: dict[str, list[str]], name: str, default: int | None = None) -> int | None:
    raw = _first_param(qs, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool_param(qs: dict[str, list[str]], name: str, default: bool) -> bool:
    raw = _first_param(qs, name)
    if raw is None:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def _list_param(qs: dict[str, list[str]], name: str) -> list[str] | None:
    vals = qs.get(name)
    if not vals:
        return None
    out: list[str] = []
    for item in vals:
        for piece in item.split(","):
            s = piece.strip()
            if s:
                out.append(s)
    return out or None


class UsageSidecarHTTPServer(ThreadingHTTPServer):
    """托管 Core Engine、ShardedJsonStore 与 token 校验的回环 HTTP 服务。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        data_dir: Path,
        store: Any,
        engine: Any,
        token: str | None = None,
        html_path: str | Path | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.store = store
        self.engine = engine
        self.ui_token = (token or "").strip()
        self.html_path = html_path
        self.preload_js = load_preload_js()
        self._meta_sync_thread: threading.Thread | None = None
        super().__init__(server_address, _SidecarRequestHandler)
        self._start_metadata_sync_if_configured()

    def _start_metadata_sync_if_configured(self) -> None:
        """启动时做一次异步标题元数据同步后立即退出，零后台定时轮询；后续均在请求到达时按需刷新。"""
        sync_fn = getattr(self.engine, "sync_conversation_metadata", None)
        conv_client = getattr(self.engine, "conv_client", None)
        if not callable(sync_fn) or conv_client is None or not getattr(conv_client, "is_configured", False):
            return

        def _sync_once() -> None:
            try:
                sync_fn(force=True)
            except Exception:
                pass

        t = threading.Thread(target=_sync_once, name="agy-usage-meta-sync-once", daemon=True)
        self._meta_sync_thread = t
        t.start()

    def shutdown_resources(self) -> None:
        if self._meta_sync_thread is not None and self._meta_sync_thread.is_alive():
            self._meta_sync_thread.join(timeout=2.0)
        if self.engine is not None and hasattr(self.engine, "shutdown"):
            try:
                self.engine.shutdown()
            except Exception as exc:
                print(f"[agy-usage-sidecar] engine shutdown warning: {exc}", file=sys.stderr)
        if self.store is not None and hasattr(self.store, "close"):
            try:
                self.store.close()
            except Exception as exc:
                print(f"[agy-usage-sidecar] store close warning: {exc}", file=sys.stderr)


class _SidecarRequestHandler(BaseHTTPRequestHandler):
    server: UsageSidecarHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        # 保持 stdout 干净，避免干扰 Antigravity Sidecar 监听输出
        return

    def _validate_token(self, qs: dict[str, list[str]]) -> bool:
        expected = self.server.ui_token
        if not expected:
            return True
        provided = self.headers.get("x-sidecar-token") or _first_param(qs, "token") or ""
        return bool(provided) and hmac.compare_digest(provided, expected)

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            return {}
        if length <= 0 or length > _MAX_BODY_BYTES:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else {}

    def _settings_response(self) -> dict[str, Any]:
        settings = self.server.store.load_settings()
        raw_stats = self.server.store.get_stats() if hasattr(self.server.store, "get_stats") else {}
        return {
            "settings": settings.to_dict(),
            "storageStats": {
                "dataDir": str(raw_stats.get("dataDir") or self.server.data_dir),
                "shardCount": int(raw_stats.get("shardCount", SHARD_COUNT)),
                "indexedSessions": int(raw_stats.get("indexedSessions", 0)),
                "cacheBytes": int(raw_stats.get("cacheBytes", 0)),
            },
        }

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)

        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True, "plugin": PLUGIN_NAME, "version": PLUGIN_VERSION})
                return

            if path == "/preload.js":
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/javascript; charset=utf-8",
                    self.server.preload_js.encode("utf-8"),
                )
                return

            if path in ("/", "/index.html"):
                html = load_sidecar_html(self.server.html_path)
                self._send_bytes(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    html.encode("utf-8"),
                )
                return

            if path == "/api/session":
                cid = _first_param(qs, "conversationId")
                revision = _first_param(qs, "revision")
                event_kinds = _list_param(qs, "eventKinds")
                res = self.server.engine.get_session_view(
                    conversationId=cid,
                    revision=revision,
                    eventKinds=event_kinds,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/commands":
                cid = _first_param(qs, "conversationId") or ""
                cursor = _int_param(qs, "cursor", None)
                limit = max(1, min(200, _int_param(qs, "limit", 50) or 50))
                status = _first_param(qs, "status")
                program = _first_param(qs, "program")
                revision = _first_param(qs, "revision")
                res = self.server.engine.get_commands_page(
                    conversationId=cid,
                    cursor=cursor,
                    limit=limit,
                    status=status,
                    program=program,
                    revision=revision,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/fleet":
                cid = _first_param(qs, "conversationId")
                mode = _first_param(qs, "mode") or "summary"
                member_ids = _list_param(qs, "memberIds")
                focus_member_id = _first_param(qs, "focusMemberId")
                revision = _first_param(qs, "revision")
                res = self.server.engine.get_fleet(
                    conversationId=cid,
                    mode=mode,
                    memberIds=member_ids,
                    focusMemberId=focus_member_id,
                    revision=revision,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/overview":
                part = _first_param(qs, "part") or "full"
                range_preset = _first_param(qs, "rangePreset")
                start_date = _first_param(qs, "startDate")
                end_date = _first_param(qs, "endDate")
                sort_by = _first_param(qs, "sortBy")
                group_by_project = _bool_param(qs, "groupByProject", True)
                filter_skill = _first_param(qs, "filterSkill")
                filter_tool = _first_param(qs, "filterTool")
                filter_command = _first_param(qs, "filterCommand")
                cursor = _int_param(qs, "cursor", None)
                limit = max(1, min(200, _int_param(qs, "limit", 50) or 50))
                revision = _first_param(qs, "revision")
                res = self.server.engine.get_overview(
                    part=part,
                    rangePreset=range_preset,
                    startDate=start_date,
                    endDate=end_date,
                    sortBy=sort_by,
                    groupByProject=group_by_project,
                    filterSkill=filter_skill,
                    filterTool=filter_tool,
                    filterCommand=filter_command,
                    cursor=cursor,
                    limit=limit,
                    revision=revision,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, self._settings_response())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)

        if not self._validate_token(qs):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return

        try:
            body = self._read_json_body()

            if path == "/_sidecar/get-conversation-metadata":
                # 兼容官方 sidecar_sdk/preload.js 启动时自动探活调用；本插件纯只读，不主动发消息
                self._send_json(HTTPStatus.OK, {"response": {}})
                return

            if path == "/api/settings":
                cur = self.server.store.load_settings()
                merged = PluginSettings(
                    defaultOverviewRange=body.get("defaultOverviewRange", cur.defaultOverviewRange),
                    defaultOverviewSort=body.get("defaultOverviewSort", cur.defaultOverviewSort),
                ).normalized()
                saved = self.server.store.save_settings(merged)
                self._send_json(HTTPStatus.OK, {"ok": True, "settings": saved.to_dict()})
                return

            if path == "/api/clear-cache":
                clear_events = bool(body.get("clearHookEvents", False))
                cleared_shards = int(self.server.store.clear_index())
                cleared_events = int(self.server.store.clear_hook_events()) if clear_events else 0
                if hasattr(self.server.engine, "invalidate_cache"):
                    self.server.engine.invalidate_cache()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "clearedShards": cleared_shards,
                        "clearedEvents": cleared_events,
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def create_sidecar_server(
    *,
    port: int | None = None,
    data_dir: str | Path | None = None,
    brain_dir: str | Path | None = None,
    store: Any = None,
    engine: Any = None,
    token: str | None = None,
    html_path: str | Path | None = None,
) -> UsageSidecarHTTPServer:
    resolved_port = (
        int(port)
        if port is not None
        else int(os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "0"))
    )
    resolved_token = token if token is not None else os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
    resolved_data_dir = _resolve_data_dir(data_dir)
    resolved_store = store if store is not None else ShardedJsonStore(resolved_data_dir, debounce_seconds=1.0)
    resolved_brain = Path(brain_dir) if brain_dir is not None else (_resolve_app_data_dir() / "brain")
    resolved_engine = engine if engine is not None else UsageEngine(store=resolved_store, brain_dir=resolved_brain)

    return UsageSidecarHTTPServer(
        (_BIND_HOST, resolved_port),
        data_dir=resolved_data_dir,
        store=resolved_store,
        engine=resolved_engine,
        token=resolved_token,
        html_path=html_path,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{PLUGIN_NAME}-sidecar",
        description="Antigravity 用量统计（agy-usage）原生右侧辅助面板 Sidecar 服务",
    )
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认读取 ANTIGRAVITY_SIDECAR_WEB_PORT）")
    parser.add_argument("--data-dir", dest="data_dir", default=None, help="持久化数据目录")
    parser.add_argument("--html-path", dest="html_path", default=None, help="自定义 sidecar.html 路径")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    httpd = create_sidecar_server(
        port=args.port,
        data_dir=args.data_dir,
        html_path=args.html_path,
    )

    def _handle_signal(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    actual_port = httpd.server_address[1]
    print(f"[sidecar] listening on {_BIND_HOST}:{actual_port}", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.shutdown_resources()


if __name__ == "__main__":
    main()
