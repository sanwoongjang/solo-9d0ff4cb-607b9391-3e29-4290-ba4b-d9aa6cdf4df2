"""快照式数据存储。

核心设计：每次更正生成一个*新版本目录*（复制全部段 CSV 并改写命中的那一行），
再用原子替换的 ``CURRENT`` 指针发布版本。查询在开始时固定读取一次当前快照
（``Snapshot``），随后无论是段范围（manifest）还是实际 CSV 读数，都来自同一版本，
从而保证"每次查询的读数和段范围须来自同一版"。

并发模型（单进程多线程 / 单 gunicorn worker 多线程）：

* 查询不持写锁，固定快照后只读不可变的版本目录，更正期间照常完成；
* 更正持有写锁串行化，写新目录不触碰旧目录，最后原子发布；
* 更正失败（含模拟失败、校验失败）时清理半成品目录、不发布，旧快照与旧读数原样保留。
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .sample_data import COLUMNS, write_seed


class StoreError(Exception):
    """存储层基础异常。"""


class RecordNotFound(StoreError):
    """更正的记录号在当前版本中不存在。"""


class InvalidVibration(StoreError):
    """更正的读数不是有效数字。"""


class SimulatedFailure(StoreError):
    """按请求模拟的更正失败。"""


@dataclass(frozen=True)
class Segment:
    name: str
    filename: str
    path: str
    min_value: float
    max_value: float
    record_count: int

    def disjoint(self, low: float, high: float) -> bool:
        """该段的当前最小/最大值与查询区间是否不相交。"""
        return self.max_value < low or self.min_value > high


@dataclass(frozen=True)
class Snapshot:
    version: int
    directory: str
    segments: List[Segment]


@dataclass(frozen=True)
class QueryResult:
    version: int
    low: float
    high: float
    hits: List[Dict[str, Any]]
    opened_files: List[str]
    skipped_segments: List[Dict[str, float]]
    considered_segments: List[Dict[str, float]]


class SnapshotStore:
    def __init__(self, data_root: str) -> None:
        self.data_root = os.path.abspath(data_root)
        self._lock = threading.Lock()
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        if not os.path.exists(os.path.join(self.data_root, "CURRENT")):
            write_seed(self.data_root, version=1)
        self._snapshot = self._load_snapshot(self._read_current_version())

    # ------------------------------------------------------------------ 内部
    def _read_current_version(self) -> int:
        with open(os.path.join(self.data_root, "CURRENT"), "r", encoding="utf-8") as f:
            return int(f.read().strip())

    def _load_snapshot(self, version: int) -> Snapshot:
        vdir = os.path.join(self.data_root, "versions", f"v{version:06d}")
        with open(os.path.join(vdir, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if manifest["version"] != version:
            raise StoreError(f"manifest 版本号与目录不一致: {vdir}")
        segments = [
            Segment(
                name=item["name"],
                filename=item["filename"],
                path=os.path.join(vdir, item["filename"]),
                min_value=float(item["min_value"]),
                max_value=float(item["max_value"]),
                record_count=int(item["record_count"]),
            )
            for item in manifest["segments"]
        ]
        return Snapshot(version=version, directory=vdir, segments=segments)

    # ------------------------------------------------------------------ 只读
    def current(self) -> Snapshot:
        """返回当前不可变快照（引用原子可见，无需加锁）。"""
        return self._snapshot

    def get_record(self, record_id: str) -> Optional[Dict[str, Any]]:
        snap = self._snapshot
        for seg in snap.segments:
            for row in self._read_csv(seg.path):
                if row["record_id"] == record_id:
                    row["segment"] = seg.name
                    row["vibration"] = float(row["vibration"])
                    return row
        return None

    @staticmethod
    def _read_csv(path: str) -> List[Dict[str, str]]:
        with open(path, "r", newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def query(self, low: float, high: float) -> QueryResult:
        """振动值区间查询。

        先以当前快照中每段的 min/max 做剪枝（不相交的段根本不打开），
        再打开剩余段 CSV 逐行过滤。命中记录、实际打开文件、段范围全部来自同一快照。
        """
        if low > high:
            raise StoreError("查询下限不得大于上限")
        snap = self._snapshot  # 整次查询固定同一版
        hits: List[Dict[str, Any]] = []
        opened_files: List[str] = []
        skipped: List[Dict[str, float]] = []
        considered: List[Dict[str, float]] = []

        for seg in snap.segments:
            seg_info = {
                "name": seg.name,
                "filename": seg.filename,
                "min_value": seg.min_value,
                "max_value": seg.max_value,
            }
            if seg.disjoint(low, high):
                skipped.append(seg_info)
                continue
            considered.append(seg_info)
            opened_files.append(seg.path)
            for row in self._read_csv(seg.path):
                value = float(row["vibration"])
                if low <= value <= high:
                    hits.append(
                        {
                            "record_id": row["record_id"],
                            "shift": row["shift"],
                            "vibration": value,
                            "note": row["note"],
                            "segment": seg.name,
                        }
                    )

        hits.sort(key=lambda r: r["record_id"])
        return QueryResult(
            version=snap.version,
            low=low,
            high=high,
            hits=hits,
            opened_files=opened_files,
            skipped_segments=skipped,
            considered_segments=considered,
        )

    # ------------------------------------------------------------------ 更正
    def correct(
        self,
        record_id: str,
        new_value: Any,
        simulate_failure: bool = False,
    ) -> Dict[str, Any]:
        """按记录号更正读数，成功则发布新版本；任何失败都保留旧版本不动。"""
        try:
            new_value = float(new_value)
        except (TypeError, ValueError) as exc:
            raise InvalidVibration(f"读数必须是数字，收到: {new_value!r}") from exc

        record_id = str(record_id).strip()
        if not record_id:
            raise StoreError("记录号不能为空")

        with self._lock:
            base = self._snapshot  # 以当前最新版为基线
            old_value: Optional[float] = None
            target_file: Optional[str] = None
            target_shift: Optional[str] = None
            target_note: Optional[str] = None

            for seg in base.segments:
                for row in self._read_csv(seg.path):
                    if row["record_id"] == record_id:
                        old_value = float(row["vibration"])
                        target_file = seg.filename
                        target_shift = row["shift"]
                        target_note = row["note"]
                        break
                if target_file is not None:
                    break

            if target_file is None:
                raise RecordNotFound(f"当前版本 v{base.version} 中找不到记录 {record_id}")

            new_version = base.version + 1
            new_dir = os.path.join(
                self.data_root, "versions", f"v{new_version:06d}"
            )
            # 半成品放在临时目录，失败整体删除，绝不留下半版本
            tmp_dir = tempfile.mkdtemp(
                prefix=f".v{new_version:06d}.tmp-",
                dir=os.path.join(self.data_root, "versions"),
            )
            try:
                manifest_segments: List[Dict[str, Any]] = []
                for seg in base.segments:
                    rows = self._read_csv(seg.path)
                    new_min: Optional[float] = None
                    new_max: Optional[float] = None
                    out_path = os.path.join(tmp_dir, seg.filename)
                    with open(out_path, "w", newline="", encoding="utf-8") as f:
                        writer = csv.DictWriter(f, fieldnames=COLUMNS)
                        writer.writeheader()
                        for row in rows:
                            if row["record_id"] == record_id:
                                row = dict(row)
                                row["vibration"] = repr(new_value)
                            value = float(row["vibration"])
                            new_min = value if new_min is None else min(new_min, value)
                            new_max = value if new_max is None else max(new_max, value)
                            writer.writerow(row)
                    manifest_segments.append(
                        {
                            "name": seg.name,
                            "filename": seg.filename,
                            "min_value": new_min,
                            "max_value": new_max,
                            "record_count": len(rows),
                        }
                    )

                # 模拟失败点：文件已写好但不发布，旧版本保持完好
                if simulate_failure:
                    raise SimulatedFailure(
                        f"已按请求模拟更正失败（记录 {record_id}），未发布新版本"
                    )

                manifest = {
                    "version": new_version,
                    "created_at": None,
                    "base_version": base.version,
                    "correction": {
                        "record_id": record_id,
                        "old_value": old_value,
                        "new_value": new_value,
                        "shift": target_shift,
                        "note": target_note,
                        "simulated_failure": False,
                    },
                    "segments": manifest_segments,
                }
                from datetime import datetime, timezone

                manifest["created_at"] = datetime.now(timezone.utc).isoformat()
                tmp_manifest = os.path.join(tmp_dir, "manifest.json.tmp")
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                os.replace(tmp_manifest, os.path.join(tmp_dir, "manifest.json"))

                # 原子发布目录与指针
                os.replace(tmp_dir, new_dir)
                tmp_current = os.path.join(
                    self.data_root, f".CURRENT.tmp.{os.getpid()}"
                )
                with open(tmp_current, "w", encoding="utf-8") as f:
                    f.write(str(new_version))
                os.replace(tmp_current, os.path.join(self.data_root, "CURRENT"))

                self._snapshot = self._load_snapshot(new_version)
            except BaseException:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        return {
            "version": new_version,
            "record_id": record_id,
            "old_value": old_value,
            "new_value": new_value,
            "segment": target_shift,
        }
