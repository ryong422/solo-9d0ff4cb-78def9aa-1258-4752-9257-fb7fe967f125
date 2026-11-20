"""设备采样周期：整秒旧表 → 毫秒新表 的兼容升级演示。

物理表 ``device_ms`` 只有一份数据，``sample_period_ms`` 是唯一事实来源：

* 新版程序直接读写 ``device_ms`` / ``sample_period_ms``（毫秒，最短 1000）；
* 旧版程序继续在原表名、原列名下工作：``device`` / ``sample_period_sec``。
  ``device`` 是升级后建立的兼容视图，配 INSTEAD OF 触发器：

  - 读：``sample_period_sec = sample_period_ms / 1000``（整数除法，舍去不足一秒的部分）；
  - 写：若写回的整秒数等于提交时该行当前的整秒读数，就保留 ``sample_period_ms``
        余下的毫秒；写回其他秒数则按整秒生效，``sample_period_ms = 秒数 * 1000``。

两种读法都来自同一条 ``device_ms`` 行，所以每次提交后必然满足
``old_sec == new_ms // 1000``：旧版读到的秒数就是新版毫秒读数向下取整。
"""
from __future__ import annotations

import psycopg2

MAX_ROWS = 200

DEFAULT_OLD_SQL = "UPDATE device SET sample_period_sec = 5 WHERE id = 1;"
DEFAULT_NEW_SQL = "UPDATE device_ms SET sample_period_ms = 5500 WHERE id = 1;"

# ---------------------------------------------------------------------------
# 升级用的 SQL（页面上也原样展示）
# ---------------------------------------------------------------------------

RESET_PREFIX_SQL = """-- 清掉上一次演示对象，保证可以从“旧表只存整秒”重新演一遍
DO $$
DECLARE
    kind "char";
BEGIN
    SELECT c.relkind INTO kind
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = current_schema() AND c.relname = 'device';
    IF kind = 'v' THEN
        EXECUTE 'DROP VIEW device CASCADE';
    END IF;
    EXECUTE 'DROP TABLE IF EXISTS device_ms CASCADE';
    EXECUTE 'DROP TABLE IF EXISTS device CASCADE';
END
$$;

DROP FUNCTION IF EXISTS device_old_insert() CASCADE;
DROP FUNCTION IF EXISTS device_old_update() CASCADE;
DROP FUNCTION IF EXISTS device_old_delete() CASCADE;
"""

OLD_SCHEMA_SQL = """-- 升级前：旧表只存整秒
CREATE TABLE device (
    id                integer PRIMARY KEY,
    name              text NOT NULL,
    sample_period_sec integer NOT NULL,
    CONSTRAINT device_period_min_1s CHECK (sample_period_sec >= 1)
);

INSERT INTO device (id, name, sample_period_sec) VALUES
    (1, '温度传感器', 5),
    (2, '压力传感器', 10);
"""

MIGRATION_SQL = """-- 升级：原表原地改造成毫秒物理表
ALTER TABLE device RENAME TO device_ms;
ALTER TABLE device_ms RENAME COLUMN sample_period_sec TO sample_period_ms;
ALTER TABLE device_ms ALTER COLUMN sample_period_ms TYPE bigint;

-- 已有数据按整秒折算成毫秒，旧读数不变
UPDATE device_ms SET sample_period_ms = sample_period_ms * 1000;

-- 约束从“至少 1 秒”换成“至少 1000 毫秒”
ALTER TABLE device_ms DROP CONSTRAINT device_period_min_1s;
ALTER TABLE device_ms ADD CONSTRAINT device_ms_period_min_1s
    CHECK (sample_period_ms >= 1000);

-- 旧版兼容视图：沿用原表名、原列名，读取时舍去不足一秒的部分
CREATE VIEW device AS
SELECT id,
       name,
       (sample_period_ms / 1000)::integer AS sample_period_sec
FROM device_ms;

-- 旧版 INSERT：整秒 → 毫秒
CREATE FUNCTION device_old_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.sample_period_sec IS NULL OR NEW.sample_period_sec < 1 THEN
        RAISE EXCEPTION '旧版采样周期至少为 1 整秒，收到 %', NEW.sample_period_sec
            USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO device_ms (id, name, sample_period_ms)
    VALUES (NEW.id, NEW.name, NEW.sample_period_sec::bigint * 1000);
    RETURN NEW;
END;
$$;

CREATE TRIGGER device_old_insert_tg
    INSTEAD OF INSERT ON device
    FOR EACH ROW EXECUTE FUNCTION device_old_insert();

-- 旧版 UPDATE：
--   写回该行当前的整秒读数 → 保留余下的毫秒，不清零；
--   写回其他秒数           → 按整秒生效，毫秒部分归零。
CREATE FUNCTION device_old_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.sample_period_sec IS NULL OR NEW.sample_period_sec < 1 THEN
        RAISE EXCEPTION '旧版采样周期至少为 1 整秒，收到 %', NEW.sample_period_sec
            USING ERRCODE = 'check_violation';
    END IF;

    UPDATE device_ms AS d
       SET id = NEW.id,
           name = NEW.name,
           sample_period_ms = CASE
               WHEN NEW.sample_period_sec::bigint = d.sample_period_ms / 1000
               THEN d.sample_period_ms                      -- 写回当前整秒读数：保留毫秒
               ELSE NEW.sample_period_sec::bigint * 1000    -- 其他秒数：按整秒生效
           END
     WHERE d.id = OLD.id;

    IF NOT FOUND THEN
        RETURN NULL;  -- 行已被新版删除：UPDATE 影响 0 行
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER device_old_update_tg
    INSTEAD OF UPDATE ON device
    FOR EACH ROW EXECUTE FUNCTION device_old_update();

-- 旧版 DELETE：直接删物理行
CREATE FUNCTION device_old_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM device_ms WHERE id = OLD.id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN OLD;
END;
$$;

CREATE TRIGGER device_old_delete_tg
    INSTEAD OF DELETE ON device
    FOR EACH ROW EXECUTE FUNCTION device_old_delete();
"""

FULL_RESET_SQL = "\n\n".join([RESET_PREFIX_SQL, OLD_SCHEMA_SQL, MIGRATION_SQL])

# ---------------------------------------------------------------------------
# 交错保存演示：每一步是一次独立提交，提交后立刻用两种读法核对
# ---------------------------------------------------------------------------

INTERLEAVE_STEPS = [
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 5 WHERE id = 1;",
        "expect_ms": 5000,
        "why": "旧版写回它读到的 5 秒（当前也是 5 秒），保留原有 0 毫秒",
    },
    {
        "side": "new",
        "sql": "UPDATE device_ms SET sample_period_ms = 5500 WHERE id = 1;",
        "expect_ms": 5500,
        "why": "新版写入 5500 毫秒；旧版读到的仍是 5 秒",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 5 WHERE id = 1;",
        "expect_ms": 5500,
        "why": "旧版写回当前整秒读数 5，余下的 500 毫秒被保留",
    },
    {
        "side": "new",
        "sql": "UPDATE device_ms SET sample_period_ms = 6500 WHERE id = 1;",
        "expect_ms": 6500,
        "why": "新版写入 6500 毫秒；旧版读数变为 6 秒",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 6 WHERE id = 1;",
        "expect_ms": 6500,
        "why": "旧版写回当前整秒读数 6，保留余下的 500 毫秒",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 4 WHERE id = 1;",
        "expect_ms": 4000,
        "why": "旧版写入其他秒数 4，按整秒生效，毫秒归零",
    },
    {
        "side": "new",
        "sql": "UPDATE device_ms SET sample_period_ms = 4250 WHERE id = 1;",
        "expect_ms": 4250,
        "why": "新版写入 4250 毫秒；旧版读到 4 秒",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 4 WHERE id = 1;",
        "expect_ms": 4250,
        "why": "旧版再次写回 4 秒，250 毫秒被保留",
    },
    {
        "side": "new",
        "sql": "UPDATE device_ms SET sample_period_ms = 5250 WHERE id = 1;",
        "expect_ms": 5250,
        "why": "新版把周期改到 5250 毫秒；旧版读到 5 秒",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 5 WHERE id = 1;",
        "expect_ms": 5250,
        "why": "旧版写回当前整秒读数 5，余下的 250 毫秒被保留",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 3 WHERE id = 1;",
        "expect_ms": 3000,
        "why": "旧版写入其他秒数 3，按整秒生效",
    },
    {
        "side": "new",
        "sql": "UPDATE device_ms SET sample_period_ms = 3250 WHERE id = 1;",
        "expect_ms": 3250,
        "why": "新版写入 3250 毫秒；旧版读到 3 秒",
    },
    {
        "side": "old",
        "sql": "UPDATE device SET sample_period_sec = 3 WHERE id = 1;",
        "expect_ms": 3250,
        "why": "旧版写回 3 秒，250 毫秒被保留；两种读法仍对应同一周期",
    },
]


# ---------------------------------------------------------------------------
# 数据库辅助函数
# ---------------------------------------------------------------------------

def _connect(conninfo):
    conn = psycopg2.connect(**conninfo)
    conn.autocommit = False
    return conn


def _normalize(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _err(exc):
    pgcode = getattr(exc, "pgcode", None)
    diag = getattr(exc, "diag", None)
    msg = getattr(diag, "message_primary", None) if diag else None
    return pgcode, (msg or str(exc).strip())


def _run_sql(conninfo, sql):
    """在一条独立连接、独立事务里执行一段 SQL；成功则提交，失败则回滚。"""
    out = {"ok": False, "error": None, "pgcode": None, "status": None,
           "columns": None, "rows": None}
    conn = None
    try:
        conn = _connect(conninfo)
        cur = conn.cursor()
        cur.execute(sql)
        out["status"] = cur.statusmessage
        if cur.description:
            out["columns"] = [d.name for d in cur.description]
            out["rows"] = [[_normalize(v) for v in row]
                           for row in cur.fetchmany(MAX_ROWS)]
        cur.close()
        conn.commit()
        out["ok"] = True
    except Exception as exc:
        out["pgcode"], out["error"] = _err(exc)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


def read_views(conninfo):
    """用旧版视图和新版物理表各读一遍，并核对两种读数是否对应。

    两条查询放在同一个 REPEATABLE READ 事务里，读的是同一个已提交快照，
    即“每次提交后”那一刻的状态；不会因为两次查询之间别人又提交一次而误报。
    旧视图与新表都从同一条 ``device_ms`` 行取值，正常情况下必然满足
    ``old_sec == new_ms // 1000``。
    """
    old = {"ok": False, "error": None, "pgcode": None,
           "columns": None, "rows": None, "status": None}
    new = {"ok": False, "error": None, "pgcode": None,
           "columns": None, "rows": None, "status": None}
    conn = None
    try:
        conn = _connect(conninfo)
        cur = conn.cursor()
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        cur.execute("SELECT id, name, sample_period_sec FROM device ORDER BY id")
        old.update(ok=True, status=cur.statusmessage,
                   columns=[d.name for d in cur.description] if cur.description else None,
                   rows=[[_normalize(v) for v in row]
                         for row in cur.fetchmany(MAX_ROWS)] if cur.description else None)
        cur.execute("SELECT id, name, sample_period_ms FROM device_ms ORDER BY id")
        new.update(ok=True, status=cur.statusmessage,
                   columns=[d.name for d in cur.description] if cur.description else None,
                   rows=[[_normalize(v) for v in row]
                         for row in cur.fetchmany(MAX_ROWS)] if cur.description else None)
        cur.close()
        conn.commit()
    except Exception as exc:
        pgcode, msg = _err(exc)
        for side in (old, new):
            if not side["ok"]:
                side["pgcode"], side["error"] = pgcode, msg
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    result = {"initialized": bool(old["ok"] and new["ok"]),
              "consistent": False, "old": old, "new": new, "rows": []}
    if not result["initialized"]:
        return result

    old_by_id = {row[0]: row for row in old["rows"]}
    new_by_id = {row[0]: row for row in new["rows"]}
    rows = []
    all_consistent = True
    for rid in sorted(set(old_by_id) | set(new_by_id)):
        o = old_by_id.get(rid)
        n = new_by_id.get(rid)
        old_sec = o[2] if o else None
        new_ms = n[2] if n else None
        same_row = o is not None and n is not None
        consistent = bool(
            same_row
            and o[1] == n[1]
            and new_ms is not None
            and old_sec == new_ms // 1000
        )
        all_consistent = all_consistent and consistent
        rows.append({
            "id": rid,
            "name": o[1] if o else n[1],
            "old_sec": old_sec,
            "new_ms": new_ms,
            "remainder_ms": (new_ms % 1000) if new_ms is not None else None,
            "present_old": o is not None,
            "present_new": n is not None,
            "consistent": consistent,
        })

    result["rows"] = rows
    result["consistent"] = bool(rows) and all_consistent
    return result


def reset_demo(conninfo):
    """重放一次升级：旧整秒表 → 迁移 → 旧版兼容视图。"""
    result = _run_sql(conninfo, FULL_RESET_SQL)
    return {"reset": result, "state": read_views(conninfo)}


def execute_side(conninfo, side, sql):
    """从旧版或新版入口执行一次 SQL，提交后立刻核对两种读法。"""
    if side not in ("old", "new"):
        raise ValueError("side 必须是 old 或 new")
    result = _run_sql(conninfo, sql)
    state = read_views(conninfo)
    return {"side": side, "sql": sql, "result": result,
            "state": state, "consistent": state["consistent"]}


def run_interleave_demo(conninfo):
    """重置演示数据，然后按预置脚本交错保存；每步提交后都核对两种读法。"""
    reset = reset_demo(conninfo)
    if not reset["reset"]["ok"]:
        return {"ok": False, "reset": reset["reset"], "steps": [],
                "state": reset["state"], "final_ms": None}

    steps = []
    all_ok = True
    for index, spec in enumerate(INTERLEAVE_STEPS, start=1):
        executed = execute_side(conninfo, spec["side"], spec["sql"])
        row = next((r for r in executed["state"]["rows"] if r["id"] == 1), None)
        actual_ms = row["new_ms"] if row else None
        ok = (executed["result"]["ok"]
              and executed["consistent"]
              and actual_ms == spec["expect_ms"])
        all_ok = all_ok and ok
        steps.append({
            "index": index,
            "side": spec["side"],
            "sql": spec["sql"],
            "why": spec["why"],
            "expect_ms": spec["expect_ms"],
            "actual_ms": actual_ms,
            "old_sec": row["old_sec"] if row else None,
            "remainder_ms": row["remainder_ms"] if row else None,
            "consistent": executed["consistent"],
            "result": executed["result"],
            "ok": bool(ok),
        })

    return {"ok": bool(all_ok), "reset": reset["reset"], "steps": steps,
            "state": read_views(conninfo),
            "final_ms": steps[-1]["actual_ms"] if steps else None}
