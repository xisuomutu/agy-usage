"""端到端全链路集成测试（零 Fake：真实 probe.cjs + ShardedJsonStore + UsageEngine + FastMCP + dist/app.html）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from agy_usage.contracts import (
    APP_RESOURCE_MIME,
    APP_RESOURCE_URI,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    TOKEN_BUCKETS,
)
from agy_usage.core import UsageEngine
from agy_usage.core.conversation_client import ConversationClient
from agy_usage.server import create_server, shutdown_server
from agy_usage.storage import ShardedJsonStore

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PROBE_SCRIPT = PLUGIN_ROOT / "hooks" / "probe.cjs"
DIST_HTML = PLUGIN_ROOT / "dist" / "app.html"


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _run_hook(payload: dict[str, Any], data_dir: Path) -> None:
    env = dict(os.environ)
    env["PLUGIN_DATA"] = str(data_dir)
    proc = subprocess.run(
        ["node", str(PROBE_SCRIPT)],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "{}"


def _build_fixture_brain(brain_dir: Path, data_dir: Path) -> dict[str, str]:
    root_cid = "11111111-1111-4111-8111-111111111111"
    child_cid = "22222222-2222-4222-8222-222222222222"
    grand_cid = "33333333-3333-4333-8333-333333333333"

    # 1) Hook 探针真实写入 root_cid 事件流
    root_transcript = brain_dir / root_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _run_hook(
        {
            "hookEventName": "SessionStart",
            "conversationId": root_cid,
            "workspacePaths": ["D:/work/demo-app"],
            "transcriptPath": str(root_transcript),
            "modelName": "gemini-4-neon-xhigh",
        },
        data_dir,
    )
    _run_hook(
        {
            "hookEventName": "PreInvocation",
            "conversationId": root_cid,
            "invocationNum": 0,
            "initialNumSteps": 0,
            "modelName": "gemini-4-neon-xhigh",
        },
        data_dir,
    )
    _run_hook(
        {
            "hookEventName": "PreToolUse",
            "conversationId": root_cid,
            "stepIdx": 2,
            "toolCall": {
                "id": "tc_cmd_1",
                "name": "run_command",
                "args": {"CommandLine": "git status"},
            },
        },
        data_dir,
    )
    _run_hook(
        {
            "hookEventName": "PostToolUse",
            "conversationId": root_cid,
            "stepIdx": 2,
            "toolCall": {
                "id": "tc_cmd_1",
                "name": "run_command",
                "args": {"CommandLine": "git status"},
            },
        },
        data_dir,
    )
    _run_hook(
        {
            "hookEventName": "PostInvocation",
            "conversationId": root_cid,
            "invocationNum": 0,
            "initialNumSteps": 0,
        },
        data_dir,
    )
    _run_hook(
        {
            "hookEventName": "Stop",
            "conversationId": root_cid,
            "terminationReason": "NO_TOOL_CALL",
        },
        data_dir,
    )

    # 2) Root transcript（含 JSON 编码字符串 args、SKILL.md、CHECKPOINT 计费、异步 run_command 回填、invoke_subagent）
    _write_jsonl(
        root_transcript,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:00Z",
                "content": "请检查项目状态并派发子代理分析测试",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:05Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 12000,
                "cache_read_tokens": 0,
                "output_tokens": 450,
                "thinking": "先阅读插件技能并查看 git 状态。",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": json.dumps("C:/skills/mcp-app-development/SKILL.md")},
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": json.dumps("git status"),
                            "WaitMsBeforeAsync": json.dumps(5000),
                            "BypassSandbox": json.dumps(False),
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": json.dumps("env FOO=1 pytest -q"),
                            "WaitMsBeforeAsync": json.dumps(1000),
                        },
                    },
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:06Z",
                "content": "Created At: 2026-12-22T02:00:05Z\nCompleted At: 2026-12-22T02:00:06Z\n# Skill Guide",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:07Z",
                "exit_code": 0,
                "content": "Created At: 2026-12-22T02:00:06Z\nCompleted At: 2026-12-22T02:00:07Z\nOn branch main",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-22T02:00:08Z",
                "exit_code": None,
                "content": (
                    "Created At: 2026-12-22T02:00:07Z\nCompleted At: 2026-12-22T02:00:08Z\n"
                    f"Tool is running as a background task with task id: {root_cid}/task-4"
                ),
            },
            {
                "step_index": 5,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:12Z",
                "content": (
                    f'sender={root_cid}/task-4 content=Task id "{root_cid}/task-4" finished with result:\n'
                    "Duration: 4.2s\nCommand exited with code 0."
                ),
            },
            {
                "step_index": 6,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:15Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 3000,
                "cache_read_tokens": 12000,
                "output_tokens": 350,
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": json.dumps("research"),
                            "Role": json.dumps("Child Researcher"),
                            "Prompt": json.dumps("分析模块依赖关系"),
                        },
                    }
                ],
            },
            {
                "step_index": 7,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:16Z",
                "content": (
                    "Created At: 2026-12-22T02:00:15Z\nCompleted At: 2026-12-22T02:00:16Z\n"
                    f'Created the following subagent:\n{{"conversationId": "{child_cid}"}}'
                ),
            },
            {
                "step_index": 8,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:20Z",
                "input_tokens": 500,
                "cache_read_tokens": 15000,
                "output_tokens": 200,
                "content": "# Resuming from a compaction",
            },
            {
                "step_index": 9,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:25Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 6000,
                "cache_read_tokens": 0,
                "output_tokens": 250,
                "content": "全部核查完成。",
            },
        ],
    )

    # Native subagent descriptor for root -> child
    sub_root_file = brain_dir / root_cid / ".system_generated" / "subagents" / f"{child_cid}.json"
    sub_root_file.parent.mkdir(parents=True, exist_ok=True)
    sub_root_file.write_text(
        json.dumps(
            {
                "conversationId": child_cid,
                "subagentDescriptor": {"typeName": "research", "role": "Child Researcher"},
                "state": "SUBAGENT_STATE_ALIVE",
                "spawnStepIndex": 6,
                "workspaceUris": ["file:///D:/work/demo-app"],
            }
        ),
        encoding="utf-8",
    )

    # 3) Child transcript -> spawns Grandchild
    child_transcript = brain_dir / child_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        child_transcript,
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:17Z",
                "model": "gemini-4-neon-medium",
                "input_tokens": 5000,
                "cache_read_tokens": 0,
                "output_tokens": 300,
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": json.dumps("self"),
                            "Role": json.dumps("Grandchild Auditor"),
                            "Prompt": json.dumps("审计单测覆盖率"),
                        },
                    }
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:18Z",
                "content": f'Created the following subagent:\n{{"conversationId": "{grand_cid}"}}',
            },
        ],
    )
    sub_child_file = brain_dir / child_cid / ".system_generated" / "subagents" / f"{grand_cid}.json"
    sub_child_file.parent.mkdir(parents=True, exist_ok=True)
    sub_child_file.write_text(
        json.dumps(
            {
                "conversationId": grand_cid,
                "subagentDescriptor": {"typeName": "self", "role": "Grandchild Auditor"},
                "state": "SUBAGENT_STATE_ALIVE",
                "spawnStepIndex": 1,
                "workspaceUris": ["file:///D:/work/demo-app"],
            }
        ),
        encoding="utf-8",
    )

    # 4) Grandchild transcript
    grand_transcript = brain_dir / grand_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        grand_transcript,
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-22T02:00:19Z",
                "model": "gemini-4-hydrogen-tiered-high",
                "input_tokens": 4000,
                "cache_read_tokens": 0,
                "output_tokens": 200,
                "content": "审计通过",
            }
        ],
    )

    return {
        "root": root_cid,
        "child": child_cid,
        "grand": grand_cid,
    }


def _extract_sc(call_result: Any) -> dict[str, Any]:
    assert not call_result.isError, f"Tool error: {call_result.content}"
    sc = call_result.structuredContent
    assert isinstance(sc, dict), f"Missing structuredContent: {call_result}"
    return sc


@pytest.mark.asyncio
async def test_full_end_to_end_real_wiring(tmp_path: Path) -> None:
    brain_dir = tmp_path / "brain"
    data_dir = tmp_path / "plugin-data"
    ids = _build_fixture_brain(brain_dir, data_dir)

    store = ShardedJsonStore(data_dir, debounce_seconds=0.05)
    # 离线 ConversationClient 确保离线双源降级 100% 可跑通
    engine = UsageEngine(
        store=store,
        brain_dir=brain_dir,
        conv_client=ConversationClient(ls_address="", csrf_token=""),
    )
    server = create_server(
        data_dir=data_dir,
        store=store,
        engine=engine,
        html_path=DIST_HTML,
    )

    try:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            # 1) 校验全部 8 工具元数据与零模型上下文污染
            tools_resp = await session.list_tools()
            tool_map = {t.name: t for t in tools_resp.tools}
            assert len(tool_map) == 8
            assert "app_get_quota" not in tool_map
            for name, tool in tool_map.items():
                meta = tool.meta or {}
                assert meta.get("ui", {}).get("visibility") == ["app"], f"{name} 必须对模型隐藏"

            entry_meta = tool_map["open_usage_stats"].meta or {}
            assert entry_meta["ui"]["resourceUri"] == APP_RESOURCE_URI
            entrypoints = entry_meta["com.google.antigravity/ui"]["entrypoints"]
            ep_by_type = {e["type"]: e for e in entrypoints}
            assert "aux_pane" not in ep_by_type  # aux_pane 由原生 Sidecar 提供，避免 + 菜单重复
            assert ep_by_type["global"]["title"] == PLUGIN_DISPLAY_NAME

            # 2) 校验单文件 MCP App HTML 资源
            res_list = await session.list_resources()
            assert any(str(r.uri) == APP_RESOURCE_URI and r.mimeType == APP_RESOURCE_MIME for r in res_list.resources)
            read_res = await session.read_resource(APP_RESOURCE_URI)
            html_text = read_res.contents[0].text
            assert len(html_text.encode("utf-8")) < 10 * 1024 * 1024
            assert PLUGIN_DISPLAY_NAME in html_text
            assert "localStorage" not in html_text

            # 3) 空参启动入口工具
            ep_sc = _extract_sc(await session.call_tool("open_usage_stats", {}))
            assert ep_sc["pluginName"] == PLUGIN_NAME
            assert ep_sc["displayName"] == PLUGIN_DISPLAY_NAME

            # 4) 单会话视图 + 7 桶守恒 + Hook 耗时 + 后台命令回填 + revision 短路
            sv = _extract_sc(await session.call_tool("app_get_session_view", {"conversationId": ids["root"]}))
            assert sv["unchanged"] is False
            sdata = sv["session"]
            # root billed = (12000+450) + (3000+12000+350) + (500+15000+200 CHECKPOINT) + (6000+250) = 49750
            assert sdata["tokenStats"]["billedTokens"] == 49750
            parts = sdata["tokenStats"]["billedParts"]
            assert set(parts.keys()) == set(TOKEN_BUCKETS)
            assert all(v >= 0 for v in parts.values())
            assert sum(parts.values()) == 49750
            assert sdata["head"]["totalSteps"] == 3  # CHECKPOINT 不计入 steps
            assert sdata["currentContext"]["usedTokens"] == 6000  # CHECKPOINT 后新上下文
            assert sdata["modelLatency"]["source"] == "hook_exact"
            assert sdata["modelLatency"]["count"] >= 1
            assert any(e["kind"] == "suspected_compaction" for e in sdata["contextEvents"]["items"])
            assert any(e["kind"] == "skill_load" and e["name"] == "mcp-app-development" for e in sdata["contextEvents"]["items"])

            # revision 短路
            sv2 = _extract_sc(
                await session.call_tool(
                    "app_get_session_view",
                    {"conversationId": ids["root"], "revision": sv["revision"]},
                )
            )
            assert sv2["unchanged"] is True

            # 5) 命令分页（含后台命令 SYSTEM_MESSAGE 回填 + env wrapper 剥离 -> pytest）
            cp = _extract_sc(await session.call_tool("app_get_commands_page", {"conversationId": ids["root"], "limit": 10}))
            progs = {c["program"]: c for c in cp["items"]}
            assert "git" in progs and progs["git"]["exitCode"] == 0
            assert "pytest" in progs
            assert progs["pytest"]["status"] == "completed"
            assert progs["pytest"]["exitCode"] == 0
            assert progs["pytest"]["durationMs"] == 4200

            # 6) 3 层 Fleet 拓扑与家族合并无双计
            fl = _extract_sc(await session.call_tool("app_get_fleet", {"conversationId": ids["grand"]}))
            assert fl["rootConversationId"] == ids["root"]
            fleet = fl["fleet"]
            member_ids = {m["conversationId"] for m in fleet["members"]}
            assert member_ids == {ids["root"], ids["child"], ids["grand"]}
            # root(49750) + child(5300) + grand(4200) = 59250
            assert fleet["familyTotals"]["totalBilledTokens"] == 59250
            assert sum(m["totalTokens"] for m in fleet["members"]) == 59250

            # 7) 用户偏好设置 + Global 总览家族汇总与排行筛选
            save_resp = _extract_sc(
                await session.call_tool(
                    "app_save_settings",
                    {
                        "defaultOverviewRange": "30d",
                        "defaultOverviewSort": "tokens",
                    },
                )
            )
            assert save_resp["ok"] is True
            assert save_resp["settings"]["defaultOverviewRange"] == "30d"

            ov = _extract_sc(
                await session.call_tool(
                    "app_get_overview",
                    {"rangePreset": "custom", "startDate": "2026-12-20", "endDate": "2026-12-25"},
                )
            )
            assert ov["kpi"]["totalFamilies"] == 1
            assert ov["kpi"]["totalSessions"] == 3  # root + child + grand
            assert ov["kpi"]["totalBilledTokens"] == 59250  # 与 Fleet 一致零双计
            assert any(r["name"] == "mcp-app-development" for r in ov["rankings"]["skills"])
            assert any(r["name"] == "pytest" for r in ov["rankings"]["commands"])

            # 8) 一键清空缓存
            clr = _extract_sc(
                await session.call_tool(
                    "app_clear_cache",
                    {"clearHookEvents": True},
                )
            )
            assert clr["ok"] is True
            assert clr["clearedEvents"] >= 1
    finally:
        shutdown_server(server)


@pytest.mark.asyncio
async def test_real_stdio_server_launch_and_clean_exit(tmp_path: Path) -> None:
    """验证与 mcp_config.json 一致的真实 Stdio 子进程启动、JSON-RPC 握手与干净退出。"""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agy_usage.server", "--data-dir", str(tmp_path / "stdio-data")],
        env={
            **os.environ,
            "AGY_USAGE_PLUGIN_ROOT": str(PLUGIN_ROOT),
            "PYTHONUTF8": "1",
        },
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await session.initialize()
            assert init.serverInfo.name == PLUGIN_NAME
            tools = await session.list_tools()
            assert len(tools.tools) == 8
            res = await session.read_resource(APP_RESOURCE_URI)
            assert PLUGIN_DISPLAY_NAME in res.contents[0].text


def test_real_local_transcripts_conservation_readonly(tmp_path: Path) -> None:
    """只读抽检本机真实 transcript.jsonl（若存在），验证 7 桶守恒零偏差与零异常崩溃。"""
    app_data = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity"))
    brain = app_data / "brain"
    if not brain.is_dir():
        pytest.skip("无本机 brain 目录")

    samples: list[tuple[str, Path]] = []
    for entry in sorted(brain.iterdir()):
        tp = entry / ".system_generated" / "logs" / "transcript.jsonl"
        if tp.is_file() and tp.stat().st_size > 0:
            samples.append((entry.name, tp))
        if len(samples) >= 5:
            break
    if not samples:
        pytest.skip("无本机 transcript 样本")

    store = ShardedJsonStore(tmp_path / "ro-cache", debounce_seconds=60.0)
    engine = UsageEngine(
        store=store,
        brain_dir=brain,
        conv_client=ConversationClient(ls_address="", csrf_token=""),
    )
    try:
        for cid, _tp in samples:
            sv = engine.get_session_view(conversationId=cid)
            sdata = sv.get("session")
            assert sdata is not None
            billed = sdata["tokenStats"]["billedTokens"]
            parts = sdata["tokenStats"]["billedParts"]
            assert sum(parts.values()) == billed, f"{cid} 7 桶不守恒: {sum(parts.values())} != {billed}"
            assert all(v >= 0 for v in parts.values())
            assert 0.0 <= sdata["tokenStats"]["cacheHitRate"] <= 1.0
    finally:
        engine.shutdown()
        store.close()
