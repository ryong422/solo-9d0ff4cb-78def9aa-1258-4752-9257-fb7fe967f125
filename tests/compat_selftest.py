"""设备采样周期升级演示的自测：旧整秒表 → 毫秒新表 → 旧版兼容读写。

用法：
  docker compose up -d --build 之后：
      docker compose exec web python tests/compat_selftest.py
  或对着任意可达的 PostgreSQL：
      PGHOST=... PGPORT=... PGDATABASE=... PGUSER=... PGPASSWORD=... python tests/compat_selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import compat  # noqa: E402

FAILURES = []


def conninfo():
    return {
        "host": os.environ.get("PGHOST", "localhost"),
        "port": int(os.environ.get("PGPORT", "5432")),
        "dbname": os.environ.get("PGDATABASE", "postgres"),
        "user": os.environ.get("PGUSER", "postgres"),
        "password": os.environ.get("PGPASSWORD", ""),
        "connect_timeout": 10,
    }


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def row_by_id(state, rid):
    return next((r for r in state["rows"] if r["id"] == rid), None)


def run_side(side, sql):
    result = compat.execute_side(conninfo(), side, sql)
    return result, row_by_id(result["state"], 1)


def test_migration():
    print("== 升级：旧整秒表 → 毫秒新表 ==")
    reset = compat.reset_demo(conninfo())
    check("重放升级成功", reset["reset"]["ok"],
          str(reset["reset"].get("error")))
    state = reset["state"]
    check("旧版视图可读", state["old"]["ok"], str(state["old"].get("error")))
    check("新版物理表可读", state["new"]["ok"], str(state["new"].get("error")))
    check("两种读法一致", state["consistent"], str(state["rows"]))
    r1 = row_by_id(state, 1)
    r2 = row_by_id(state, 2)
    check("旧数据 5 秒迁移为 5000 毫秒", r1 and r1["old_sec"] == 5 and r1["new_ms"] == 5000, str(r1))
    check("旧数据 10 秒迁移为 10000 毫秒", r2 and r2["old_sec"] == 10 and r2["new_ms"] == 10000, str(r2))

    cols = compat._run_sql(conninfo(), "SELECT column_name FROM information_schema.columns "
                                       "WHERE table_schema = current_schema() AND table_name = 'device' "
                                       "ORDER BY ordinal_position")["rows"]
    check("旧表名/旧列名仍然可用（device: id, name, sample_period_sec）",
          [c[0] for c in cols] == ["id", "name", "sample_period_sec"], str(cols))


def test_new_ms_then_old_saves_original():
    print("== 新版加毫秒 → 旧版照原值保存 ==")
    compat.reset_demo(conninfo())

    res, row = run_side("new", "UPDATE device_ms SET sample_period_ms = 5500 WHERE id = 1;")
    check("新版写 5500 毫秒成功", res["result"]["ok"], str(res["result"].get("error")))
    check("提交后旧版读到 5 秒", row and row["old_sec"] == 5, str(row))
    check("提交后两种读法一致", res["consistent"], str(row))

    res, row = run_side("old", "UPDATE device SET sample_period_sec = 5 WHERE id = 1;")
    check("旧版照原值写回 5 秒成功", res["result"]["ok"], str(res["result"].get("error")))
    check("旧版照原值保存后仍是 5500 毫秒（余下 500 毫秒保留）",
          row and row["new_ms"] == 5500, str(row))
    check("旧版读数仍为 5 秒且两种读法一致",
          res["consistent"] and row and row["old_sec"] == 5, str(row))

    res, row = run_side("old", "UPDATE device SET sample_period_sec = 6 WHERE id = 1;")
    check("旧版写其他秒数 6 按整秒生效（6000 毫秒）",
          res["result"]["ok"] and row and row["new_ms"] == 6000, str(row))

    res, row = run_side("old", "UPDATE device SET sample_period_sec = 5 WHERE id = 1;")
    check("再写回 5 秒按整秒生效（5000 毫秒）",
          res["result"]["ok"] and row and row["new_ms"] == 5000, str(row))

    # 旧版只改名称（没有改周期列）时，周期列的 NEW = OLD，毫秒应原样保留
    res, row = run_side("new", "UPDATE device_ms SET sample_period_ms = 7750 WHERE id = 1;")
    check("新版写 7750 毫秒", res["result"]["ok"] and row and row["new_ms"] == 7750, str(row))
    res, row = run_side("old", "UPDATE device SET name = '温度传感器（旧版改名）' WHERE id = 1;")
    check("旧版只改名称也保留 7750 毫秒",
          res["result"]["ok"] and res["consistent"] and row and row["new_ms"] == 7750
          and row["name"] == "温度传感器（旧版改名）", str(row))

    # 旧版读到的 5 秒在提交前被新版改成了 6 秒：旧版写回 5 属于“其他秒数”
    res, row = run_side("new", "UPDATE device_ms SET sample_period_ms = 6500 WHERE id = 1;")
    check("新版把周期改到 6500 毫秒", res["result"]["ok"] and res["consistent"], str(row))
    res, row = run_side("old", "UPDATE device SET sample_period_sec = 5 WHERE id = 1;")
    check("旧版仍写 5 秒（已不是当前整秒读数）→ 按整秒生效 5000 毫秒",
          res["result"]["ok"] and row and row["new_ms"] == 5000, str(row))


def test_interleave():
    print("== 交错保存：每次提交后两种读法对应同一周期 ==")
    result = compat.run_interleave_demo(conninfo())
    check("演示整体通过", result["ok"], str([(s["index"], s["expect_ms"], s["actual_ms"],
                                               s["consistent"]) for s in result["steps"]]))
    for step in result["steps"]:
        check(f"第 {step['index']} 步 {step['side']} → {step['expect_ms']} 毫秒",
              step["actual_ms"] == step["expect_ms"] and step["consistent"]
              and step["result"]["ok"],
              f"actual={step['actual_ms']} consistent={step['consistent']} "
              f"err={step['result'].get('error')}")
    final = row_by_id(result["state"], 1)
    check("最终 3250 毫秒 / 旧版 3 秒 / 余 250 毫秒",
          final and final["new_ms"] == 3250 and final["old_sec"] == 3
          and final["remainder_ms"] == 250, str(final))
    check("两行数据都一致（含未被改动的 id=2）",
          result["state"]["consistent"] and len(result["state"]["rows"]) == 2,
          str(result["state"]["rows"]))


def test_guards():
    print("== 边界与旧版其他入口 ==")
    compat.reset_demo(conninfo())

    res, _ = run_side("new", "UPDATE device_ms SET sample_period_ms = 999 WHERE id = 1;")
    check("新版最短 1 秒：999 毫秒被拒绝（23514）",
          not res["result"]["ok"] and res["result"]["pgcode"] == "23514",
          str(res["result"]))

    res, _ = run_side("new", "UPDATE device_ms SET sample_period_ms = 1000 WHERE id = 1;")
    check("新版允许 1000 毫秒", res["result"]["ok"], str(res["result"].get("error")))

    res, _ = run_side("old", "UPDATE device SET sample_period_sec = 0 WHERE id = 1;")
    check("旧版写入 0 秒被拒绝（23514）",
          not res["result"]["ok"] and res["result"]["pgcode"] == "23514",
          str(res["result"]))

    res, _ = run_side("old", "INSERT INTO device (id, name, sample_period_sec) "
                             "VALUES (3, '流量传感器', 2);")
    check("旧版 INSERT 整秒 2 秒 → 新版 2000 毫秒",
          res["result"]["ok"] and res["state"]["consistent"]
          and next((r for r in res["state"]["rows"] if r["id"] == 3), {}).get("new_ms") == 2000,
          str(res["state"]["rows"]))

    res, _ = run_side("new", "UPDATE device_ms SET sample_period_ms = 2250 WHERE id = 3;")
    check("新版把 id=3 改成 2250 毫秒", res["result"]["ok"] and res["consistent"],
          str(res["result"].get("error")))

    res, _ = run_side("old", "DELETE FROM device WHERE id = 3;")
    check("旧版 DELETE 删掉物理行",
          res["result"]["ok"] and not any(r["id"] == 3 for r in res["state"]["rows"]),
          str(res["state"]["rows"]))


def test_concurrent_reads():
    print("== 提交后两种读法（同一快照） ==")
    compat.reset_demo(conninfo())
    res, _ = run_side("new", "UPDATE device_ms SET sample_period_ms = 4250 WHERE id = 1;")
    state = res["state"]
    check("旧版读到 4 秒、新版读到 4250 毫秒",
          row_by_id(state, 1)["old_sec"] == 4 and row_by_id(state, 1)["new_ms"] == 4250,
          str(state["rows"]))
    check("旧版视图与新版物理表都读取成功且一致",
          state["old"]["ok"] and state["new"]["ok"] and state["consistent"])

    # 新版改了毫秒但没动整秒时，旧版读到的整秒不变
    res, _ = run_side("new", "UPDATE device_ms SET sample_period_ms = 4999 WHERE id = 1;")
    check("新版写 4999 毫秒后旧版仍读 4 秒（舍去不足一秒）",
          res["consistent"] and row_by_id(res["state"], 1)["old_sec"] == 4,
          str(res["state"]["rows"]))


def main():
    test_migration()
    test_new_ms_then_old_saves_original()
    test_interleave()
    test_guards()
    test_concurrent_reads()
    print()
    if FAILURES:
        print(f"共 {len(FAILURES)} 项失败：")
        for name in FAILURES:
            print("  -", name)
        return 1
    print("设备周期升级自测全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
