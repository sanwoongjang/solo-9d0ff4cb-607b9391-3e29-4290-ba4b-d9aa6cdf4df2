"""内置样例数据：按班次分段的风机振动记录 CSV。

每个班次一个 CSV 段文件，记录号全局唯一。首次启动且数据目录为空时，
由 :func:`write_seed` 写入第 1 版数据。
"""
from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from typing import List, Tuple

COLUMNS = ["record_id", "shift", "vibration", "note"]

# (班次名, 段文件名, [(记录号, 振动值 mm/s, 备注), ...])
SEGMENTS: List[Tuple[str, str, List[Tuple[str, float, str]]]] = [
    (
        "白班",
        "day.csv",
        [
            ("R0001", 2.4, "冷却风机A 日间巡检"),
            ("R0002", 3.1, "排风机B 日间巡检"),
            ("R0003", 4.7, "送风机C 日间巡检"),
            ("R0004", 6.2, "引风机D 日间巡检"),
        ],
    ),
    (
        "晚班",
        "evening.csv",
        [
            ("R0005", 3.6, "冷却风机A 晚间巡检"),
            ("R0006", 4.2, "排风机B 晚间巡检"),
            ("R0007", 5.5, "送风机C 晚间巡检"),
            ("R0008", 7.1, "引风机D 晚间巡检"),
        ],
    ),
    (
        "夜班",
        "night.csv",
        [
            ("R0009", 5.9, "冷却风机A 夜间巡检"),
            ("R0010", 6.8, "排风机B 夜间巡检"),
            ("R0011", 8.3, "送风机C 夜间巡检"),
            ("R0012", 9.1, "引风机D 夜间巡检"),
        ],
    ),
]


def _version_dir(data_root: str, version: int) -> str:
    return os.path.join(data_root, "versions", f"v{version:06d}")


def write_seed(data_root: str, version: int = 1) -> str:
    """在数据目录下写入一版完整样例，并原子发布 CURRENT 指针。"""
    vdir = _version_dir(data_root, version)
    if os.path.exists(vdir):
        raise FileExistsError(f"版本目录已存在: {vdir}")
    os.makedirs(vdir, exist_ok=True)

    manifest_segments = []
    for shift_name, filename, rows in SEGMENTS:
        path = os.path.join(vdir, filename)
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS)
            writer.writeheader()
            for record_id, vibration, note in rows:
                writer.writerow(
                    {
                        "record_id": record_id,
                        "shift": shift_name,
                        "vibration": str(vibration),
                        "note": note,
                    }
                )
        values = [row[1] for row in rows]
        manifest_segments.append(
            {
                "name": shift_name,
                "filename": filename,
                "min_value": min(values),
                "max_value": max(values),
                "record_count": len(rows),
            }
        )

    manifest = {
        "version": version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "segments": manifest_segments,
    }
    with open(os.path.join(vdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    # CURRENT 指针原子替换
    tmp_current = os.path.join(data_root, f".CURRENT.tmp.{os.getpid()}")
    with open(tmp_current, "w", encoding="utf-8") as f:
        f.write(str(version))
    os.replace(tmp_current, os.path.join(data_root, "CURRENT"))
    return vdir


# 接手旧数据卷场景：旧工具写出的 manifest 段范围已与 CSV 实际读数脱节。
# CSV 内容与正常播种完全一致，仅晚班 manifest 保留了过期的 min/max
# （实际 R0008=7.1 已超出声明上限 6.0），用于演示"剪枝漏掉实际读数"。
LEGACY_STALE_RANGES = {
    "晚班": {"min_value": 3.6, "max_value": 6.0},
}


def write_legacy_seed(data_root: str, version: int = 1) -> str:
    """写入一版"遗留数据卷"样例：CSV 正常，但晚班 manifest 范围过期。

    与 :func:`write_seed` 写出的 CSV 逐字节一致，差异仅在晚班
    ``manifest.json`` 的 ``min_value/max_value`` 不可信，
    用于段范围核查（:meth:`SnapshotStore.verify_shift`）演示。
    """
    vdir = _version_dir(data_root, version)
    if os.path.exists(vdir):
        raise FileExistsError(f"版本目录已存在: {vdir}")
    os.makedirs(vdir, exist_ok=True)

    manifest_segments = []
    for shift_name, filename, rows in SEGMENTS:
        path = os.path.join(vdir, filename)
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS)
            writer.writeheader()
            for record_id, vibration, note in rows:
                writer.writerow(
                    {
                        "record_id": record_id,
                        "shift": shift_name,
                        "vibration": str(vibration),
                        "note": note,
                    }
                )
        values = [row[1] for row in rows]
        stale = LEGACY_STALE_RANGES.get(shift_name)
        manifest_segments.append(
            {
                "name": shift_name,
                "filename": filename,
                # 旧 manifest 的范围可能说谎：记录数仍准确，min/max 却过期
                "min_value": stale["min_value"] if stale else min(values),
                "max_value": stale["max_value"] if stale else max(values),
                "record_count": len(rows),
            }
        )

    manifest = {
        "version": version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": "legacy_seed",
        "note": "接手的旧数据卷：晚班 manifest 段范围过期，需核查后决定是否停用剪枝",
        "segments": manifest_segments,
    }
    with open(os.path.join(vdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    tmp_current = os.path.join(data_root, f".CURRENT.tmp.{os.getpid()}")
    with open(tmp_current, "w", encoding="utf-8") as f:
        f.write(str(version))
    os.replace(tmp_current, os.path.join(data_root, "CURRENT"))
    return vdir
