# deploy-version-guard — 刚发布完，一半用户报错

在线演示：https://tech-demos-17b.pages.dev/#version

## 问题

滚动发布时线上永远混跑四种组合：浏览器缓存里的老前端、新前端、还没
下线的老后端实例、新后端实例。发布前只测「新前端+新后端」一格，
另外三格全是盲区：老前端撞上改了字段的新接口、新前端撞上还没升级的
老实例、回滚时新前端配老后端。

## 守卫：2x2 兼容矩阵 + expand-contract

- 把前端契约（发什么字段、读什么字段、认哪些枚举值）和后端契约
  （收什么、必填什么、返回什么）写成 JSON，跑全部 老/新前端 x 老/新后端
  四格，任一格不兼容就拦发布，并定位到具体字段：请求缺必填、响应字段
  被删/改名、类型变了、枚举值被删。
- 修法是 expand-contract：新后端保留旧字段别名、新必填先给默认值，
  新前端容忍旧字段；等老前端流量归零，下一版再删旧字段。
- `--audit` 退出码 1，可挂 CI 发布门禁。

## 实测

结算接口 v2 把 `total_cents` 改名 `amount_cents` 并新增必填 `currency`。
滚动发布 1000 个请求（老前端缓存占 30%，后端新老实例各半）：

- 无守卫直接发：500/1000 请求失败——老前端撞新后端 150（缺 currency、
  读不到 total_cents），新前端撞老后端 350（读不到 amount_cents）。
  本地测的那一格（新x新）是绿的，上线一半用户报错。
- 守卫（矩阵全绿才发 + 别名/默认值兼容层）：0/1000。

12 组坏发布（删字段/改名/改类型/加必填/删枚举等）全部拦下并定位到
字段，8 组干净发布（加可选字段、加枚举值、保留别名等）零误拦。
14 个测试全过。

## 跑

```bash
python3 version_guard.py --demo
python3 version_guard.py --audit examples/contracts-naive.json    # 退出码 1
python3 version_guard.py --audit examples/contracts-guarded.json  # 退出码 0
python3 -m unittest discover -s tests
```

## 边界

契约是声明式的：前端实际读了没声明的字段、后端返回了没声明的
结构变化，矩阵查不到——契约要从真实代码/抓包生成或用契约测试
（consumer-driven contract）喂。语义变化（字段同名同类型但含义变了）
也查不到，那要靠版本号和业务对账。流量分布是模拟假设，真实失败数
按你的缓存命中和实例比例换算。
