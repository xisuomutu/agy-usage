"""Hook 探针（hooks/probe.cjs）与存储抽象层（storage/）完整单元测试套件。"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agy_usage.contracts import (
    SHARD_COUNT,
    PluginSettings,
    SessionHead,
    StoredSessionRecord,
)
from agy_usage.storage import (
    SessionStore,
    ShardedJsonStore,
    atomic_write_json,
    fnv1a_32,
    sanitize_conversation_id,
    shard_index_for,
    stable_revision,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PROBE_SCRIPT = PLUGIN_ROOT / "hooks" / "probe.cjs"


def _run_probe(
    stdin_text: str,
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PLUGIN_DATA", None)
    env.pop("AGY_USAGE_DATA_DIR", None)
    if env_overrides:
        for k, v in env_overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return subprocess.run(
        ["node", str(PROBE_SCRIPT)],
        input=stdin_text,
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )


def _sample_record(cid: str, title: str = "测试会话", tokens: int = 1000) -> dict[str, Any]:
    head = SessionHead(
        conversationId=cid,
        title=title,
        totalBilledTokens=tokens,
        currentModel="gemini-4-neon-xhigh",
    )
    return StoredSessionRecord(head=head).to_dict()


# ===========================================================================
# 1. hooks/probe.cjs 探针测试
# ===========================================================================


class TestHookProbeCjs:
    def test_probe_appends_compact_jsonl_for_all_hook_fields(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "plugin-data"
        cid = "11111111-2222-4333-8444-555555555555"

        payload_1 = {
            "conversationId": cid,
            "hookEventName": "PreInvocation",
            "workspacePaths": ["D:/workspace/demo"],
            "transcriptPath": "C:/Users/alice/.gemini/antigravity/brain/demo/transcript.jsonl",
            "modelName": "gemini-4-neon-xhigh",
            "cwd": "D:/workspace/demo",
            "invocationNum": 0,
            "initialNumSteps": 0,
        }
        payload_2 = {
            "conversationId": cid,
            "hookEventName": "PostToolUse",
            "stepIdx": 19,
            "toolCall": {
                "id": "toolu_01",
                "name": "run_command",
                "args": {"CommandLine": "git status"},
            },
            "error": "exit status 1",
        }
        payload_3 = {
            "conversationId": cid,
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
        }

        for payload in (payload_1, payload_2, payload_3):
            proc = _run_probe(
                json.dumps(payload),
                env_overrides={"PLUGIN_DATA": str(data_dir)},
            )
            assert proc.returncode == 0
            assert proc.stdout == "{}\n"
            assert proc.stderr == ""

        event_file = data_dir / "events" / f"{cid}.jsonl"
        assert event_file.exists()
        raw_lines = event_file.read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 3

        rec1 = json.loads(raw_lines[0])
        assert isinstance(rec1["tsMs"], int) and rec1["tsMs"] > 0
        assert rec1["event"] == "PreInvocation"
        assert rec1["conversationId"] == cid
        assert rec1["workspacePaths"] == ["D:/workspace/demo"]
        assert rec1["transcriptPath"].endswith("transcript.jsonl")
        assert rec1["modelName"] == "gemini-4-neon-xhigh"
        assert rec1["cwd"] == "D:/workspace/demo"
        # 验证数值 0 不会因假值判定丢失
        assert rec1["invocationNum"] == 0
        assert rec1["initialNumSteps"] == 0

        rec2 = json.loads(raw_lines[1])
        assert rec2["event"] == "PostToolUse"
        assert rec2["stepIdx"] == 19
        assert rec2["toolCall"] == {
            "id": "toolu_01",
            "name": "run_command",
            "args": {"CommandLine": "git status"},
        }
        assert rec2["error"] == "exit status 1"

        rec3 = json.loads(raw_lines[2])
        assert rec3["event"] == "Stop"
        assert rec3["terminationReason"] == "NO_TOOL_CALL"

    @pytest.mark.parametrize(
        "bad_stdin",
        [
            "",
            "   \n\t  ",
            "{not-valid-json",
            "null",
            "[]",
            "12345",
            json.dumps({"hookEventName": "PreInvocation"}),  # 缺 conversationId
            json.dumps({"conversationId": "   ", "hookEventName": "Stop"}),
        ],
    )
    def test_probe_fail_open_on_empty_or_malformed_stdin(
        self,
        tmp_path: Path,
        bad_stdin: str,
    ) -> None:
        data_dir = tmp_path / "plugin-data"
        proc = _run_probe(bad_stdin, env_overrides={"PLUGIN_DATA": str(data_dir)})
        assert proc.returncode == 0
        assert proc.stdout == "{}\n"
        assert proc.stderr == ""
        assert not (data_dir / "events").exists()

    def test_probe_fail_open_when_events_path_unwritable(self, tmp_path: Path) -> None:
        # 场景 A：PLUGIN_DATA/events 已作为普通文件存在，无法创建目录或追加文件
        data_dir = tmp_path / "blocked-dir"
        data_dir.mkdir()
        (data_dir / "events").write_text("not a directory", encoding="utf-8")

        payload = json.dumps(
            {
                "conversationId": "sess-blocked",
                "hookEventName": "PreInvocation",
                "invocationNum": 1,
            }
        )
        proc = _run_probe(payload, env_overrides={"PLUGIN_DATA": str(data_dir)})
        assert proc.returncode == 0
        assert proc.stdout == "{}\n"
        assert proc.stderr == ""

        # 场景 B：目标文件位置已存在同名目录（appendFileSync 必抛 EISDIR / EPERM）
        data_dir2 = tmp_path / "blocked-file"
        (data_dir2 / "events" / "sess-isdir.jsonl").mkdir(parents=True)
        payload2 = json.dumps(
            {
                "conversationId": "sess-isdir",
                "hookEventName": "Stop",
                "terminationReason": "ERROR",
            }
        )
        proc2 = _run_probe(payload2, env_overrides={"PLUGIN_DATA": str(data_dir2)})
        assert proc2.returncode == 0
        assert proc2.stdout == "{}\n"
        assert proc2.stderr == ""

    @pytest.mark.parametrize(
        "malicious_cid",
        [
            "../../etc/passwd",
            "..\\..\\Windows\\win.ini",
            "../escape",
            "a/b/c",
            "..",
            ".",
            "CON",
            "nul.txt",
        ],
    )
    def test_probe_prevents_path_traversal_and_matches_python_sanitizer(
        self,
        tmp_path: Path,
        malicious_cid: str,
    ) -> None:
        data_dir = tmp_path / "safe-root"
        payload = json.dumps(
            {
                "conversationId": malicious_cid,
                "hookEventName": "SessionStart",
            }
        )
        proc = _run_probe(payload, env_overrides={"PLUGIN_DATA": str(data_dir)})
        assert proc.returncode == 0
        assert proc.stdout == "{}\n"

        expected_safe = sanitize_conversation_id(malicious_cid)
        assert expected_safe
        assert ".." not in expected_safe
        assert "/" not in expected_safe
        assert "\\" not in expected_safe

        events_dir = (data_dir / "events").resolve()
        expected_file = (events_dir / f"{expected_safe}.jsonl").resolve()
        assert expected_file.parent == events_dir
        assert expected_file.exists()

        # 确认 data_dir 之外（tmp_path）没有任何逃逸文件
        escaped_files = [p for p in tmp_path.iterdir() if p != data_dir]
        assert escaped_files == []

        # 确认 Python ShardedJsonStore.read_hook_events 可通过原始 malicious_cid 精准读回
        store = ShardedJsonStore(data_dir)
        try:
            events, offset = store.read_hook_events(malicious_cid, 0)
            assert len(events) == 1
            assert events[0]["conversationId"] == malicious_cid
            assert offset == expected_file.stat().st_size
        finally:
            store.close()

    def test_probe_fallback_when_plugin_data_unset(self, tmp_path: Path) -> None:
        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        cid = "fallback-cid-001"
        payload = json.dumps({"conversationId": cid, "hookEventName": "SessionStart"})

        proc = _run_probe(
            payload,
            env_overrides={
                "PLUGIN_DATA": None,
                "AGY_USAGE_DATA_DIR": None,
                "USERPROFILE": str(fake_home),
                "HOME": str(fake_home),
            },
        )
        assert proc.returncode == 0
        assert proc.stdout == "{}\n"
        expected = (
            fake_home / ".gemini" / "antigravity" / "plugin-data" / "agy-usage" / "events" / f"{cid}.jsonl"
        )
        assert expected.exists()


# ===========================================================================
# 2. FNV-1a 哈希、Revision 与 64 分片测试
# ===========================================================================


class TestHashAndSanitize:
    def test_fnv1a_32_and_revision_match_js_reference(self) -> None:
        test_vectors: list[list[str]] = [
            [],
            [""],
            ["11111111-2222-4333-8444-555555555555"],
            ["sess-1", "sess-2", "r1-abc"],
            ["中文路径", "D:/work/plugins"],
        ]
        js_code = r"""
        const vectors = JSON.parse(process.argv[1]);
        function stableHashOf(parts) {
          let hash = 0x811c9dc5;
          for (const part of parts) {
            for (let i = 0; i < part.length; i++) {
              hash ^= part.charCodeAt(i);
              hash = Math.imul(hash, 0x01000193) >>> 0;
            }
            hash ^= 0x1d;
            hash = Math.imul(hash, 0x01000193) >>> 0;
          }
          return hash;
        }
        const out = vectors.map(v => {
          const h = stableHashOf(v);
          return { hash: h, rev: 'r1-' + h.toString(36) };
        });
        process.stdout.write(JSON.stringify(out));
        """
        proc = subprocess.run(
            ["node", "-e", js_code, json.dumps(test_vectors)],
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=True,
        )
        expected = json.loads(proc.stdout)

        for parts, exp in zip(test_vectors, expected, strict=True):
            assert fnv1a_32(parts) == exp["hash"]
            assert stable_revision(parts) == exp["rev"]

    def test_shard_distribution_covers_0_to_63(self) -> None:
        buckets: set[int] = set()
        for i in range(500):
            idx = shard_index_for(f"conv-{i:04d}-uuid-abcdef")
            assert 0 <= idx < SHARD_COUNT
            buckets.add(idx)
        # 500 个样本散列到 64 分片，应几乎全覆盖（预期 >= 60）
        assert len(buckets) >= 60

    def test_sanitize_conversation_id_edge_cases(self) -> None:
        assert sanitize_conversation_id("") == ""
        assert sanitize_conversation_id("   ") == ""
        uuid = "11111111-2222-4333-8444-555555555555"
        assert sanitize_conversation_id(uuid) == uuid
        assert sanitize_conversation_id("  sess_1.2-a  ") == "sess_1.2-a"
        assert sanitize_conversation_id("../../secret") == "____secret"
        assert sanitize_conversation_id("CON") == "_CON"
        assert sanitize_conversation_id("a" * 200) == "a" * 128


# ===========================================================================
# 3. 原子写与 ShardedJsonStore 测试
# ===========================================================================


class TestAtomicWriteAndShardedStore:
    def test_atomic_write_json_preserves_old_file_and_cleans_tmp_on_replace_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        target = tmp_path / "shard-00.json"
        original_data = {"version": 1, "records": {"cid-old": {"value": "safe"}}}
        atomic_write_json(target, original_data)
        original_bytes = target.read_bytes()

        def failing_replace(src: Any, dst: Any) -> None:
            # 确认调用 os.replace 时临时文件已写出且命名匹配 .tmp.<pid>.<tid>
            src_path = Path(src)
            assert src_path.exists()
            assert f".tmp.{os.getpid()}.{threading.get_ident()}" in src_path.name
            raise OSError("Simulated disk full during atomic replace")

        monkeypatch.setattr(os, "replace", failing_replace)

        with pytest.raises(OSError, match="Simulated disk full"):
            atomic_write_json(target, {"version": 1, "records": {"cid-new": {"value": "corrupt"}}})

        # 旧文件字节级完整无损
        assert target.read_bytes() == original_bytes
        assert json.loads(target.read_text(encoding="utf-8")) == original_data
        # 临时文件已被彻底清理
        leftover_tmps = [p for p in tmp_path.iterdir() if ".tmp." in p.name]
        assert leftover_tmps == []

    def test_debounce_batching_and_overlay_consistency(self, tmp_path: Path) -> None:
        store = ShardedJsonStore(
            tmp_path,
            debounce_seconds=0.25,
            max_pending_records=256,
            max_pending_bytes=8 * 1024 * 1024,
        )
        assert isinstance(store, SessionStore)
        try:
            # 先立即落盘一条初始记录
            store.put_session("cid-disk", _sample_record("cid-disk", "磁盘旧记录", 100), immediate=True)
            assert store.get_stats()["flushCount"] == 1

            # 连续写入 3 条记录（不立即落盘，进入防抖待写批）
            store.put_session("cid-a", _sample_record("cid-a", "待写 A", 200))
            store.put_session("cid-b", _sample_record("cid-b", "待写 B", 300))
            store.put_session("cid-disk", _sample_record("cid-disk", "磁盘覆盖新版", 999))

            # Overlay 读立即看到最新值，哪怕尚未落盘
            assert store.get_session("cid-a")["head"]["title"] == "待写 A"
            assert store.get_session("cid-disk")["head"]["totalBilledTokens"] == 999
            assert set(store.list_all_sessions().keys()) == {"cid-disk", "cid-a", "cid-b"}
            assert store.get_stats()["pendingRecords"] == 3

            # 在防抖窗口内删除 cid-b，Overlay 墓碑立即生效
            store.delete_session("cid-b")
            assert store.get_session("cid-b") is None
            assert set(store.list_all_sessions().keys()) == {"cid-disk", "cid-a"}

            # 等待防抖定时器触发并完成单次合批刷盘
            deadline = time.monotonic() + 2.0
            while (
                store.get_stats()["pendingRecords"] > 0 or store.get_stats()["flushCount"] < 2
            ) and time.monotonic() < deadline:
                time.sleep(0.02)

            stats = store.get_stats()
            assert stats["pendingRecords"] == 0
            # 3 次 put + 1 次 delete 合并为 1 次后台 flush（总计 2 次）
            assert stats["flushCount"] == 2
        finally:
            store.close()

        # 重新打开新实例，验证全部落盘结果持久化一致
        reopened = ShardedJsonStore(tmp_path)
        try:
            all_records = reopened.list_all_sessions()
            assert set(all_records.keys()) == {"cid-disk", "cid-a"}
            assert all_records["cid-disk"]["head"]["totalBilledTokens"] == 999
            assert all_records["cid-a"]["head"]["title"] == "待写 A"
            assert reopened.get_session("cid-b") is None
        finally:
            reopened.close()

    def test_overlay_during_active_flush_and_delete_on_disk(self, tmp_path: Path) -> None:
        store = ShardedJsonStore(tmp_path, debounce_seconds=5.0)
        try:
            store.put_session("cid-1", _sample_record("cid-1", "v1", 10), immediate=True)

            entered_replace = threading.Event()
            release_replace = threading.Event()
            real_replace = os.replace

            def slow_replace(src: Any, dst: Any) -> None:
                entered_replace.set()
                release_replace.wait(timeout=3.0)
                real_replace(src, dst)

            # 将 cid-1 更新到 v2 并在独立线程中执行 flush，卡在 os.replace 中模拟 active 批
            store.put_session("cid-1", _sample_record("cid-1", "v2-active", 20))
            orig = os.replace
            os.replace = slow_replace  # type: ignore[assignment]
            flush_thread = threading.Thread(target=store.flush)
            try:
                flush_thread.start()
                assert entered_replace.wait(timeout=2.0)

                # 此时 v2-active 在 _active 中，读应返回 v2-active
                assert store.get_session("cid-1")["head"]["title"] == "v2-active"
                assert store.list_all_sessions()["cid-1"]["head"]["title"] == "v2-active"

                # 刷盘途中再写入 v3 到 _pending，Overlay 应优先返回 v3
                store.put_session("cid-1", _sample_record("cid-1", "v3-pending", 30))
                assert store.get_session("cid-1")["head"]["title"] == "v3-pending"
                assert store.list_all_sessions()["cid-1"]["head"]["title"] == "v3-pending"
            finally:
                release_replace.set()
                flush_thread.join(timeout=3.0)
                os.replace = orig  # type: ignore[assignment]

            # 刷盘结束后 v3 也已落盘
            assert store.get_stats()["pendingRecords"] == 0
            assert store.get_session("cid-1")["head"]["title"] == "v3-pending"

            # 删除已落盘会话并刷盘
            store.delete_session("cid-1")
            assert store.get_session("cid-1") is None
            store.flush()
            assert store.get_session("cid-1") is None
            assert store.list_all_sessions() == {}
        finally:
            store.close()

    def test_sharded_store_atomic_write_failure_keeps_old_shard_and_overlay(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = ShardedJsonStore(tmp_path, debounce_seconds=10.0)
        try:
            cid = "cid-resilient"
            shard_idx = shard_index_for(cid)
            shard_file = store.shard_path(shard_idx)

            store.put_session(cid, _sample_record(cid, "旧版本", 111), immediate=True)
            old_disk_bytes = shard_file.read_bytes()

            def boom_replace(src: Any, dst: Any) -> None:
                raise OSError("Simulated write error")

            monkeypatch.setattr(os, "replace", boom_replace)

            store.put_session(cid, _sample_record(cid, "新版本待重试", 222))
            store.flush()

            # 旧分片文件零损坏
            assert shard_file.read_bytes() == old_disk_bytes
            # 无残留 .tmp 文件
            leftover = [p for p in store.index_dir.iterdir() if ".tmp." in p.name]
            assert leftover == []
            # 错误计数递增，且内存 Overlay 仍保留未刷盘的新版本
            assert store.get_stats()["writeErrors"] == 1
            assert store.get_stats()["pendingRecords"] == 1
            assert store.get_session(cid)["head"]["title"] == "新版本待重试"
        finally:
            monkeypatch.undo()
            store.close()

        # 恢复正常后 close() 完成补刷，磁盘更新为新版本
        reopened = ShardedJsonStore(tmp_path)
        try:
            assert reopened.get_session("cid-resilient")["head"]["title"] == "新版本待重试"
        finally:
            reopened.close()

    def test_corrupt_shard_isolation(self, tmp_path: Path) -> None:
        store = ShardedJsonStore(tmp_path, debounce_seconds=5.0)
        try:
            cid_good = "cid-good-session"
            cid_bad_shard = "cid-bad-session"
            # 找一个落在不同分片的会话
            i = 0
            while shard_index_for(cid_bad_shard) == shard_index_for(cid_good):
                i += 1
                cid_bad_shard = f"cid-bad-session-{i}"

            store.put_session(cid_good, _sample_record(cid_good, "健康会话", 500), immediate=True)
            store.put_session(cid_bad_shard, _sample_record(cid_bad_shard, "将被破坏", 600), immediate=True)

            # 故意破坏其中一个分片文件
            bad_shard_path = store.shard_path(shard_index_for(cid_bad_shard))
            bad_shard_path.write_text("{corrupted-json!!!", encoding="utf-8")

            # 读取健康分片和全量列举均不崩溃
            assert store.get_session(cid_good)["head"]["title"] == "健康会话"
            assert store.get_session(cid_bad_shard) is None
            listed = store.list_all_sessions()
            assert list(listed.keys()) == [cid_good]
            assert store.get_stats()["corruptShardsSkipped"] >= 1

            # 重新写入该分片实现自愈
            store.put_session(cid_bad_shard, _sample_record(cid_bad_shard, "已自愈", 700), immediate=True)
            assert store.get_session(cid_bad_shard)["head"]["title"] == "已自愈"
        finally:
            store.close()

    def test_backpressure_by_record_count_and_bytes(self, tmp_path: Path) -> None:
        # 1. 记录数背压（阈值 3）
        store_count = ShardedJsonStore(
            tmp_path / "by-count",
            debounce_seconds=60.0,
            max_pending_records=3,
            max_pending_bytes=8 * 1024 * 1024,
        )
        try:
            store_count.put_session("c1", _sample_record("c1"))
            store_count.put_session("c2", _sample_record("c2"))
            assert store_count.get_stats()["pendingRecords"] == 2
            assert store_count.get_stats()["flushCount"] == 0

            # 第 3 条达到 max_pending_records=3，立即触发刷盘
            store_count.put_session("c3", _sample_record("c3"))
            assert store_count.get_stats()["pendingRecords"] == 0
            assert store_count.get_stats()["flushCount"] == 1
        finally:
            store_count.close()

        # 2. 字节数背压（阈值 2048 字节）
        store_bytes = ShardedJsonStore(
            tmp_path / "by-bytes",
            debounce_seconds=60.0,
            max_pending_records=256,
            max_pending_bytes=2048,
        )
        try:
            big_rec = _sample_record("big-1", title="X" * 3000)
            store_bytes.put_session("big-1", big_rec)
            # 单条超过 2048B，立即触发刷盘
            assert store_bytes.get_stats()["pendingRecords"] == 0
            assert store_bytes.get_stats()["flushCount"] == 1
            assert store_bytes.get_session("big-1")["head"]["title"] == "X" * 3000
        finally:
            store_bytes.close()

    def test_settings_atomic_persistence_and_legacy_keys_ignored(self, tmp_path: Path) -> None:
        store = ShardedJsonStore(tmp_path)
        try:
            # 初始默认设置
            default_settings = store.load_settings()
            assert default_settings == PluginSettings().normalized()

            # 保存并归一化设置
            custom = PluginSettings(
                defaultOverviewRange="30d",
                defaultOverviewSort="tokens",
            )
            saved = store.save_settings(custom)
            assert saved.defaultOverviewRange == "30d"
            assert saved.defaultOverviewSort == "tokens"
            assert store.load_settings() == saved

            # 兼容旧版 settings.json 中遗留字段，不崩溃
            (tmp_path / "settings.json").write_text(
                json.dumps(
                    {
                        "defaultOverviewRange": "today",
                        "defaultOverviewSort": "context",
                        "quotaEnabled": False,
                        "quotaRefreshMinutes": 5,
                        "excludedWorkspacePaths": ["D:/legacy"],
                    }
                ),
                encoding="utf-8",
            )
            loaded_legacy = store.load_settings()
            assert loaded_legacy.defaultOverviewRange == "today"
            assert loaded_legacy.defaultOverviewSort == "context"

            # 损坏 settings.json 优雅回退默认值
            (tmp_path / "settings.json").write_text("not-json", encoding="utf-8")
            assert store.load_settings() == PluginSettings().normalized()
        finally:
            store.close()

    def test_clear_index_and_stats(self, tmp_path: Path) -> None:
        store = ShardedJsonStore(tmp_path, debounce_seconds=5.0)
        try:
            for i in range(10):
                store.put_session(f"sess-{i}", _sample_record(f"sess-{i}", f"会话 {i}", i * 100))
            store.flush()

            stats_before = store.get_stats()
            assert stats_before["dataDir"] == str(tmp_path)
            assert stats_before["indexedSessions"] == 10
            assert stats_before["shardCount"] > 0
            assert stats_before["cacheBytes"] > 0

            cleared = store.clear_index()
            assert cleared == stats_before["shardCount"]
            assert store.list_all_sessions() == {}

            stats_after = store.get_stats()
            assert stats_after["indexedSessions"] == 0
            assert stats_after["shardCount"] == 0
            assert stats_after["cacheBytes"] == 0
        finally:
            store.close()

    def test_read_hook_events_incremental_half_line_safe_and_activity(
        self,
        tmp_path: Path,
    ) -> None:
        store = ShardedJsonStore(tmp_path)
        try:
            cid = "cid-tail-utf8"
            events_dir = store.events_dir()
            events_dir.mkdir(parents=True, exist_ok=True)
            log_file = events_dir / f"{cid}.jsonl"

            # 第一段写入：1 条完整行（含中文多字节 UTF-8）+ 1 条未写完的半行（无换行符）
            line1 = json.dumps(
                {"tsMs": 1000, "event": "PreInvocation", "cwd": "D:/工作区/测试"},
                ensure_ascii=False,
            )
            half_line2_part1 = '{"tsMs": 1050, "event": "Post'
            half_line2_part2 = 'Invocation", "invocationNum": 0}\n'

            with open(log_file, "wb") as fp:
                fp.write((line1 + "\n").encode("utf-8"))
                fp.write(half_line2_part1.encode("utf-8"))

            events_1, offset_1 = store.read_hook_events(cid, 0)
            assert len(events_1) == 1
            assert events_1[0]["event"] == "PreInvocation"
            assert events_1[0]["cwd"] == "D:/工作区/测试"
            # 偏移严格停在第一行 \n 之后，未吞掉半行
            assert offset_1 == len((line1 + "\n").encode("utf-8"))

            # 再次读取仍无完整行，偏移保持不变
            events_retry, offset_retry = store.read_hook_events(cid, offset_1)
            assert events_retry == []
            assert offset_retry == offset_1

            # 补齐第二行后半段 + 一条畸形坏行 + 第三条正常行
            line3 = json.dumps({"tsMs": 1100, "event": "Stop", "terminationReason": "NO_TOOL_CALL"})
            with open(log_file, "ab") as fp:
                fp.write(half_line2_part2.encode("utf-8"))
                fp.write(b"{broken-json-line\n")
                fp.write((line3 + "\n").encode("utf-8"))

            events_2, offset_2 = store.read_hook_events(cid, offset_1)
            assert len(events_2) == 2
            assert events_2[0]["event"] == "PostInvocation"
            assert events_2[0]["invocationNum"] == 0
            assert events_2[1]["event"] == "Stop"
            assert offset_2 == log_file.stat().st_size

            # 模拟文件截断重写（新文件大小 < 旧偏移）：应自动从 0 重读（亦覆盖 Windows CRLF 精确字节偏移）
            reset_line = json.dumps({"tsMs": 2000, "event": "SessionStart"}) + "\n"
            log_file.write_text(reset_line, encoding="utf-8")
            events_reset, offset_reset = store.read_hook_events(cid, offset_2)
            assert len(events_reset) == 1
            assert events_reset[0]["event"] == "SessionStart"
            assert offset_reset == log_file.stat().st_size

            # latest_hook_activity 按 mtime 降序返回
            older_file = events_dir / "cid-older.jsonl"
            newer_file = events_dir / "cid-newer.jsonl"
            older_file.write_text('{"tsMs":1}\n', encoding="utf-8")
            newer_file.write_text('{"tsMs":2}\n', encoding="utf-8")
            now = time.time()
            os.utime(older_file, (now - 100, now - 100))
            os.utime(log_file, (now - 50, now - 50))
            os.utime(newer_file, (now, now))

            activity = store.latest_hook_activity()
            assert [pair[0] for pair in activity] == ["cid-newer", cid, "cid-older"]

            # clear_hook_events 清理全部事件文件
            cleared_events = store.clear_hook_events()
            assert cleared_events == 3
            assert store.latest_hook_activity() == []
        finally:
            store.close()

    def test_concurrent_readers_writers_and_flushes_thread_safety(self, tmp_path: Path) -> None:
        store = ShardedJsonStore(
            tmp_path,
            debounce_seconds=0.05,
            max_pending_records=16,
        )
        errors: list[BaseException] = []

        def writer(worker_id: int) -> None:
            try:
                for i in range(25):
                    cid = f"worker-{worker_id}-sess-{i}"
                    store.put_session(cid, _sample_record(cid, f"w{worker_id}-{i}", i))
                    if i % 7 == 0:
                        store.flush()
            except BaseException as exc:
                errors.append(exc)

        def reader() -> None:
            try:
                for _ in range(30):
                    _ = store.list_all_sessions()
                    _ = store.get_session("worker-0-sess-5")
                    time.sleep(0.002)
            except BaseException as exc:
                errors.append(exc)

        threads = [
            *(threading.Thread(target=writer, args=(w,)) for w in range(4)),
            threading.Thread(target=reader),
            threading.Thread(target=reader),
        ]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
                assert not t.is_alive()
            assert errors == []
            store.flush()
            all_sessions = store.list_all_sessions()
            assert len(all_sessions) == 100
        finally:
            store.close()

    def test_deleted_sessions_archive_roundtrip_and_survives_clear_index(
        self, tmp_path: Path
    ) -> None:
        store = ShardedJsonStore(tmp_path, debounce_seconds=0.0)
        try:
            store.put_session("active-1", _sample_record("active-1", "活跃会话", 100))
            deleted_rec = _sample_record("deleted-1", "已删除会话", 500)
            deleted_rec["head"]["isDeleted"] = True
            assert store.save_deleted_sessions({"deleted-1": deleted_rec}) is True

            stats_before = store.get_stats()
            assert stats_before["indexedSessions"] == 1
            assert stats_before["archivedDeletedSessions"] == 1

            # 清空活跃索引分片不会丢失已删会话历史用量归档
            store.clear_index()
            assert store.list_all_sessions() == {}
            loaded = store.load_deleted_sessions()
            assert list(loaded.keys()) == ["deleted-1"]
            assert loaded["deleted-1"]["head"]["totalBilledTokens"] == 500
            assert store.get_stats()["archivedDeletedSessions"] == 1

            # 归档文件损坏时静默回退空字典
            (tmp_path / "deleted-sessions.v1.json").write_text("{corrupt", encoding="utf-8")
            assert store.load_deleted_sessions() == {}
        finally:
            store.close()
