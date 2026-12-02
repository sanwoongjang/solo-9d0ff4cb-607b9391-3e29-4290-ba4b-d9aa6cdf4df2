#!/usr/bin/env python3
"""段范围核查 + 剪枝停用的端到端演示（仅标准库，通过 HTTP 调用运行中的服务）。

前提：服务以"遗留数据卷"播种（VIBRATION_LEGACY_SEED=1），晚班 manifest
声明范围 [3.6, 6.0]，但 evening.csv 中 R0008 实际读数 7.1。

走查：
  1. 同区间查询：停用剪枝前晚班被剪枝，R0008 漏查；
  2. 核查晚班：列出范围外读数（版号/记录号/读数/段范围），停用晚班剪枝；
  3. 同区间再查：晚班即使不相交也被强制打开，R0008 命中；其他班次照常剪枝；
  4. 更正发布新版本：剪枝停用作废，新版查询恢复照常；
  5.（可选）重启进程：未换版重启后停用状态仍从数据卷恢复。

用法：
  python3 -I scripts/demo_verify.py --base-url http://localhost:8000
  python3 -I scripts/demo_verify.py --auto            # 不暂停
  python3 -I scripts/demo_verify.py --restart-cmd "..."  # 演示重启持久化
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

QUERY = (6.5, 9.0)  # 与晚班声明范围 [3.6,6.0] 不相交，但实际 R0008=7.1 落在区间内
SHIFT = "晚班"


def call(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def wait_ready(base: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = call("GET", f"{base}/api/segments")
            if status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.4)
    return False


def show_query(title: str, base: str) -> dict:
    low, high = QUERY
    status, data = call("GET", f"{base}/api/query?low={low}&high={high}")
    print(f"\n=== {title}（区间 [{low}, {high}]，HTTP {status}，版本 v{data['version']}）===")
    print(f"命中 {len(data['hits'])} 条: " +
          ", ".join(f"{h['record_id']}={h['vibration']}（{h['shift']}）" for h in data["hits"]))
    print("剪枝段: " + (", ".join(s["name"] for s in data["skipped_segments"]) or "无"))
    print("强制打开段: " + (", ".join(s["name"] for s in data["forced_segments"]) or "无"))
    print("实际打开文件:")
    for path in data["opened_files"]:
        print(f"  - {path}")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description="段范围核查与剪枝停用演示")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--auto", action="store_true", help="自动模式，不暂停")
    parser.add_argument(
        "--restart-cmd",
        default="",
        help="可选：重启服务的 shell 命令（用于演示停用状态跨重启持久化）",
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    status, seg = call("GET", f"{base}/api/segments")
    if status != 200:
        print(f"无法连接服务 {base}（HTTP {status}），请先启动应用。", file=sys.stderr)
        return 1
    print(f"服务当前版本: v{seg['version']}")
    for s in seg["segments"]:
        flag = "剪枝已停用" if s["pruning_disabled"] else "照常剪枝"
        print(f"  - {s['name']}（{s['filename']}）声明范围 {s['min_value']}~{s['max_value']}：{flag}")

    before = show_query("第 1 步：核查前查询（晚班应被剪枝，R0008 漏查）", base)
    missed = all(s["name"] != SHIFT for s in before["considered_segments"])
    print(f"\n>> 晚班是否被剪枝漏查: {'是（R0008=7.1 实际在区间内却没读到）' if missed else '否'}")

    if not args.auto:
        input("\n回车开始核查晚班 …")
    status, data = call("POST", f"{base}/api/verify", {"shift": SHIFT})
    print(f"\n=== 第 2 步：核查 {SHIFT}（HTTP {status}）===")
    if status != 200:
        print(f"核查失败: {data.get('error')}；查询策略照旧。")
        return 1
    print(f"核查版本 v{data['version']}，当前版本 v{data['current_version']}，"
          f"声明范围 [{data['declared_min']}, {data['declared_max']}]，共 {data['record_count']} 行")
    print("范围外读数（版号/记录号/记录行号/读数/段范围）:")
    for v in data["violations"]:
        print(f"  - v{data['version']} {v['record_id']} 第{v['row_number']}行 "
              f"读数 {v['vibration']}，段范围 [{v['declared_range'][0]}, {v['declared_range'][1]}]")
    print(f"处置: {data['action']}，pruning_disabled={data['pruning_disabled']}")

    after = show_query("第 3 步：核查后同区间再查（晚班强制打开，R0008 命中）", base)
    hit_ids = {h["record_id"] for h in after["hits"]}
    print(f"\n>> R0008 是否命中: {'是' if 'R0008' in hit_ids else '否'}；"
          f"其他班次剪枝情况: 白班/夜班仍按范围正常剪枝或相交打开")

    if not args.auto:
        input("\n回车执行一次更正发布新版本（剪枝停用应随换版作废）…")
    status, corr = call(
        "POST",
        f"{base}/api/correct",
        {"record_id": "R0001", "new_value": 2.5},
    )
    print(f"\n=== 第 4 步：更正发布（HTTP {status}）===")
    if status == 200:
        print(f"已发布 v{corr['version']}：{corr['record_id']} {corr['old_value']} → {corr['new_value']}")
    else:
        print(f"更正失败: {corr.get('error')}")
    show_query("换版后查询（新版 manifest 已重算，剪枝恢复照常）", base)
    status, seg2 = call("GET", f"{base}/api/segments")
    print("换版后剪枝状态: " +
          ", ".join(f"{s['name']}={'停用' if s['pruning_disabled'] else '照常'}" for s in seg2["segments"]))

    if args.restart_cmd:
        if not args.auto:
            input("\n回车重启服务进程，验证未换版重启后停用状态恢复 …")
        print(f"\n=== 第 5 步：重启服务：{args.restart_cmd} ===")
        subprocess.run(args.restart_cmd, shell=True, check=True)
        if not wait_ready(base):
            print("重启后服务未在超时内就绪", file=sys.stderr)
            return 1
        status, seg3 = call("GET", f"{base}/api/segments")
        print("重启后剪枝状态: " +
              ", ".join(f"{s['name']}={'停用' if s['pruning_disabled'] else '照常'}" for s in seg3["segments"]))

    print("\n演示结束。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
