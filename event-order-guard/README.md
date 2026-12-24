# event-order-guard：钱还没付，系统先退款了

支付/物流回调不保证顺序：退款先到、付款后到是常事。无脑处理
（来什么事件就把状态改成什么）会让终态被旧事件拉回去——已退款
的订单又变回已发货、甚至变回刚创建，客服和对账一起崩。

守卫三件事：

1. **单调状态机**：状态只许前进，终态（refunded/cancelled）吸收
   一切后来事件；旧事件记为 stale 丢弃并留痕，不静默。
2. **前置缓冲**：前置没满足的事件（没付款先来退款）先进缓冲，
   前置到达后按顺序回放——不丢，也不提前生效。
3. **事件去重**：同一事件 id 只处理一次；同 id 不同类型是冲突，
   单独报警。

缓冲里一直等不到前置的事件留在 `pending` 里报告：那说明上游
真的丢了事件，而不是被守卫藏起来了。

## 实测

created/paid/shipped/refunded 四个事件的全部 24 种到达排列全跑：

```
$ python3 event_order_guard.py --demo
乱序示例（退款最先到，创建最后到）: refunded -> shipped -> paid -> created
  无脑处理: refunded -> shipped -> paid -> created  最终=created 倒退=3 次
  守卫    : created -> paid -> shipped -> refunded  最终=refunded 倒退=0 次 stale=0

created/paid/shipped/refunded 全部 24 种排列:
  无脑处理: 23/24 种排列出现状态倒退（共 36 次），18/24 种最终状态不是 refunded
  守卫    : 24/24 种排列最终 refunded、倒退 0、pending 0
```

正常顺序零误报（不缓冲、不丢弃）；重复投递只生效一次；
同 id 异类型报冲突；缺前置的事件 pending 报警。
17 个测试全过：`python3 -m unittest discover -s tests`

## 用法

```bash
python3 event_order_guard.py --demo
python3 event_order_guard.py --audit examples/out-of-order.json
# audit 发现 pending/conflict 时退出码 1，可挂 CI/定时任务
```

```python
from event_order_guard import GuardedOrder
order = GuardedOrder()
order.feed("evt-1", "refunded")   # -> "buffered"（还没付款，不生效）
order.feed("evt-2", "created")    # -> "applied"
order.feed("evt-3", "paid")       # -> "applied"，缓冲的退款随即回放
assert order.status == "refunded"
```

在线演示：https://tech-demos-17b.pages.dev/#eventorder

## 边界

- 这是单订单状态机。状态集合（created/paid/shipped/delivered/
  refunded/cancelled）是订单生命周期示例，自己的业务改 `EVENTS`
  表的序号与前置即可；序号必须能排出全序，分叉状态（如部分退款
  与部分发货并行）需要拆成子状态机，别硬塞一个序号。
- 缓冲是内存的：进程重启会丢。生产环境把缓冲和状态一起落库
  （同一事务），pending 超时要告警并人工/对账兜底。
- 守卫保证"不倒退、不提前、终态不被拉回"，不保证事件本身是
  真的——验签、防重放看 webhook-guard，重复消费看
  queue-idempotency-guard，三者是配套的。
