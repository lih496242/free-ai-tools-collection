# approval-ticket-guard — 工具审批票据重放守卫

你只批了一次，Agent 却想删第二次？很多 Agent 审批只存一个布尔值
「用户已批准」：批的是删 `/tmp/report-old.csv`，之后换参数删别的文件、
拿删除的批准去发邮件、原样再删一遍、过一小时再用——全都继承了
那声「好」。批准是对某一次具体调用的，布尔值什么都没记住。

守卫把批准变成一张签名、单次使用的票据，绑定批准的全部内容：

- **签票** `issue()`：HMAC-SHA256 签名，载荷含批准人、subject
  （哪个 Agent/会话）、工具名、参数的规范化哈希（键序无关，类型
  敏感：`100` 与 `"100"`、`True` 与 `1` 哈希不同）、签发与过期时间，
  并登记进 sqlite 票据表。
- **验票消费** `verify_and_consume()`：验签名（常数时间比较）、
  工具/subject/参数哈希逐项对账、时间窗（过期、未生效都拦），
  最后原子消费——一条 `UPDATE ... WHERE consumed_at IS NULL`，
  并发重放只有一个能赢。被拦的篡改尝试不烧票，原批准那一次
  之后仍可正常执行。
- **撤销** `revoke()`：未消费的票可撤销，撤销后再用直接拦。

## 跑

```bash
python3 approval_guard.py --demo
# ⛔ 改参数删别的文件 reason=args_mismatch
# ⛔ 拿删除批准去发邮件 reason=tool_mismatch
# ✅ 原批准那一次 reason=ok
# ⛔ 原样重放第二次 reason=replay
# ⛔ 过期后再用 reason=expired
# [naive boolean approval] effects executed: 5/5
# [ticket guard] effects executed: 1/5, attacks blocked 4/4
python3 approval_guard.py --acceptance
python3 -m unittest discover -s tests
```

在线演示：https://tech-demos-17b.pages.dev/#ticket

## 实测

19 个测试全过（含 16 线程并发重放只有一个赢）。演示：一次批准、
五次尝试——布尔批准五次全执行，票据守卫只执行原批准那一次，
改参数/跨工具/重放/过期四类攻击全拦（4/4）。验收套件：12 组坏
尝试（重放、改路径、多加字段、改参数类型、跨工具、跨 subject、
过期、未生效、伪造签名、篡改载荷、异地票据、已撤销）全拦；
8 组干净调用（正常执行、键重排、中文路径、同参数第二次批准、
过期前一秒、浮点金额自有票、空参数、篡改被拦后原调用）误拦 0。

## 边界

这是票据机制的确定性模型（固定时钟、演示密钥），不是生产审批
系统：真实部署要把密钥放 KMS/环境变量、票据表放共享存储（多
实例消费同一张表才防得住跨实例重放）、批准界面把工具名和参数
原样展示给批准人——票据绑得再死，批准人没看清参数也白搭。
参数哈希只绑你传进来的参数；工具内部再拼出来的副作用（通配符
展开、相对路径解析）要在签票前先规范化成最终形态。
