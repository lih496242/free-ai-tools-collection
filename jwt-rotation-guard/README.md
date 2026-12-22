# jwt-rotation-guard — JWT 密钥轮换演练守卫

换个密钥，全站用户怎么被踢下线了？轮换本身没错，错在时序：
新 kid 还没进验证方 JWKS（或缓存没刷）签发就切过去了，新 token
全被 unknown_kid 拒；旧 kid 退役太早，存量 token 还没过期就验
不了。两边日志都只说「验签失败」，用户先掉线你才知道。

做法：真签真验（stdlib HMAC-SHA256，无第三方依赖），按轮换计划
回放——切换前后每 5 分钟发一个 token，在它有效期内多个年龄点
拿验证方当时实际有的 keyring 去验。还有效的 token 被拒 = 误拒，
定位到 kid、原因和时间窗：

- `sign_jwt()` / `verify_jwt()`：HS256 签验，alg 白名单（none 直接拒）、
  kid 定位、常数时间比签名、exp/nbf + leeway
- `audit_rotation(plan)`：计划含 token TTL、新 kid 发布时间、
  旧 kid 退役时间、验证方时钟偏差与 leeway；报误拒 token 数、
  每类原因的时间窗，和怎么改（先发布等缓存、旧钥至少留 TTL+leeway+偏差）

## 跑

```bash
python3 jwt_guard.py --demo
# [坏轮换] 发行 55 个 token，误拒有效 token 23 个
#   unknown_kid:key-new 验证时刻 0~25 分钟
#   unknown_kid:key-old 验证时刻 30~114 分钟
# [安全轮换] 误拒 0 个
python3 jwt_guard.py --audit examples/plan-bad.json   # 退出码 1，可挂发版流水线
python3 jwt_guard.py --acceptance
```

## 实测

13 个测试全过。验收：12 组坏轮换（切换即退役、退役过早、新钥
晚发布、JWKS 缓存 1 小时、时钟偏差压过 leeway、长 TTL 提前退役
等）检出 12/12 并定位 kid 与时间窗；8 组干净计划误拦 0。
演示计划：坏轮换误拒 23/55 个有效 token，安全轮换 0。

## 边界

只演 HS256 对称钥的时序问题；RS256/ES256 的公钥分发时序同理，
把 publish/retire 时间填进来即可，但本工具不验非对称签名。
计划里的时间是相对切换时刻的分钟数，JWKS 缓存刷新要按你验证方
实际 TTL 折算进 new_publish_min。演示密钥是假的，真密钥不要进计划文件。
