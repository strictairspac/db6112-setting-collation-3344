# 绒星镶坊·珠宝镶嵌工票转版

预检票号对照规则变化，定位同间重名并核验旧票保留和别名换发方案。

## 业务流程

1. 转版审阅
2. 旧票卷宗
3. 目标试写
4. 改号交接

MySQL 真实排序规则分组、目标唯一键试写和别名碰撞重试。

制签组过去用表格不区分工作间地搜索重名，容易漏掉重音等价、覆盖老票索引，也可能让新别名撞到早已使用的票。上游接收工作间旧票台账，下游由镶嵌技师用工票 ID 找原票并领取新标。

13:00 打开 setting-tickets-north-1124.json 对应的冬展卷。13:04 核对北间 N001 与 N002。13:07 设置允许改号 6 张。13:10 执行试写。13:12 核对 2 组必须改号及西间 W001 保留。13:16 确认 N002 改为 R-N002-2。13:20 导出交接单给制签员。

源卷唯一键使用 utf8mb4_0900_bin。目标中工作间仍按二进制排序规则区分，票号切换到 utf8mb4_0900_ai_ci。先在真实 MySQL 用目标规则分组，从每组取登记最早、ID 最小的票保留。对其余票用目标唯一索引实际拒绝原号，按固定候选序列预留可用别名。演练表在同一会话隔离并自动清除，只产出交接证据。

## 启动

```sh
cp -n .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
```

打开 <http://localhost:18313>。OpenAPI 在 <http://localhost:19313/docs>，数据库映射到本机 17813。所有暴露端口只绑定回环地址。Compose 启动 frontend、backend、worker、db、redis，各自通过健康探针检查。数据库、Redis 和共享产物目录各有命名卷；任务状态及导出内容以数据库中的证据为准。

首次启动时幂等载入演示数据。手动载入可运行 `docker compose exec -T backend python -m scripts.seed_demo`。常规停止可用 `docker compose down`。验收环境清理才加 `-v`，它会删除本项目的数据卷。

## 角色与交接

演示账号共用口令 `Demo-DbWorkbench-2026`。

| 登录名 | 角色 | 可执行操作 |
|---|---|---|
| operator | 资料操作员 | 登记业务资料、设置「本次允许改号张数」、提交、查看和下载结果 |
| reviewer | 业务复核员 | 查看执行证据、签署单次复核、下载交接单 |
| viewer | 只读观察员 | 查看资料、执行结果及审计，下载证据 |

选用「setting-tickets-north-1124.json」对应的演示资料，保存一份复演资料，再以默认参数 6 提交。worker 保存结果摘要、业务明细和 SHA-256。复核员登录后在「改号交接」签署。

## 主库/备用库共用改号单

旺季启用备用库后，同一卷要同时按两边的实际判重规则试写，但制签组只接收一张改号单：

- 主库、备用库的等价类分别构成二分图两侧，每张工票是一条边；保留票不能共享任一等价类，因此最多保留数等于最大匹配，`需改号 = 票数 - 最大匹配数`，这是能做到的最少改号张数。
- 别名仍使用固定序列 `R-<工票ID>`、`R-<工票ID>-2`、`R-<工票ID>-3`……，候选必须同时被两边 MySQL 唯一索引接受。默认主库规则为 `utf8mb4_0900_ai_ci`，备用库为 `utf8mb4_0900_as_ci`；可用 `PRIMARY_COLLATION`、`STANDBY_COLLATION` 覆盖。Compose 另启 `standby-db`，未配置 `STANDBY_DATABASE_URL` 时则在同一 MySQL 中用两套排序规则临时表演示。
- 最少改号数超过「本次允许改号张数」时，整单状态为 `budget_hold`，只列待处理票，不生成可交接单号，复核签署和导出闸均关闭。
- 每张改号单的快照存 `dual_orders.snapshot`。一边中断后用同一单号调用 resume/verify，已在 `checked_ids` 中的票不重复验；另一边已验的 `verified + order_hash + rule_version` 结论继续有效。
- 某一边调用规则更新后，只清空该边的旧检查点并置为 `stale`；另一边不受影响。两边都针对同一 `order_hash` 验讫后，`can_handoff=true`，才能生成/下载交接单。

纯领域状态机在 `backend/src/domain/dual.py`，真实 MySQL 双表试写在 `backend/src/domain/dual_collation.py`。HTTP 入口为：

```text
POST /dual-orders                         # 直接提交 {payload, parameter}
POST /cases/{case_id}/dual-orders          # 从已登记资料建单
GET  /dual-orders/{order_id}
POST /dual-orders/{order_id}/verify        # body: {side, rule_version?, fail_after?}
POST /dual-orders/{order_id}/resume        # 同一续验入口
POST /dual-orders/{order_id}/rule          # body: {side, rule_version}
POST /dual-orders/{order_id}/invalidate    # body: {side, reason?}
POST /dual-orders/{order_id}/handoff
GET  /dual-orders/{order_id}/handoff       # 闸通过后下载 JSON
```

`side` 接受 `primary`/`standby`、`main`/`backup` 或 `主库`/`备用库`。资料页底部有「双库试写与共用改号单」面板，可演练验一张即中断、恢复、更新本边规则和导出交接。

无外部依赖的纯规则测试可运行：

```sh
cd backend
python3 -I -m unittest tests.test_dual -v
```

## 开发说明

| 部分 | 实现 |
|---|---|
| 前端 | 原生 HTML、CSS、JavaScript ES Modules、Nginx |
| 后端 | Python 3.11、FastAPI、SQLAlchemy、JWT |
| 数据库 | MySQL 8.0 |
| 后台执行 | Redis 通知、数据库持久任务队列和行锁、Python worker |

从 `backend/src/domain/scenario.py` 修改业务入口和演示口径，运行 `docker compose up -d --build --wait` 查看变更。数据库表结构在 `backend/src/models` 和 `backend/migrations`，输入模型在 `backend/src/schemas`。业务页和请求接口在 `frontend/src/pages`、`frontend/src/api`。资料、执行、复核三个工作流实体各有独立表和 API；场景输入及结果保留在所属资料和批次中。

角色枚举在 `backend/src/constants/roles.py`、`frontend/src/constants/roles.js`，用于服务端访问控制、账号初始化、前端导航与签署。批次状态在 `backend/src/constants/job_state.py`、`frontend/src/constants/states.js`，用于队列、状态 API、状态标记与轮询。登记、提交、完成和签署事件写入审计表。

`COMPOSE_PROJECT_NAME` 设置栈名，`FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT` 设置端口。通过 `DB_PASSWORD`、`JWT_SECRET`、`DEMO_PASSWORD` 配置本地凭据。设置 `SEED_DEMO=false` 可关闭演示数据载入，此时数据库初始没有演示账号。数据库密码调整后，已有数据卷需在数据库内同步修改用户密码。

## 验收范围

按 MySQL 目标排序规则试写临时表，通过后导出工票改号建议。 当前界面用 JSON 编辑业务资料，以 JSON 下载证据。过程和截图保存在批次的 [验收记录](../../test-artifacts/gb-6112/TESTING.md)。

[MIT License](LICENSE)
