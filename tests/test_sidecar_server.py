"""原生 Sidecar HTTP 服务集成测试（按 conversationId 严格会话隔离 + token 鉴权 + 静态产物）。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agy_usage.contracts import PLUGIN_DISPLAY_NAME, PLUGIN_NAME
from agy_usage.core import UsageEngine
from agy_usage.core.conversation_client import ConversationClient
from agy_usage.sidecar_server import create_sidecar_server
from agy_usage.storage import ShardedJsonStore

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
DIST_SIDECAR_HTML = PLUGIN_ROOT / "dist" / "sidecar.html"


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def _seed_two_conversations(brain_dir: Path) -> tuple[str, str]:
    conv_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    conv_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    _write_jsonl(
        brain_dir / conv_a / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-22T01:00:00Z",
                "content": "会话甲：分析后端存储分片",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T01:00:05Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 10000,
                "cache_read_tokens": 20000,
                "output_tokens": 500,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": json.dumps("pytest -q")},
                    }
                ],
                "content": "已完成会话甲检查。",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-22T01:00:07Z",
                "exit_code": 0,
                "content": "Created At: 2026-12-22T01:00:05Z\nCompleted At: 2026-12-22T01:00:07Z\n1 passed in 0.1s",
            },
        ],
    )

    _write_jsonl(
        brain_dir / conv_b / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:00Z",
                "content": "会话乙：优化前端 CSS 布局",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:05Z",
                "model": "gemini-4-hydrogen-tiered-high",
                "input_tokens": 50000,
                "cache_read_tokens": 150000,
                "output_tokens": 2500,
                "content": "已完成会话乙优化。",
            },
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-22T02:01:00Z",
                "content": "继续调整 390px 窄栏断点",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:01:05Z",
                "model": "gemini-4-hydrogen-tiered-high",
                "input_tokens": 5000,
                "cache_read_tokens": 202500,
                "output_tokens": 1000,
                "content": "窄栏适配已完成。",
            },
        ],
    )
    return conv_a, conv_b


def test_sidecar_server_isolates_conversations_and_enforces_token(tmp_path: Path) -> None:
    brain_dir = tmp_path / "brain"
    data_dir = tmp_path / "plugin-data"
    conv_a, conv_b = _seed_two_conversations(brain_dir)

    store = ShardedJsonStore(data_dir, debounce_seconds=0.05)
    engine = UsageEngine(
        store=store,
        brain_dir=brain_dir,
        conv_client=ConversationClient(ls_address="", csrf_token=""),
    )
    secret_token = "sidecar-test-token-9f8e7d"
    httpd = create_sidecar_server(
        port=0,
        data_dir=data_dir,
        brain_dir=brain_dir,
        store=store,
        engine=engine,
        token=secret_token,
        html_path=DIST_SIDECAR_HTML,
    )
    host, port = httpd.server_address
    assert host == "127.0.0.1"
    base_url = f"http://{host}:{port}"

    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    try:
        # 1) 健康检查、preload.js 与静态单文件入口
        code, body = _http_request(f"{base_url}/healthz")
        assert code == 200
        health = json.loads(body.decode("utf-8"))
        assert health["ok"] is True
        assert health["plugin"] == PLUGIN_NAME

        code, preload_body = _http_request(f"{base_url}/preload.js")
        assert code == 200
        assert b"window.sidecar" in preload_body

        code, html_body = _http_request(f"{base_url}/?conversationId={conv_a}")
        assert code == 200
        html_text = html_body.decode("utf-8")
        assert '<script src="/preload.js"></script>' in html_text
        assert PLUGIN_DISPLAY_NAME in html_text

        # 2) 会话甲与会话乙严格隔离（分别打开不同会话得到完全独立的统计）
        code_a, body_a = _http_request(f"{base_url}/api/session?conversationId={conv_a}")
        code_b, body_b = _http_request(f"{base_url}/api/session?conversationId={conv_b}")
        assert code_a == 200 and code_b == 200
        res_a = json.loads(body_a.decode("utf-8"))
        res_b = json.loads(body_b.decode("utf-8"))

        assert res_a["unchanged"] is False
        assert res_b["unchanged"] is False
        assert res_a["conversationId"] == conv_a
        assert res_b["conversationId"] == conv_b
        assert res_a["session"]["head"]["title"] == "会话甲：分析后端存储分片"
        assert res_b["session"]["head"]["title"] == "会话乙：优化前端 CSS 布局"
        assert res_a["session"]["head"]["currentModel"] == "gemini-4-neon-xhigh"
        assert res_b["session"]["head"]["currentModel"] == "gemini-4-hydrogen-tiered-high"
        assert res_a["session"]["tokenStats"]["billedTokens"] == 30_500
        assert res_b["session"]["tokenStats"]["billedTokens"] == 411_000
        assert res_a["session"]["head"]["totalTurns"] == 1
        assert res_b["session"]["head"]["totalTurns"] == 2

        # revision 短路验证
        rev_a = res_a["revision"]
        code_same, body_same = _http_request(
            f"{base_url}/api/session?conversationId={conv_a}&revision={rev_a}"
        )
        assert code_same == 200
        assert json.loads(body_same.decode("utf-8"))["unchanged"] is True

        # 3) 命令分页、Fleet 与总览 API
        code_cmd, body_cmd = _http_request(f"{base_url}/api/commands?conversationId={conv_a}&limit=20")
        assert code_cmd == 200
        cmd_res = json.loads(body_cmd.decode("utf-8"))
        assert cmd_res["total"] == 1
        assert cmd_res["items"][0]["program"] == "pytest"

        code_flt, body_flt = _http_request(f"{base_url}/api/fleet?conversationId={conv_b}")
        assert code_flt == 200
        flt_res = json.loads(body_flt.decode("utf-8"))
        assert flt_res["rootConversationId"] == conv_b
        assert flt_res["fleet"]["familyTotals"]["totalBilledTokens"] == 411_000

        code_ov, body_ov = _http_request(f"{base_url}/api/overview?rangePreset=30d")
        assert code_ov == 200
        ov_res = json.loads(body_ov.decode("utf-8"))
        assert ov_res["kpi"]["totalSessions"] == 2
        assert ov_res["kpi"]["totalBilledTokens"] == 30_500 + 411_000

        # 4) POST 鉴权：无 token 拒绝 401，携带 x-sidecar-token 通过 200
        code_unauth, _ = _http_request(
            f"{base_url}/api/settings",
            method="POST",
            body={"defaultOverviewRange": "30d"},
        )
        assert code_unauth == 401

        auth_headers = {"x-sidecar-token": secret_token}
        code_meta, body_meta = _http_request(
            f"{base_url}/_sidecar/get-conversation-metadata",
            method="POST",
            headers=auth_headers,
            body={"conversationId": conv_a},
        )
        assert code_meta == 200
        assert json.loads(body_meta.decode("utf-8")) == {"response": {}}

        code_save, body_save = _http_request(
            f"{base_url}/api/settings",
            method="POST",
            headers=auth_headers,
            body={"defaultOverviewRange": "30d", "defaultOverviewSort": "tokens"},
        )
        assert code_save == 200
        saved = json.loads(body_save.decode("utf-8"))
        assert saved["ok"] is True
        assert saved["settings"]["defaultOverviewRange"] == "30d"
        assert saved["settings"]["defaultOverviewSort"] == "tokens"

        code_get_set, body_get_set = _http_request(f"{base_url}/api/settings")
        assert code_get_set == 200
        assert json.loads(body_get_set.decode("utf-8"))["settings"]["defaultOverviewSort"] == "tokens"

        code_clr, body_clr = _http_request(
            f"{base_url}/api/clear-cache",
            method="POST",
            headers=auth_headers,
            body={"clearHookEvents": False},
        )
        assert code_clr == 200
        assert json.loads(body_clr.decode("utf-8"))["ok"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.shutdown_resources()
        thread.join(timeout=3)


def test_sidecar_resolve_data_dir_unifies_plugin_data_underscore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agy_usage.sidecar_server import _resolve_data_dir

    app_data = tmp_path / "antigravity"
    underscore_dir = app_data / "plugin_data" / PLUGIN_NAME
    hyphen_dir = app_data / "plugin-data" / PLUGIN_NAME
    (hyphen_dir / "events").mkdir(parents=True)
    underscore_dir.mkdir(parents=True)

    monkeypatch.delenv("AGY_USAGE_DATA_DIR", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_SIDECAR_APP_DATA_DIR", str(app_data))
    monkeypatch.setenv("PLUGIN_DATA", str(underscore_dir))

    # plugin_data 无 events/ 时自动统一收敛到与 Hook/MCP 共享的 plugin-data
    assert _resolve_data_dir() == hyphen_dir

    # 若显式通过 AGY_USAGE_DATA_DIR 指定则严格遵循
    explicit_dir = tmp_path / "custom-data"
    monkeypatch.setenv("AGY_USAGE_DATA_DIR", str(explicit_dir))
    assert _resolve_data_dir() == explicit_dir
