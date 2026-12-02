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
from app.store import (
    InvalidVibration,
    RecordNotFound,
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
