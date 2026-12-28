"""纯本地离线 Stdio MCP Server 单元与线协议测试（全部 8 个 visibility: ["app"] 工具 + UI 资源）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import AnyUrl

from agy_usage.contracts import (
    APP_RESOURCE_MIME,
    APP_RESOURCE_URI,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    PluginSettings,
)
from agy_usage.server import (
    build_arg_parser,
    create_server,
    main,
    shutdown_server,
)


class FakeStore:
    """实现 SessionStore 协议的内存替身。"""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir or Path("D:/fake-data/agy-usage")
        self.settings = PluginSettings().normalized()
        self.sessions: dict[str, dict[str, Any]] = {"conv-1": {"id": "conv-1"}}
        self.hook_event_files: int = 3
        self.closed: bool = False

    def load_settings(self) -> PluginSettings:
        return self.settings.normalized()

    def save_settings(self, settings: PluginSettings) -> PluginSettings:
        self.settings = settings.normalized()
        return self.settings

    def clear_index(self) -> int:
        count = len(self.sessions)
        self.sessions.clear()
        return count

    def clear_hook_events(self) -> int:
        count = self.hook_event_files
        self.hook_event_files = 0
        return count

    def get_stats(self) -> dict[str, Any]:
        return {
            "dataDir": str(self.data_dir),
            "shardCount": 64,
            "indexedSessions": len(self.sessions),
            "cacheBytes": 4096,
        }

    def close(self) -> None:
        self.closed = True


class FakeEngine:
    """实现 Core Engine 高层查询契约与 revision 短路的内存替身。"""

    def __init__(self) -> None:
        self.shutdown_called = False
        self.backfill_triggered = False
        self.invalidate_called = False
        self.last_calls: dict[str, dict[str, Any]] = {}
        self.session_rev = "r1-sess1"
        self.commands_rev = "r1-cmd1"
        self.fleet_rev = "r1-flt1"
        self.overview_rev = "r1-ov1"

    def get_active_conversation_id(self) -> str | None:
        return "conv-1"

    def list_session_options(self, limit: int = 50) -> list[dict[str, Any]]:
        return [
            {
                "conversationId": "conv-1",
                "title": "验证用量统计",
                "projectName": "context_plugins",
                "updatedAt": "2026-12-22T04:00:00Z",
                "currentModel": "gemini-4-neon-xhigh",
                "totalBilledTokens": 120_000,
                "currentContextTokens": 45_000,
                "runState": "RUN_STATE_IDLE",
                "isSubagent": False,
                "hasFleet": True,
            }
        ][:limit]

    def trigger_background_backfill(self) -> None:
        self.backfill_triggered = True

    def invalidate_cache(self) -> None:
        self.invalidate_called = True

    def get_session_view(
        self,
        conversation_id: str | None = None,
        revision: str | None = None,
        event_kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        self.last_calls["session_view"] = {
            "conversation_id": conversation_id,
            "revision": revision,
            "event_kinds": event_kinds,
        }
        cid = conversation_id or "conv-1"
        if revision == self.session_rev:
            return {
                "revision": self.session_rev,
                "unchanged": True,
                "conversationId": cid,
            }
        return {
            "revision": self.session_rev,
            "unchanged": False,
            "conversationId": cid,
            "sessions": self.list_session_options(),
            "session": {
                "head": {"conversationId": cid, "currentModel": "gemini-4-neon-xhigh"},
                "tokenStats": {
                    "inputTokens": 20_000,
                    "cacheReadTokens": 90_000,
                    "cacheWriteTokens": 0,
                    "outputTokens": 10_000,
                    "billedTokens": 120_000,
                    "cacheHitRate": 0.818182,
                    "billedParts": {
                        "base": 15_000,
                        "user": 5_000,
                        "skill_inject": 10_000,
                        "tool_calls": 60_000,
                        "thinking": 15_000,
                        "answers": 10_000,
                        "unattributed": 5_000,
                    },
                },
                "currentContext": {
                    "usedTokens": 45_000,
                    "contextWindow": 1_000_000,
                    "percent": 4.5,
                    "compactionLineTokens": 512_000,
                    "parts": {
                        "base": 12_000,
                        "user": 3_000,
                        "skill_inject": 5_000,
                        "tool_calls": 18_000,
                        "thinking": 3_000,
                        "answers": 4_000,
                        "unattributed": 0,
                    },
                },
                "modelLatency": {
                    "totalMs": 3200,
                    "avgMs": 1600,
                    "count": 2,
                    "source": "hook_exact",
                },
                "contextEvents": {
                    "total": 1,
                    "kindCounts": {"skill_load": 1},
                    "items": [
                        {
                            "seq": 1,
                            "stepIndex": 2,
                            "time": "2026-12-22T04:01:00Z",
                            "kind": "skill_load",
                            "name": "mcp-app-development",
                            "deltaTokens": 2400,
                            "count": 1,
                            "detail": "SKILL.md",
                        }
                    ],
                },
                "commandSummary": {
                    "totalCount": 1,
                    "failedCount": 0,
                    "runningCount": 0,
                    "programDistribution": [{"program": "uv", "count": 1}],
                    "recentItems": [],
                },
                "hasFleet": True,
                "fleetMemberCount": 2,
            },
        }

    def get_commands_page(
        self,
        conversationId: str,
        cursor: int | None = None,
        limit: int = 50,
        status: str | None = None,
        program: str | None = None,
        revision: str | None = None,
    ) -> dict[str, Any]:
        self.last_calls["commands_page"] = {
            "conversationId": conversationId,
            "cursor": cursor,
            "limit": limit,
            "status": status,
            "program": program,
            "revision": revision,
        }
        if revision == self.commands_rev:
            return {
                "revision": self.commands_rev,
                "unchanged": True,
                "conversationId": conversationId,
                "total": 1,
                "items": [],
                "nextCursor": None,
                "programDistribution": [],
            }
        return {
            "revision": self.commands_rev,
            "unchanged": False,
            "conversationId": conversationId,
            "total": 1,
            "items": [
                {
                    "seq": 1,
                    "stepIndex": 4,
                    "toolCallId": "tc-1",
                    "tool": "run_command",
                    "cmd": "uv run pytest",
                    "program": "uv",
                    "startedAt": "2026-12-22T04:02:00Z",
                    "endedAt": "2026-12-22T04:02:02Z",
                    "durationMs": 2000,
                    "status": "completed",
                    "exitCode": 0,
                    "bypassSandbox": False,
                    "isDaemon": False,
                    "isError": False,
                }
            ],
            "nextCursor": None,
            "programDistribution": [{"program": "uv", "count": 1}],
        }

    def get_fleet(
        self,
        conversationId: str,
        mode: str = "summary",
        memberIds: list[str] | None = None,
        focusMemberId: str | None = None,
        revision: str | None = None,
    ) -> dict[str, Any]:
        self.last_calls["fleet"] = {
            "conversationId": conversationId,
            "mode": mode,
            "memberIds": memberIds,
            "focusMemberId": focusMemberId,
            "revision": revision,
        }
        if revision == self.fleet_rev:
            return {
                "revision": self.fleet_rev,
                "unchanged": True,
                "rootConversationId": conversationId,
            }
        return {
            "revision": self.fleet_rev,
            "unchanged": False,
            "rootConversationId": conversationId,
            "fleet": {
                "rootConversationId": conversationId,
                "swarmTitle": "编队测试",
                "source": "hybrid",
                "members": [],
                "edges": [],
                "messages": [],
                "familyTotals": {
                    "totalBilledTokens": 120_000,
                    "totalInputTokens": 20_000,
                    "totalCacheReadTokens": 90_000,
                    "totalCacheWriteTokens": 0,
                    "totalOutputTokens": 10_000,
                    "cacheHitRate": 0.818182,
                    "memberShares": [],
                },
            },
        }

    def get_overview(
        self,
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
        self.last_calls["overview"] = {
            "part": part,
            "rangePreset": rangePreset,
            "startDate": startDate,
            "endDate": endDate,
            "sortBy": sortBy,
            "groupByProject": groupByProject,
            "filterSkill": filterSkill,
            "filterTool": filterTool,
            "filterCommand": filterCommand,
            "cursor": cursor,
            "limit": limit,
            "revision": revision,
        }
        if revision == self.overview_rev:
            return {"revision": self.overview_rev, "unchanged": True}
        return {
            "revision": self.overview_rev,
            "unchanged": False,
            "range": {
                "preset": rangePreset or "7d",
                "startDate": startDate or "2026-12-16",
                "endDate": endDate or "2026-12-22",
            },
            "coverage": {
                "indexedSessions": 1,
                "totalSessions": 1,
                "backfilling": False,
                "stale": False,
            },
            "kpi": {
                "totalSessions": 1,
                "totalFamilies": 1,
                "totalBilledTokens": 120_000,
                "totalInputTokens": 20_000,
                "totalCacheReadTokens": 90_000,
                "totalCacheWriteTokens": 0,
                "totalOutputTokens": 10_000,
                "cacheHitRate": 0.818182,
                "totalTurns": 4,
                "totalToolCalls": 12,
                "todayBilledTokens": 120_000,
                "todayInputTokens": 20_000,
                "todayCacheReadTokens": 90_000,
                "todayCacheWriteTokens": 0,
                "todayOutputTokens": 10_000,
                "todayTurns": 4,
            },
            "daily7d": [],
            "tokenHeatmap": {
                "startDate": "2025-12-22",
                "endDate": "2026-12-22",
                "maxDailyTokens": 120_000,
                "totalTokens": 120_000,
                "activeDays": 1,
                "days": [
                    {
                        "dayKey": "2026-12-22",
                        "tokens": 120_000,
                        "inputTokens": 20_000,
                        "cacheReadTokens": 90_000,
                        "cacheWriteTokens": 0,
                        "outputTokens": 10_000,
                        "turns": 4,
                    }
                ],
            },
            "tokenParts": {
                "base": 15_000,
                "user": 5_000,
                "skill_inject": 10_000,
                "tool_calls": 60_000,
                "thinking": 15_000,
                "answers": 10_000,
                "unattributed": 5_000,
            },
            "todayDetail": {
                "dayKey": "2026-12-22",
                "totalBilledTokens": 120_000,
                "inputTokens": 20_000,
                "cacheReadTokens": 90_000,
                "cacheWriteTokens": 0,
                "outputTokens": 10_000,
                "cacheHitRate": 0.818182,
                "totalTurns": 4,
                "totalToolCalls": 12,
                "tokenParts": {
                    "base": 15_000,
                    "user": 5_000,
                    "skill_inject": 10_000,
                    "tool_calls": 60_000,
                    "thinking": 15_000,
                    "answers": 10_000,
                    "unattributed": 5_000,
                },
                "projectBreakdown": [
                    {
                        "projectName": "context_plugins",
                        "billedTokens": 120_000,
                        "sessionCount": 2,
                        "familyCount": 1,
                        "sharePercent": 100.0,
                    }
                ],
                "sessions": [
                    {
                        "conversationId": "conv-1",
                        "title": "验证用量统计",
                        "projectName": "context_plugins",
                        "currentModel": "gemini-4-neon-xhigh",
                        "updatedAt": "2026-12-22T04:00:00Z",
                        "runState": "RUN_STATE_IDLE",
                        "fleetMemberCount": 2,
                        "todayBilledTokens": 120_000,
                        "todayInputTokens": 20_000,
                        "todayCacheReadTokens": 90_000,
                        "todayCacheWriteTokens": 0,
                        "todayOutputTokens": 10_000,
                        "todayCacheHitRate": 0.818182,
                        "todayTurns": 4,
                        "todayToolCalls": 12,
                        "sharePercent": 100.0,
                    }
                ],
            },
            "rankings": {"skills": [], "tools": [], "commands": []},
            "sessionsPage": {
                "total": 1,
                "nextCursor": None,
                "items": [],
                "groupByProject": groupByProject,
                "sortBy": sortBy or "recent",
            },
        }

    def shutdown(self) -> None:
        self.shutdown_called = True


async def _protocol_call_tool(mcp: Any, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    handler = mcp._mcp_server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
    server_result = await handler(req)
    assert isinstance(server_result.root, types.CallToolResult)
    return server_result.root


class TestMcpServer:
    @pytest.fixture
    def server_bundle(self, tmp_path: Path) -> tuple[Any, FakeStore, FakeEngine]:
        store = FakeStore(data_dir=tmp_path)
        engine = FakeEngine()
        mcp = create_server(data_dir=tmp_path, store=store, engine=engine)
        return mcp, store, engine

    async def test_all_eight_tools_have_app_visibility_and_exact_entrypoint_meta(
        self, server_bundle: tuple[Any, FakeStore, FakeEngine]
    ) -> None:
        mcp, _, _ = server_bundle
        tools = await mcp.list_tools()

        expected_names = {
            "open_usage_stats",
            "app_get_session_view",
            "app_get_commands_page",
            "app_get_fleet",
            "app_get_overview",
            "app_get_settings",
            "app_save_settings",
            "app_clear_cache",
        }
        assert {t.name for t in tools} == expected_names
        assert len(tools) == 8

        by_name = {t.name: t.model_dump(by_alias=True) for t in tools}
        for name, dumped in by_name.items():
            meta = dumped.get("_meta")
            assert isinstance(meta, dict), f"{name} missing _meta"
            assert meta.get("ui", {}).get("visibility") == ["app"], f"{name} missing visibility:['app']"

        entry = by_name["open_usage_stats"]
        assert entry["title"] == PLUGIN_DISPLAY_NAME
        entry_meta = entry["_meta"]
        assert entry_meta["ui"]["resourceUri"] == APP_RESOURCE_URI
        assert entry_meta["ui"]["visibility"] == ["app"]
        assert entry_meta["com.google.antigravity/ui"]["entrypoints"] == [
            {
                "type": "global",
                "title": "用量统计",
            },
        ]

    async def test_ui_resource_mime_meta_env_override_and_placeholder_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        server_bundle: tuple[Any, FakeStore, FakeEngine],
    ) -> None:
        mcp, _, _ = server_bundle

        resources = await mcp.list_resources()
        assert len(resources) == 1
        res_dump = resources[0].model_dump(by_alias=True)
        assert str(res_dump["uri"]) == APP_RESOURCE_URI
        assert res_dump["name"] == "用量统计"
        assert res_dump["mimeType"] == APP_RESOURCE_MIME
        assert res_dump["_meta"] == {"ui": {"prefersBorder": False}}

        monkeypatch.delenv("AGY_USAGE_APP_HTML", raising=False)
        monkeypatch.setenv("AGY_USAGE_PLUGIN_ROOT", str(tmp_path / "empty_root"))
        contents = list(await mcp.read_resource(APP_RESOURCE_URI))
        placeholder = str(contents[0].content)
        assert "用量统计" in placeholder
        assert "http://" not in placeholder and "https://" not in placeholder

        dist_dir = tmp_path / "empty_root" / "dist"
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "app.html").write_text("<!doctype html><html><body>DIST_APP</body></html>", encoding="utf-8")
        contents_dist = list(await mcp.read_resource(APP_RESOURCE_URI))
        assert "DIST_APP" in str(contents_dist[0].content)

        override_file = tmp_path / "dev-app.html"
        override_file.write_text("<!doctype html><html><body>DEV_OVERRIDE</body></html>", encoding="utf-8")
        monkeypatch.setenv("AGY_USAGE_APP_HTML", str(override_file))
        contents_env = list(await mcp.read_resource(APP_RESOURCE_URI))
        assert "DEV_OVERRIDE" in str(contents_env[0].content)

    async def test_all_eight_tools_structured_content_and_revision_short_circuit(
        self, server_bundle: tuple[Any, FakeStore, FakeEngine]
    ) -> None:
        mcp, _, engine = server_bundle

        r_open = await _protocol_call_tool(mcp, "open_usage_stats", {})
        assert r_open.isError is False
        assert r_open.structuredContent is not None
        assert r_open.structuredContent["pluginName"] == PLUGIN_NAME
        assert r_open.structuredContent["displayName"] == PLUGIN_DISPLAY_NAME
        assert r_open.structuredContent["version"] == PLUGIN_VERSION
        assert r_open.structuredContent["activeConversationId"] == "conv-1"
        assert engine.backfill_triggered is True

        r_sess = await _protocol_call_tool(
            mcp,
            "app_get_session_view",
            {"conversationId": "conv-1", "eventKinds": ["skill_load"]},
        )
        assert r_sess.isError is False
        assert r_sess.structuredContent is not None
        assert r_sess.structuredContent["unchanged"] is False
        r_sess_same = await _protocol_call_tool(
            mcp,
            "app_get_session_view",
            {"conversationId": "conv-1", "revision": r_sess.structuredContent["revision"]},
        )
        assert r_sess_same.structuredContent == {
            "revision": "r1-sess1",
            "unchanged": True,
            "conversationId": "conv-1",
        }

        r_cmd = await _protocol_call_tool(
            mcp,
            "app_get_commands_page",
            {"conversationId": "conv-1", "limit": 20, "program": "uv"},
        )
        assert r_cmd.isError is False
        assert r_cmd.structuredContent is not None
        assert r_cmd.structuredContent["items"][0]["program"] == "uv"
        r_cmd_same = await _protocol_call_tool(
            mcp,
            "app_get_commands_page",
            {"conversationId": "conv-1", "revision": r_cmd.structuredContent["revision"]},
        )
        assert r_cmd_same.structuredContent is not None
        assert r_cmd_same.structuredContent["unchanged"] is True

        r_fleet = await _protocol_call_tool(
            mcp,
            "app_get_fleet",
            {"conversationId": "conv-1", "mode": "summary", "focusMemberId": "conv-1"},
        )
        assert r_fleet.isError is False
        assert r_fleet.structuredContent is not None
        assert r_fleet.structuredContent["fleet"]["swarmTitle"] == "编队测试"
        r_fleet_same = await _protocol_call_tool(
            mcp,
            "app_get_fleet",
            {"conversationId": "conv-1", "revision": r_fleet.structuredContent["revision"]},
        )
        assert r_fleet_same.structuredContent is not None
        assert r_fleet_same.structuredContent["unchanged"] is True

        r_ov = await _protocol_call_tool(
            mcp,
            "app_get_overview",
            {"part": "full", "rangePreset": "30d", "sortBy": "tokens", "filterSkill": "mcp-app-development"},
        )
        assert r_ov.isError is False
        assert r_ov.structuredContent is not None
        assert r_ov.structuredContent["kpi"]["totalBilledTokens"] == 120_000
        assert r_ov.structuredContent["tokenHeatmap"] == {
            "startDate": "2025-12-22",
            "endDate": "2026-12-22",
            "maxDailyTokens": 120_000,
            "totalTokens": 120_000,
            "activeDays": 1,
            "days": [
                {
                    "dayKey": "2026-12-22",
                    "tokens": 120_000,
                    "inputTokens": 20_000,
                    "cacheReadTokens": 90_000,
                    "cacheWriteTokens": 0,
                    "outputTokens": 10_000,
                    "turns": 4,
                }
            ],
        }
        assert r_ov.structuredContent["todayDetail"] == {
            "dayKey": "2026-12-22",
            "totalBilledTokens": 120_000,
            "inputTokens": 20_000,
            "cacheReadTokens": 90_000,
            "cacheWriteTokens": 0,
            "outputTokens": 10_000,
            "cacheHitRate": 0.818182,
            "totalTurns": 4,
            "totalToolCalls": 12,
            "tokenParts": {
                "base": 15_000,
                "user": 5_000,
                "skill_inject": 10_000,
                "tool_calls": 60_000,
                "thinking": 15_000,
                "answers": 10_000,
                "unattributed": 5_000,
            },
            "projectBreakdown": [
                {
                    "projectName": "context_plugins",
                    "billedTokens": 120_000,
                    "sessionCount": 2,
                    "familyCount": 1,
                    "sharePercent": 100.0,
                }
            ],
            "sessions": [
                {
                    "conversationId": "conv-1",
                    "title": "验证用量统计",
                    "projectName": "context_plugins",
                    "currentModel": "gemini-4-neon-xhigh",
                    "updatedAt": "2026-12-22T04:00:00Z",
                    "runState": "RUN_STATE_IDLE",
                    "fleetMemberCount": 2,
                    "todayBilledTokens": 120_000,
                    "todayInputTokens": 20_000,
                    "todayCacheReadTokens": 90_000,
                    "todayCacheWriteTokens": 0,
                    "todayOutputTokens": 10_000,
                    "todayCacheHitRate": 0.818182,
                    "todayTurns": 4,
                    "todayToolCalls": 12,
                    "sharePercent": 100.0,
                }
            ],
        }
        r_ov_same = await _protocol_call_tool(
            mcp,
            "app_get_overview",
            {"revision": r_ov.structuredContent["revision"]},
        )
        assert r_ov_same.structuredContent == {"revision": "r1-ov1", "unchanged": True}

        r_set = await _protocol_call_tool(mcp, "app_get_settings", {})
        assert r_set.isError is False
        assert r_set.structuredContent is not None
        assert r_set.structuredContent["storageStats"]["shardCount"] == 64

        r_save = await _protocol_call_tool(
            mcp,
            "app_save_settings",
            {
                "defaultOverviewRange": "30d",
                "defaultOverviewSort": "tokens",
            },
        )
        assert r_save.isError is False
        assert r_save.structuredContent == {
            "ok": True,
            "settings": {
                "defaultOverviewRange": "30d",
                "defaultOverviewSort": "tokens",
            },
        }

        r_clear = await _protocol_call_tool(mcp, "app_clear_cache", {"clearHookEvents": True})
        assert r_clear.isError is False
        assert r_clear.structuredContent == {
            "ok": True,
            "clearedShards": 1,
            "clearedEvents": 3,
        }
        assert engine.invalidate_called is True

    def test_arg_parser_and_graceful_shutdown(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        server_bundle: tuple[Any, FakeStore, FakeEngine],
    ) -> None:
        mcp, store, engine = server_bundle
        parser = build_arg_parser()
        parsed = parser.parse_args(["--data-dir", str(tmp_path)])
        assert parsed.data_dir == str(tmp_path)

        shutdown_server(mcp)
        assert engine.shutdown_called is True
        assert store.closed is True

        store2 = FakeStore(data_dir=tmp_path)
        engine2 = FakeEngine()
        mcp2 = create_server(data_dir=tmp_path, store=store2, engine=engine2)

        def fake_run(transport: str = "stdio") -> None:
            assert transport == "stdio"
            raise KeyboardInterrupt()

        monkeypatch.setattr("agy_usage.server.create_server", lambda **kwargs: mcp2)
        monkeypatch.setattr(mcp2, "run", fake_run)
        main(["--data-dir", str(tmp_path)])
        assert engine2.shutdown_called is True
        assert store2.closed is True

    async def test_mcp_client_session_wire_protocol_roundtrip(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        server_bundle: tuple[Any, FakeStore, FakeEngine],
    ) -> None:
        mcp, _, _ = server_bundle
        monkeypatch.delenv("AGY_USAGE_APP_HTML", raising=False)
        monkeypatch.setenv("AGY_USAGE_PLUGIN_ROOT", str(tmp_path / "wire_empty_root"))

        async with create_connected_server_and_client_session(mcp._mcp_server) as session:
            init_res = await session.initialize()
            assert init_res.capabilities.tools is not None
            assert init_res.capabilities.resources is not None

            tools_res = await session.list_tools()
            assert len(tools_res.tools) == 8
            for tool in tools_res.tools:
                dumped = tool.model_dump(by_alias=True)
                assert dumped["_meta"]["ui"]["visibility"] == ["app"]

            read_res = await session.read_resource(AnyUrl(APP_RESOURCE_URI))
            content0 = read_res.contents[0]
            assert isinstance(content0, types.TextResourceContents)
            assert content0.mimeType == APP_RESOURCE_MIME
            assert "用量统计" in content0.text

            open_res = await session.call_tool("open_usage_stats", {})
            assert open_res.isError is False
            assert open_res.structuredContent is not None
            assert open_res.structuredContent["displayName"] == "用量统计"

    def test_extract_host_conversation_id_from_meta(self) -> None:
        from agy_usage.server import _extract_cid_from_mapping

        assert _extract_cid_from_mapping({"conversationId": "conv-abc"}) == "conv-abc"
        assert _extract_cid_from_mapping({"com.google.antigravity/ui": {"conversationId": "conv-nested"}}) == "conv-nested"
        assert _extract_cid_from_mapping({"cascadeId": "casc-1"}) == "casc-1"
        assert _extract_cid_from_mapping({}) is None
