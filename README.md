# 并发写入观测台（隔离级别沙箱）

给数据库工程师的一个小工具：在改隔离级别之前，先看看**同一组并发写入**在不同隔离级别下会留下什么数据。

两个会话（A、B）按可编辑的脚本交错执行 SQL。同一组脚本、同一份初始数据，分别在
**READ COMMITTED** 和 **SERIALIZABLE** 下各跑一轮，页面上并排展示：

- 每一步的执行时间线（完成 / 出错 / 被阻塞 / 解除阻塞）；
- 每个事务的结局（已提交 / 已回滚 / 40001 中止）；
- 两轮事务都结束后，核对查询查到的最终数据。

页面还有第二个页签**设备周期升级（整秒 ↔ 毫秒）**：用一份只存整秒的旧设备表演示
升级为按毫秒读写、旧程序仍照常读写，见下文。

每步有两种推进方式：

| 模式 | 含义 |
| --- | --- |
| `complete`（默认） | 等这条语句执行完成再推进下一步 |
| `blocked` | 语句在后台执行，等数据库确认它**被另一会话阻塞**（`pg_blocking_pids()`）就推进下一步；语句仍在飞，持锁会话可以继续走完自己的 `COMMIT` |

每轮有超时（默认 5 秒）：超时立即结束本轮，取消卡住的语句并**回滚未提交的事务**。
重跑总是从“初始数据 SQL”重新开始，两轮之间、两次运行之间互不影响。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8080
```

`web` 依赖 `db` 的健康检查，数据库就绪后页面即可用。端口默认 `127.0.0.1:8080`
（本工具不做任何鉴权，会原样执行你贴的 SQL，请勿暴露到公共网络）。

## 页面与脚本语法

页面上三段可编辑内容：

1. **初始数据 SQL**：每轮开始前在控制连接上执行（可多条语句），负责把库重置到相同起点；
2. **交错脚本**：见下；
3. **核对查询**：两轮事务都结束后，在新连接上执行并展示结果。

交错脚本由步骤组成，每个步骤一行头部 + 一段 SQL：

```sql
@A complete
UPDATE accounts SET balance = balance - 100 WHERE id = 1;

@B blocked
UPDATE accounts SET balance = balance - 200 WHERE id = 1;

@A complete
COMMIT;
```

- 头部：`@A` 或 `@B`，模式可写 `complete` / `blocked`（也接受 `完成` / `阻塞`），省略时是 `complete`；
- 事务由引擎按本轮隔离级别自动 `BEGIN ISOLATION LEVEL ...`，**脚本里不要写 `BEGIN`**，
  用 `COMMIT` / `ROLLBACK` 结束事务；脚本结束仍未提交的事务会被引擎回滚并记在时间线里；
- 一个步骤里可以写多条语句（结果只展示最后一条的），但建议一步一条，时间线更清晰。

## 内置样例

页面顶部可一键载入：

1. **两人同时撤班（写偏斜）**：`alice`、`bob` 两人在岗，规则是“至少留一人在岗”。
   两人同时撤班：各自确认在岗人数 ≥ 2 才撤。READ COMMITTED 下两笔都成功，
   核对查询显示 `on_duty_count = 0`——**无人值守**；SERIALIZABLE 下后提交者收到
   `40001 could not serialize access`，事务中止，仍有一人在岗。
2. **行锁等待（blocked 模式）**：两个会话更新同一行。B 用 `blocked` 模式确认被 A
   阻塞即推进，让 A 先提交。READ COMMITTED 下 B 在 A 的结果上继续（余额 700）；
   SERIALIZABLE 下 B 解除阻塞时收到 40001（余额 900）。
3. **超时回滚（演示）**：B 用 `complete` 模式等 A 的行锁，而 A 的 `COMMIT` 排在 B 之后
   永远轮不到 → 本轮超时，引擎取消卡住的语句并回滚两个事务，余额保持 1000。
   超时后立刻重跑，仍从初始数据开始。

## 设备采样周期升级演示（整秒 ↔ 毫秒）

页面顶部第二个页签。演示一份**只存整秒**的旧设备表升级为按**毫秒**读写、且旧程序不改代码继续可用。

**结构**（`app/compat.py`，页面上可展开完整 SQL）：

1. 升级前：`device(id, name, sample_period_sec)`，只存整秒，约束 `>= 1`；
2. 升级：`ALTER TABLE device RENAME TO device_ms`、`sample_period_sec → sample_period_ms`
   （`bigint`，旧数据 ×1000），约束改为 `sample_period_ms >= 1000`（最短仍是一秒）；
3. 兼容层：在原表名、原列名上建视图 `device(id, name, sample_period_sec)`：
   `sample_period_sec = sample_period_ms / 1000`（整数除法，舍去不足一秒的部分），
   配 `INSTEAD OF` 触发器承担旧版写入。

**写入语义**（触发器实现）：

| 旧版写入 | 结果 |
| --- | --- |
| 写回的秒数 = 提交时该行的整秒读数（`sample_period_ms / 1000`） | 保留 `sample_period_ms`，余下毫秒不清零（“照原值保存”） |
| 写回其他秒数 | 按整秒生效：`sample_period_ms = 秒数 * 1000` |
| `INSERT` / `DELETE` | 直接落到 `device_ms`（INSERT 按整秒 ×1000，DELETE 删物理行） |

两种读法都来自同一行 `device_ms`，读旧视图只是对同一列做整除，所以**每次提交后**
必然满足 `old_sec == new_ms // 1000`。页面每次保存后都在一个 `REPEATABLE READ`
只读快照里分别查询旧视图和新表（两条 SQL、同一已提交快照），核对“那一刻”两种读法
对应同一个周期，不会因为两次查询之间别人又提交一次而误报。

**两个编辑入口**：左边旧版 `device`，右边新版 `device_ms`，各自一个“保存”按钮、各自独立提交，
交替点击即可复现交错保存。另有：

- **重放升级**：从“旧整秒表”重新执行一遍升级（`/api/compat/reset`）；
- **一键演示**：13 步预置交错保存（`/api/compat/interleave`），每步提交后核对两种读法；
- **只读核对**：随时用两种读法读一遍（`/api/compat/check`）。

## 自测

栈起来之后，在容器里跑端到端自测（覆盖：写偏斜两种结局、锁等待的阻塞确认与解除、
超时回滚、超时后重跑、blocked 模式未阻塞分支、脚本解析器）：

```bash
docker compose up -d --build
docker compose exec web python tests/selftest.py
docker compose exec web python tests/compat_selftest.py
```

也可以对着任意可达的 PostgreSQL 跑：

```bash
pip install -r app/requirements.txt
PGHOST=... PGDATABASE=... PGUSER=... PGPASSWORD=... python tests/selftest.py
PGHOST=... PGDATABASE=... PGUSER=... PGPASSWORD=... python tests/compat_selftest.py
```

`tests/compat_selftest.py` 覆盖：升级后旧表名/旧列名可读且旧数据（5 s / 10 s）折算正确；
新版写 5500 ms 后旧版读到 5 s；旧版照原值写回 5 s 后仍是 5500 ms；旧版写其他秒数按整秒生效；
13 步交错保存每步提交后两种读法一致；新版 < 1000 ms 与旧版 < 1 s 均被拒绝（23514）；
旧版 INSERT/DELETE 落到新表。

## 实现要点

- `app/engine.py`：执行引擎。每个会话一条连接（`autocommit=True`，事务边界完全由
  SQL 语句控制），语句在工作线程里执行；`blocked` 模式通过控制连接轮询
  `pg_blocking_pids()` 确认阻塞；超时用 `pg_cancel` 取消在飞语句；收尾先回滚
  “没有在飞语句”的事务（可能借此解除另一会话的阻塞），再等在飞语句结束。
- 事务结局以服务器命令标签为准：`COMMIT` 一个已失败的事务时 PostgreSQL 实际返回
  `ROLLBACK`，页面会如实显示为回滚；`40001` / `40P01` 记为“已中止”。
- `app/script_parser.py`：`@A complete` / `@B blocked` 头部解析，带行号报错。
- `app/main.py`：Flask 页面、`/api/run`（并发实验）与 `/api/compat/*`（设备周期演示）。
  并发实验同一时刻只允许一轮在跑（其余请求收到 409）；兼容演示用独立的锁，
  与并发实验互不阻塞（两者使用不同的表）。
- `app/compat.py`：升级 SQL、旧版兼容视图/触发器、交错保存演示与两种读法的核对。
- `tests/selftest.py` / `tests/compat_selftest.py`：上面的两组自测。

## 限制与说明

- 只支持两个会话；`blocked` 确认是 50ms 轮询，时间线精度有限；
- 引擎**不会**自动重试 40001（重试策略属于应用层，可在脚本里自行表达）；
- 单步可含多条语句，但只展示最后一条的结果；
- 初始数据 SQL 在 `postgres` 超级用户下执行，能力不设限——这是本地沙箱，不是多租户服务；
- 数据不持久化：每轮重置，容器删除即清空。
- 设备周期演示的已知限制：单表视图是自动可更新视图，`SELECT ... FOR UPDATE` 与
  `UPDATE` 都会锁住底层 `device_ms` 行（实测 `SELECT * FROM device FOR UPDATE` 能挡住
  新版对同一行的写入）；`INSERT ... ON CONFLICT` 不适用于视图（没有唯一约束）；
  旧版 `INSERT` 必须写明 `sample_period_sec`（视图上没定义默认值，触发器在 `BEFORE`
  阶段也拿不到默认值，缺列会按 NULL 被拒绝）；旧版读到的是**已提交的**整秒读数，
  若两个入口在未提交事务里互相等待，需要业务层自己用行锁/版本号约束——本演示保证的是
  “每次提交后两种读法对应同一周期”。
