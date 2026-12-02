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
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional

from .sample_data import COLUMNS, write_legacy_seed, write_seed

# 剪枝停用状态的持久化文件（位于数据卷根目录，与 CURRENT 平级）。
# 停用按"核查时的版本号 + 段文件名"记录；重启后重新载入，换版（更正发布）即作废。
PRUNING_STATE_FILENAME = "pruning_disabled.json"


class StoreError(Exception):
    """存储层基础异常。"""


class RecordNotFound(StoreError):
    """更正的记录号在当前版本中不存在。"""


class InvalidVibration(StoreError):
    """更正的读数不是有效数字。"""


class SimulatedFailure(StoreError):
    """按请求模拟的更正失败。"""


class ShiftNotFound(StoreError):
    """核查的班次（段）在当前版本中不存在。"""


class SegmentReadError(StoreError):
    """核查时读取段 CSV 失败；此时不改动任何查询策略。"""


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
class PruningState:
    """剪枝停用状态：仅对 ``version`` 这一版中 ``disabled_files`` 列出的段生效。

    引用整体不可变；停用/换版时整体替换，查询线程无需加锁即可安全读取。
    """

    version: int
    disabled_files: FrozenSet[str] = frozenset()
    # 段文件名 → 停用原因（核查证据），便于页面与审计追溯
    reasons: Dict[str, str] = field(default_factory=dict)

    def is_disabled(self, seg: Segment, version: int) -> bool:
        """该段在指定版本上是否已停用剪枝（停用后即使不相交也必须打开）。"""
        return self.version == version and seg.filename in self.disabled_files


EMPTY_PRUNING = PruningState(version=0, disabled_files=frozenset(), reasons={})


@dataclass(frozen=True)
class QueryResult:
    version: int
    low: float
    high: float
    hits: List[Dict[str, Any]]
    opened_files: List[str]
    skipped_segments: List[Dict[str, float]]
    considered_segments: List[Dict[str, float]]
    # 因停用剪枝而被强制打开的段（其 min/max 与查询区间本不相交）
    forced_segments: List[Dict[str, float]]


class SnapshotStore:
    def __init__(self, data_root: str) -> None:
        self.data_root = os.path.abspath(data_root)
        self._lock = threading.Lock()
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        if not os.path.exists(os.path.join(self.data_root, "CURRENT")):
            # 正常播种可信样例；显式要求时播种"旧数据卷"遗留样例（manifest 范围过期）
            if os.environ.get("VIBRATION_LEGACY_SEED", "").strip().lower() in {"1", "true", "yes"}:
                write_legacy_seed(self.data_root, version=1)
            else:
                write_seed(self.data_root, version=1)
        self._snapshot = self._load_snapshot(self._read_current_version())
        self._pruning = self._load_pruning_state(self._snapshot.version)

    # ------------------------------------------------------------------ 内部
    def _read_current_version(self) -> int:
        with open(os.path.join(self.data_root, "CURRENT"), "r", encoding="utf-8") as f:
            return int(f.read().strip())

    @property
    def _pruning_state_path(self) -> str:
        return os.path.join(self.data_root, PRUNING_STATE_FILENAME)

    def _load_pruning_state(self, current_version: int) -> PruningState:
        """重启后恢复剪枝停用状态。

        文件缺失/损坏一律按"无停用"处理，绝不阻塞启动；状态里记录的版本号
        与当前版不一致时（未换版重启不会发生），停用记录整体作废。
        """
        path = self._pruning_state_path
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            version = int(payload["version"])
            disabled = frozenset(str(name) for name in payload.get("disabled_files", []))
            reasons = {
                str(k): str(v) for k, v in (payload.get("reasons") or {}).items()
            }
        except (FileNotFoundError, KeyError, ValueError, TypeError, json.JSONDecodeError):
            return EMPTY_PRUNING
        if version != current_version:
            # 已换版：旧停用记录不再适用（正常换版时该文件会被直接重置）
            return EMPTY_PRUNING
        return PruningState(
            version=version,
            disabled_files=disabled,
            reasons={k: v for k, v in reasons.items() if k in disabled},
        )

    def _write_pruning_state(self, state: PruningState) -> None:
        """原子落盘剪枝停用状态（调用方须持有写锁）。"""
        payload = {
            "version": state.version,
            "disabled_files": sorted(state.disabled_files),
            "reasons": state.reasons,
        }
        tmp_path = os.path.join(
            self.data_root, f".{PRUNING_STATE_FILENAME}.tmp.{os.getpid()}"
        )
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self._pruning_state_path)

    def _reset_pruning_state(self) -> None:
        """更正发布新版本后停用状态作废（调用方须持有写锁）。"""
        self._pruning = EMPTY_PRUNING
        self._write_pruning_state(EMPTY_PRUNING)

    def pruning_disabled_filenames(self) -> FrozenSet[str]:
        """当前版本上已停用剪枝的段文件名集合（快照式读取，无需加锁）。"""
        state, snap = self._pruning, self._snapshot
        if state.version != snap.version:
            return frozenset()
        return state.disabled_files

    def pruning_reason(self, filename: str) -> Optional[str]:
        state, snap = self._pruning, self._snapshot
        if state.version != snap.version:
            return None
        return state.reasons.get(filename)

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

        已被核查停用剪枝的段（见 :meth:`verify_shift`）即使其 min/max 与区间
        不相交也强制打开，避免"段范围说谎"时漏掉实际读数；其他班次照常剪枝。
        """
        if low > high:
            raise StoreError("查询下限不得大于上限")
        snap = self._snapshot  # 整次查询固定同一版
        pruning = self._pruning  # 同一时刻的停用状态，引用不可变
        hits: List[Dict[str, Any]] = []
        opened_files: List[str] = []
        skipped: List[Dict[str, float]] = []
        considered: List[Dict[str, float]] = []
        forced: List[Dict[str, float]] = []

        for seg in snap.segments:
            disabled = pruning.is_disabled(seg, snap.version)
            seg_info = {
                "name": seg.name,
                "filename": seg.filename,
                "min_value": seg.min_value,
                "max_value": seg.max_value,
                "pruning_disabled": disabled,
            }
            if seg.disjoint(low, high):
                if not disabled:
                    skipped.append(seg_info)
                    continue
                # 剪枝已停用：范围不相交也要读该文件
                forced.append(seg_info)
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
            forced_segments=forced,
        )

    # ------------------------------------------------------------------ 核查
    def _find_segment(self, snap: Snapshot, shift: str) -> Segment:
        for seg in snap.segments:
            if seg.name == shift or seg.filename == shift:
                return seg
        raise ShiftNotFound(
            f"当前版本 v{snap.version} 中找不到班次/段 {shift!r}，"
            f"可选：{', '.join(s.name for s in snap.segments)}"
        )

    def audit_shift(self, shift: str) -> Dict[str, Any]:
        """只读核查：用同一版清单（manifest 段范围）和 CSV 逐行比对。

        找出读数落在该段声明 min/max 之外的记录。核查期间不持写锁、
        不修改任何状态，查询与更正可照常完成。读文件失败抛
        :class:`SegmentReadError`，查询策略保持不变。
        """
        snap = self._snapshot
        seg = self._find_segment(snap, shift)
        try:
            rows = self._read_csv(seg.path)
        except OSError as exc:
            raise SegmentReadError(
                f"核查读取段文件失败（{seg.name} {seg.path}）：{exc}；"
                "本次未改动任何查询策略，剪枝照旧。"
            ) from exc

        violations: List[Dict[str, Any]] = []
        for index, row in enumerate(rows, start=1):
            try:
                value = float(row["vibration"])
            except (TypeError, ValueError) as exc:
                raise SegmentReadError(
                    f"段文件 {seg.path} 第 {index} 行读数无法解析："
                    f"{row.get('vibration')!r}（{exc}）；本次未改动任何查询策略。"
                ) from exc
            if value < seg.min_value or value > seg.max_value:
                violations.append(
                    {
                        "record_id": row["record_id"],
                        "row_number": index,
                        "vibration": value,
                        "segment": seg.name,
                        "declared_range": [seg.min_value, seg.max_value],
                    }
                )
        return {
            "version": snap.version,
            "shift": seg.name,
            "filename": seg.filename,
            "path": seg.path,
            "declared_min": seg.min_value,
            "declared_max": seg.max_value,
            "record_count": len(rows),
            "violations": violations,
        }

    def verify_shift(self, shift: str) -> Dict[str, Any]:
        """核查班次并在满足条件时停用该班次的剪枝。

        规则：
        * 找到范围外读数且**核查的版本仍为当前版** → 停用该段剪枝并持久化；
        * 核查期间更正先发布（版本已变）→ 不动策略，仍返回核查版号与证据，
          新版查询照旧（新版 manifest 已由全量行重算，剪枝照旧）；
        * 未发现范围外读数 → 不变更任何状态。
        """
        audit = self.audit_shift(shift)  # 只读、无锁
        audited_version = audit["version"]
        filename = audit["filename"]
        violations = audit["violations"]

        with self._lock:
            current = self._snapshot
            still_current = current.version == audited_version
            current_seg = next(
                (s for s in current.segments if s.filename == filename), None
            )
            previously_disabled = (
                still_current
                and current_seg is not None
                and self._pruning.is_disabled(current_seg, current.version)
            )

            action = "unchanged"
            if violations and still_current:
                disabled = set(self._pruning.disabled_files)
                reasons = dict(self._pruning.reasons)
                disabled.add(filename)
                sample = ", ".join(
                    f"{v['record_id']}={v['vibration']}" for v in violations
                )
                reasons[filename] = (
                    f"v{audited_version} 核查发现 {len(violations)} 条读数超出声明范围 "
                    f"[{audit['declared_min']}, {audit['declared_max']}]：{sample}"
                )
                new_state = PruningState(
                    version=current.version,
                    disabled_files=frozenset(disabled),
                    reasons=reasons,
                )
                self._write_pruning_state(new_state)
                self._pruning = new_state
                action = "unchanged" if previously_disabled else "disabled"
            elif violations and not still_current:
                action = "stale_version"

        audit["current_version"] = self._snapshot.version
        audit["still_current"] = still_current
        audit["pruning_disabled"] = bool(violations) and still_current
        audit["action"] = action
        return audit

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
                # 换版即新版本：新版 manifest 由全量行重算，剪枝恢复照常；
                # 旧版的剪枝停用记录作废并落盘，重启后同样按新版查询。
                self._reset_pruning_state()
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
