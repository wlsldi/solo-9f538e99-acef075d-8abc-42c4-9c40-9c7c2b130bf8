"""NUMA 准入演练台 Flask 应用。

路由：
  GET  /                        演练网页
  GET  /api/health              健康检查（Docker healthcheck 用）
  GET  /api/state               全量状态：两区余量/资源 owner、订单、回执、台账
  POST /api/reset               立即重置为样例节点（自动化演练 / 命令行用；可带 {"zones": [...]}）
  POST /api/resets              手动重置第 1 步：按目标配置列出待清订单，返回待确认清单
  POST /api/resets/<id>/confirm 手动重置第 2 步：值班员确认后生效；清单过期则 409 + 新清单
  POST /api/resets/<id>/cancel  取消待确认清单（不改动节点）
  POST /api/orders              提交 Pod 申请 {cores, hugepages, vf, policy, hold_receipt}
  POST /api/receipts/<rid>/release   放行扣住的回执
  POST /api/receipts/<rid>/reject     拒绝扣住的回执

状态保存在单个引擎实例的内存中，因此容器必须只跑 1 个 gunicorn worker
（compose/Dockerfile 已固定 -w 1，多线程处理并发请求）。
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from .numa_engine import (
    ConflictError,
    NotFoundError,
    NumaDrillEngine,
    ResetPlanStale,
    ValidationError,
)

app = Flask(__name__)
engine = NumaDrillEngine()


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify(ok=True, service="numa-admission-drill")


@app.get("/api/state")
def get_state():
    return jsonify(engine.snapshot())


@app.post("/api/reset")
def reset_node():
    data = request.get_json(silent=True)
    config = None
    if isinstance(data, dict):
        config = data.get("zones")
    elif isinstance(data, list):
        config = data
    try:
        engine.reset(config)
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, state=engine.snapshot())


def _reset_target_config(data):
    """从手动重置请求体解析目标配置（None=样例配置）。"""
    if isinstance(data, dict):
        return data.get("zones")
    if isinstance(data, list):
        return data
    return None


@app.post("/api/resets")
def prepare_reset():
    """手动重置第 1 步：列出目标配置与将被清掉的待回执单、已准入单。"""
    data = request.get_json(silent=True)
    try:
        plan = engine.prepare_reset(_reset_target_config(data))
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, plan=plan, state=engine.snapshot())


@app.post("/api/resets/<plan_id>/confirm")
def confirm_reset(plan_id: str):
    """手动重置第 2 步：确认后按清单配置重置；清单过期则 409 并返回新清单。"""
    try:
        state, plan, failed_added = engine.confirm_reset(plan_id)
    except NotFoundError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    except ResetPlanStale as exc:
        return jsonify(
            ok=False, error=str(exc), stale=True,
            plan=exc.plan, state=engine.snapshot(),
        ), 409
    return jsonify(ok=True, state=state, plan=plan, failed_orders_added=failed_added)


@app.post("/api/resets/<plan_id>/cancel")
def cancel_reset(plan_id: str):
    try:
        engine.cancel_reset(plan_id)
    except NotFoundError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    return jsonify(ok=True)


@app.post("/api/orders")
def create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="请求体必须是 JSON 对象"), 400
    try:
        order = engine.submit_order(
            cores=data.get("cores", 0),
            hugepages=data.get("hugepages", 0),
            vf=1 if data.get("vf") else 0,
            policy=data.get("policy", "reserve_first"),
            hold_receipt=bool(data.get("hold_receipt", False)),
        )
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order), 201


@app.post("/api/receipts/<receipt_id>/release")
def release_receipt(receipt_id: str):
    return _resolve(receipt_id, "release")


@app.post("/api/receipts/<receipt_id>/reject")
def reject_receipt(receipt_id: str):
    return _resolve(receipt_id, "reject")


def _resolve(receipt_id: str, action: str):
    try:
        order, receipt = engine.resolve_receipt(receipt_id, action)
    except NotFoundError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    except ConflictError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order, receipt=receipt, state=engine.snapshot())


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    # threaded=True：扣回执只是内存状态，请求线程不会被挂起，其他申请照常处理。
    app.run(host=host, port=port, threaded=True, debug=False)
