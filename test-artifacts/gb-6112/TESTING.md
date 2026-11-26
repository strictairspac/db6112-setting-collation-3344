# gb-6112 主库/备用库共用改号单验收记录

> 规范路径为 `/test-artifacts/gb-6112/TESTING.md`；当前沙箱根目录不可写或不随仓库交付，因此记录在 Git 工作根下的 `test-artifacts/gb-6112/TESTING.md`。

## 需求到实现对照

| 验收点 | 实现/证据 |
|---|---|
| 同一卷到两边，按各库实际规则验号 | `domain/dual_collation.py` 分别建主库、备用库 MySQL 临时唯一索引；Compose 增加 `standby-db`，默认主库 `utf8mb4_0900_ai_ci`、备用库 `utf8mb4_0900_as_ci`。未配置独立备用库 URL 时，也可在同库用两套 collation 试写。 |
| 同工作间两边都不重号 | 判重键始终为 `(workshop, code_rule_key)`；真实唯一键是 `UNIQUE(workshop, code)`。不同工作间同号不冲突。 |
| 改号张数最少 | 两套等价类构成二分图，每张票是边；保留票集合等于匹配，最大匹配给出最大保留数，故 `required = n - maximum_matching` 为全局最少改号数。 |
| 固定候选别名 | 继续使用 `R-<ID>`、`R-<ID>-2`、`R-<ID>-3`……；候选必须同时通过两边试写。演示卷 N002 仍得到 `R-N002-2`。 |
| 超额度留待处理 | `required > budget` 时订单为 `budget_hold`，不分配目标别名、不允许验讫/交接；快照记录 `over_quota_count`。 |
| 一边中断，恢复后续验 | `SharedOrder` 将每边 `checked_ids`、状态、规则版本、摘要放入可 JSON 序列化快照；恢复后跳过已验票。SQL 服务每张票后独立提交快照，`POST /dual-orders/{id}/resume` 续验。 |
| 另一边已验结果算数 | 两边状态独立；恢复/重验一边不会清空另一边。只有 `status=verified`、`order_hash` 与当前单一致、`rule_version` 为当前版本的一边才算有效。 |
| 规则更新只作废该边 | `POST /dual-orders/{id}/rule` 或 `SharedOrder.update_rule(side, version)` 只清空目标边检查点并置 `stale`；另一边的版本、检查点和 digest 不变。 |
| 两边同单验讫才交接 | `can_handoff()` 要求两边均针对同一 `order_hash` 有效；否则 `handoff_document()` 抛 `HandoffBlocked`，API 返回 409。运行批次的复核签署和证据导出也加了同一道闸。 |
| 工作台可见/可操作 | 资料页底部新增「双库试写与共用改号单」面板，可建单、验一张后中断、续验、更新某边规则、在双验后导出；证据页新增「双库验号」表。 |

## 主要接口

```text
POST /dual-orders
POST /cases/{case_id}/dual-orders
GET  /dual-orders/{public_id}
POST /dual-orders/{public_id}/verify
POST /dual-orders/{public_id}/resume
POST /dual-orders/{public_id}/rule
POST /dual-orders/{public_id}/invalidate
POST /dual-orders/{public_id}/handoff
GET  /dual-orders/{public_id}/handoff
```

`side` 兼容 `primary`、`main`、`backup`、`standby`、`主库`、`备用库`。

## 已在当前沙箱执行

当前环境没有 Docker/MySQL 客户端，因此真实 MySQL collation 待 Compose 环境冒烟；以下已通过：

```sh
# 纯领域规则（标准库即可，-I 避免当前目录杂散模块影响）
python3 -I /workspace/gb-6112/backend/tests/test_dual.py
# Ran 6 tests ... OK

# 全部 Python 语法
python3 -m compileall -q /workspace/gb-6112/backend/src \
  /workspace/gb-6112/backend/migrations \
  /workspace/gb-6112/backend/tests

# 全部前端 ES Module 语法
for f in $(find /workspace/gb-6112/frontend/src -name '*.js'); do node --check "$f"; done
```

另用 FastAPI TestClient + SQLite + 替换 `SqlSideVerifier` 为内存验证器跑通：

1. 建单；
2. `primary` 验 2 张后注入中断，状态持久化为 `interrupted`；
3. 同一单号恢复 `primary` 至 `verified`；
4. `standby` 验讫，订单 `verified`；
5. 更新 `primary` 规则版本，仅主库变 `stale`、备用库仍 `verified`；
6. 以新版本重验主库；
7. POST/GET handoff 均成功并返回 JSON 交接单。

jsdom 已验证资料页双库面板可渲染标题、建单表单、中断/规则更新入口。TestClient + SQLite 也验证了 lifespan 建表、演示账号登录和演示资料载入（为此给 seed 的幂等写入补了 SQLite dialect 分支，不影响 MySQL/PostgreSQL）。

## 待 Docker + MySQL 8 冒烟

```sh
cd gb-6112
cp -n .env.example .env
docker compose up -d --build --wait

# operator / Demo-DbWorkbench-2026 登录后：
# 1. 选用 setting-tickets-north-1124 / SET-1124-NORTH，参数 6 提交；
# 2. 证据页应显示主库、备用库均已验，N002 -> R-N002-2；
# 3. 资料页「双库试写与共用改号单」建单；
# 4. 主库「验一张后中断」-> 刷新可见 interrupted/断点；
# 5. 主库「继续试写验号」-> verified；备用库直接验至 verified；
# 6. 任一边更新规则 -> 仅该边 stale，另一边仍 verified；
# 7. 重验该边后导出交接单；
# 8. 用参数 1 对 7 张演示卷建单，应得到 budget_hold 且不能交接。
```

数据库端口：主库 `127.0.0.1:17813`，备用库 `127.0.0.1:17814`。
