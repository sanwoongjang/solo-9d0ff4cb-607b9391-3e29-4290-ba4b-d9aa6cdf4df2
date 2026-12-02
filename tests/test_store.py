"""存储层与 HTTP API 自测。

运行：
  PYTHONPATH=. python3 -I -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest

from app import create_app
from app.sample_data import write_legacy_seed
from app.store import (
    EMPTY_PRUNING,
    InvalidVibration,
    RecordNotFound,
    SegmentReadError,
    ShiftNotFound,
    SimulatedFailure,
    SnapshotStore,
)


class StoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        self.store = SnapshotStore(self.data_root)

    def seg(self, snap, name: str):
        return next(s for s in snap.segments if s.name == name)


class SeedAndPruneTests(StoreTestBase):
    def test_seed_snapshot_ranges(self):
        snap = self.store.current()
        self.assertEqual(snap.version, 1)
        names = [s.name for s in snap.segments]
        self.assertEqual(names, ["白班", "晚班", "夜班"])
        day = self.seg(snap, "白班")
        self.assertEqual((day.min_value, day.max_value), (2.4, 6.2))
        night = self.seg(snap, "夜班")
        self.assertEqual((night.min_value, night.max_value), (5.9, 9.1))

    def test_query_prunes_disjoint_segments_and_lists_opened_files(self):
        # [7.5, 10]：白班 max=6.2、晚班 max=7.1 均不相交，只有夜班被打开
        result = self.store.query(7.5, 10.0)
        self.assertEqual([s["name"] for s in result.skipped_segments], ["白班", "晚班"])
        self.assertEqual(len(result.opened_files), 1)
        self.assertTrue(result.opened_files[0].endswith("night.csv"))
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})
        self.assertEqual(result.version, self.store.current().version)

    def test_query_without_pruning_opens_all(self):
        result = self.store.query(0.0, 100.0)
        self.assertEqual(result.skipped_segments, [])
        self.assertEqual(len(result.opened_files), 3)
        self.assertEqual(len(result.hits), 12)


class CorrectionTests(StoreTestBase):
    def test_correction_crosses_into_query_range(self):
        # R0003 = 4.7 不在 [5.5, 6.0]；更正为 5.8 后跨入
        before = self.store.query(5.5, 6.0)
        self.assertNotIn("R0003", {h["record_id"] for h in before.hits})

        info = self.store.correct("R0003", 5.8)
        self.assertEqual(info["version"], 2)
        self.assertEqual(info["old_value"], 4.7)
        self.assertEqual(info["new_value"], 5.8)

        after = self.store.query(5.5, 6.0)
        ids = {h["record_id"] for h in after.hits}
        self.assertIn("R0003", ids)
        # 同段最大值不变、最小值由 2.4 仍为 2.4，R0003 所在白班范围被重算
        day = self.seg(self.store.current(), "白班")
        self.assertEqual((day.min_value, day.max_value), (2.4, 6.2))

    def test_correction_crosses_out_of_query_range(self):
        # R0007 = 5.5 在 [5.0, 6.0]；更正为 2.0 后跨出，并拉低晚班最小值
        before = self.store.query(5.0, 6.0)
        self.assertIn("R0007", {h["record_id"] for h in before.hits})

        self.store.correct("R0007", 2.0)
        after = self.store.query(5.0, 6.0)
        self.assertNotIn("R0007", {h["record_id"] for h in after.hits})

        evening = self.seg(self.store.current(), "晚班")
        self.assertEqual(evening.min_value, 2.0)
        self.assertEqual(evening.max_value, 7.1)
        # 晚班最小值 2.0 与 [5.0,6.0] 仍有交集（max=7.1），段不会被误剪枝
        self.assertIn("晚班", [s["name"] for s in after.considered_segments])

    def test_old_version_files_remain_immutable_after_correction(self):
        old_path = self.seg(self.store.current(), "白班").path
        with open(old_path, encoding="utf-8") as f:
            old_content = f.read()
        self.store.correct("R0003", 5.8)
        with open(old_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), old_content)  # 旧版文件未被改写

    def test_record_not_found(self):
        with self.assertRaises(RecordNotFound):
            self.store.correct("R9999", 1.0)
        self.assertEqual(self.store.current().version, 1)

    def test_invalid_vibration(self):
        with self.assertRaises(InvalidVibration):
            self.store.correct("R0003", "不是数字")
        self.assertEqual(self.store.current().version, 1)


class FailureTests(StoreTestBase):
    def test_simulated_failure_keeps_old_reading_and_ranges(self):
        before_snap = self.store.current()
        before_record = self.store.get_record("R0003")
        before_listing = set(os.listdir(os.path.join(self.data_root, "versions")))

        with self.assertRaises(SimulatedFailure):
            self.store.correct("R0003", 5.8, simulate_failure=True)

        # 版本指针未变、旧读数未变、旧范围未变
        self.assertEqual(self.store.current().version, 1)
        self.assertEqual(self.store.get_record("R0003")["vibration"], before_record["vibration"])
        self.assertEqual(
            [(s.name, s.min_value, s.max_value) for s in self.store.current().segments],
            [(s.name, s.min_value, s.max_value) for s in before_snap.segments],
        )
        # 半成品临时目录已清理，没有留下半版本
        after_listing = set(os.listdir(os.path.join(self.data_root, "versions")))
        self.assertEqual(before_listing, after_listing)

        # 失败后查询仍按旧读数/旧范围工作
        result = self.store.query(5.5, 6.0)
        self.assertNotIn("R0003", {h["record_id"] for h in result.hits})
        self.assertEqual(result.version, 1)


class ConcurrencyTests(StoreTestBase):
    def test_queries_complete_while_correction_runs_and_are_version_consistent(self):
        errors: list[str] = []
        query_log: list[dict] = []
        barrier = threading.Barrier(2)

        def worker_query():
            barrier.wait()
            for _ in range(50):
                r = self.store.query(4.0, 6.0)
                # 独立重读该查询所声明版本的全部 CSV，校验命中集合与快照版本一致
                expected = set()
                for seg in self.store._load_snapshot(r.version).segments:
                    if not seg.disjoint(r.low, r.high):
                        for row in self.store._read_csv(seg.path):
                            value = float(row["vibration"])
                            if r.low <= value <= r.high:
                                expected.add(row["record_id"])
                query_log.append(
                    {"version": r.version, "ids": {h["record_id"] for h in r.hits}}
                )
                if {h["record_id"] for h in r.hits} != expected:
                    errors.append("查询命中与所声明版本文件不一致")

        def worker_correct():
            barrier.wait()
            # 多次更正制造版本切换
            self.store.correct("R0003", 5.8)
            self.store.correct("R0003", 3.3)
            self.store.correct("R0003", 5.9)

        tq = threading.Thread(target=worker_query)
        tc = threading.Thread(target=worker_correct)
        tq.start()
        tc.start()
        tq.join()
        tc.join()

        self.assertEqual(errors, [])
        self.assertTrue(query_log, "查询线程应至少完成一次查询")
        versions = {q["version"] for q in query_log}
        # 更正期间查询照常完成，且观察到了新旧多个版本
        self.assertTrue(versions.issubset({1, 2, 3, 4}))
        self.assertGreaterEqual(len(versions), 2)
        self.assertEqual(self.store.current().version, 4)
        self.assertEqual(self.store.get_record("R0003")["vibration"], 5.9)


class HttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        app = create_app(data_root=os.path.join(self.tmp.name, "data"))
        self.client = app.test_client()

    def test_query_api_includes_opened_files(self):
        resp = self.client.get("/api/query?low=7.5&high=10")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(data["opened_files"]), 1)
        self.assertTrue(data["opened_files"][0].endswith("night.csv"))

    def test_correct_api_success_then_simulated_failure(self):
        resp = self.client.post(
            "/api/correct",
            json={"record_id": "R0003", "new_value": 5.8},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["version"], 2)

        resp = self.client.post(
            "/api/correct",
            json={"record_id": "R0003", "new_value": 9.9, "simulate_failure": True},
        )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["kind"], "simulated_failure")

        # 失败后仍是 v2，读数 5.8
        resp = self.client.get("/api/records/R0003")
        self.assertEqual(resp.get_json()["record"]["vibration"], 5.8)
        seg = self.client.get("/api/segments").get_json()
        self.assertEqual(seg["version"], 2)

    def test_correct_api_record_not_found_and_bad_value(self):
        resp = self.client.post("/api/correct", json={"record_id": "NOPE", "new_value": 1})
        self.assertEqual(resp.status_code, 404)
        resp = self.client.post("/api/correct", json={"record_id": "R0003", "new_value": "x"})
        self.assertEqual(resp.status_code, 400)

    def test_bad_query_params(self):
        resp = self.client.get("/api/query?low=a&high=b")
        self.assertEqual(resp.status_code, 400)


class LegacyStoreTestBase(StoreTestBase):
    """在 setUp 中改播"遗留数据卷"（晚班 manifest 范围过期）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        write_legacy_seed(self.data_root, version=1)
        self.store = SnapshotStore(self.data_root)


class VerifyPruningTests(LegacyStoreTestBase):
    def test_legacy_seed_has_stale_range_but_real_reading_outside(self):
        snap = self.store.current()
        evening = self.seg(snap, "晚班")
        # manifest 声称晚班范围 [3.6, 6.0]，CSV 里 R0008 实际是 7.1
        self.assertEqual((evening.min_value, evening.max_value), (3.6, 6.0))
        record = self.store.get_record("R0008")
        self.assertEqual(record["vibration"], 7.1)

    def test_query_before_verify_misses_reading_due_to_pruning(self):
        # [6.5, 9.0] 与晚班声明范围不相交 → 晚班被剪枝，R0008 漏查
        result = self.store.query(6.5, 9.0)
        self.assertIn("晚班", [s["name"] for s in result.skipped_segments])
        self.assertNotIn("R0008", {h["record_id"] for h in result.hits})
        self.assertEqual(result.forced_segments, [])

    def test_verify_lists_out_of_range_evidence_and_disables_pruning(self):
        audit = self.store.verify_shift("晚班")
        self.assertEqual(audit["version"], 1)
        self.assertTrue(audit["still_current"])
        self.assertEqual(audit["action"], "disabled")
        self.assertTrue(audit["pruning_disabled"])
        self.assertEqual(len(audit["violations"]), 1)
        evidence = audit["violations"][0]
        self.assertEqual(evidence["record_id"], "R0008")
        self.assertEqual(evidence["row_number"], 4)
        self.assertEqual(evidence["vibration"], 7.1)
        self.assertEqual(evidence["declared_range"], [3.6, 6.0])
        # 状态已持久化
        with open(os.path.join(self.data_root, "pruning_disabled.json"), encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["version"], 1)
        self.assertIn("evening.csv", persisted["disabled_files"])

    def test_query_after_verify_opens_disjoint_segment_and_hits(self):
        self.store.verify_shift("晚班")
        result = self.store.query(6.5, 9.0)
        # 晚班不再出现在剪枝列表，而是强制打开
        self.assertNotIn("晚班", [s["name"] for s in result.skipped_segments])
        self.assertEqual([s["name"] for s in result.forced_segments], ["晚班"])
        self.assertTrue(any(p.endswith("evening.csv") for p in result.opened_files))
        self.assertIn("R0008", {h["record_id"] for h in result.hits})
        # 其他班次照常剪枝：白班范围 [2.4,6.2] 与 [6.5,9.0] 不相交，仍被剪
        self.assertIn("白班", [s["name"] for s in result.skipped_segments])

    def test_verify_clean_segment_changes_nothing(self):
        # 白班 manifest 与 CSV 一致
        audit = self.store.verify_shift("白班")
        self.assertEqual(audit["violations"], [])
        self.assertEqual(audit["action"], "unchanged")
        self.assertFalse(audit["pruning_disabled"])
        self.assertFalse(os.path.exists(os.path.join(self.data_root, "pruning_disabled.json")))
        result = self.store.query(6.5, 9.0)
        self.assertIn("白班", [s["name"] for s in result.skipped_segments])

    def test_repeat_verify_is_idempotent(self):
        first = self.store.verify_shift("晚班")
        second = self.store.verify_shift("晚班")
        self.assertEqual(first["action"], "disabled")
        self.assertEqual(second["action"], "unchanged")  # 已停用，不重复变更
        self.assertTrue(second["pruning_disabled"])
        result = self.store.query(6.5, 9.0)
        self.assertEqual([s["name"] for s in result.forced_segments], ["晚班"])

    def test_verify_unknown_shift_raises(self):
        with self.assertRaises(ShiftNotFound):
            self.store.verify_shift("不存在的班")

    def test_verify_read_failure_keeps_query_strategy(self):
        evening = self.seg(self.store.current(), "晚班")
        original_read_csv = self.store._read_csv

        def flaky_read(path):
            if path == evening.path:
                raise OSError("模拟磁盘读取失败")
            return original_read_csv(path)

        self.store._read_csv = flaky_read
        with self.assertRaises(SegmentReadError):
            self.store.verify_shift("晚班")
        self.store._read_csv = original_read_csv
        # 没有任何停用状态落盘，查询策略照旧：晚班依旧被剪枝
        self.assertFalse(os.path.exists(os.path.join(self.data_root, "pruning_disabled.json")))
        result = self.store.query(6.5, 9.0)
        self.assertIn("晚班", [s["name"] for s in result.skipped_segments])
        self.assertEqual(result.forced_segments, [])

    def test_disabled_pruning_survives_restart_without_version_change(self):
        self.store.verify_shift("晚班")
        # 模拟重启：同数据卷重新构造 store（CURRENT 仍指向 v1）
        reopened = SnapshotStore(self.data_root)
        self.assertEqual(reopened.current().version, 1)
        self.assertIn("evening.csv", reopened.pruning_disabled_filenames())
        result = reopened.query(6.5, 9.0)
        self.assertEqual([s["name"] for s in result.forced_segments], ["晚班"])
        self.assertIn("R0008", {h["record_id"] for h in result.hits})

    def test_correction_publishes_new_version_and_resets_pruning(self):
        self.store.verify_shift("晚班")
        info = self.store.correct("R0001", 2.5)
        self.assertEqual(info["version"], 2)
        # 新版 manifest 重算，剪枝恢复照常
        self.assertEqual(self.store.pruning_disabled_filenames(), frozenset())
        with open(os.path.join(self.data_root, "pruning_disabled.json"), encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["disabled_files"], [])
        result = self.store.query(6.5, 9.0)
        # 晚班新版范围 [3.6,7.1] 与 [6.5,9.0] 相交，正常参与过滤（非强制）
        self.assertEqual(result.forced_segments, [])
        self.assertIn("晚班", [s["name"] for s in result.considered_segments])

    def test_restart_after_new_version_does_not_restore_stale_disable(self):
        self.store.verify_shift("晚班")
        self.store.correct("R0001", 2.5)  # 发布 v2，停用作废
        reopened = SnapshotStore(self.data_root)
        self.assertEqual(reopened.current().version, 2)
        self.assertEqual(reopened.pruning_disabled_filenames(), frozenset())

    def test_corrupt_pruning_state_file_is_ignored_on_restart(self):
        self.store.verify_shift("晚班")
        with open(os.path.join(self.data_root, "pruning_disabled.json"), "w", encoding="utf-8") as f:
            f.write("{损坏的 JSON")
        reopened = SnapshotStore(self.data_root)
        self.assertEqual(reopened.pruning_disabled_filenames(), frozenset())
        # 服务仍可正常查询
        result = reopened.query(0.0, 100.0)
        self.assertEqual(len(result.hits), 12)


class VerifyCorrectionInterleaveTests(LegacyStoreTestBase):
    def test_correction_published_during_verify_keeps_old_evidence_and_old_policy(self):
        # 让核查读取 CSV 变慢，在读取期间插入一次更正发布
        original_read_csv = self.store._read_csv
        started = threading.Event()
        release = threading.Event()

        def slow_read(path):
            if path.endswith("evening.csv"):
                started.set()
                release.wait(timeout=5)
            return original_read_csv(path)

        self.store._read_csv = slow_read
        audit_box: dict = {}

        def worker_verify():
            audit_box["result"] = self.store.verify_shift("晚班")

        tv = threading.Thread(target=worker_verify)
        tv.start()
        self.assertTrue(started.wait(timeout=5))
        # 核查进行中：查询照常完成
        concurrent = self.store.query(6.5, 9.0)
        self.assertEqual(concurrent.version, 1)
        # 更正先发布 v2（新版晚班范围重算为 [3.6, 7.1]）
        info = self.store.correct("R0001", 2.5)
        self.assertEqual(info["version"], 2)
        release.set()
        tv.join()

        audit = audit_box["result"]
        # 仍返回核查的版号 v1 与证据
        self.assertEqual(audit["version"], 1)
        self.assertEqual(audit["current_version"], 2)
        self.assertFalse(audit["still_current"])
        self.assertEqual(audit["action"], "stale_version")
        self.assertFalse(audit["pruning_disabled"])
        self.assertEqual(audit["violations"][0]["record_id"], "R0008")
        # 新版查询策略照旧：无强制打开段
        result = self.store.query(6.5, 9.0)
        self.assertEqual(result.version, 2)
        self.assertEqual(result.forced_segments, [])
        self.assertEqual(self.store.pruning_disabled_filenames(), frozenset())

    def test_verify_finishes_first_then_correction_resets_disable(self):
        audit = self.store.verify_shift("晚班")
        self.assertTrue(audit["pruning_disabled"])
        # 停用生效期间查询强制打开晚班
        forced = self.store.query(6.5, 9.0)
        self.assertIn("R0008", {h["record_id"] for h in forced.hits})
        # 之后更正发布，停用随换版作废
        self.store.correct("R0002", 3.2)
        self.assertEqual(self.store.pruning_disabled_filenames(), frozenset())
        self.assertEqual(self.store.current().version, 2)

    def test_queries_keep_working_throughout_verify(self):
        errors: list[str] = []

        def worker_queries():
            for _ in range(30):
                try:
                    r = self.store.query(6.5, 9.0)
                    if r.version not in (1, 2):
                        errors.append("出现意外版本")
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc))

        tq = threading.Thread(target=worker_queries)
        tq.start()
        self.store.verify_shift("晚班")
        self.store.correct("R0003", 4.8)
        tq.join()
        self.assertEqual(errors, [])


class VerifyHttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        write_legacy_seed(self.data_root, version=1)
        app = create_app(data_root=self.data_root)
        self.client = app.test_client()

    def test_verify_endpoint_disables_and_query_reports_forced_segment(self):
        resp = self.client.get("/api/query?low=6.5&high=9.0")
        data = resp.get_json()
        self.assertIn("晚班", [s["name"] for s in data["skipped_segments"]])
        self.assertNotIn("R0008", {h["record_id"] for h in data["hits"]})

        resp = self.client.post("/api/verify", json={"shift": "晚班"})
        self.assertEqual(resp.status_code, 200)
        audit = resp.get_json()
        self.assertEqual(audit["version"], 1)
        self.assertEqual(audit["violations"][0]["record_id"], "R0008")
        self.assertTrue(audit["pruning_disabled"])

        resp = self.client.get("/api/query?low=6.5&high=9.0")
        data = resp.get_json()
        self.assertEqual([s["name"] for s in data["forced_segments"]], ["晚班"])
        self.assertIn("R0008", {h["record_id"] for h in data["hits"]})
        # 白班仍照常剪枝
        self.assertIn("白班", [s["name"] for s in data["skipped_segments"]])

        resp = self.client.get("/api/segments")
        segments = {s["name"]: s for s in resp.get_json()["segments"]}
        self.assertTrue(segments["晚班"]["pruning_disabled"])
        self.assertIn("R0008", segments["晚班"]["pruning_reason"])
        self.assertFalse(segments["白班"]["pruning_disabled"])

    def test_verify_endpoint_missing_shift_and_unknown_shift(self):
        resp = self.client.post("/api/verify", json={})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/verify", json={"shift": "未知班"})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["kind"], "shift_not_found")

    def test_verify_endpoint_read_error_returns_500_and_policy_unchanged(self):
        # 用不可读路径模拟读文件失败：把晚班 CSV 改成目录，open 即失败
        seg = self.client.get("/api/segments").get_json()
        evening_path = next(s["path"] for s in seg["segments"] if s["name"] == "晚班")
        os.replace(evening_path, evening_path + ".bak")
        os.mkdir(evening_path)
        try:
            resp = self.client.post("/api/verify", json={"shift": "晚班"})
            self.assertEqual(resp.status_code, 500)
            self.assertEqual(resp.get_json()["kind"], "segment_read_error")
        finally:
            os.rmdir(evening_path)
            os.replace(evening_path + ".bak", evening_path)
        # 策略照旧：晚班仍被正常剪枝
        resp = self.client.get("/api/query?low=6.5&high=9.0")
        self.assertIn("晚班", [s["name"] for s in resp.get_json()["skipped_segments"]])

    def test_verify_then_correct_via_api_resets_disable(self):
        self.client.post("/api/verify", json={"shift": "晚班"})
        resp = self.client.post("/api/correct", json={"record_id": "R0001", "new_value": 2.5})
        self.assertEqual(resp.status_code, 200)
        seg = self.client.get("/api/segments").get_json()
        self.assertFalse(any(s["pruning_disabled"] for s in seg["segments"]))
        q = self.client.get("/api/query?low=6.5&high=9.0").get_json()
        self.assertEqual(q["forced_segments"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
