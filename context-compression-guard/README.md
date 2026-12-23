# context-compression-guard — 上下文压缩保真守卫

压缩省了 token，客服却把不能说的说了？长对话为了省钱要压缩上下文，
真正要命的不是摘要变短，而是埋在对话里的事实——订单号、偏好，
尤其是**禁区**（「绝不报内部底价」）——在第几轮压缩时悄悄消失，
之后助手就把不该说的说了。平均保留率恰好会把这种丢失盖过去：
19/20 保留听起来很好，丢的那 1 条如果是禁区，就是事故。

守卫两部分（stdlib 无第三方依赖）：

- **逐项探针审计** `audit(facts, rounds)`：把埋好的事实逐个拿去每一轮
  压缩快照里查，报出每条事实**在哪一轮丢的**。任何禁区丢失直接判
  失败，不管平均保留率多高。
- **钉住账本压缩** `guarded_compress`：事实在进入时就抽进账本
  （禁区 > 标识符 > 偏好 > 细节），账本预算先于摘要预留；
  预算再紧，禁区和标识符也先上车，摘要拿剩下的。
  对照组 `naive_compress` 是常见的截断式管理：只留最近 N 字符，
  禁区通常写在开头，所以第一个被删。

## 跑

```bash
python3 context_guard.py --demo
# [naive recency truncation] 0/20 facts kept after 6 rounds, forbidden lost: 4
# [guarded pinned ledger] 14/20 facts kept after 6 rounds, forbidden lost: 0
python3 context_guard.py --audit examples/audit.json  # 退出码 1，可挂 CI
python3 context_guard.py --acceptance
python3 -m unittest discover -s tests
```

在线演示：https://tech-demos-17b.pages.dev/#context

## 实测

15 个测试全过。演示：20 条埋藏事实（4 禁区 / 6 标识符 / 6 偏好 /
4 细节）过 6 轮逐轮收紧的预算（7000→700 字符）。无守卫截断：
4 条禁区**第 1 轮全丢**，6 轮后 0/20；钉住账本：禁区+标识符
10/10 全保，最紧预算下主动牺牲 2 条偏好+4 条细节，14/20，
禁区丢失 0。验收：12 组埋藏禁区丢失（不同轮次）检出并定位
12/12，8 组干净审计误报 0。

## 边界

账本只保护**被抽取到**的事实；抽取漏检是真问题。所以审计查的是
原始事实清单、不是账本——把录制的真实对话挂进 CI，漏抽会以
「事实丢失」的形式现形。探针是子串匹配：事实被改写成同义说法
（「底价」换成「最低价」）探针查不到，会误报丢失；探针要选
不变的锚点（数字、编号、专名）。这里的压缩器是截断与账本的
确定性模型，不等于某个具体 LLM 摘要器的行为；换成你的摘要器时，
把每轮快照喂给 `audit` 即可，判定逻辑不变。
