# queue-idempotency-guard — 队列重复消费守卫

同一笔订单，怎么扣了两次钱？队列是至少投递一次（at-least-once）：
消费者扣完款、发完货，还没来得及 ack 就崩了，broker 只能重投。
没有去重，同一条消息就再扣一次、再发一次。客户先投诉，你才知道。

做法是收件箱模式（inbox pattern），本工具真投递、真落账
（sqlite3，stdlib 无第三方依赖）：去重记录和业务效果写进**同一个
事务**——要么一起提交（重投被认出、跳过），要么一起回滚
（重投正常处理，恰好一次）。同 message_id 但内容变了（金额/订单
被改）不是重复，是冲突，单独报警不静默吞掉。

- `Consumer(guarded=True).process(delivery, crash=...)`：inbox 主键
  去重 + payload 哈希冲突检测；可模拟提交前崩溃 / 提交后未 ack 崩溃
- `run(deliveries, guarded)`：同一串投递分别跑无去重与守卫，落账对账
- `audit_deliveries(deliveries)`：审计已有投递日志，定位每次重投与
  同 ID 异内容冲突（第几条、哪个 message_id）

## 跑

```bash
python3 queue_guard.py --demo
# [无去重] 投递 6 次，落账 6 笔（ORD-1001 扣两次、发两次）
# [收件箱去重] 落账 3 笔，拦重复 2 次，同ID异内容冲突 1 次
python3 queue_guard.py --audit examples/deliveries.json  # 退出码 1，可挂 CI
python3 queue_guard.py --acceptance
python3 -m unittest discover -s tests
```

## 实测

14 个测试全过。验收：12 组坏投递（精确重投、三连重投、落账后
崩溃未 ack、提交前崩溃、同 ID 金额被改/订单被换、交错重投、
延迟 20 条后重投、重复发货、重复退款、投递元数据变化、扣款+
发货各自重投）守卫全部只落账应落的笔数，无去重每组都多落；
8 组干净投递（唯一消息、同订单分期扣款、乱序到达等）误拦 0；
另验进程重启后重投仍去重（inbox 落盘）。演示：6 次投递无去重
落账 6 笔，守卫 3 笔，多扣/多发 3 笔对 0 笔。

## 边界

去重键必须是生产者给的稳定 message_id；生产者每次重试都换新 ID
的话，任何消费者去重都救不了，要先修生产者。inbox 表会一直涨，
生产环境要按重投窗口定期清理（清理早于 broker 最大重投间隔 =
重新打开重复窗口）。效果在外部系统（真扣款 API）时，inbox 事务
只能保护本地账，外部调用还要带幂等键让对方去重。
