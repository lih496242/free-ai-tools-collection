# revocation-delay-guard — 权限撤销延迟守卫

人已离职、API Key 半夜还在跑？管理员点下「禁用」只改了数据库里
一行，另外五扇门可能还认旧账：带缓存角色的会话 cookie、查缓存的
API Key、挡在 DB 前面的权限缓存、连上时验一次就再不验的长连接、
以及无状态签名 token（只有签名+过期，没有可撤销的东西）。

守卫两部分（stdlib 无第三方依赖，时间显式传入、审计可回放）：

- **撤销审计** `audit(guarded, delays)`：撤销后在多个延迟点
  （+1s/+30s/+120s/+600s）逐扇门敲，报出哪扇门、拖了多久还放行。
- **纪元守卫** `AuthSystem(guarded=True)`：撤销时把该主体的
  revocation epoch +1；每张凭据带签发时的 epoch，每次访问对账；
  长连接在撤销瞬间被关。重新授权签发新 epoch 凭据，旧凭据永远
  死透——不会因为人回来，旧 Key 跟着复活。对照组只改 DB 行。

## 跑

```bash
python3 revocation_guard.py --demo
# [naive DB-row-only] after revoke 17/20 attempts still allowed, max delay 600s
# [guarded epoch+kill] after revoke 0/20 attempts still allowed
python3 revocation_guard.py --audit examples/audit.json  # 有泄漏退出码 1，可挂 CI
python3 revocation_guard.py --acceptance
python3 -m unittest discover -s tests
```

在线演示：https://tech-demos-17b.pages.dev/#revoke

## 实测

14 个测试全过。演示：凭据在撤销前 10 秒签发（人刚活跃、所有快照
都新鲜，最坏也最常见），撤销后 5 扇门 × 4 个延迟点共 20 次尝试：
只改 DB 行的系统放行 **17/20**，最长拖到 +600s 仍放行（会话/长
连接/签名 token 三扇门全程没关）；纪元守卫 **0/20**。验收：12 组
坏撤销（五扇门不同延迟）无守卫全泄漏、守卫全拦下；8 组干净用例
（撤销前正常访问、他人不受影响、重新授权新凭据可用、旧凭据不
复活）误拦 0。签名 token 真 HMAC 验签，篡改两边都拒。

## 边界

这是五扇门的确定性模型，不是你的 IdP：真实系统里把每扇门的实际
TTL 和校验路径量出来填进 `SNAPSHOT_TTL`，审计逻辑不变。纪元对账
要求每次访问能读到当前 epoch——跨区域复制时 epoch 本身的传播
延迟就是新的撤销延迟，要单独测。已经导出去的数据收不回来，
守卫只保证撤销后不再放行。
