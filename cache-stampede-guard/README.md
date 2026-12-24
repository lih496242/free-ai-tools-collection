# 热 key 刚过期，请求全冲向数据库：cache-stampede-guard

缓存击穿：一个热点 key 过期的那一瞬，所有并发请求同时 miss、
同时回源。一次过期变成几百次一模一样的数据库查询；源站排队、
超时，缓存还填不回去，下一波继续冲。大促、秒杀、热点接口
上线前最容易在这里翻车——平时压测没事，因为 key 还没过期。

这个工具两层，都能跑：

1. **真并发缓存 `StampedeCache`**（纯标准库，线程安全）
   - 单飞合并（singleflight）：同一 key 只有一个线程回源，
     其余等它并共享结果；回源失败不缓存、等待者里只有一个
     重试，失败也不会二次击穿。
   - 逻辑过期（stale-while-revalidate）：过期后一段窗口内先
     返回旧值、后台只起一个刷新，请求不等源站。
   - TTL 抖动：同批写入的 key 过期时刻被种子随机打散，
     不会同一秒集体过期。
2. **确定性模拟 `simulate()`**：把过期瞬间建模成可复现的数字——
   N 个请求同时打到已过期热 key，源站并发上限、单次耗时、
   请求截止时间都可调，算回源次数/成功/超时。放 CI 里当
   上线前热点检查，参数改坏了数字立刻变。

## 跑

```bash
python3 stampede_guard.py --demo
# [  naive] requests=200 origin_fetches=200 succeeded=60 timed_out=140 amplification=200x
# [guarded] requests=200 origin_fetches=1 succeeded=200 timed_out=0 amplification=1x
# [  stale] requests=200 origin_fetches=1 succeeded=200 timed_out=0 amplification=1x
python3 stampede_guard.py --acceptance   # 12 组坏场景 + 8 组干净场景
python3 stampede_guard.py --requests 500 --latency-ms 300 --capacity 20 --deadline-ms 1000
python3 -m unittest discover -s tests
```

在线演示：https://tech-demos-17b.pages.dev/#stampede

接入自己的代码：

```python
from stampede_guard import StampedeCache
cache = StampedeCache(ttl=60, stale_window=30, jitter=0.1)
product = cache.get(f"product:{pid}", lambda k: db.fetch_product(pid))
```

## 实测

16 个测试全过，含真并发：64 线程同时打同一 key 只回源 1 次；
过期后 32 线程突发只回源 1 次；回源持续失败时并发峰值仍是 1
（重试不击穿）；不同 key 互不阻塞并行加载；逻辑过期窗口内
20 次读全部立刻返回旧值、后台刷新只有 1 个。模拟验收：
12 组坏场景（50~1000 并发）无保护回源次数=请求数且全部出现
超时，守卫回源恒为 1、请求全成功；8 组干净场景（小并发/
源站宽裕）守卫不添乱，成功数不变、回源不多于无保护。

头条场景：200 请求、源站单次 300ms、并发上限 20、截止 1000ms
——无保护回源 200 次、只成功 60、超时 140；单飞合并回源 1 次、
200 全成功；逻辑过期同样 1 次且请求零等待。

## 边界

单飞合并是单进程内的：多实例部署时每个实例各回源一次，
放大倍数从「请求数」降到「实例数」，要再压需要分布式锁或
逻辑过期（旧值先顶着，刷新谁抢到谁做）。模拟是确定性模型
（请求同一时刻到达、源站 FIFO 批次），真实流量有到达分布，
数字用来比方案和卡 CI，不当容量规划的唯一依据。逻辑过期
返回的是旧数据，价格/库存这类强一致字段要缩短 stale 窗口
或不用。
