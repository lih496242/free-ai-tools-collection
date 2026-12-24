# pool-exhaustion-guard：一个慢接口，把整个连接池堵死了

多租户网关 / 高并发 API 共用一个连接池时，最常见的雪崩不是池子太小，
而是一个慢上游把连接全占住：其他租户自己的上游明明健康，却只能排队
等连接，等到请求截止时间过了还没轮到。加池子只是把雪崩推迟。

守卫是舱壁隔离（bulkhead）：给每个租户设并发上限，池子里永远留一截
保留区给其他人；再加有界的取连接超时，排队太久就快速失败，不把整个
请求预算耗在等待上。

## 三件套

- `BulkheadPool`：真线程池（条件变量 + 每租户上限 + 取连接超时 + 统计），
  套在真实连接借出外面即可。`per_tenant_cap >= total` 直接报错——
  那等于没有保留区。
- `simulate()`：确定性离散事件模拟，同一套策略先算再上。
  是模型不是压测，数字对输入精确。
- `audit_config()`：静态检查池子配置（无舱壁、上限盖住全池、无取连接
  超时、超时超过请求截止、池子永远用不满），CLI 模式有问题退出码 1，
  可挂 CI。

## 实测

演示场景：池子 10，慢租户 30 个请求（单次 800ms）先到，
正常租户 20 个（单次 50ms）紧随其后，截止 1000ms。

```
$ python3 pool_guard.py --demo
naive shared pool: normal 0/20 ok (max wait 2450ms), slow 10/30 ok, total 10/50
bulkhead cap=7 (reserve 3): normal 20/20 ok (max wait 300ms), slow 7/30 ok, total 27/50
```

无隔离时正常租户全军覆没（最长等 2450ms 连接）；隔离后 20/20 成功，
代价是慢租户第一波少占 3 个连接（10→7），有界、可算。
12 组坏场景（池子 5/10/20 × 慢流量 4 种形状）隔离后正常租户成功数
全部高于无隔离；干净流量两种模式都 40/40，不误伤。
真线程测试：4 个慢线程占满上限后，正常租户仍能立刻拿到保留区连接，
第 5 个慢请求被上限挡住（哪怕池子里还有空位）。

16 个测试全过：`python3 -m unittest discover -s tests`

## 用法

```python
from pool_guard import BulkheadPool, PoolTimeout

pool = BulkheadPool(total=10, per_tenant_cap=7, acquire_timeout=0.2)
try:
    with pool.lease(tenant_id):
        conn = checkout_real_connection()
        ...
except PoolTimeout:
    return 503  # 快速失败，别排队到截止
```

配置审计：`python3 pool_guard.py --audit examples/pool-config.json`

在线演示：https://tech-demos-17b.pages.dev/#pool

## 边界

- 舱壁是单进程内的；多实例时每个实例各留保留区，慢租户总占用上限
  = 单实例上限 × 实例数， sizing 时要乘回去。
- 上限太低会浪费池子：`audit_config` 会报 `pool_unusable`；
  租户数多时考虑按租户权重分档，而不是一刀切。
- 模拟假设服务时间固定、到达顺序已知；真实流量有抖动，
  保留区大小要用自己的 p99 服务时间重算，别照抄 3。
