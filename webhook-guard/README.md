# webhook-guard

《回调丢了，订单去哪了？》

支付成功了，订单却没开通——多半不是支付平台的错，是你的回调处理少了三件套。
webhook-guard 把这三件事做成一个纯 Python 标准库、零依赖的小工具（SQLite 存事件）：

| 故障 | 后果 | 防法 |
|---|---|---|
| 伪造回调被当真 | 没付钱也开通 | HMAC-SHA256 签名校验（`t=时间戳,v1=签名`，签的是 `时间戳.原始body`）+ 5 分钟时间窗防重放 + 常量时间比较 |
| 同一事件投递两次 | 重复开通/重复发货 | 按 `event_id` 幂等去重；同 id 不同 payload 直接拒绝并暴露，不静默吞掉 |
| 处理时服务正好挂了 | 事件丢了，单也丢了 | 先落库再处理；失败进死信队列，指数退避重试（30s 起、上限 1h、最多 5 次），可一键重放 |

关键顺序：**事件先写进库，再跑 handler**。进程中途死了，事件还在盘上能重放；
发送方重投同一个 `event_id`，会被识别为 duplicate，handler 不会跑第二次。

还有个反直觉的点：重复事件和进死信队列的事件，HTTP 层都回 **200**——事件已经
安全落库了，就该让发送方停止重试。回 500 是重试风暴的起点。

## 怎么跑

```bash
# 注入三种故障，看它怎么扛（正常/重复/伪造/重放旧包/服务宕机/重放恢复）
python3 webhook_guard.py simulate

# 起一个演示接收服务（密钥走环境变量，不要写进代码）
WEBHOOK_SECRET=whsec_xxx python3 webhook_guard.py serve --port 8787

# 看死信队列 / 手动重放
python3 webhook_guard.py list
python3 webhook_guard.py replay

# 测试
python3 -m unittest discover -s tests -v
```

## 接进你自己的服务

```python
import os
from webhook_guard import WebhookGuard

guard = WebhookGuard("events.db", secret=os.environ["WEBHOOK_SECRET"])

def open_order(event):          # 你的业务处理，抛异常 = 进死信队列
    ...

# raw_body 必须是原始字节，不要先 json 解析再重新序列化——
# 重新序列化会改变字节，签名就对不上了，这是最常见的接不通原因。
result = guard.receive(raw_body, request.headers["X-Signature"], open_order)
# result.status: processed | duplicate | rejected | dead_lettered
```

定时重放（cron 每分钟跑一次，只重试到期的）：

```python
guard.replay(open_order, only_due=True)
```

## 实测

- 13 个单元测试全过：签名通过/伪造/篡改 body/旧时间戳重放/畸形头不崩、
  重复投递不重处理、同 id 换 payload 拒绝、handler 失败进死信后重放成功、
  退避期内 cron 重放不抢跑、5 次失败后 given_up。
- `simulate` 注入 6 步故障：两笔订单各只开通一次。
- HTTP 层真验：valid → `processed`，同包重发 → `duplicate`，
  伪造签名 → 400 `rejected`。
- 踩坑记录：第一版 SQLite 连接没开 `check_same_thread=False`，
  HTTP handler 线程一进来就抛 `ProgrammingError`——回调处理恰恰是最不能
  在这种地方崩的地方。已改成跨线程连接 + 锁串行化存储访问。

在线演示（点开就能玩，纯前端模拟、不收集输入）：
https://tech-demos-17b.pages.dev/#webhook

需要帮你排查丢单、把去重和重放接进现有回调，私信客服 @xiaoxiao_service_bot
