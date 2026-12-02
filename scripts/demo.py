#!/usr/bin/env python3
"""内置演示脚本：走查"试查 → 暂停 → 更正/模拟失败 → 再试查"。

用法：
  python3 -I scripts/demo.py                # 交互模式，更正提交前暂停等待确认
  python3 -I scripts/demo.py --auto         # 自动模式，不暂停
  python3 -I scripts/demo.py --auto --fail  # 自动模式且模拟更正失败
  python3 -I scripts/demo.py --base-url http://localhost:8000

脚本只依赖标准库，通过 HTTP 调用运行中的服务（默认 http://localhost:8000）。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

RECORD_ID = "R0003"  # 白班，初始读数 4.7
NEW_VALUE = 5.8      # 跨入 [5.5, 6.0]；演示失败时不生效
QUERY = (5.5, 6.0)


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


def show_query(title: str, base_url: str) -> None:
    low, high = QUERY
    status, data = call("GET", f"{base_url}/api/query?low={low}&high={high}")
    print(f"\n=== {title}（区间 [{low}, {high}]，HTTP {status}）===")
    print(f"固定快照版本: v{data['version']}  命中 {len(data['hits'])} 条:")
    for hit in data["hits"]:
        print(f"  - {hit['record_id']} {hit['shift']} {hit['vibration']} mm/s")
    print("剪枝段（未打开）:")
    for seg in data["skipped_segments"]:
        print(f"  - {seg['name']} 范围 {seg['min_value']}~{seg['max_value']} 不相交")
    print("实际打开的文件:")
    for path in data["opened_files"]:
        print(f"  - {path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="风机振动复核演示")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--auto", action="store_true", help="自动模式，不暂停")
    parser.add_argument("--fail", action="store_true", help="模拟更正失败")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    status, seg = call("GET", f"{base}/api/segments")
    if status != 200:
        print(f"无法连接服务 {base}（HTTP {status}），请先启动应用。", file=sys.stderr)
        return 1
    print(f"服务当前版本: v{seg['version']}，段: " + ", ".join(s["name"] for s in seg["segments"]))

    show_query("第 1 步：更正前试查", base)

    status, data = call("GET", f"{base}/api/records/{RECORD_ID}")
    print(f"\n第 2 步：读取 {RECORD_ID} 当前值 → {data['record']['vibration']}（版本 v{data['version']}）")

    print(f"\n第 3 步：计划更正 {RECORD_ID} → {NEW_VALUE}，模拟失败={args.fail}")
    if not args.auto:
        answer = input("提交前暂停：现在可打开网页自行试查。回车提交更正，输入 n 取消: ").strip().lower()
        if answer == "n":
            print("已取消，未做任何更改。")
            return 0

    status, data = call(
        "POST",
        f"{base}/api/correct",
        {"record_id": RECORD_ID, "new_value": NEW_VALUE, "simulate_failure": args.fail},
    )
    if status == 200:
        print(f"第 4 步：更正成功，已发布 v{data['version']}："
              f"{data['record_id']} {data['old_value']} → {data['new_value']}")
    else:
        print(f"第 4 步：更正失败（HTTP {status}）：{data['error']}")
        print("        旧版本未发布替换，旧读数与旧段范围保持不变。")

    show_query("第 5 步：更正/失败后再次查询", base)

    status, seg = call("GET", f"{base}/api/segments")
    print(f"\n当前版本: v{seg['version']}，各段范围:")
    for s in seg["segments"]:
        print(f"  - {s['name']}: {s['min_value']} ~ {s['max_value']}")
    print("\n演示结束。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
