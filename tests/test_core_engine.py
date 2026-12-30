"""Core Engine 完整独立测试套件（使用内存 FakeStore，零外部依赖）。

覆盖：
- commands.py: Bash / PowerShell 双语法、包装器/cd/变量/here-string/截断与归一化
- ledger.py: 锁定计费公式、7 桶锚定缩放、output 拆分、balance_token_totals 零偏差零负值、FNV-1a revision
- cold_read.py: 跨平台内存读取、ColdReadGate 高水位拒绝/前台抢占/排队上限、BackfillWorkerPool 懒启动/去重/空闲回收/shutdown
- parser.py: 真实轨迹 JSON 字符串 args、GENERIC 顺序配对、CHECKPOINT 入账与防误报兜底压缩、
  run_command 同步失败/异步后台 SYSTEM_MESSAGE 回填、SKILL.md 识别、增量尾读/半行/截断/Total Fold、Hook 精确模型耗时对齐
- conversation_client.py: 只读 GetConversation（扁平/包装兼容）、ListConversations 分页、无配置/异常静默降级
- fleet.py: 3 层嵌套防环 BFS、ConversationService + 本地原生文件 + 轨迹双保险、协作泳道与 focusMemberId、无双计家族合并
- engine.py: 全量高层视图接口与 ui/src/contracts.ts 字段对齐、revision 短路、分页/筛选/排序/分组/隐私排除/后台回填
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from agy_usage.contracts import (
    LEDGER_DAYS_MAX,
    MAX_CMDS_PER_DAY,
    MAX_COMMAND_CHARS,
    MAX_CONTEXT_EVENTS,
    MAX_SKILLS_PER_DAY,
    MAX_TOOLS_PER_DAY,
    TOKEN_BUCKETS,
    PluginSettings,
    calc_billed_tokens,
    calc_cache_hit_rate,
    calc_context_tokens,
)
from agy_usage.core import (
    BackfillWorkerPool,
    ColdReadGate,
    UsageEngine,
    ConversationClient,
    anchor_prompt_parts,
    balance_token_totals,
    build_fleet_snapshot,
    compute_step_ledger,
    decode_tool_args,
    extract_program,
    extract_programs,
    fnv1a_32,
    get_process_memory_bytes,
    normalize_program,
    parse_session_incremental,
    split_output_tokens,
    stable_revision,
    truncate_command,
)


# ---------------------------------------------------------------------------
# 内存 FakeStore（与 storage/base.py 协议严格一致，测试零耦合）
# ---------------------------------------------------------------------------


class FakeStore:
    def __init__(self, settings: PluginSettings | None = None) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._settings = (settings or PluginSettings()).normalized()
        self._hook_events: dict[str, list[dict[str, Any]]] = {}
        self._hook_activity: dict[str, float] = {}
        self.flushed = 0

    def get_session(self, cid: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._sessions.get(cid)
            return json.loads(json.dumps(rec)) if rec is not None else None

    def put_session(self, cid: str, record: dict[str, Any], immediate: bool = False) -> None:
        with self._lock:
            self._sessions[cid] = json.loads(json.dumps(record))

    def delete_session(self, cid: str) -> None:
        with self._lock:
            self._sessions.pop(cid, None)

    def list_all_sessions(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: json.loads(json.dumps(v)) for k, v in self._sessions.items()}

    def flush(self) -> None:
        with self._lock:
            self.flushed += 1

    def load_settings(self) -> PluginSettings:
        with self._lock:
            return self._settings.normalized()

    def save_settings(self, settings: PluginSettings) -> PluginSettings:
        with self._lock:
            self._settings = settings.normalized()
            return self._settings

    def add_hook_events(self, cid: str, events: list[dict[str, Any]], ts: float | None = None) -> None:
        with self._lock:
            self._hook_events.setdefault(cid, []).extend(events)
            self._hook_activity[cid] = ts if ts is not None else time.time()

    def read_hook_events(self, cid: str, byte_offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            ev_list = self._hook_events.get(cid, [])
            if byte_offset >= len(ev_list):
                return ([], len(ev_list))
            return (list(ev_list[byte_offset:]), len(ev_list))

    def latest_hook_activity(self) -> list[tuple[str, float]]:
        with self._lock:
            return sorted(self._hook_activity.items(), key=lambda kv: kv[1], reverse=True)


# ---------------------------------------------------------------------------
# 辅助函数：构造真实 Antigravity transcript.jsonl 行
# ---------------------------------------------------------------------------


def _json_args(d: dict[str, Any]) -> dict[str, str]:
    """模拟 Antigravity 真实落盘形态：tool_calls[].args 100% 为 JSON 编码字符串。"""
    return {k: json.dumps(v, ensure_ascii=False) for k, v in d.items()}


def _write_jsonl(path: Path, rows: list[dict[str, Any]], append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _transcript_path(brain_dir: Path, cid: str) -> Path:
    return brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"


# ===========================================================================
# 1. commands.py 测试（Bash + PowerShell 双语法）
# ===========================================================================


class TestCommands:
    def test_bash_wrappers_cd_env_and_vars(self) -> None:
        assert extract_program("git status") == "git"
        assert extract_program("cd /repo && git diff --stat") == "git"
        assert extract_program('cd -P "my dir"; /usr/local/bin/python3 -m pytest') == "python3"
        assert (
            extract_program(
                "FOO=1 BAR='a b' env X=2 sudo -u root timeout -k 5 30 nohup nice -n 10 /usr/bin/node server.js"
            )
            == "node"
        )
        assert extract_program("export PY=/opt/bin/python3.exe; $PY main.py") == "python3"
        assert extract_program("time command uv run pytest") == "uv"
        assert extract_program("exec -a custom /usr/bin/python3 -V") == "python3"
        assert extract_program("if true; then echo hi; fi") == "shell"
        assert extract_program("# pure comment\n") == "shell"
        assert extract_program("   ") == ""

    def test_bash_heredoc_and_multi_segment(self) -> None:
        cmd = "cd /app && git fetch && uv run pytest | tee result.log"
        progs = extract_programs(cmd)
        assert progs == ["git", "uv", "tee"]

        heredoc_cmd = "cat <<'EOF'\nhello; not_a_cmd\nEOF\ngit status"
        assert extract_programs(heredoc_cmd) == ["cat", "git"]

    def test_powershell_syntax_and_normalization(self) -> None:
        assert extract_program('Set-Location -Path "D:\\repo"; uv run pytest') == "uv"
        assert extract_program("sl C:\\proj; git status") == "git"
        assert extract_program('& "C:\\Program Files\\nodejs\\node.exe" index.js') == "node"
        assert extract_program(". .\\scripts\\setup.ps1") == "setup.ps1"
        assert extract_program('$py = "C:\\Python312\\python.exe"; & $py -m pytest') == "python"
        assert extract_program("<# block comment #> Get-ChildItem -Recurse") == "Get-ChildItem"
        herestring_cmd = "$code = @'\nimport sys\nprint(1)\n'@\nC:\\Tools\\python.EXE -c $code"
        assert extract_program(herestring_cmd) == "python"
        assert extract_program("if ($true) { Write-Output 'ok' }") == "pwsh"

    def test_normalize_and_truncate(self) -> None:
        assert normalize_program("C:\\bin\\NPM.CMD") == "NPM"
        assert normalize_program("/opt/tools/run.bat") == "run"
        assert normalize_program("C:\\Python\\python.EXE") == "python"
        assert len(truncate_command("a" * (MAX_COMMAND_CHARS + 500))) == MAX_COMMAND_CHARS

    def test_strip_guard_prevents_infinite_loop(self) -> None:
        # 超过 32 层嵌套 wrapper 不死循环
        cmd = " ".join(["env"] * 40) + " python"
        prog = extract_program(cmd)
        assert isinstance(prog, str) and len(prog) > 0


# ===========================================================================
# 2. ledger.py 测试（锁定公式与 7 桶守恒零偏差）
# ===========================================================================


class TestLedger:
    def test_locked_formulas_match_probe_evidence(self) -> None:
        # 探针样本 A step 10: input=21965, cache_read=14010, output=561
        ctx = calc_context_tokens(21_965, 14_010, 0)
        billed = calc_billed_tokens(21_965, 14_010, 561, 0)
        hit = calc_cache_hit_rate(21_965, 14_010, 0)
        assert ctx == 35_975
        assert billed == 36_536
        assert abs(hit - (14_010 / 35_975)) < 1e-5
        assert calc_cache_hit_rate(0, 0, 0) == 0.0

    def test_seven_bucket_conservation_zero_drift(self) -> None:
        raw = {
            "base": 12_000,
            "user": 800,
            "skill_inject": 1_500,
            "tool_calls": 4_200,
            "thinking": 2_100,
            "answers": 950,
        }
        # 覆盖各种输入/缓存读/缓存写/输出组合，验证严格守恒零偏差零负值
        cases = [
            (14_009, 0, 0, 1_024, 600, 300, 100),
            (21_965, 14_010, 0, 561, 0, 400, 200),
            (1_200, 48_800, 500, 2_345, 2_500, 0, 0),
            (0, 0, 0, 500, 0, 0, 0),
            (13, 17, 7, 11, 3, 5, 7),
            (100, 200, 50, 0, 0, 0, 0),
        ]
        for idx, (in_t, cr_t, cw_t, out_t, e_th, e_an, e_ca) in enumerate(cases):
            res = compute_step_ledger(
                raw,
                est_base_overhead=0 if idx == 0 else 12_000,
                calibrate_base=(idx == 0),
                input_tokens=in_t,
                cache_read_tokens=cr_t,
                cache_write_tokens=cw_t,
                output_tokens=out_t,
                est_thinking=e_th,
                est_answers=e_an,
                est_calls=e_ca,
            )
            assert res.context_tokens == in_t + cr_t + cw_t
            assert res.billed_tokens == in_t + cr_t + cw_t + out_t
            assert set(res.current_breakdown.keys()) == set(TOKEN_BUCKETS)
            assert set(res.billed_parts.keys()) == set(TOKEN_BUCKETS)
            assert all(v >= 0 for v in res.current_breakdown.values())
            assert all(v >= 0 for v in res.billed_parts.values())
            assert sum(res.current_breakdown.values()) == res.context_tokens
            assert sum(res.billed_parts.values()) == res.billed_tokens

    def test_balance_token_totals_and_split_output(self) -> None:
        # delta > 0 -> unattributed
        b1 = balance_token_totals({"base": 100, "user": 50}, 200)
        assert b1["unattributed"] == 50
        assert sum(b1.values()) == 200

        # delta < 0 -> 逆序扣减且无负值
        b2 = balance_token_totals({"base": 100, "user": 50, "answers": 30, "unattributed": 10}, 160)
        assert b2["unattributed"] == 0
        assert b2["answers"] == 10
        assert all(v >= 0 for v in b2.values())
        assert sum(b2.values()) == 160

        # split_output_tokens 边界情况
        assert split_output_tokens(100, est_thinking=150, est_answers=0, est_calls=0) == (100, 0, 0)
        assert split_output_tokens(100, est_thinking=20, est_answers=0, est_calls=0) == (100, 0, 0)
        assert split_output_tokens(100, est_thinking=0, est_answers=0, est_calls=0) == (0, 0, 100)
        th, an, ca = split_output_tokens(100, est_thinking=30, est_answers=35, est_calls=35)
        assert (th, an, ca) == (30, 35, 35)

        # anchor_prompt_parts 无估算时归 unattributed
        anchored = anchor_prompt_parts({}, 500)
        assert anchored["unattributed"] == 500
        assert sum(anchored.values()) == 500

    def test_fnv1a_32_and_stable_revision(self) -> None:
        h1 = fnv1a_32(["abc", "123"])
        h2 = fnv1a_32(["abc", "123"])
        h3 = fnv1a_32(["abc", "124"])
        assert h1 == h2
        assert h1 != h3
        assert 0 <= h1 <= 0xFFFFFFFF
        rev = stable_revision(["abc", "123"])
        assert rev.startswith("r1-")


# ===========================================================================
# 3. cold_read.py 测试（跨平台内存、高水位拒绝、前台抢占、后台回填池）
# ===========================================================================


class TestColdReadAndBackfill:
    def test_get_process_memory_bytes_positive(self) -> None:
        rss = get_process_memory_bytes()
        assert isinstance(rss, int)
        assert rss > 0

    def test_cold_read_gate_high_water_rejects(self) -> None:
        called = False

        def _read() -> str:
            nonlocal called
            called = True
            return "ok"

        # 精确达到 2/3 水位线即拒绝
        gate = ColdReadGate(mem_reader=lambda: (200, 300), high_water=2.0 / 3.0)
        assert gate.is_memory_clear() is False
        assert gate.admit(_read, priority="foreground") is None
        assert called is False
        assert gate.stats()["rejectedHighWater"] == 1

        # 低于 2/3 水位放行
        gate_ok = ColdReadGate(mem_reader=lambda: (199, 300), high_water=2.0 / 3.0)
        assert gate_ok.admit(_read, priority="foreground") == "ok"
        assert called is True

    def test_cold_read_gate_foreground_preempts_background_and_queue_cap(self) -> None:
        gate = ColdReadGate(mem_reader=lambda: (10, 1000), max_waiting=3)
        started_first = threading.Event()
        release_first = threading.Event()
        order: list[str] = []

        def run_first() -> str:
            started_first.set()
            release_first.wait(timeout=3.0)
            order.append("first")
            return "first"

        t0 = threading.Thread(target=lambda: gate.admit(run_first, priority="background"))
        t0.start()
        assert started_first.wait(timeout=2.0)

        results: dict[str, Any] = {}
        t_bg1 = threading.Thread(
            target=lambda: results.__setitem__("bg1", gate.admit(lambda: order.append("bg1") or "bg1", priority="background"))
        )
        t_bg2 = threading.Thread(
            target=lambda: results.__setitem__("bg2", gate.admit(lambda: order.append("bg2") or "bg2", priority="background"))
        )
        t_fg = threading.Thread(
            target=lambda: results.__setitem__("fg", gate.admit(lambda: order.append("fg") or "fg", priority="foreground"))
        )

        # 按序排队：bg1 -> bg2 -> fg（此时等待队列满 3 个）
        t_bg1.start()
        while gate.waiting_count < 1:
            time.sleep(0.005)
        t_bg2.start()
        while gate.waiting_count < 2:
            time.sleep(0.005)
        t_fg.start()
        while gate.waiting_count < 3:
            time.sleep(0.005)

        # 第 4 个等待者超出 max_waiting=3，立即被拒绝返回 None
        assert gate.admit(lambda: "overflow", priority="foreground") is None
        assert gate.stats()["rejectedQueueFull"] == 1

        release_first.set()
        for t in (t0, t_bg1, t_bg2, t_fg):
            t.join(timeout=3.0)

        # 前台 fg 必须在排队更早的 bg1/bg2 之前执行！
        assert order == ["first", "fg", "bg1", "bg2"]
        assert results["fg"] == "fg"

    def test_backfill_pool_lazy_dedup_idle_reclaim_and_shutdown(self) -> None:
        pool = BackfillWorkerPool(max_queue=4, idle_seconds=0.12, chunk_lines=100)
        assert pool.is_thread_alive() is False

        blocker = threading.Event()
        started = threading.Event()

        def slow_job() -> str:
            started.set()
            blocker.wait(timeout=2.0)
            return "slow"

        f0 = pool.submit(slow_job, key="k0")
        assert f0 is not None
        assert started.wait(timeout=2.0)
        assert pool.is_thread_alive() is True

        f1 = pool.submit(lambda: "v1", key="same")
        f1_dup = pool.submit(lambda: "v1-dup", key="same")
        assert f1 is f1_dup  # 相同 key 复用 Future

        blocker.set()
        assert f0.result(timeout=2.0) == "slow"
        assert f1 is not None and f1.result(timeout=2.0) == "v1"

        # 等待超过 idle_seconds=0.12，后台线程自动回收
        deadline = time.monotonic() + 2.0
        while pool.is_thread_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pool.is_thread_alive() is False

        # 回收后再次提交可懒重生
        f2 = pool.submit(lambda: "respawned", key="k2")
        assert f2 is not None and f2.result(timeout=2.0) == "respawned"

        pool.shutdown(wait=True)
        assert pool.submit(lambda: "after-shutdown") is None


# ===========================================================================
# 4. parser.py 测试（真实轨迹陷阱、增量尾读、CHECKPOINT、后台回填、Hook 对齐）
# ===========================================================================


class TestParser:
    def test_real_transcript_traps_checkpoint_bg_cmd_and_conservation(self, tmp_path: Path) -> None:
        cid = "sess-real-01"
        tp = _transcript_path(tmp_path, cid)

        rows = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "created_at": "2026-12-20T10:00:00Z",
                "content": "请阅读 mcp-app-development 技能并运行测试",
                "media": [{"mime": "image/png"}],
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "created_at": "2026-12-20T10:00:02Z",
                "model": "gemini-4-neon-medium",
                "input_tokens": 14_009,
                "cache_read_tokens": 0,
                "output_tokens": 1_024,
                "thinking": "先加载 SKILL.md 再跑命令检查状态",
                "content": "",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": _json_args(
                            {"Path": "C:/Users/alice/.gemini/antigravity/builtin/skills/mcp-app-development/SKILL.md"}
                        ),
                    },
                    {
                        "name": "run_command",
                        "args": _json_args(
                            {
                                "CommandLine": "cd /repo && pytest -q",
                                "WaitMsBeforeAsync": 5000,
                                "BypassSandbox": True,
                            }
                        ),
                    },
                    {
                        "name": "run_command",
                        "args": _json_args(
                            {
                                "CommandLine": "uv run --offline --no-sync pytest tests/",
                                "WaitMsBeforeAsync": 500,
                            }
                        ),
                    },
                ],
            },
            # 按序配对的 3 个 GENERIC（无 tool_call_id）
            {
                "step_index": 2,
                "type": "GENERIC",
                "source": "MODEL",
                "status": "DONE",
                "created_at": "2026-12-20T10:00:03Z",
                "content": "Created At: 2026-12-20T10:00:02.100Z\nCompleted At: 2026-12-20T10:00:02.150Z\n# MCP App Skill\n"
                + ("skill doc " * 100),
            },
            # 同步失败命令：注意真实轨迹中 status == "DONE" 但 exit_code == 1！
            {
                "step_index": 3,
                "type": "GENERIC",
                "source": "MODEL",
                "status": "DONE",
                "exit_code": 1,
                "created_at": "2026-12-20T10:00:04Z",
                "content": "Created At: 2026-12-20T10:00:02.200Z\nCompleted At: 2026-12-20T10:00:03.500Z\nCommand exited with code 1.\nAssertionError",
            },
            # 异步转后台命令：status == "RUNNING", exit_code == null
            {
                "step_index": 4,
                "type": "GENERIC",
                "source": "MODEL",
                "status": "RUNNING",
                "exit_code": None,
                "created_at": "2026-12-20T10:00:05Z",
                "content": f"Created At: 2026-12-20T10:00:04.000Z\nTool is running as a background task with task id: {cid}/task-4",
            },
            # 切换模型 + 缓存命中（裸 input_tokens 从 14009 骤降到 5000，但 contextTokens 从 14009 升到 45000，绝不能误报压缩！）
            {
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "created_at": "2026-12-20T10:00:10Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 5_000,
                "cache_read_tokens": 40_000,
                "output_tokens": 600,
                "thinking": "分析结果",
                "content": "正在等待后台测试完成。",
            },
            # 原生 CHECKPOINT 压缩步（自身携带 token 且无 model 字段）
            {
                "step_index": 6,
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "status": "DONE",
                "created_at": "2026-12-20T10:00:20Z",
                "input_tokens": 11_332,
                "cache_read_tokens": 45_000,
                "output_tokens": 4_572,
                "content": "# Resuming from a compaction\nSummary of prior steps.",
            },
            # 压缩后的 PLANNER_RESPONSE（context 骤降但紧随 CHECKPOINT，不应重复发射 context_drop）
            {
                "step_index": 7,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "created_at": "2026-12-20T10:00:25Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 18_000,
                "cache_read_tokens": 0,
                "output_tokens": 400,
                "content": "压缩恢复后继续执行。",
            },
        ]
        _write_jsonl(tp, rows)

        # 第一轮解析（此时后台任务仍在运行）
        rec1 = parse_session_incremental(cid, tp)
        h1 = rec1["head"]

        # 校验真实字段解析
        assert h1["totalSteps"] == 3  # CHECKPOINT 不计入 totalSteps！
        assert h1["humanInputs"] == 1
        assert h1["totalTurns"] == 1
        assert h1["toolCalls"] == 3
        assert h1["currentModel"] == "gemini-4-neon-xhigh"
        assert h1["contextWindow"] == 512_000
        assert h1["compactionLineTokens"] is None
        assert h1["currentContextTokens"] == 18_000  # CHECKPOINT 未覆写，取 step 7 的 18000
        assert h1["latencySource"] == "none"

        # 校验总计费包含 CHECKPOINT 的 token（14009+1024 + 5000+40000+600 + 11332+45000+4572 + 18000+400）
        expected_in = 14_009 + 5_000 + 11_332 + 18_000
        expected_cr = 0 + 40_000 + 45_000 + 0
        expected_out = 1_024 + 600 + 4_572 + 400
        expected_billed = expected_in + expected_cr + expected_out
        assert h1["totalInputTokens"] == expected_in
        assert h1["totalCacheReadTokens"] == expected_cr
        assert h1["totalOutputTokens"] == expected_out
        assert h1["totalBilledTokens"] == expected_billed

        # 7 桶严格守恒零偏差零负值！
        assert sum(h1["billedParts"].values()) == expected_billed
        assert all(v >= 0 for v in h1["billedParts"].values())
        assert h1["billedParts"]["unattributed"] >= (11_332 + 45_000 + 4_572)
        assert sum(h1["currentBreakdown"].values()) == h1["currentContextTokens"]

        # 校验事件：skill_load、model_switch、且仅有 1 次 checkpoint 压缩（无误报也无重复）
        kinds = [(e["kind"], e["name"]) for e in rec1["events"]]
        assert ("skill_load", "mcp-app-development") in kinds
        assert ("model_switch", "gemini-4-neon-xhigh") in kinds
        compactions = [e for e in rec1["events"] if e["kind"] == "suspected_compaction"]
        assert len(compactions) == 1
        assert compactions[0]["name"] == "checkpoint"

        # 校验 2 条 run_command 状态：第 1 条同步失败，第 2 条异步运行中
        assert len(rec1["commands"]) == 2
        c0, c1 = rec1["commands"]
        assert c0["program"] == "pytest"
        assert c0["bypassSandbox"] is True
        assert c0["status"] == "failed"
        assert c0["exitCode"] == 1
        assert c0["isError"] is True
        assert c0["durationMs"] == 1300

        assert c1["program"] == "uv"
        assert c1["status"] == "running"
        assert c1["exitCode"] is None

        # 第二轮增量追加：后台任务结束的 SYSTEM_MESSAGE + 畸形行 + EOF 半行撕裂
        offset_after_1 = h1["parsedByteOffset"]
        with tp.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("{corrupted json line}\n")
            fh.write(
                json.dumps(
                    {
                        "step_index": 8,
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "status": "DONE",
                        "created_at": "2026-12-20T10:00:30Z",
                        "content": (
                            f'[Message] sender={cid}/task-4 content=Task id "{cid}/task-4" '
                            "finished with result:\nDuration: 4.5s\nCommand exited with code 0.\nAll passed."
                        ),
                    }
                )
                + "\n"
            )
            # 写入未完成的半行（无换行且非合法 JSON）
            fh.write('{"step_index": 9, "type": "PLANNER_RESP')

        rec2 = parse_session_incremental(cid, tp, existing_record=rec1)
        assert rec2["head"]["parsedByteOffset"] > offset_after_1
        # 后台命令被跨增量精确回填！
        c1_done = rec2["commands"][1]
        assert c1_done["status"] == "completed"
        assert c1_done["exitCode"] == 0
        assert c1_done["durationMs"] == 4500
        assert c1_done["isError"] is False

        # 补完 EOF 半行后再次增量读取
        with tp.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(
                'ONSE", "model": "gemini-4-neon-xhigh", "created_at": "2026-12-20T10:00:35Z", '
                '"input_tokens": 2000, "cache_read_tokens": 18000, "output_tokens": 100}\n'
            )
        rec3 = parse_session_incremental(cid, tp, existing_record=rec2)
        assert rec3["head"]["totalSteps"] == 4
        assert rec3["head"]["currentContextTokens"] == 20_000
        assert sum(rec3["head"]["billedParts"].values()) == rec3["head"]["totalBilledTokens"]

        # 文件被截断替换时从 0 重解析
        _write_jsonl(
            tp,
            [
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "model": "claude-sonnet-4",
                    "created_at": "2026-12-20T11:00:00Z",
                    "input_tokens": 1000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                }
            ],
        )
        rec4 = parse_session_incremental(cid, tp, existing_record=rec3)
        assert rec4["head"]["totalSteps"] == 1
        assert rec4["head"]["currentModel"] == "claude-sonnet-4"
        assert rec4["head"]["totalBilledTokens"] == 1200

    def test_trailing_manual_compact_checkpoint_immediately_updates_current_context(self, tmp_path: Path) -> None:
        cid = "sess-compact-tail"
        tp = _transcript_path(tmp_path, cid)
        _write_jsonl(
            tp,
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T06:00:00Z",
                    "content": "开始分析模块重构方案",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "created_at": "2026-12-22T06:00:05Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 16_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 500,
                    "content": "首轮分析完成。",
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "created_at": "2026-12-22T06:40:20Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 408_933,
                    "cache_read_tokens": 0,
                    "output_tokens": 2237,
                    "content": "你可以先发 /compact。",
                },
                {
                    "step_index": 3,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T06:41:45Z",
                    "content": "/compact",
                },
                {
                    "step_index": 4,
                    "type": "CHECKPOINT",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "created_at": "2026-12-22T06:41:45Z",
                    "input_tokens": 3_361,
                    "cache_read_tokens": 408_720,
                    "output_tokens": 6_037,
                    "content": "# Resuming from a compaction\nSummary of outbound work.",
                },
            ],
        )

        rec = parse_session_incremental(cid, tp)
        h = rec["head"]
        # 手动 /compact 后尚未发送下一条消息，currentContextTokens 应立刻从 408.9K 回落至 基座 + 压缩摘要（~22K）
        expected_post = h["estBaseOverheadTokens"] + 6_037
        assert h["currentContextTokens"] == expected_post
        assert h["currentContextTokens"] < 30_000
        assert sum(h["currentBreakdown"].values()) == h["currentContextTokens"]
        assert h["currentBreakdown"]["base"] == h["estBaseOverheadTokens"]
        assert h["currentBreakdown"]["skill_inject"] == 6_037
        assert h["currentBreakdown"]["tool_calls"] == 0
        assert sum(h["billedParts"].values()) == h["totalBilledTokens"]

        comp = [e for e in rec["events"] if e["kind"] == "suspected_compaction"]
        assert len(comp) == 1
        assert comp[0]["name"] == "checkpoint"
        assert comp[0]["deltaTokens"] == expected_post - 408_933
        assert comp[0]["deltaTokens"] < -350_000

    def test_fallback_compaction_uses_context_tokens_and_hook_exact_latency(self, tmp_path: Path) -> None:
        cid = "sess-hook-01"
        tp = _transcript_path(tmp_path, cid)
        _write_jsonl(
            tp,
            [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-21T08:00:00Z",
                    "input_tokens": 20_000,
                    "cache_read_tokens": 80_000,  # context = 100,000
                    "output_tokens": 500,
                    "tool_calls": [
                        {"name": "run_command", "args": _json_args({"CommandLine": "git status"})}
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "exit_code": 0,
                    "created_at": "2026-12-21T08:00:01Z",
                    "content": "Command exited with code 0.",
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-21T08:00:05Z",
                    "input_tokens": 35_000,
                    "cache_read_tokens": 0,  # context 从 100,000 骤降到 35,000（降幅 65% > 30%）
                    "output_tokens": 300,
                    "content": "完成。",
                },
            ],
        )

        hooks = [
            {
                "tsMs": 1_766_304_000_000,
                "event": "SessionStart",
                "conversationId": cid,
                "workspacePaths": ["D:/Projects/my-awesome-app"],
            },
            {
                "tsMs": 1_766_304_000_100,
                "event": "PreInvocation",
                "conversationId": cid,
                "invocationNum": 0,
            },
            # 首个 PreToolUse 距 PreInvocation = 420ms -> 记为本次模型耗时（不包含后续工具执行时间）
            {
                "tsMs": 1_766_304_000_520,
                "event": "PreToolUse",
                "conversationId": cid,
                "invocationNum": 0,
                "stepIdx": 2,
                "toolCall": {"id": "toolu_cmd_1", "name": "run_command", "args": {"CommandLine": "git status"}},
            },
            {
                "tsMs": 1_766_304_001_320,
                "event": "PostToolUse",
                "conversationId": cid,
                "invocationNum": 0,
                "stepIdx": 2,
                "toolCall": {"id": "toolu_cmd_1", "name": "run_command", "args": {"CommandLine": "git status"}},
                "error": "",
            },
            # 同 invocationNum=0 的 PostInvocation 不应重复计入模型耗时！
            {
                "tsMs": 1_766_304_001_350,
                "event": "PostInvocation",
                "conversationId": cid,
                "invocationNum": 0,
            },
            # 第二步无工具调用：PostInvocation - PreInvocation = 680ms
            {
                "tsMs": 1_766_304_002_000,
                "event": "PreInvocation",
                "conversationId": cid,
                "invocationNum": 1,
            },
            {
                "tsMs": 1_766_304_002_680,
                "event": "PostInvocation",
                "conversationId": cid,
                "invocationNum": 1,
            },
            {
                "tsMs": 1_766_304_002_700,
                "event": "Stop",
                "conversationId": cid,
                "stepIdx": 3,
                "terminationReason": "NO_TOOL_CALL",
            },
        ]

        rec = parse_session_incremental(cid, tp, hook_events=hooks, new_hook_offset=len(hooks))
        h = rec["head"]
        assert h["workspacePath"] == "D:/Projects/my-awesome-app"
        assert h["projectName"] == "my-awesome-app"
        assert h["latencySource"] == "hook_exact"
        assert h["modelLatencyCount"] == 2
        assert h["modelLatencyTotalMs"] == 420 + 680
        assert h["lastTerminationReason"] == "NO_TOOL_CALL"
        assert rec["commands"][0]["toolCallId"] == "toolu_cmd_1"
        assert rec["commands"][0]["durationMs"] == 800

        comp = [e for e in rec["events"] if e["kind"] == "suspected_compaction"]
        assert len(comp) == 1
        assert comp[0]["name"] == "context_drop"
        assert comp[0]["deltaTokens"] == -65_000
        assert any(e["kind"] == "stop_event" and e["name"] == "NO_TOOL_CALL" for e in rec["events"])

    def test_decode_tool_args_and_bounded_caps(self, tmp_path: Path) -> None:
        decoded = decode_tool_args(
            {
                "CommandLine": '"echo hi"',
                "WaitMsBeforeAsync": "5000",
                "BypassSandbox": "true",
                "RawPlain": "plain_unquoted",
            }
        )
        assert decoded == {
            "CommandLine": "echo hi",
            "WaitMsBeforeAsync": 5000,
            "BypassSandbox": True,
            "RawPlain": "plain_unquoted",
        }

        # 有界上限测试：410 天 -> 裁至 400 天；420 事件 -> 裁至 400 条；120 技能 -> 100；80 工具 -> 64
        cid = "sess-caps"
        tp = _transcript_path(tmp_path, cid)
        many_rows: list[dict[str, Any]] = []
        # 先塞单日超限技能/工具/命令
        tool_calls = []
        for i in range(110):
            tool_calls.append(
                {"name": "read_file", "args": _json_args({"Path": f"/skills/skill-{i:03d}/SKILL.md"})}
            )
        for i in range(70):
            tool_calls.append({"name": f"tool_{i:03d}", "args": _json_args({})})
            tool_calls.append({"name": "run_command", "args": _json_args({"CommandLine": f"cmd{i:03d} --help"})})
        many_rows.append(
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-xhigh",
                "created_at": "2026-12-20T10:00:00Z",
                "input_tokens": 1000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
                "tool_calls": tool_calls,
            }
        )
        # 再跨 410 天（每年 ~365 天）
        base_dt = date(2025, 1, 1)
        for d in range(410):
            day_iso = f"{date.fromordinal(base_dt.toordinal() + d).isoformat()}T12:00:00Z"
            many_rows.append(
                {
                    "step_index": d + 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": day_iso,
                    "input_tokens": 100,
                    "cache_read_tokens": 0,
                    "output_tokens": 10,
                    "tool_calls": [{"name": "update_steps", "args": _json_args({"summary": f"s{d}"})}],
                }
            )
        _write_jsonl(tp, many_rows)
        rec = parse_session_incremental(cid, tp)
        assert len(rec["days"]) == LEDGER_DAYS_MAX
        assert len(rec["events"]) == MAX_CONTEXT_EVENTS
        heavy_day = rec["days"]["2026-12-20"]
        assert len(heavy_day["skills"]) == MAX_SKILLS_PER_DAY
        assert len(heavy_day["tools"]) == MAX_TOOLS_PER_DAY
        assert len(heavy_day["cmds"]) == MAX_CMDS_PER_DAY


# ===========================================================================
# 5. conversation_client.py 测试（只读端点与扁平响应兼容）
# ===========================================================================


class TestConversationClient:
    def test_unconfigured_degrades_silently(self) -> None:
        client = ConversationClient(ls_address=None, csrf_token=None)
        assert client.is_configured is False
        assert client.get_conversation("abc") is None
        assert client.list_conversations() == []

    def test_get_flat_and_wrapped_and_list_pagination(self) -> None:
        calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

        def fake_transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            calls.append((url, payload, headers))
            if url.endswith("/GetConversation"):
                if payload["conversationId"] == "flat-id":
                    return {
                        "id": "flat-id",
                        "metadata": {"projectId": "proj-1", "rootConversationId": "flat-id"},
                        "annotations": {"title": "扁平标题"},
                        "state": {"runState": "RUN_STATE_RUNNING", "updateTime": "2026-12-22T01:00:00Z"},
                    }
                return {
                    "conversation": {
                        "id": "wrap-id",
                        "metadata": {"parentConversationId": "flat-id", "rootConversationId": "flat-id"},
                        "annotations": {},
                        "state": {"summary": "包装摘要", "runState": "RUN_STATE_IDLE"},
                    }
                }
            if url.endswith("/ListConversations"):
                if payload.get("pageToken") == "p2":
                    return {
                        "conversations": [
                            {"id": "c2", "metadata": {}, "annotations": {"title": "Two"}, "state": {"runState": "RUN_STATE_IDLE"}}
                        ]
                    }
                return {
                    "conversations": [
                        {"id": "c1", "metadata": {}, "annotations": {"title": "One"}, "state": {"runState": "RUN_STATE_RUNNING"}}
                    ],
                    "nextPageToken": "p2",
                }
            raise RuntimeError("unexpected url")

        client = ConversationClient("localhost:59849", "tok-123", transport=fake_transport)
        m1 = client.get_conversation("flat-id")
        assert m1 is not None
        assert m1.title == "扁平标题"
        assert m1.run_state == "RUN_STATE_RUNNING"
        assert calls[0][2]["x-antigravity-csrf-token"] == "tok-123"

        m2 = client.get_conversation("wrap-id")
        assert m2 is not None
        assert m2.title == "包装摘要"
        assert m2.parent_conversation_id == "flat-id"

        listed = client.list_conversations(parent_conversation_id="flat-id")
        assert [m.id for m in listed] == ["c1", "c2"]

        # 异常静默降级
        broken = ConversationClient("localhost:59849", "tok-123", transport=lambda *a: (_ for _ in ()).throw(OSError("down")))
        assert broken.get_conversation("flat-id") is None
        assert broken.list_conversations() == []

    def test_windows_localhost_prefers_ipv4_with_fallback_and_sticky_cache(self) -> None:
        # 1) 优先同端口 127.0.0.1（规避 Windows localhost -> ::1 2s 超时），并记住成功地址
        seen_urls: list[str] = []

        def ok_ipv4(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            seen_urls.append(url)
            return {"id": payload["conversationId"], "annotations": {"title": "fast"}, "state": {}}

        client = ConversationClient(
            "localhost:59849",
            "tok-win",
            transport=ok_ipv4,
            prefer_ipv4_localhost=True,
        )
        m = client.get_conversation("c-fast")
        assert m is not None and m.title == "fast"
        assert seen_urls == ["http://127.0.0.1:59849/product.v1.ConversationService/GetConversation"]

        # 2) 若 127.0.0.1 连接失败，回退原 localhost 同端口，并记住可用地址（后续直接走 localhost）
        fallback_urls: list[str] = []

        def only_localhost(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            fallback_urls.append(url)
            if "127.0.0.1" in url:
                raise OSError("ipv4 refused")
            return {"id": payload["conversationId"], "annotations": {"title": "ipv6-ok"}, "state": {}}

        client_fb = ConversationClient(
            "http://localhost:59849",
            "tok-win",
            transport=only_localhost,
            prefer_ipv4_localhost=True,
        )
        m_fb1 = client_fb.get_conversation("c-1")
        assert m_fb1 is not None and m_fb1.title == "ipv6-ok"
        assert fallback_urls == [
            "http://127.0.0.1:59849/product.v1.ConversationService/GetConversation",
            "http://localhost:59849/product.v1.ConversationService/GetConversation",
        ]
        # 第二次调用应直接走已记住的 localhost，不再重复尝试 127.0.0.1
        m_fb2 = client_fb.get_conversation("c-2")
        assert m_fb2 is not None and m_fb2.title == "ipv6-ok"
        assert fallback_urls[-1] == "http://localhost:59849/product.v1.ConversationService/GetConversation"
        assert len(fallback_urls) == 3

        # 3) 非 localhost 主机不改写
        other_urls: list[str] = []
        client_other = ConversationClient(
            "127.0.0.1:59849",
            "tok-win",
            transport=lambda u, p, h, t: other_urls.append(u) or {"id": "x"},
            prefer_ipv4_localhost=True,
        )
        client_other.get_conversation("x")
        assert other_urls == ["http://127.0.0.1:59849/product.v1.ConversationService/GetConversation"]


# ===========================================================================
# 6. fleet.py 测试（多层嵌套、防环、本地原生文件 + RPC 双保险、泳道聚焦、零双计）
# ===========================================================================


class TestFleet:
    def test_multilevel_fleet_hybrid_swimlane_focus_and_no_double_count(self, tmp_path: Path) -> None:
        brain = tmp_path / "brain"
        root_id = "11111111-1111-1111-1111-111111111111"
        w1_id = "22222222-2222-2222-2222-222222222222"
        w2_id = "33333333-3333-3333-3333-333333333333"
        grand_id = "44444444-4444-4444-4444-444444444444"

        # 写入各成员 transcript.jsonl
        _write_jsonl(
            _transcript_path(brain, root_id),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T02:00:00Z",
                    "content": "启动编队并行开发",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T02:00:05Z",
                    "input_tokens": 10_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 500,
                    "tool_calls": [
                        {
                            "name": "swarm",
                            "args": _json_args({"action": "add", "name": "core-engine", "brief": "实现核心引擎"}),
                        }
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T02:00:06Z",
                    "content": json.dumps({"status": "added", "name": "core-engine", "conversation_id": w1_id}),
                },
            ],
        )
        _write_jsonl(
            _transcript_path(brain, w1_id),
            [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T02:01:00Z",
                    "input_tokens": 6_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 400,
                    "tool_calls": [
                        {
                            "name": "invoke_subagent",
                            "args": _json_args({"Role": "parser-helper", "TypeName": "helper", "Prompt": "检查解析边界"}),
                        }
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T02:01:02Z",
                    "content": f'Created the following subagent:\n{{"conversationId": "{grand_id}"}}',
                },
            ],
        )
        _write_jsonl(
            _transcript_path(brain, w2_id),
            [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-medium",
                    "created_at": "2026-12-22T02:01:30Z",
                    "input_tokens": 4_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                }
            ],
        )
        _write_jsonl(
            _transcript_path(brain, grand_id),
            [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-hydrogen-tiered-high",
                    "created_at": "2026-12-22T02:02:00Z",
                    "input_tokens": 3_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                }
            ],
        )

        # 写入本地原生 swarm/{swarm.json, members.json, board.jsonl} 与 subagents/*.json
        swarm_dir = brain / root_id / ".system_generated" / "swarm"
        swarm_dir.mkdir(parents=True, exist_ok=True)
        (swarm_dir / "swarm.json").write_text(json.dumps({"version": 1, "swarm_id": root_id}), encoding="utf-8")
        (swarm_dir / "members.json").write_text(
            json.dumps(
                {
                    "title": "agy-usage 并行编队",
                    "members": {
                        "core-engine": {
                            "conversation_id": w1_id,
                            "role": "Worker 2",
                            "model": "gemini-4-neon-xhigh",
                            "workspace_mode": "inherit",
                            "phase": "working",
                            "killed": False,
                        },
                        "ui-app": {
                            "conversation_id": w2_id,
                            "role": "Worker 4",
                            "model": "gemini-4-neon-medium",
                            "workspace_mode": "share",
                            "phase": "waiting",
                            "killed": False,
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _write_jsonl(
            swarm_dir / "board.jsonl",
            [
                {
                    "seq": 1,
                    "agent": "coordinator",
                    "text": "@core-engine 请实现核心引擎",
                    "time": "2026-12-22 02:00:06",
                    "kind": "brief",
                },
                {
                    "seq": 2,
                    "agent": "core-engine",
                    "text": "@coordinator [done] 核心引擎完成",
                    "time": "2026-12-22 02:05:00",
                    "kind": "message",
                },
                {
                    "seq": 3,
                    "agent": "ui-app",
                    "text": "@coordinator [done] UI 完成",
                    "time": "2026-12-22 02:06:00",
                    "kind": "message",
                },
            ],
        )

        sub_dir = brain / w1_id / ".system_generated" / "subagents"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / f"{grand_id}.json").write_text(
            json.dumps(
                {
                    "conversationId": grand_id,
                    "subagentDescriptor": {"typeName": "helper", "role": "parser-helper"},
                    "state": "SUBAGENT_STATE_ALIVE",
                    "spawnStepIndex": 1,
                }
            ),
            encoding="utf-8",
        )

        # 同时写入 messages/*.json（含一条应被忽略的 task 通知与一条有效子 Agent 回复）
        msg_dir = brain / w1_id / ".system_generated" / "messages"
        msg_dir.mkdir(parents=True, exist_ok=True)
        (msg_dir / "m1.json").write_text(
            json.dumps(
                {
                    "id": "m1",
                    "sender": grand_id,
                    "recipient": w1_id,
                    "timestamp": "2026-12-22T02:03:00Z",
                    "content": "边界检查全部通过",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (msg_dir / "m2_task.json").write_text(
            json.dumps(
                {
                    "id": "m2",
                    "sender": f"{w1_id}/task-9",
                    "recipient": w1_id,
                    "timestamp": "2026-12-22T02:03:10Z",
                    "content": "task finished",
                }
            ),
            encoding="utf-8",
        )

        # 构造 mock ConversationService（仅提供部分状态，测试 hybrid 融合）
        def fake_rpc(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            if url.endswith("/GetConversation"):
                cid = payload["conversationId"]
                if cid == grand_id:
                    return {
                        "id": grand_id,
                        "metadata": {"parentConversationId": w1_id, "rootConversationId": root_id},
                        "state": {"runState": "RUN_STATE_RUNNING"},
                    }
                return {"id": cid, "metadata": {"rootConversationId": root_id}, "state": {"runState": "RUN_STATE_IDLE"}}
            if url.endswith("/ListConversations"):
                p = payload.get("parentConversationId")
                if p == root_id:
                    return {
                        "conversations": [
                            {"id": w1_id, "metadata": {"parentConversationId": root_id}, "state": {"runState": "RUN_STATE_RUNNING"}},
                            {"id": w2_id, "metadata": {"parentConversationId": root_id}, "state": {"runState": "RUN_STATE_IDLE"}},
                        ]
                    }
                return {"conversations": []}
            return {}

        rpc_client = ConversationClient("localhost:59849", "csrf-xyz", transport=fake_rpc)
        parsed_cache = {
            cid: parse_session_incremental(cid, _transcript_path(brain, cid))
            for cid in (root_id, w1_id, w2_id, grand_id)
        }

        # 从最深层孙会话 grand_id 反查整个 4 成员家族！
        snap = build_fleet_snapshot(
            grand_id,
            get_record=lambda c: parsed_cache.get(c),
            brain_dir=brain,
            conv_client=rpc_client,
        )
        assert snap.rootConversationId == root_id
        assert snap.swarmTitle == "agy-usage 并行编队"
        assert snap.source == "hybrid"
        assert len(snap.members) == 4
        ids = {m.conversationId for m in snap.members}
        assert ids == {root_id, w1_id, w2_id, grand_id}

        # 边表覆盖 root->w1, root->w2, w1->grand
        edge_pairs = {(e.fromId, e.toId) for e in snap.edges}
        assert edge_pairs == {(root_id, w1_id), (root_id, w2_id), (w1_id, grand_id)}

        # 家族 Token 汇总严格零双计：(10000+500) + (6000+400) + (4000+200) + (3000+100) = 24200
        ft = snap.familyTotals
        assert ft["totalBilledTokens"] == 10_500 + 6_400 + 4_200 + 3_100
        assert sum(ft["billedParts"].values()) == ft["totalBilledTokens"]
        assert ft["totalSteps"] == 4
        assert ft["totalTurns"] >= 1
        assert abs(sum(s["sharePercent"] for s in ft["memberShares"]) - 100.0) < 0.05

        # task 通知未混入泳道消息；有效跨 Agent 消息存在
        assert all("/task-" not in m.fromId for m in snap.messages)
        assert any("边界检查全部通过" in m.previewText for m in snap.messages)

        # focusMemberId 聚焦仅保留与 w2_id 有关的消息（不含 grand_id -> w1_id）
        focused = build_fleet_snapshot(
            root_id,
            get_record=lambda c: parsed_cache.get(c),
            brain_dir=brain,
            conv_client=rpc_client,
            focus_member_id=w2_id,
        )
        assert all(m.fromId == w2_id or m.toId in (w2_id, "all") for m in focused.messages)
        assert any("UI 完成" in m.previewText for m in focused.messages)
        assert not any("边界检查全部通过" in m.previewText for m in focused.messages)

    def test_fleet_cycle_proof(self) -> None:
        # 人工构造循环父子关系 A <-> B，确保防环不死循环
        recs = {
            "A": {"head": {"conversationId": "A", "parentConversationId": "B", "totalBilledTokens": 100}, "childIds": ["B"]},
            "B": {"head": {"conversationId": "B", "parentConversationId": "A", "totalBilledTokens": 200}, "childIds": ["A"]},
        }
        snap = build_fleet_snapshot("A", get_record=lambda c: recs.get(c))
        assert {m.conversationId for m in snap.members} == {"A", "B"}
        assert snap.familyTotals["totalBilledTokens"] == 300


# ===========================================================================
# 7. engine.py 全链路集成测试（单会话视图、分页、Fleet、总览、隐私排除、revision 短路）
# ===========================================================================


class TestUsageEngine:
    def _build_fixture_env(self, tmp_path: Path) -> tuple[UsageEngine, FakeStore, Path]:
        brain = tmp_path / "brain"
        store = FakeStore()

        # 会话 A（主会话，含子会话 A_sub，工作区 D:/work/alpha，今天活跃）
        _write_jsonl(
            _transcript_path(brain, "sess-a"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T03:00:00Z",
                    "content": "重构核心解析器",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T03:00:10Z",
                    "input_tokens": 12_000,
                    "cache_read_tokens": 8_000,
                    "output_tokens": 1_000,
                    "tool_calls": [
                        {"name": "read_file", "args": _json_args({"Path": "/skills/alpha-skill/SKILL.md"})},
                        {"name": "run_command", "args": _json_args({"CommandLine": "git status"})},
                        {"name": "run_command", "args": _json_args({"CommandLine": "pytest -q"})},
                        {"name": "run_command", "args": _json_args({"CommandLine": "git diff"})},
                        {"name": "invoke_subagent", "args": _json_args({"Role": "tester", "Prompt": "跑回归"})},
                    ],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-22T03:00:11Z", "content": "skill body"},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T03:00:12Z", "content": "ok"},
                {"step_index": 4, "type": "GENERIC", "status": "DONE", "exit_code": 1, "created_at": "2026-12-22T03:00:13Z", "content": "fail"},
                {"step_index": 5, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T03:00:14Z", "content": "diff"},
                {
                    "step_index": 6,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T03:00:15Z",
                    "content": 'Created the following subagent:\n{"conversationId": "sess-a-sub"}',
                },
            ],
        )
        store.add_hook_events(
            "sess-a",
            [
                {"tsMs": 1_766_372_400_000, "event": "SessionStart", "workspacePaths": ["D:/work/alpha"]},
                {"tsMs": 1_766_372_405_000, "event": "PreInvocation", "invocationNum": 0},
                {"tsMs": 1_766_372_405_500, "event": "PostInvocation", "invocationNum": 0},
            ],
            ts=3000.0,
        )

        # 子会话 A_sub（无双计合并进 A 家族）
        _write_jsonl(
            _transcript_path(brain, "sess-a-sub"),
            [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-medium",
                    "created_at": "2026-12-22T03:01:00Z",
                    "input_tokens": 5_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 500,
                    "tool_calls": [{"name": "run_command", "args": _json_args({"CommandLine": "uv run pytest"})}],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T03:01:05Z", "content": "ok"},
            ],
        )

        # 会话 B（工作区 D:/work/beta，3 天前，更高上下文窗口占用）
        _write_jsonl(
            _transcript_path(brain, "sess-b"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-19T06:00:00Z",
                    "content": "分析 Beta 架构",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-19T06:00:10Z",
                    "input_tokens": 50_000,
                    "cache_read_tokens": 50_000,
                    "output_tokens": 2_000,
                    "tool_calls": [
                        {"name": "read_file", "args": _json_args({"Path": "/skills/beta-skill/SKILL.md"})},
                        {"name": "search_web", "args": _json_args({"query": "antigravity"})},
                    ],
                },
            ],
        )
        store.add_hook_events(
            "sess-b",
            [{"tsMs": 1_766_124_000_000, "event": "SessionStart", "workspacePaths": ["D:/work/beta"]}],
            ts=2000.0,
        )

        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=ConversationClient(None, None),
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: date(2026, 12, 22),
        )
        return engine, store, brain

    def test_session_view_commands_page_fleet_and_revision_short_circuit(self, tmp_path: Path) -> None:
        engine, _store, _brain = self._build_fixture_env(tmp_path)
        try:
            # 活跃会话应优先命中最近 Hook 活动的 sess-a
            assert engine.get_active_conversation_id() == "sess-a"

            # 1) get_session_view + eventKinds 筛选 + revision 短路
            sv = engine.get_session_view("sess-a")
            assert sv["unchanged"] is False
            assert sv["conversationId"] == "sess-a"
            assert sv["session"] is not None
            sdata = sv["session"]
            assert sdata["tokenStats"]["billedTokens"] == 21_000
            assert sdata["tokenStats"]["todayBilledTokens"] == 21_000
            assert sum(sdata["tokenStats"]["billedParts"].values()) == 21_000
            assert sdata["currentContext"]["usedTokens"] == 20_000
            assert sdata["modelLatency"] == {"totalMs": 500, "avgMs": 500.0, "count": 1, "source": "hook_exact"}
            assert sdata["hasFleet"] is True
            assert sdata["fleetMemberCount"] == 2
            assert sdata["commandSummary"]["totalCount"] == 3
            assert sdata["commandSummary"]["failedCount"] == 1

            # 严禁出现任何已裁剪字段
            dumped = json.dumps(sv)
            for forbidden in ("costUsd", "activeTime", "heatmap", "toolLatency"):
                assert forbidden not in dumped

            # revision 短路
            sv_same = engine.get_session_view("sess-a", revision=sv["revision"])
            assert sv_same == {"revision": sv["revision"], "unchanged": True, "conversationId": "sess-a"}

            # eventKinds 筛选（兼测 camelCase 别名）
            sv_filtered = engine.get_session_view(conversationId="sess-a", eventKinds=["skill_load"])
            assert sv_filtered["session"]["contextEvents"]["total"] == 1
            assert sv_filtered["session"]["contextEvents"]["items"][0]["kind"] == "skill_load"
            assert sv_filtered["session"]["contextEvents"]["kindCounts"]["subagent_spawn"] == 1

            # 2) get_commands_page 向后分页 + status/program 筛选 + revision 短路
            p1 = engine.get_commands_page("sess-a", limit=2)
            assert p1["unchanged"] is False
            assert p1["total"] == 3
            assert [c["seq"] for c in p1["items"]] == [3, 2]
            assert p1["nextCursor"] == 2

            p2 = engine.get_commands_page("sess-a", cursor=p1["nextCursor"], limit=2)
            assert [c["seq"] for c in p2["items"]] == [1]
            assert p2["nextCursor"] is None

            p_failed = engine.get_commands_page("sess-a", status="failed")
            assert p_failed["total"] == 1
            assert p_failed["items"][0]["program"] == "pytest"

            p_git = engine.get_commands_page("sess-a", program="git")
            assert p_git["total"] == 2

            p_same = engine.get_commands_page("sess-a", limit=2, revision=p1["revision"])
            assert p_same["unchanged"] is True

            # 3) get_fleet（summary / batch / revision 短路）
            fl = engine.get_fleet("sess-a", mode="summary")
            assert fl["unchanged"] is False
            assert fl["rootConversationId"] == "sess-a"
            assert len(fl["fleet"]["members"]) == 2
            assert fl["fleet"]["familyTotals"]["totalBilledTokens"] == 21_000 + 5_500
            assert fl["fleet"]["familyTotals"]["todayBilledTokens"] == 21_000 + 5_500

            # 3 天前的历史会话 sess-b 今日消耗应严格为 0
            sv_b = engine.get_session_view("sess-b")
            assert sv_b["session"]["tokenStats"]["billedTokens"] == 102_000
            assert sv_b["session"]["tokenStats"]["todayBilledTokens"] == 0

            fl_batch = engine.get_fleet("sess-a", mode="batch", memberIds=["sess-a-sub"])
            assert [m["conversationId"] for m in fl_batch["fleet"]["members"]] == ["sess-a-sub"]
            assert fl_batch["fleet"]["familyTotals"]["totalBilledTokens"] == 26_500

            fl_same = engine.get_fleet("sess-a", mode="summary", revision=fl["revision"])
            assert fl_same == {"revision": fl["revision"], "unchanged": True, "rootConversationId": "sess-a"}
        finally:
            engine.shutdown()

    def test_overview_ranges_rankings_filters_sorting_and_revision(self, tmp_path: Path) -> None:
        engine, store, _brain = self._build_fixture_env(tmp_path)
        try:
            store.save_settings(
                PluginSettings(
                    defaultOverviewRange="7d",
                    defaultOverviewSort="recent",
                )
            )

            # 1) 7d full 总览：合并 sess-a + sess-a-sub 为 1 家族，加上 sess-b 共 2 家族 3 会话
            ov = engine.get_overview(part="full", range_preset="7d", sort_by="recent", group_by_project=True)
            assert ov["unchanged"] is False
            assert ov["range"] == {"preset": "7d", "startDate": "2026-12-16", "endDate": "2026-12-22"}
            assert ov["kpi"]["totalFamilies"] == 2
            assert ov["kpi"]["totalSessions"] == 3
            # 总计费 = (sess-a 21000 + sess-a-sub 5500) + sess-b 102000 = 128500
            assert ov["kpi"]["totalBilledTokens"] == 128_500
            assert sum(ov["tokenParts"].values()) == 128_500
            assert [(p["projectName"], p["billedTokens"]) for p in ov["projectBreakdown"]] == [
                ("beta", 102_000),
                ("alpha", 26_500),
            ]
            assert sum(p["billedTokens"] for p in ov["projectBreakdown"]) == 128_500
            # 今日消耗始终反映 today（2026-12-22）精确消耗，不受 7d/custom 区间影响
            assert ov["kpi"]["todayBilledTokens"] == 26_500
            assert len(ov["daily7d"]) == 7
            assert ov["daily7d"][-1]["dayKey"] == "2026-12-22"
            assert ov["daily7d"][-1]["tokens"] == 26_500
            assert ov["daily7d"][3]["dayKey"] == "2026-12-19"
            assert ov["daily7d"][3]["tokens"] == 102_000

            # 排行检查
            skill_names = {r["name"] for r in ov["rankings"]["skills"]}
            assert skill_names == {"alpha-skill", "beta-skill"}
            cmd_map = {r["name"]: r["count"] for r in ov["rankings"]["commands"]}
            assert cmd_map["git"] == 2
            assert cmd_map["uv"] == 1  # 来自子会话 sess-a-sub 合并！

            # 2) revision 短路
            ov_same = engine.get_overview(part="full", range_preset="7d", sort_by="recent", group_by_project=True, revision=ov["revision"])
            assert ov_same == {"revision": ov["revision"], "unchanged": True}

            # 3) 按 today 筛选仅含 sess-a 家族（不含 3 天前的 sess-b）
            ov_today = engine.get_overview(part="summary", rangePreset="today")
            assert "kpi" in ov_today and "tokenParts" in ov_today
            assert "sessionsPage" not in ov_today
            assert ov_today["kpi"]["totalFamilies"] == 1
            assert ov_today["kpi"]["totalBilledTokens"] == 26_500

            # 4) custom 日期范围（仅选 2026-12-19）
            ov_custom = engine.get_overview(part="full", rangePreset="custom", startDate="2026-12-19", endDate="2026-12-19")
            assert ov_custom["kpi"]["totalFamilies"] == 1
            assert ov_custom["sessionsPage"]["items"][0]["conversationId"] == "sess-b"

            # 5) 点击排行项筛选（filterSkill / filterTool / filterCommand）
            ov_f_skill = engine.get_overview(part="page", rangePreset="7d", filterSkill="alpha-skill")
            assert [c["conversationId"] for c in ov_f_skill["sessionsPage"]["items"]] == ["sess-a"]

            ov_f_tool = engine.get_overview(part="page", rangePreset="7d", filterTool="search_web")
            assert [c["conversationId"] for c in ov_f_tool["sessionsPage"]["items"]] == ["sess-b"]

            ov_f_cmd = engine.get_overview(part="page", rangePreset="7d", filterCommand="uv")
            assert [c["conversationId"] for c in ov_f_cmd["sessionsPage"]["items"]] == ["sess-a"]

            # 6) 排序模式：tokens 与 context（sess-b 的 tokens=102000、context=100000 均大于 sess-a）
            ov_tokens = engine.get_overview(part="page", rangePreset="7d", sortBy="tokens", groupByProject=False)
            assert [c["conversationId"] for c in ov_tokens["sessionsPage"]["items"]] == ["sess-b", "sess-a"]

            ov_ctx = engine.get_overview(part="page", rangePreset="7d", sortBy="context", groupByProject=False)
            assert [c["conversationId"] for c in ov_ctx["sessionsPage"]["items"]] == ["sess-b", "sess-a"]

            # 7) days 与 tally 局部 part 返回契约校验
            ov_days = engine.get_overview(part="days", rangePreset="7d")
            assert "daily7d" in ov_days and "tokenHeatmap" in ov_days and "kpi" not in ov_days
            ov_tally = engine.get_overview(part="tally", rangePreset="7d")
            assert "rankings" in ov_tally and "kpi" not in ov_tally and "tokenHeatmap" not in ov_tally

            # 8) 后台回填触发
            _write_jsonl(
                _transcript_path(_brain, "sess-cold-bg"),
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "created_at": "2026-12-22T01:00:00Z",
                        "input_tokens": 500,
                        "cache_read_tokens": 0,
                        "output_tokens": 50,
                    }
                ],
            )
            queued = engine.trigger_background_backfill(["sess-cold-bg"])
            assert queued == 1
            deadline = time.monotonic() + 3.0
            while store.get_session("sess-cold-bg") is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert store.get_session("sess-cold-bg") is not None

            # 9) 轨迹截断重解析后仍自动重放 Hook 计时（不丢失 latencySource="hook_exact"）
            _write_jsonl(
                _transcript_path(_brain, "sess-a"),
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "created_at": "2026-12-22T04:00:00Z",
                        "input_tokens": 1000,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                    }
                ],
            )
            sv_re = engine.get_session_view("sess-a")
            assert sv_re["session"]["tokenStats"]["billedTokens"] == 1100
            assert sv_re["session"]["modelLatency"] == {
                "totalMs": 500,
                "avgMs": 500.0,
                "count": 1,
                "source": "hook_exact",
            }
        finally:
            engine.shutdown()
            assert store.flushed >= 1

    def test_commands_page_zero_or_negative_cursor_fallback_and_batch_rpc_avoidance(self, tmp_path: Path) -> None:
        brain = tmp_path / "brain"
        store = FakeStore()

        # 创建 6 个冷会话（模拟未在 ListConversations 首页命中的旧会话），其中 sess-0 含 3 条命令
        for i in range(6):
            cid = f"cold-sess-{i}"
            rows: list[dict[str, Any]] = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": f"2026-12-22T01:0{i}:00Z",
                    "content": f"任务 {i}",
                }
            ]
            if i == 0:
                rows.extend(
                    [
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-neon-xhigh",
                            "created_at": "2026-12-22T01:00:05Z",
                            "input_tokens": 1000,
                            "cache_read_tokens": 0,
                            "output_tokens": 100,
                            "tool_calls": [
                                {"name": "run_command", "args": _json_args({"CommandLine": "git status"})},
                                {"name": "run_command", "args": _json_args({"CommandLine": "git diff"})},
                                {"name": "run_command", "args": _json_args({"CommandLine": "pytest -q"})},
                            ],
                        },
                        {"step_index": 2, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T01:00:06Z", "content": "ok"},
                        {"step_index": 3, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T01:00:07Z", "content": "ok"},
                        {"step_index": 4, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T01:00:08Z", "content": "ok"},
                    ]
                )
            else:
                rows.append(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "created_at": f"2026-12-22T01:0{i}:05Z",
                        "input_tokens": 500,
                        "cache_read_tokens": 0,
                        "output_tokens": 50,
                    }
                )
            _write_jsonl(_transcript_path(brain, cid), rows)

        rpc_calls: list[str] = []

        def spy_transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            if url.endswith("/ListConversations"):
                rpc_calls.append("list")
                # 仅返回其中 1 条，故意让另外 5 条未命中列表缓存
                return {
                    "conversations": [
                        {
                            "id": "cold-sess-5",
                            "annotations": {"title": "RPC 标题 5"},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        }
                    ]
                }
            if url.endswith("/GetConversation"):
                rpc_calls.append(f"get:{payload['conversationId']}")
                return {
                    "id": payload["conversationId"],
                    "annotations": {"title": f"单查标题 {payload['conversationId']}"},
                    "state": {"runState": "RUN_STATE_IDLE"},
                }
            return {}

        rpc_client = ConversationClient("localhost:59849", "tok-spy", transport=spy_transport, prefer_ipv4_localhost=True)
        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=rpc_client,
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: date(2026, 12, 22),
        )
        try:
            # 1) list_session_options 批量冷刷 6 个会话：仅 1 次 ListConversations，0 次逐会话 GetConversation！
            opts = engine.list_session_options(limit=50)
            assert len(opts) == 6
            assert rpc_calls == ["list"]
            opt_map = {o["conversationId"]: o for o in opts}
            assert opt_map["cold-sess-5"]["title"] == "RPC 标题 5"

            # 2) get_overview 批量刷新同样零逐会话 GetConversation
            store_ov = FakeStore()
            rpc_calls.clear()
            engine_ov = UsageEngine(
                store=store_ov,
                brain_dir=brain,
                conv_client=rpc_client,
                cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
                backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
                today_fn=lambda: date(2026, 12, 22),
            )
            try:
                ov = engine_ov.get_overview(part="summary", range_preset="7d")
                assert ov["kpi"]["totalFamilies"] == 6
                assert rpc_calls == ["list"]
            finally:
                engine_ov.shutdown()

            # 3) get_commands_page 对 cursor=0 / cursor=-1 按首页容错，与 cursor=None 完全一致
            p_none = engine.get_commands_page("cold-sess-0", cursor=None, limit=2)
            p_zero = engine.get_commands_page("cold-sess-0", cursor=0, limit=2)
            p_neg = engine.get_commands_page("cold-sess-0", cursor=-10, limit=2)
            assert [c["seq"] for c in p_none["items"]] == [3, 2]
            assert p_none["nextCursor"] == 2
            assert p_zero == p_none
            assert p_neg == p_none

            # 正常正向键集游标 cursor=2 翻到下一页 seq=1
            p_next = engine.get_commands_page("cold-sess-0", cursor=p_zero["nextCursor"], limit=2)
            assert [c["seq"] for c in p_next["items"]] == [1]
            assert p_next["nextCursor"] is None
        finally:
            engine.shutdown()

    def test_title_strips_user_request_xml_wrapper_and_active_resolves_root(self, tmp_path: Path) -> None:
        from agy_usage.core.parser import _extract_title_from_user_input

        assert (
            _extract_title_from_user_input("<USER_REQUEST>\n实现用量统计插件\n</USER_REQUEST>")
            == "实现用量统计插件"
        )
        assert _extract_title_from_user_input("<USER_REQUEST>单行请求</USER_REQUEST>") == "单行请求"

        engine, store, _brain = self._build_fixture_env(tmp_path)
        try:
            # 模拟子智能体 sess-a-sub 有最新 Hook 写入，但活跃会话应自动回溯到根会话 sess-a
            engine.get_session_view("sess-a")
            engine.get_session_view("sess-a-sub")
            store.add_hook_events(
                "sess-a-sub",
                [{"tsMs": 1_766_999_999_000, "event": "PreInvocation", "invocationNum": 0}],
                ts=99999.0,
            )
            assert engine.get_active_conversation_id() == "sess-a"
        finally:
            engine.shutdown()

    def test_workspace_recovery_schema_upgrade_and_ghost_pruning(self, tmp_path: Path) -> None:
        from agy_usage.core.parser import file_uri_to_path, infer_workspace_from_dirs

        # 1) file:/// URI 规范化
        assert file_uri_to_path("file:///d%3A/work/demo-rag") == "D:/work/demo-rag"
        assert file_uri_to_path("file:///Users/me/work/app/") == "/Users/me/work/app"
        assert file_uri_to_path(r"d:\work\plugins\context_plugins\\") == "D:/work/plugins/context_plugins"

        # 2) 工具路径簇推断（忽略 .gemini/AppData，取最长公共目录，不退化到盘符根）
        inferred = infer_workspace_from_dirs(
            [
                "C:/Users/alice/.gemini/antigravity/builtin/skills/plugin",
                "D:/work/plugins/context_plugins/submod/src/host",
                "D:/work/plugins/context_plugins/submod/docs",
                "D:/work/plugins/context_plugins",
            ]
        )
        assert inferred == "D:/work/plugins/context_plugins"
        assert infer_workspace_from_dirs(["C:/Users/alice/.gemini/antigravity/brain/abc"]) is None

        brain = tmp_path / "brain"
        store = FakeStore()

        # 会话 1：无 Hook，但 .system_generated/subagents/*.json 含 workspaceUris -> Tier 2 恢复 demo-rag
        c_sub = "11111111-aaaa-4111-8111-111111111111"
        _write_jsonl(
            _transcript_path(brain, c_sub),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T01:00:00Z",
                    "content": "<USER_REQUEST>\n检查文档检索逻辑\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T01:00:05Z",
                    "input_tokens": 5000,
                    "cache_read_tokens": 10000,
                    "output_tokens": 300,
                },
            ],
        )
        sub_meta = brain / c_sub / ".system_generated" / "subagents" / "child-1.json"
        sub_meta.parent.mkdir(parents=True, exist_ok=True)
        sub_meta.write_text(
            json.dumps({"conversationId": "child-1", "workspaceUris": ["file:///d%3A/work/demo-rag"]}),
            encoding="utf-8",
        )

        # 会话 2：无 Hook 无 subagents，工具读取了 D:/work/plugins/context_plugins/submod/...
        # 且与会话 3 共享 projectId -> Tier 3/4 收敛到外层 context_plugins
        c_design = "22222222-bbbb-4222-8222-222222222222"
        _write_jsonl(
            _transcript_path(brain, c_design),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T02:00:00Z",
                    "content": "<USER_REQUEST>\n阅读源码并设计插件\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T02:00:05Z",
                    "input_tokens": 4000,
                    "cache_read_tokens": 8000,
                    "output_tokens": 200,
                    "tool_calls": [
                        {
                            "name": "read_file",
                            "args": {"Path": json.dumps(r"D:\work\plugins\context_plugins\submod\README.md")},
                        }
                    ],
                },
            ],
        )

        # 会话 3：有 Hook workspacePaths = D:/work/plugins/context_plugins
        c_main = "33333333-cccc-4333-8333-333333333333"
        _write_jsonl(
            _transcript_path(brain, c_main),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T03:00:00Z",
                    "content": "<USER_REQUEST>\n实现用量统计插件\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T03:00:05Z",
                    "input_tokens": 3000,
                    "cache_read_tokens": 6000,
                    "output_tokens": 150,
                },
            ],
        )
        store.add_hook_events(
            c_main,
            [
                {
                    "tsMs": 1_766_370_000_000,
                    "event": "SessionStart",
                    "workspacePaths": [r"D:\work\plugins\context_plugins"],
                }
            ],
        )

        # 预先塞入一条 schemaVersion=1 且标题为旧 "<USER_REQUEST>" 的缓存记录，验证自动升级重解析
        old_st = _transcript_path(brain, c_sub).stat()
        store.put_session(
            c_sub,
            {
                "head": {
                    "conversationId": c_sub,
                    "schemaVersion": 1,
                    "title": "<USER_REQUEST>",
                    "projectName": "未分组工作区",
                    "transcriptPath": str(_transcript_path(brain, c_sub)),
                    "fileSizeBytes": int(old_st.st_size),
                    "fileMtimeMs": int(old_st.st_mtime * 1000),
                    "parsedByteOffset": int(old_st.st_size),
                },
                "days": {},
                "events": [],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )

        # 预先塞入一条已从 brain 删除但存在消耗记录的缓存，验证用量保留且不在会话列表显示
        c_ghost = "99999999-ffff-4999-8999-999999999999"
        store.put_session(
            c_ghost,
            {
                "head": {
                    "conversationId": c_ghost,
                    "schemaVersion": 2,
                    "title": "已删除历史会话",
                    "projectName": "未分组工作区",
                    "transcriptPath": str(_transcript_path(brain, c_ghost)),
                    "totalBilledTokens": 999,
                },
                "days": {"2026-12-22": {"dayKey": "2026-12-22", "tokens": 999}},
                "events": [{"seq": 1, "kind": "stop_event"}],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )
        # 另塞入一条已从 brain 删除且 0 消耗的空幽灵，验证自动彻底清理
        c_empty_ghost = "88888888-ffff-4888-8888-888888888888"
        store.put_session(
            c_empty_ghost,
            {
                "head": {
                    "conversationId": c_empty_ghost,
                    "schemaVersion": 2,
                    "title": "零消耗幽灵会话",
                    "projectName": "未分组工作区",
                    "transcriptPath": str(_transcript_path(brain, c_empty_ghost)),
                    "totalBilledTokens": 0,
                },
                "days": {},
                "events": [],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )

        def fake_rpc(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            if url.endswith("/ListConversations"):
                return {
                    "conversations": [
                        {
                            "id": c_design,
                            "metadata": {"projectId": "pid-ctx"},
                            "annotations": {"title": "插件方案设计"},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                        {
                            "id": c_main,
                            "metadata": {"projectId": "pid-ctx"},
                            "annotations": {"title": "上下文插件"},
                            "state": {"runState": "RUN_STATE_RUNNING"},
                        },
                    ]
                }
            return {}

        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=ConversationClient("localhost:59849", "tok", transport=fake_rpc, prefer_ipv4_localhost=True),
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: date(2026, 12, 22),
        )
        try:
            ov = engine.get_overview(part="full", range_preset="7d")
            cards = {c["conversationId"]: c for c in ov["sessionsPage"]["items"]}
            assert c_ghost not in cards
            assert c_empty_ghost not in cards
            assert store.get_session(c_empty_ghost) is None
            ghost_saved = store.get_session(c_ghost)
            assert ghost_saved is not None
            assert ghost_saved["head"]["isDeleted"] is True
            assert ghost_saved["events"] == []
            # 有消耗的已删除会话保留在总计费与今日统计中
            assert ov["todayDetail"]["deletedBilledTokens"] == 999
            assert ov["kpi"]["totalBilledTokens"] == 15300 + 12200 + 9150 + 999

            # schemaVersion=1 的旧记录自动重解析：标题去除了 <USER_REQUEST>，工作区通过 subagents 恢复为 demo-rag
            assert cards[c_sub]["title"] == "检查文档检索逻辑"
            assert cards[c_sub]["projectName"] == "demo-rag"

            # c_design 与 c_main 均归入 context_plugins，且采用 RPC 标题
            assert cards[c_main]["projectName"] == "context_plugins"
            assert cards[c_main]["title"] == "上下文插件"
            assert cards[c_design]["projectName"] == "context_plugins"
            assert cards[c_design]["title"] == "插件方案设计"
        finally:
            engine.shutdown()

    def test_shared_conversation_titles_sync_from_sidecar_to_offline_mcp(self, tmp_path: Path) -> None:
        from agy_usage.storage import ShardedJsonStore

        brain = tmp_path / "brain"
        data_dir = tmp_path / "plugin-data"
        c1 = "aaaa1111-0000-4000-8000-000000000001"
        c2 = "bbbb2222-0000-4000-8000-000000000002"

        for cid, first_msg in (
            (c1, "你是一位资深工程师，请帮我设计一个插件方案..."),
            (c2, "# 项目交接说明（接手示例检索服务项目）"),
        ):
            _write_jsonl(
                _transcript_path(brain, cid),
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "created_at": "2026-12-22T02:00:00Z",
                        "content": first_msg,
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "created_at": "2026-12-22T02:00:05Z",
                        "input_tokens": 2000,
                        "cache_read_tokens": 4000,
                        "output_tokens": 200,
                    },
                ],
            )

        title_state = {
            c1: "Antigravity Context 插件方案设计",
            c2: "检索服务排查记录",
        }
        seen_headers: list[dict[str, str]] = []

        def fake_rpc(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            seen_headers.append(dict(headers))
            if url.endswith("/ListConversations"):
                assert payload.get("includeArchived") is True
                return {
                    "conversations": [
                        {
                            "id": c1,
                            "metadata": {"projectId": "pid-ctx"},
                            "annotations": {"title": title_state[c1]},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                        {
                            "id": c2,
                            "metadata": {"projectId": "pid-rag"},
                            "annotations": {"title": title_state[c2], "archived": True},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                    ]
                }
            return {}

        sidecar_store = ShardedJsonStore(data_dir, debounce_seconds=0.0)
        mcp_store = ShardedJsonStore(data_dir, debounce_seconds=0.0)
        sidecar_engine = UsageEngine(
            store=sidecar_store,
            brain_dir=brain,
            conv_client=ConversationClient("localhost:59849", "tok", transport=fake_rpc, prefer_ipv4_localhost=True),
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: date(2026, 12, 22),
        )
        mcp_engine = UsageEngine(
            store=mcp_store,
            brain_dir=brain,
            conv_client=ConversationClient(None, None),  # 模拟 Stdio MCP Server 无 LS 环境变量
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: date(2026, 12, 22),
        )
        try:
            # 1) Sidecar 同步全量会话命名（包含从未单独打开的历史与已归档会话）
            synced = sidecar_engine.sync_conversation_metadata(force=True)
            assert synced == 2
            assert seen_headers and seen_headers[0].get("Connect-Protocol-Version") == "1"

            # 2) 无 RPC 凭据的 MCP Server 调用 get_overview 立即拿到真实会话命名
            ov1 = mcp_engine.get_overview(part="full", range_preset="7d")
            cards1 = {c["conversationId"]: c for c in ov1["sessionsPage"]["items"]}
            assert cards1[c1]["title"] == "Antigravity Context 插件方案设计"
            assert cards1[c2]["title"] == "检索服务排查记录"

            # 3) 用户在 Antigravity 中重命名会话，Sidecar 再次同步后，MCP Server 无需手动清缓存即可零延迟跟随更新
            title_state[c2] = "检索服务巡检"
            sidecar_engine.sync_conversation_metadata(force=True)
            ov2 = mcp_engine.get_overview(part="full", range_preset="7d", revision=ov1["revision"])
            assert ov2["unchanged"] is False
            cards2 = {c["conversationId"]: c for c in ov2["sessionsPage"]["items"]}
            assert cards2[c2]["title"] == "检索服务巡检"
        finally:
            sidecar_engine.shutdown()
            mcp_engine.shutdown()
            sidecar_store.close()
            mcp_store.close()

    def test_overview_token_heatmap_window_dedup_sparse_and_midnight_revision(self, tmp_path: Path) -> None:
        # 1) 验证不同星期下的周一对齐近一年窗口边界（跨度严格落在 365~371 天）
        for test_today, expected_start, expected_span in (
            (date(2026, 12, 22), "2025-12-22", 366),  # 周二 -> 前推 364 天为周二，对齐周一
            (date(2026, 12, 28), "2025-12-29", 365),  # 周一 -> 恰好 365 天
            (date(2026, 12, 27), "2025-12-22", 371),  # 周日 -> 前推 364 天为周日，回退 6 天到周一（371 天）
        ):
            empty_engine = UsageEngine(
                store=FakeStore(),
                brain_dir=tmp_path / f"empty-{test_today.isoformat()}",
                conv_client=ConversationClient(None, None),
                cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
                backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
                today_fn=lambda d=test_today: d,
            )
            try:
                ov_empty = empty_engine.get_overview(part="full", range_preset="7d")
                hm_empty = ov_empty["tokenHeatmap"]
                assert hm_empty == {
                    "startDate": expected_start,
                    "endDate": test_today.isoformat(),
                    "maxDailyTokens": 0,
                    "totalTokens": 0,
                    "activeDays": 0,
                    "days": [],
                }
                start_dt = date.fromisoformat(hm_empty["startDate"])
                end_dt = date.fromisoformat(hm_empty["endDate"])
                assert start_dt.weekday() == 0
                span_days = (end_dt - start_dt).days + 1
                assert 365 <= span_days <= 371
                assert span_days == expected_span
            finally:
                empty_engine.shutdown()

        # 2) 构建多子智能体家族 + 过早日期 + 边界日期 + 零消耗日，校验无双计、稀疏升序、范围无关与跨日刷新
        brain = tmp_path / "brain-hm"
        store = FakeStore()
        current_day = [date(2026, 12, 22)]  # startDate = 2025-12-22（周一）

        # 主会话：含 2025-12-21（早于窗口 1 天，应排除）、2025-12-22（窗口首日边界，应纳入）、2026-12-22（今日）
        _write_jsonl(
            _transcript_path(brain, "hm-root"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2025-12-21T12:00:00Z",
                    "content": "超过一年前的历史请求",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2025-12-21T12:01:00Z",
                    "input_tokens": 99_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 1_000,
                },
                {
                    "step_index": 2,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2025-12-22T12:00:00Z",
                    "content": "窗口起点边界日请求",
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2025-12-22T12:01:00Z",
                    "input_tokens": 10_000,
                    "cache_read_tokens": 2_000,
                    "output_tokens": 500,
                },
                {
                    "step_index": 4,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T03:00:00Z",
                    "content": "今天触发子智能体",
                },
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T03:01:00Z",
                    "input_tokens": 12_000,
                    "cache_read_tokens": 8_000,
                    "output_tokens": 1_000,
                    "tool_calls": [
                        {"name": "invoke_subagent", "args": _json_args({"Role": "worker-1", "Prompt": "子任务 1"})},
                    ],
                },
                {
                    "step_index": 6,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T03:01:05Z",
                    "content": 'Created the following subagent:\n{"conversationId": "hm-sub-1"}',
                },
            ],
        )

        # 子会话 1（派生孙会话 hm-sub-2），今天消耗 5500 Token
        _write_jsonl(
            _transcript_path(brain, "hm-sub-1"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T03:02:00Z",
                    "content": "执行子任务 1",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-medium",
                    "created_at": "2026-12-22T03:02:10Z",
                    "input_tokens": 4_000,
                    "cache_read_tokens": 1_000,
                    "output_tokens": 500,
                    "tool_calls": [
                        {"name": "invoke_subagent", "args": _json_args({"Role": "worker-2", "Prompt": "孙任务"})},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T03:02:15Z",
                    "content": 'Created the following subagent:\n{"conversationId": "hm-sub-2"}',
                },
            ],
        )

        # 孙会话 2：今天消耗 3300 Token（验证 3 层家族合并无双计）
        _write_jsonl(
            _transcript_path(brain, "hm-sub-2"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T03:03:00Z",
                    "content": "执行孙任务",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-medium",
                    "created_at": "2026-12-22T03:03:10Z",
                    "input_tokens": 2_000,
                    "cache_read_tokens": 1_000,
                    "output_tokens": 300,
                },
            ],
        )

        # 预置一条缓存会话：含年中活跃日（含 cacheWriteTokens）、零消耗日（必须被稀疏过滤）、以及超前未来日（必须排除）
        store.put_session(
            "hm-cached-mid",
            {
                "head": {
                    "conversationId": "hm-cached-mid",
                    "schemaVersion": 4,
                    "title": "年中会话",
                    "projectName": "mid-proj",
                    "updatedAt": "2026-08-10T10:00:00Z",
                    "createdAt": "2026-06-15T10:00:00Z",
                    "detailRev": "r1-mid",
                    "transcriptPath": "",
                },
                "days": {
                    "2026-06-15": {
                        "dayKey": "2026-06-15",
                        "tokens": 0,
                        "inputTokens": 0,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "outputTokens": 0,
                        "turns": 1,
                    },
                    "2026-08-10": {
                        "dayKey": "2026-08-10",
                        "tokens": 45_000,
                        "inputTokens": 10_000,
                        "cacheReadTokens": 28_000,
                        "cacheWriteTokens": 5_000,
                        "outputTokens": 2_000,
                        "turns": 3,
                    },
                    "2026-12-23": {
                        "dayKey": "2026-12-23",
                        "tokens": 7_000,
                        "inputTokens": 3_000,
                        "cacheReadTokens": 3_000,
                        "cacheWriteTokens": 0,
                        "outputTokens": 1_000,
                        "turns": 2,
                    },
                },
                "events": [],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )

        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=ConversationClient(None, None),
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: current_day[0],
        )
        try:
            ov_full = engine.get_overview(part="full", range_preset="7d")
            hm = ov_full["tokenHeatmap"]
            assert hm["startDate"] == "2025-12-22"
            assert hm["endDate"] == "2026-12-22"
            assert hm["activeDays"] == 3
            assert [d["dayKey"] for d in hm["days"]] == ["2025-12-22", "2026-08-10", "2026-12-22"]

            # 验证过早日期（2025-12-21）、零消耗日（2026-06-15）、未来日（2026-12-23）均未纳入
            day_keys = {d["dayKey"] for d in hm["days"]}
            assert "2025-12-21" not in day_keys
            assert "2026-06-15" not in day_keys
            assert "2026-12-23" not in day_keys

            # 验证各日明细及 3 层家族合并无双计：
            # 2026-12-22 = hm-root(12000+8000+1000=21000, turns=1) + hm-sub-1(4000+1000+500=5500, turns=1) + hm-sub-2(2000+1000+300=3300, turns=1)
            assert hm["days"][0] == {
                "dayKey": "2025-12-22",
                "tokens": 12_500,
                "inputTokens": 10_000,
                "cacheReadTokens": 2_000,
                "cacheWriteTokens": 0,
                "outputTokens": 500,
                "turns": 1,
            }
            assert hm["days"][1] == {
                "dayKey": "2026-08-10",
                "tokens": 45_000,
                "inputTokens": 10_000,
                "cacheReadTokens": 28_000,
                "cacheWriteTokens": 5_000,
                "outputTokens": 2_000,
                "turns": 3,
            }
            assert hm["days"][2] == {
                "dayKey": "2026-12-22",
                "tokens": 29_800,
                "inputTokens": 18_000,
                "cacheReadTokens": 10_000,
                "cacheWriteTokens": 0,
                "outputTokens": 1_800,
                "turns": 3,
            }
            assert hm["maxDailyTokens"] == 45_000
            assert hm["totalTokens"] == 12_500 + 45_000 + 29_800

            # 严禁出现费用/活跃时长字段
            hm_json = json.dumps(hm)
            for forbidden in ("costUsd", "activeTime", "durationMs", "price"):
                assert forbidden not in hm_json

            # 切换 range_preset="today" / "1y" 或自定义历史区间时，tokenHeatmap 始终覆盖完整近一年
            ov_today = engine.get_overview(part="full", range_preset="today")
            assert ov_today["tokenHeatmap"] == hm
            ov_1y = engine.get_overview(part="full", range_preset="1y")
            assert ov_1y["range"] == {
                "preset": "1y",
                "startDate": "2025-12-23",
                "endDate": "2026-12-22",
            }
            assert ov_1y["tokenHeatmap"] == hm
            # 精确 365 天口径（2025-12-23 ~ 2026-12-22），不含 366 天前的 2025-12-22
            assert ov_1y["kpi"]["totalBilledTokens"] == 45_000 + 29_800
            ov_custom = engine.get_overview(
                part="full",
                range_preset="custom",
                start_date="2026-08-10",
                end_date="2026-08-10",
            )
            assert ov_custom["tokenHeatmap"] == hm

            # part="days" 与 part="full" 均含 tokenHeatmap；summary/page/tally 不含
            ov_days = engine.get_overview(part="days", range_preset="today")
            assert ov_days["tokenHeatmap"] == hm
            assert "tokenHeatmap" not in engine.get_overview(part="summary", range_preset="7d")
            assert "tokenHeatmap" not in engine.get_overview(part="page", range_preset="7d")
            assert "tokenHeatmap" not in engine.get_overview(part="tally", range_preset="7d")

            # 跨天零点刷新：即便 custom 历史区间固定，today 变为次日后 revision 必须变化且新日期纳入热力图
            current_day[0] = date(2026, 12, 23)
            ov_next_day = engine.get_overview(
                part="full",
                range_preset="custom",
                start_date="2026-08-10",
                end_date="2026-08-10",
                revision=ov_custom["revision"],
            )
            assert ov_next_day["unchanged"] is False
            assert ov_next_day["revision"] != ov_custom["revision"]
            hm_next = ov_next_day["tokenHeatmap"]
            assert hm_next["endDate"] == "2026-12-23"
            assert hm_next["activeDays"] == 4
            assert hm_next["days"][-1]["dayKey"] == "2026-12-23"
            assert hm_next["days"][-1]["tokens"] == 7_000
        finally:
            engine.shutdown()

    def test_overview_today_detail_aggregation_sorting_conservation_and_isolation(self, tmp_path: Path) -> None:
        brain = tmp_path / "brain-today"
        store = FakeStore()
        current_day = [date(2026, 12, 22)]

        # 家族 1（proj-alpha，时间较早但今日总消耗最大：40,000 + 11,000 + 9,000 = 60,000，含 3 层子智能体防双计）
        _write_jsonl(
            _transcript_path(brain, "td-alpha-big"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-18T08:00:00Z",
                    "content": "Alpha 大任务",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-18T08:01:00Z",
                    "input_tokens": 80_000,
                    "cache_read_tokens": 20_000,
                    "output_tokens": 5_000,
                },
                {
                    "step_index": 2,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T06:00:00Z",
                    "content": "今天继续执行 Alpha 编排",
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T06:01:00Z",
                    "input_tokens": 15_000,
                    "cache_read_tokens": 20_000,
                    "output_tokens": 5_000,
                    "tool_calls": [
                        {"name": "read_file", "args": _json_args({"Path": "D:/work/proj-alpha/README.md"})},
                        {"name": "invoke_subagent", "args": _json_args({"Role": "worker-1", "Prompt": "子任务 1"})},
                    ],
                },
                {"step_index": 4, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-22T06:01:02Z", "content": "readme"},
                {
                    "step_index": 5,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T06:01:05Z",
                    "content": 'Created the following subagent:\n{"conversationId": "td-alpha-big-sub"}',
                },
            ],
        )
        store.add_hook_events(
            "td-alpha-big",
            [{"tsMs": 1_766_383_200_000, "event": "SessionStart", "workspacePaths": ["D:/work/proj-alpha"]}],
        )

        # 子会话 1（派生孙会话 td-alpha-big-sub2），今日消耗 11,000
        _write_jsonl(
            _transcript_path(brain, "td-alpha-big-sub"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T06:02:00Z",
                    "content": "执行子任务 1",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-medium",
                    "created_at": "2026-12-22T06:02:10Z",
                    "input_tokens": 6_000,
                    "cache_read_tokens": 4_000,
                    "output_tokens": 1_000,
                    "tool_calls": [
                        {"name": "invoke_subagent", "args": _json_args({"Role": "worker-2", "Prompt": "孙任务"})},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-22T06:02:15Z",
                    "content": 'Created the following subagent:\n{"conversationId": "td-alpha-big-sub2"}',
                },
            ],
        )

        # 孙会话 2，今日消耗 9,000（验证 3 层家族合并无双计，且 updatedAt 晚于父会话）
        _write_jsonl(
            _transcript_path(brain, "td-alpha-big-sub2"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T06:03:00Z",
                    "content": "执行孙任务",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-medium",
                    "created_at": "2026-12-22T06:03:10Z",
                    "input_tokens": 3_000,
                    "cache_read_tokens": 5_000,
                    "output_tokens": 1_000,
                },
            ],
        )

        # 家族 2（同属 proj-alpha，今日更新时间最晚 10:00Z，但今日消耗仅 10,000，必须排在最后！）
        _write_jsonl(
            _transcript_path(brain, "td-alpha-small"),
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-12-22T10:00:00Z",
                    "content": "Alpha 最新小会话",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-xhigh",
                    "created_at": "2026-12-22T10:00:10Z",
                    "input_tokens": 2_000,
                    "cache_read_tokens": 7_000,
                    "output_tokens": 1_000,
                    "tool_calls": [
                        {"name": "run_command", "args": _json_args({"CommandLine": "git status"})},
                    ],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "2026-12-22T10:00:12Z", "content": "ok"},
            ],
        )
        store.add_hook_events(
            "td-alpha-small",
            [{"tsMs": 1_766_397_600_000, "event": "SessionStart", "workspacePaths": ["D:/work/proj-alpha"]}],
        )

        # 家族 3（proj-beta，预置缓存记录，故意给出不守恒/缺失的 tokenParts 与 cacheWriteTokens，验证 balance_token_totals 兜底守恒）
        store.put_session(
            "td-beta-mid",
            {
                "head": {
                    "conversationId": "td-beta-mid",
                    "schemaVersion": 4,
                    "title": "Beta 中等消耗任务",
                    "projectName": "proj-beta",
                    "currentModel": "claude-sonnet-4",
                    "updatedAt": "2026-12-22T08:00:00Z",
                    "createdAt": "2026-12-22T07:30:00Z",
                    "runState": "RUN_STATE_RUNNING",
                    "detailRev": "r1-beta-mid",
                    "transcriptPath": "",
                },
                "days": {
                    "2026-12-22": {
                        "dayKey": "2026-12-22",
                        "tokens": 30_000,
                        "inputTokens": 6_000,
                        "cacheReadTokens": 18_000,
                        "cacheWriteTokens": 4_000,
                        "outputTokens": 2_000,
                        "turns": 2,
                        "toolCalls": 5,
                        "tokenParts": {"base": 5_000},  # 故意少于 30,000，应自动对账补入 unattributed=25,000
                    }
                },
                "events": [],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )

        # 仅历史消耗会话（2026-12-20 消耗 500,000），严禁出现在 todayDetail 中
        store.put_session(
            "td-hist-only",
            {
                "head": {
                    "conversationId": "td-hist-only",
                    "schemaVersion": 4,
                    "title": "历史会话",
                    "projectName": "proj-gamma",
                    "currentModel": "gemini-4-neon-xhigh",
                    "updatedAt": "2026-12-20T09:00:00Z",
                    "createdAt": "2026-12-20T08:00:00Z",
                    "runState": "RUN_STATE_IDLE",
                    "detailRev": "r1-hist",
                    "transcriptPath": "",
                },
                "days": {
                    "2026-12-20": {
                        "dayKey": "2026-12-20",
                        "tokens": 500_000,
                        "inputTokens": 100_000,
                        "cacheReadTokens": 380_000,
                        "cacheWriteTokens": 0,
                        "outputTokens": 20_000,
                        "turns": 10,
                        "toolCalls": 25,
                    }
                },
                "events": [],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )

        # 今日 0 Token 畸形缓存记录：严禁出现在 sessions/projectBreakdown，也不得污染 tokenParts 守恒
        store.put_session(
            "td-zero-today",
            {
                "head": {
                    "conversationId": "td-zero-today",
                    "schemaVersion": 4,
                    "title": "今日零消耗会话",
                    "projectName": "proj-zero",
                    "currentModel": "gemini-4-neon-xhigh",
                    "updatedAt": "2026-12-22T09:00:00Z",
                    "createdAt": "2026-12-22T09:00:00Z",
                    "runState": "RUN_STATE_IDLE",
                    "detailRev": "r1-zero",
                    "transcriptPath": "",
                },
                "days": {
                    "2026-12-22": {
                        "dayKey": "2026-12-22",
                        "tokens": 0,
                        "inputTokens": 0,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "outputTokens": 0,
                        "turns": 0,
                        "toolCalls": 0,
                        "tokenParts": {"base": 999},
                    }
                },
                "events": [],
                "commands": [],
                "fleetEdges": [],
                "fleetMessages": [],
                "childIds": [],
            },
        )

        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=ConversationClient(None, None),
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: current_day[0],
        )
        try:
            ov = engine.get_overview(part="full", range_preset="7d", sort_by="recent", group_by_project=True)
            td = ov["todayDetail"]
            kpi = ov["kpi"]

            # 1) 总量聚合精确（60,000 + 30,000 + 10,000 = 100,000），与 kpi.today* 100% 一致
            assert td["dayKey"] == "2026-12-22"
            assert td["totalBilledTokens"] == 100_000
            assert td["inputTokens"] == 15_000 + 6_000 + 3_000 + 2_000 + 6_000  # 32,000
            assert td["cacheReadTokens"] == 20_000 + 4_000 + 5_000 + 7_000 + 18_000  # 54,000
            assert td["cacheWriteTokens"] == 4_000
            assert td["outputTokens"] == 5_000 + 1_000 + 1_000 + 1_000 + 2_000  # 10,000
            assert td["cacheHitRate"] == calc_cache_hit_rate(32_000, 54_000, 4_000)
            assert td["totalTurns"] == 3 + 1 + 2  # 6
            assert td["totalToolCalls"] == (2 + 1 + 0) + 1 + 5  # 9

            assert kpi["todayBilledTokens"] == td["totalBilledTokens"]
            assert kpi["todayInputTokens"] == td["inputTokens"]
            assert kpi["todayCacheReadTokens"] == td["cacheReadTokens"]
            assert kpi["todayCacheWriteTokens"] == td["cacheWriteTokens"]
            assert kpi["todayOutputTokens"] == td["outputTokens"]
            assert kpi["todayTurns"] == td["totalTurns"]

            # 2) 7 桶严格守恒：sum(tokenParts) == totalBilledTokens，零负值
            assert set(td["tokenParts"].keys()) == set(TOKEN_BUCKETS)
            assert all(v >= 0 for v in td["tokenParts"].values())
            assert sum(td["tokenParts"].values()) == td["totalBilledTokens"] == 100_000
            assert td["tokenParts"]["unattributed"] >= 25_000

            # 3) projectBreakdown 按 (-billedTokens, projectName) 降序且占比精确
            assert td["projectBreakdown"] == [
                {
                    "projectName": "proj-alpha",
                    "billedTokens": 70_000,
                    "sessionCount": 4,  # 3 + 1
                    "familyCount": 2,
                    "sharePercent": 70.0,
                },
                {
                    "projectName": "proj-beta",
                    "billedTokens": 30_000,
                    "sessionCount": 1,
                    "familyCount": 1,
                    "sharePercent": 30.0,
                },
            ]
            assert sum(p["sharePercent"] for p in td["projectBreakdown"]) == 100.0

            # 4) sessions 严格按 todayBilledTokens 降序（时间更早的 td-alpha-big 排第 1，最新的 td-alpha-small 排最后；历史/零消耗会话排除）
            assert [s["conversationId"] for s in td["sessions"]] == [
                "td-alpha-big",
                "td-beta-mid",
                "td-alpha-small",
            ]
            s0, s1, s2 = td["sessions"]
            assert s0["projectName"] == "proj-alpha"
            assert s0["fleetMemberCount"] == 3
            assert s0["updatedAt"] == "2026-12-22T06:03:10Z"
            assert s0["todayBilledTokens"] == 60_000
            assert s0["todayInputTokens"] == 24_000
            assert s0["todayCacheReadTokens"] == 29_000
            assert s0["todayCacheWriteTokens"] == 0
            assert s0["todayOutputTokens"] == 7_000
            assert s0["todayCacheHitRate"] == calc_cache_hit_rate(24_000, 29_000, 0)
            assert s0["todayTurns"] == 3
            assert s0["todayToolCalls"] == 3
            assert s0["sharePercent"] == 60.0

            assert s1["projectName"] == "proj-beta"
            assert s1["runState"] == "RUN_STATE_RUNNING"
            assert s1["currentModel"] == "claude-sonnet-4"
            assert s1["fleetMemberCount"] == 1
            assert s1["todayBilledTokens"] == 30_000
            assert s1["todayCacheWriteTokens"] == 4_000
            assert s1["todayCacheHitRate"] == calc_cache_hit_rate(6_000, 18_000, 4_000)
            assert s1["todayTurns"] == 2
            assert s1["todayToolCalls"] == 5
            assert s1["sharePercent"] == 30.0

            assert s2["projectName"] == "proj-alpha"
            assert s2["fleetMemberCount"] == 1
            assert s2["todayBilledTokens"] == 10_000
            assert s2["todayTurns"] == 1
            assert s2["todayToolCalls"] == 1
            assert s2["sharePercent"] == 10.0
            assert sum(s["sharePercent"] for s in td["sessions"]) == 100.0

            # 严禁出现费用/活跃时长等裁剪字段
            td_json = json.dumps(td)
            for forbidden in ("costUsd", "activeTime", "durationMs", "price"):
                assert forbidden not in td_json

            # 5) 完全不受 range_preset（7d/30d/1y/custom）、sort_by、group_by_project、filter_* 影响
            for kwargs in (
                {"range_preset": "today", "sort_by": "recent"},
                {"range_preset": "30d", "sort_by": "recent"},
                {"range_preset": "1y", "sort_by": "context", "group_by_project": False},
                {
                    "range_preset": "custom",
                    "start_date": "2026-12-20",
                    "end_date": "2026-12-20",
                    "sort_by": "recent",
                },
                {
                    "range_preset": "7d",
                    "sort_by": "recent",
                    "filter_skill": "nonexistent-skill",
                    "filter_tool": "nonexistent-tool",
                    "filter_command": "nonexistent-cmd",
                },
            ):
                ov_variant = engine.get_overview(part="full", **kwargs)
                assert ov_variant["todayDetail"] == td

            # 6) part 返回分支校验：full / summary 包含 todayDetail，days / page / tally 不包含
            ov_summary = engine.get_overview(part="summary", range_preset="30d")
            assert ov_summary["todayDetail"] == td
            assert "todayDetail" not in engine.get_overview(part="days", range_preset="7d")
            assert "todayDetail" not in engine.get_overview(part="page", range_preset="7d")
            assert "todayDetail" not in engine.get_overview(part="tally", range_preset="7d")

            # 7) 今日无活动时返回全 0、空列表与全 0 的 7 桶，且跨天后 revision 刷新
            current_day[0] = date(2026, 12, 25)
            ov_empty_today = engine.get_overview(
                part="full",
                range_preset="7d",
                sort_by="recent",
                group_by_project=True,
                revision=ov["revision"],
            )
            assert ov_empty_today["unchanged"] is False
            assert ov_empty_today["revision"] != ov["revision"]
            assert ov_empty_today["todayDetail"] == {
                "dayKey": "2026-12-25",
                "totalBilledTokens": 0,
                "deletedBilledTokens": 0,
                "inputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "outputTokens": 0,
                "cacheHitRate": 0.0,
                "totalTurns": 0,
                "totalToolCalls": 0,
                "tokenParts": {k: 0 for k in TOKEN_BUCKETS},
                "projectBreakdown": [],
                "sessions": [],
            }
        finally:
            engine.shutdown()


class TestSideQuestionAttribution:
    """分支问题（CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION）发现、精准归属与零双计测试。"""

    def test_conversation_client_detects_side_question_error(self) -> None:
        import io
        import urllib.error

        def _transport(url: str, payload: dict[str, Any], _headers: dict[str, str], _timeout: float) -> dict[str, Any] | None:
            if url.endswith("/GetConversation"):
                cid = payload.get("conversationId")
                if cid == "sq-http-err":
                    body = json.dumps(
                        {
                            "code": "not_found",
                            "message": (
                                "not_found: conversation sq-http-err not found: "
                                "trajectory sq-http-err has type CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION: "
                                "trajectory is not a conversation"
                            ),
                        }
                    ).encode("utf-8")
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(body))  # type: ignore[arg-type]
                if cid == "fork-real":
                    return {
                        "id": "fork-real",
                        "metadata": {"createTime": "2026-12-28T01:00:00Z", "rootConversationId": "fork-real"},
                        "annotations": {"title": "独立分支会话"},
                        "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-28T01:10:00Z"},
                    }
            return None

        client = ConversationClient(ls_address="127.0.0.1:12345", csrf_token="tok", transport=_transport)
        meta_sq, is_sq = client.probe_side_question("sq-http-err")
        assert meta_sq is None
        assert is_sq is True
        assert client.is_side_question("sq-http-err") is True

        meta_fork, is_fork_sq = client.probe_side_question("fork-real")
        assert meta_fork is not None
        assert meta_fork.title == "独立分支会话"
        assert is_fork_sq is False
        assert client.is_side_question("fork-real") is False

    def test_side_question_attributed_to_parent_in_fleet_and_overview(self, tmp_path: Path) -> None:
        brain = tmp_path / "brain"

        # 1) 父会话：停在 step_index=1266，上下文 ~355.6K，最后活跃在 12-25（今日 12-28 自身消耗 0）
        parent_id = "parent-feature-main"
        _write_jsonl(
            brain / parent_id / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-21T02:49:04Z",
                    "content": "核心服务功能开发",
                },
                {
                    "step_index": 1266,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-25T10:05:10Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 2557,
                    "cache_read_tokens": 353081,
                    "output_tokens": 914,
                    "content": "已完成 P0 改动",
                },
            ],
        )

        # 2) 同项目另一条较短历史会话：step_index=947，绝不能被误匹配
        other_id = "other-shorter"
        _write_jsonl(
            brain / other_id / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-17T10:59:47Z",
                    "content": "接口巡检",
                },
                {
                    "step_index": 947,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-21T02:37:35Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 3345,
                    "cache_read_tokens": 200279,
                    "output_tokens": 143,
                    "content": "好的",
                },
            ],
        )

        # 3) 分支问题：12-28 发起，step_index=1268 起步，输入 355562 + 输出 2033 = 357595
        sq_id = "sq-tech-concepts"
        sq_tp = brain / sq_id / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(
            sq_tp,
            [
                {
                    "step_index": 1268,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:55:06Z",
                    "content": "<USER_REQUEST>\n解释缓存预热、独立连接池与冷启动查询的区别\n</USER_REQUEST>",
                },
                {
                    "step_index": 1269,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:55:07Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 355562,
                    "cache_read_tokens": 0,
                    "output_tokens": 2033,
                    "content": "见 [app.py](file:///d:/work/sample-app/src/core/app.py)",
                },
            ],
        )

        # 4) 模拟 /fork 独立会话（step_index=1268 但由 ConversationService 确认为真实会话，不得被吞并）
        fork_id = "fork-independent"
        _write_jsonl(
            brain / fork_id / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {
                    "step_index": 1268,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-28T02:10:00Z",
                    "content": "独立实验分支",
                },
                {
                    "step_index": 1269,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-28T02:10:05Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 355600,
                    "cache_read_tokens": 0,
                    "output_tokens": 400,
                    "content": "实验回复",
                },
            ],
        )

        store = FakeStore()
        for cid in (parent_id, other_id, sq_id, fork_id):
            store.add_hook_events(
                cid,
                [
                    {
                        "tsMs": 1798422906000,
                        "event": "PreInvocation",
                        "conversationId": cid,
                        "workspacePaths": ["D:\\work\\sample-app"],
                    }
                ],
            )

        def _rpc_transport(url: str, payload: dict[str, Any], _headers: dict[str, str], _timeout: float) -> dict[str, Any] | None:
            if url.endswith("/ListConversations"):
                if payload.get("parentConversationId"):
                    return {"conversations": []}
                return {
                    "conversations": [
                        {
                            "id": parent_id,
                            "metadata": {"createTime": "2026-12-21T02:49:04Z", "projectId": "proj-sample", "rootConversationId": parent_id},
                            "annotations": {"title": "核心服务功能"},
                            "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-25T10:05:23Z"},
                        },
                        {
                            "id": other_id,
                            "metadata": {"createTime": "2026-12-17T10:59:47Z", "projectId": "proj-sample", "rootConversationId": other_id},
                            "annotations": {"title": "接口巡检"},
                            "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-21T02:37:44Z"},
                        },
                        {
                            "id": fork_id,
                            "metadata": {"createTime": "2026-12-28T02:10:00Z", "projectId": "proj-sample", "rootConversationId": fork_id},
                            "annotations": {"title": "独立实验分支"},
                            "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-28T02:10:05Z"},
                        },
                    ]
                }
            if url.endswith("/GetConversation"):
                req_id = payload.get("conversationId")
                if req_id == sq_id:
                    return {
                        "code": "not_found",
                        "message": f"trajectory {sq_id} has type CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION: trajectory is not a conversation",
                    }
            return None

        conv_client = ConversationClient(ls_address="127.0.0.1:19999", csrf_token="tok", transport=_rpc_transport)
        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=conv_client,
            today_fn=lambda: date(2026, 12, 28),
        )
        try:
            # 1) 冷启动直接查右侧栏 get_fleet(parent_id)，未先打开全局总览也应自动发现并归属分支问题
            fleet_res = engine.get_fleet(conversation_id=parent_id)
            fleet = fleet_res["fleet"]
            member_ids = {m["conversationId"] for m in fleet["members"]}
            assert member_ids == {parent_id, sq_id}
            assert fork_id not in member_ids

            sq_member = next(m for m in fleet["members"] if m["conversationId"] == sq_id)
            assert sq_member["typeName"] == "side_question"
            assert sq_member["parentId"] == parent_id
            assert sq_member["totalTokens"] == 357_595

            ft = fleet["familyTotals"]
            assert ft["todayBilledTokens"] == 357_595
            assert ft["totalBilledTokens"] == (2557 + 353081 + 914) + 357_595

            # 2) 分支问题继续追问一轮后，revision 立即变化且今日消耗累加
            with sq_tp.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 1271,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-28T02:00:00Z",
                            "model": "gemini-4-neon-xhigh",
                            "input_tokens": 1000,
                            "cache_read_tokens": 357000,
                            "output_tokens": 500,
                            "content": "补充解释",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            fleet_res2 = engine.get_fleet(conversation_id=parent_id, revision=fleet_res["revision"])
            assert fleet_res2["unchanged"] is False
            assert fleet_res2["fleet"]["familyTotals"]["todayBilledTokens"] == 357_595 + 358_500

            # 3) 左侧全局总览中分支问题并入主会话家族，独立 /fork 会话保持独立，零双计
            ov = engine.get_overview(part="full", range_preset="7d", sort_by="recent", group_by_project=True)
            td = ov["todayDetail"]
            sq_today_total = 357_595 + 358_500
            fork_today_total = 355_600 + 400
            assert td["totalBilledTokens"] == sq_today_total + fork_today_total
            assert [s["conversationId"] for s in td["sessions"]] == [parent_id, fork_id]
            assert td["sessions"][0]["todayBilledTokens"] == sq_today_total
            assert td["sessions"][0]["fleetMemberCount"] == 2
            assert td["sessions"][1]["todayBilledTokens"] == fork_today_total
        finally:
            engine.shutdown()

    def test_side_question_matched_even_after_parent_grew_and_compacted(self, tmp_path: Path) -> None:
        brain = tmp_path / "brain"
        parent_id = "parent-grew"
        sq_id = "sq-mid-fork"

        _write_jsonl(
            brain / parent_id / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:00:00Z",
                    "content": "主会话开始",
                },
                {
                    "step_index": 10,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:10:00Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 5000,
                    "cache_read_tokens": 145000,
                    "output_tokens": 600,
                    "content": "中间答复",
                },
                {
                    "step_index": 15,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:30:00Z",
                    "content": "压缩摘要",
                },
                {
                    "step_index": 20,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:35:00Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 2000,
                    "cache_read_tokens": 38000,
                    "output_tokens": 400,
                    "content": "压缩后继续推进",
                },
            ],
        )

        # 在主会话 step 10 后发起分支问题（step_index=12），随后主会话继续跑到了 step 20 且经历了压缩
        _write_jsonl(
            brain / sq_id / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {
                    "step_index": 12,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:12:00Z",
                    "content": "解释一下刚才那个术语",
                },
                {
                    "step_index": 13,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-28T01:12:05Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 150200,
                    "cache_read_tokens": 0,
                    "output_tokens": 800,
                    "content": "术语说明 [x.py](file:///d:/Code/ProjX/src/x.py)",
                },
            ],
        )

        store = FakeStore()
        store.add_hook_events(
            parent_id,
            [{"tsMs": 1798420000000, "event": "PreInvocation", "conversationId": parent_id, "workspacePaths": ["D:\\Code\\ProjX"]}],
        )
        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=ConversationClient(ls_address="", csrf_token=""),
            today_fn=lambda: date(2026, 12, 28),
        )
        try:
            fleet = engine.get_fleet(conversation_id=parent_id)["fleet"]
            assert {m["conversationId"] for m in fleet["members"]} == {parent_id, sq_id}
            # 主会话两步 (150600 + 40400 = 191000) + 分支问题 (151000) = 342000
            assert fleet["familyTotals"]["todayBilledTokens"] == 191_000 + 151_000
        finally:
            engine.shutdown()

    def test_deleted_session_usage_retained_across_cache_clear_and_hidden_from_lists(
        self, tmp_path: Path
    ) -> None:
        import shutil
        from agy_usage.storage import ShardedJsonStore

        brain = tmp_path / "brain"
        data_dir = tmp_path / "plugin-data"
        c_keep = "1111aaaa-0000-4000-8000-000000000001"
        c_del = "2222bbbb-0000-4000-8000-000000000002"

        keep_rows = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-12-27T02:00:00Z",
                "content": "保留会话昨日问题",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-xhigh",
                "created_at": "2026-12-27T02:00:05Z",
                "input_tokens": 10_000,
                "cache_read_tokens": 20_000,
                "output_tokens": 1_000,
            },
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-12-28T03:00:00Z",
                "content": "保留会话今日问题",
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-xhigh",
                "created_at": "2026-12-28T03:00:05Z",
                "input_tokens": 5_000,
                "cache_read_tokens": 15_000,
                "output_tokens": 500,
            },
        ]
        del_rows = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-12-28T04:00:00Z",
                "content": "待删除会话今日问题",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-xhigh",
                "created_at": "2026-12-28T04:00:05Z",
                "input_tokens": 8_000,
                "cache_read_tokens": 30_000,
                "output_tokens": 2_000,
            },
        ]
        _write_jsonl(_transcript_path(brain, c_keep), keep_rows)
        _write_jsonl(_transcript_path(brain, c_del), del_rows)

        store = ShardedJsonStore(data_dir, debounce_seconds=0.0)
        engine = UsageEngine(
            store=store,
            brain_dir=brain,
            conv_client=ConversationClient(ls_address="", csrf_token=""),
            cold_read_gate=ColdReadGate(mem_reader=lambda: (10, 1000)),
            backfill_pool=BackfillWorkerPool(idle_seconds=0.2),
            today_fn=lambda: date(2026, 12, 28),
        )
        try:
            ov_before = engine.get_overview(part="full", range_preset="7d")
            # keep: 31,000 + 20,500 = 51,500; del: 40,000 -> total 91,500; today 60,500
            assert ov_before["kpi"]["totalBilledTokens"] == 91_500
            assert ov_before["kpi"]["todayBilledTokens"] == 60_500
            assert ov_before["todayDetail"]["totalBilledTokens"] == 60_500
            assert ov_before["todayDetail"]["deletedBilledTokens"] == 0
            assert {c["conversationId"] for c in ov_before["sessionsPage"]["items"]} == {c_keep, c_del}
            assert {s["conversationId"] for s in ov_before["todayDetail"]["sessions"]} == {c_keep, c_del}

            # 模拟用户在 Antigravity 中删除 c_del 会话目录
            shutil.rmtree(brain / c_del)

            ov_after = engine.get_overview(
                part="full",
                range_preset="7d",
                revision=ov_before["revision"],
            )
            assert ov_after["unchanged"] is False
            assert ov_after["revision"] != ov_before["revision"]
            # 总计费、今日消耗、趋势与热力图全部保持不变
            assert ov_after["kpi"]["totalBilledTokens"] == 91_500
            assert ov_after["kpi"]["todayBilledTokens"] == 60_500
            assert ov_after["todayDetail"]["totalBilledTokens"] == 60_500
            assert ov_after["todayDetail"]["deletedBilledTokens"] == 40_000
            assert ov_after["tokenHeatmap"]["totalTokens"] == 91_500
            assert ov_after["daily7d"][-1]["tokens"] == 60_500
            # 但已删除会话从会话总览、今日会话列表与活跃选项中隐藏
            assert [c["conversationId"] for c in ov_after["sessionsPage"]["items"]] == [c_keep]
            assert [s["conversationId"] for s in ov_after["todayDetail"]["sessions"]] == [c_keep]
            assert [o["conversationId"] for o in engine.list_session_options()] == [c_keep]
            # 已转入 deleted-sessions.v1.json 归档并从活跃索引分片移除
            assert store.get_session(c_del) is None
            assert store.get_stats()["archivedDeletedSessions"] == 1

            # 清空本地索引缓存后，已删会话历史用量归档依然安全保留
            store.clear_index()
            engine.invalidate_cache()
            ov_rebuilt = engine.get_overview(part="full", range_preset="7d")
            assert ov_rebuilt["kpi"]["totalBilledTokens"] == 91_500
            assert ov_rebuilt["kpi"]["todayBilledTokens"] == 60_500
            assert ov_rebuilt["todayDetail"]["deletedBilledTokens"] == 40_000
            assert [c["conversationId"] for c in ov_rebuilt["sessionsPage"]["items"]] == [c_keep]

            # 若该会话轨迹重新恢复到磁盘，自动离开已删归档并重新可见
            _write_jsonl(_transcript_path(brain, c_del), del_rows)
            ov_restored = engine.get_overview(part="full", range_preset="7d")
            assert ov_restored["kpi"]["totalBilledTokens"] == 91_500
            assert ov_restored["todayDetail"]["deletedBilledTokens"] == 0
            assert {c["conversationId"] for c in ov_restored["sessionsPage"]["items"]} == {c_keep, c_del}
            assert store.get_stats()["archivedDeletedSessions"] == 0
        finally:
            engine.shutdown()
            store.close()
