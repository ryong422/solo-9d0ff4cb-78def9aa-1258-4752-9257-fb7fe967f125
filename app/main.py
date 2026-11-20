"""Flask 入口：页面 + 并发实验接口 + 设备周期兼容演示接口。

环境变量：PGHOST / PGPORT / PGDATABASE / PGUSER / PGPASSWORD / PORT
"""
import os
import threading

from flask import Flask, jsonify, render_template, request

import compat
from engine import run_experiment
from presets import PRESETS
from script_parser import ScriptError, parse_script

app = Flask(__name__)

# 所有请求共用一个沙箱库，同一时刻只允许跑一轮实验，避免互相重置数据
RUN_LOCK = threading.Lock()
# 设备周期演示与并发实验用不同的表，各自串行即可，互不挡路
COMPAT_LOCK = threading.Lock()

MAX_SQL_LENGTH = 20000

DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 60.0


def conninfo():
    return {
        "host": os.environ.get("PGHOST", "localhost"),
        "port": int(os.environ.get("PGPORT", "5432")),
        "dbname": os.environ.get("PGDATABASE", "sandbox"),
        "user": os.environ.get("PGUSER", "postgres"),
        "password": os.environ.get("PGPASSWORD", ""),
        "connect_timeout": 10,
    }


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/presets")
def get_presets():
    return jsonify(PRESETS)


@app.post("/api/run")
def run():
    body = request.get_json(force=True, silent=True) or {}
    init_sql = (body.get("init_sql") or "").strip()
    script = (body.get("script") or "").strip()
    check_sql = (body.get("check_sql") or "").strip()
    try:
        timeout_s = float(body.get("timeout_s") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT
    timeout_s = min(max(timeout_s, 1.0), MAX_TIMEOUT)

    if not init_sql:
        return jsonify({"error": "初始数据 SQL 不能为空"}), 400
    if not check_sql:
        return jsonify({"error": "核对查询不能为空"}), 400
    try:
        steps = parse_script(script)
    except ScriptError as exc:
        return jsonify({"error": f"脚本解析失败：{exc}"}), 400

    if not RUN_LOCK.acquire(blocking=False):
        return jsonify({"error": "已有实验正在运行，请稍候（所有会话共用一个沙箱库）"}), 409
    try:
        rounds = run_experiment(conninfo(), init_sql, steps, check_sql, timeout_s)
    finally:
        RUN_LOCK.release()
    return jsonify({"rounds": rounds, "timeout_s": timeout_s})


# ---------------------------------------------------------------------------
# 设备采样周期：整秒旧版 ↔ 毫秒新版
# ---------------------------------------------------------------------------

@app.get("/api/compat")
def compat_schema():
    """演示用 SQL 原文 + 默认值与当前数据库状态。"""
    return jsonify({
        "reset_prefix_sql": compat.RESET_PREFIX_SQL,
        "old_schema_sql": compat.OLD_SCHEMA_SQL,
        "migration_sql": compat.MIGRATION_SQL,
        "default_old_sql": compat.DEFAULT_OLD_SQL,
        "default_new_sql": compat.DEFAULT_NEW_SQL,
        "state": compat.read_views(conninfo()),
    })


def _read_demo_body():
    body = request.get_json(force=True, silent=True) or {}
    old_sql = (body.get("old_sql") or "").strip()
    new_sql = (body.get("new_sql") or "").strip()
    if not old_sql and not new_sql:
        return None, None, (jsonify({"error": "至少填写新旧两个入口之一"}), 400)
    if len(old_sql) > MAX_SQL_LENGTH or len(new_sql) > MAX_SQL_LENGTH:
        return None, None, (jsonify({"error": "SQL 过长"}), 400)
    return old_sql, new_sql, None


@app.post("/api/compat/reset")
def compat_reset():
    if not COMPAT_LOCK.acquire(blocking=False):
        return jsonify({"error": "上一次操作还在执行，请稍候"}), 409
    try:
        result = compat.reset_demo(conninfo())
    finally:
        COMPAT_LOCK.release()
    return jsonify(result)


@app.post("/api/compat/save")
def compat_save():
    """两个编辑入口：旧版写 device，新版写 device_ms；可只保存一边。"""
    old_sql, new_sql, error = _read_demo_body()
    if error is not None:
        return error
    if not COMPAT_LOCK.acquire(blocking=False):
        return jsonify({"error": "上一次操作还在执行，请稍候"}), 409
    try:
        sides = []
        if old_sql:
            sides.append(compat.execute_side(conninfo(), "old", old_sql))
        if new_sql:
            sides.append(compat.execute_side(conninfo(), "new", new_sql))
    finally:
        COMPAT_LOCK.release()
    return jsonify({
        "sides": sides,
        "all_ok": all(s["result"]["ok"] and s["consistent"] for s in sides),
        "state": sides[-1]["state"] if sides else compat.read_views(conninfo()),
    })


@app.post("/api/compat/interleave")
def compat_interleave():
    """一键演示：新版写入毫秒后旧版照原值保存，以及两种读法的一致性。"""
    if not COMPAT_LOCK.acquire(blocking=False):
        return jsonify({"error": "上一次操作还在执行，请稍候"}), 409
    try:
        result = compat.run_interleave_demo(conninfo())
    finally:
        COMPAT_LOCK.release()
    return jsonify(result)


@app.post("/api/compat/check")
def compat_check():
    """只读核对：提交后两种读法是否对应同一周期。"""
    return jsonify({"state": compat.read_views(conninfo())})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
