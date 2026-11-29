# 收拢运营完成订单用例

2026-11-29 ｜ 架构完善 ｜ 已实现，SQLite 回归通过 ｜ 依据 [后端架构评审](../../../../../codex开发文档/2026-11-29-旅游Agent后端架构评审.md)

## 原因、目标和边界

目前 `app/api/orders.py::complete_order` 拥有完成订单的完整状态转换，服务层只提供单独记录完成事件的函数。目标是让其他受信任的业务入口将来可以调用同一个用例，并保证状态变化、版本递增和操作记录一起成功或回滚。现有接口、错误语义、权限、数据表及事务边界都是兼容约束。本次只涉及运营「完成订单」，排除履约任务自身的完成接口、订单批准、支付与退款。

## 落地契约

1. API 保留现有 `POST /api/v1/admin/orders/{order_id}/complete`、`CurrentOperator`、`WriteDB`、`OrderDetail`。把订单 ID 和从已认证运营账号取得的 ID、用户名传给订单服务；返回详情继续用 `orders.order_detail`。
2. 在 `app/services/orders.py` 内新增单一公开用例，例如 `complete_order(db, order_id, *, operator_id, operator_name) -> Order`。用传入的会话调用已有 `get_order(..., lock=True)`，检查 `confirmed`，复用 `fulfillment.order_completion_blockers` 的判定。成功时修改为 `completed`、版本只加一、写一条 `confirmed → completed` 事件并记录操作者。现有 `record_completion` 仅在该路由使用，可将其逻辑归入用例，沿用已有 `_event` 与 flush 语义。无需为这个动作引入新的仓储、基类或依赖框架。
3. 继续在同一写事务中执行，保留 SQLite 的 `reserve_write`、支持行锁的数据库上的订单锁，以及请求级提交/回滚。不在新服务中开第二个会话或提前提交。履约模块维护「所有任务均已完成或作废，且至少一项完成」的判断；订单服务只消费结果。
4. 兼容现有响应。缺单为 404；订单非 confirmed 为 409，保留原 `detail.message/status`；履约未就绪为 409，保留原 `detail.message/total/completed/unfinished`。重复提交按原合同返回 409，成功响应仍为原订单详情。首次实现沿用订单服务现有异常约定。

## 测试、顺序与验收

先在 `backend/tests/` 复用临时 SQLite、游客与运营身份和订单/履约 fixture，对旧实现补贯穿真实 HTTP 入口的行为测试。先绿，再移动代码，最后对新用例与旧 HTTP 结果做对照。

| 场景 | 可观察结果 |
|---|---|
| 缺少身份、游客操作、运营处理不存在的订单 | 分别维持原 401、403、404；无订单写入。 |
| 订单非 confirmed；无任务；全作废；仍有未结束的任务 | 分别命中原有 409 分支及响应结构；失败后状态、版本和完成事件数不变。 |
| confirmed 且至少一项已完成，其余均已完成或作废 | 通过；另开会话验证状态 completed、版本原值 +1、仅新增一条含正确操作者的完成事件。 |
| 相同订单连续提交；隔离环境内两次并发提交 | 只能一次成功，另一请求按原合同返回 409，最终只有一次状态变化和一条完成事件。分别说明验证所用的数据库。 |
| 模拟写事件失败，以新会话回查 | 整笔操作回滚；订单仍为 confirmed，版本保持原值。 |

回归至少覆盖上述新用例以及现有 `test_orders.py`、`test_stock.py`、`test_fulfillment.py`。评审时检查路由已无订单状态赋值、版本递增和履约判定；没有新增表、修改响应或重复实现履约守卫。主要副作用风险是失去锁、提前提交或漏写事件，上述用例分别覆盖。建议作为一次独立提交，可整体回退；实现者在本规格末尾追加文件清单、测试命令、结果及未验证项。

## 实际验证

- `app/api/orders.py` 将订单 ID 和已认证运营账号传给服务，再序列化订单详情。权限依赖、写会话和响应模型继续沿用原接口。
- `app/services/orders.py` 的 `complete_order` 在调用方写事务中锁单、调用履约完成守卫、递增版本并写入操作事件。
- `tests/test_order_completion.py` 覆盖 401、403、404，订单状态与履约阻塞的 409 响应，成功及重复提交，并发只完成一次，以及事件写入失败时的数据库回滚。直接调用用例后由调用方回滚，另开会话可确认原状态和版本。

从后端目录执行。使用本地测试依赖、临时 SQLite 库和测试配置。

```text
pytest -q tests/test_order_completion.py
pytest -q tests/test_order_completion.py tests/test_orders.py tests/test_stock.py tests/test_fulfillment.py
```

- 抽取服务之前，原 HTTP 接口的 9 项行为测试全部通过。
- 抽取后，订单完成、订单交易、库存和履约合计 40 项通过。两个独立 HTTP 客户端并发提交时，一次返回 200、一次返回 409，订单版本增加一次，仅写入一条含正确操作者的完成事件。事件写入失败返回 500，新会话读到原状态和版本。
- 未执行 PostgreSQL 实库并发测试。
