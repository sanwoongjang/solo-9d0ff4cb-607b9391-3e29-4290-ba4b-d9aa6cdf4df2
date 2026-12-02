"""Flask 应用工厂与 HTTP 路由。

页面服务与 JSON API 共用同一个 :class:`~app.store.SnapshotStore` 实例。
"""
from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from .store import (
    InvalidVibration,
    RecordNotFound,
    SegmentReadError,
    ShiftNotFound,
    SimulatedFailure,
    SnapshotStore,
    StoreError,
)


def create_app(data_root: str | None = None) -> Flask:
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(
        __name__,
        template_folder=os.path.join(base_dir, "templates"),
        static_folder=os.path.join(base_dir, "static"),
    )
    data_root = data_root or os.environ.get(
        "VIBRATION_DATA_ROOT", os.path.join(os.getcwd(), "data")
    )
    store = SnapshotStore(data_root)
    app.extensions["vibration_store"] = store

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/api/segments")
    def api_segments():
        """返回当前版本的全部段及其当前 min/max 与剪枝停用状态。"""
        snap = store.current()
        disabled = store.pruning_disabled_filenames()
        return jsonify(
            {
                "version": snap.version,
                "segments": [
                    {
                        "name": s.name,
                        "filename": s.filename,
                        "min_value": s.min_value,
                        "max_value": s.max_value,
                        "record_count": s.record_count,
                        "path": s.path,
                        "pruning_disabled": s.filename in disabled,
                        "pruning_reason": store.pruning_reason(s.filename),
                    }
                    for s in snap.segments
                ],
            }
        )

    @app.get("/api/query")
    def api_query():
        try:
            low = float(request.args.get("low", ""))
            high = float(request.args.get("high", ""))
        except (TypeError, ValueError):
            return jsonify({"error": "区间上下限必须是数字"}), 400
        try:
            result = store.query(low, high)
        except StoreError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(
            {
                "version": result.version,
                "low": result.low,
                "high": result.high,
                "hits": result.hits,
                "opened_files": result.opened_files,
                "skipped_segments": result.skipped_segments,
                "considered_segments": result.considered_segments,
                "forced_segments": result.forced_segments,
            }
        )

    @app.get("/api/records/<record_id>")
    def api_record(record_id: str):
        record = store.get_record(record_id)
        if record is None:
            return jsonify({"error": f"找不到记录 {record_id}"}), 404
        return jsonify({"version": store.current().version, "record": record})

    @app.post("/api/correct")
    def api_correct():
        payload = request.get_json(silent=True) or {}
        record_id = payload.get("record_id", "")
        new_value = payload.get("new_value")
        simulate_failure = bool(payload.get("simulate_failure", False))
        try:
            result = store.correct(record_id, new_value, simulate_failure)
        except InvalidVibration as exc:
            return jsonify({"error": str(exc), "kind": "invalid_vibration"}), 400
        except RecordNotFound as exc:
            return jsonify({"error": str(exc), "kind": "record_not_found"}), 404
        except SimulatedFailure as exc:
            # 模拟失败按 500 返回，语义上代表"更正未生效"
            return jsonify({"error": str(exc), "kind": "simulated_failure"}), 500
        except StoreError as exc:
            return jsonify({"error": str(exc), "kind": "store_error"}), 400
        return jsonify(result)

    @app.post("/api/verify")
    def api_verify():
        """段范围核查：同版 manifest 与 CSV 比对，必要时停用该班次剪枝。"""
        payload = request.get_json(silent=True) or {}
        shift = str(payload.get("shift", "")).strip()
        if not shift:
            return jsonify({"error": "请选择要核查的班次", "kind": "missing_shift"}), 400
        try:
            result = store.verify_shift(shift)
        except ShiftNotFound as exc:
            return jsonify({"error": str(exc), "kind": "shift_not_found"}), 404
        except SegmentReadError as exc:
            # 读文件失败：提示原因，查询策略照旧（状态未做任何改动）
            return jsonify({"error": str(exc), "kind": "segment_read_error"}), 500
        return jsonify(result)

    return app
