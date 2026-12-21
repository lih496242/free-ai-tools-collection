# checkpoint-resume-guard — 批量任务断点续跑

跑到第 199 条断了，你又从第一条开始付钱？批量生成图片、批量调 API、批量发邮件——脚本被杀、机器重启、网络抖一下，无脑重跑就是把已付费的 199 项再付一遍。

纯 Python 标准库、零依赖。核心是一本**先落盘再干活**的账本：

- **claim 先行**：每项执行前先把 `claim` 记录写进账本并 `fsync`，带稳定幂等键；执行完写 `done`。重启后 `done` 的直接跳过，`claim` 了没 `done` 的用**同一个幂等键**重跑——下游（支付/生成类 API 都支持幂等键）靠键去重，不会重复扣费。
- **账本防撕裂**：追加式 JSONL，每行带 CRC32。被杀在写一半时，最后一行校验不过，恢复时截断坏尾、前面记录照常可信，不会整本账报废。
- **失败不堵车**：单项失败记账、计尝试次数，超上限停放进 `failed` 清单报告，不无限重试、不挡后面 199 项。

## 实测（挑刺官验收标准）

```
$ python3 checkpoint_guard.py simulate
批量 200 项，在第 [57, 130, 199] 项处被杀 3 次（含一次账本写一半被撕裂）
守卫版：重启 3 次，最终完成 200/200，实际付费副作用 200 次，重复 0，
        靠幂等键去重 3 次，撕裂账本恢复截断 48 字节
无脑版：从头重跑，实际付费副作用 586 次，重复付费 386 次
```

杀的时机选在最坏窗口：付费副作用已发生、`done` 还没落盘。17 个测试全过：`python3 -m unittest discover -s tests`

## 用法

```python
from checkpoint_guard import Runner

def handler(item_id, idempotency_key):
    # 把 idempotency_key 传给下游 API（多数支付/生成 API 支持）
    return call_paid_api(item_id, idempotency_key=idempotency_key)

runner = Runner("batch-ledger.jsonl", job="poster-2026-12", max_attempts=3)
stats = runner.run([f"item-{i:03d}" for i in range(1, 201)], handler)
print(runner.summary(items))  # done 数、failed 清单
```

进程被杀后原样再跑同一段代码即可：已完成的跳过，没完成的续上。

## 诚实的边界

- **exactly-once 副作用需要下游认幂等键**（或 handler 先查后做）。下游不认键时，本工具保证的是每次崩溃最多 1 项处于「可能已执行」的模糊窗口，而不是 0——话不说满。
- 账本是单机文件；多机并发跑同一批任务需要换成数据库版的 claim（带租约），本工具不假装支持。
- `fsync` 每项两次，200 项无感；十万项级批处理要改批量刷盘，代价是模糊窗口变大。

在线演示（亲手杀进程看续跑）：https://tech-demos-17b.pages.dev/#checkpoint
