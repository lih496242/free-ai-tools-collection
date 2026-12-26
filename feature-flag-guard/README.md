# feature-flag-guard — 开关开了，功能没来

在线演示：https://tech-demos-17b.pages.dev/#flag

## 问题

同一个账号，手机是新版、网页还是旧版；前端把新按钮亮出来，
点下去后端接口说没开通；出了事把开关关了，过一会儿还有人在用。
灰度开关不一致通常不是开关坏了，而是四层对不齐：

- **分桶层**：各端拿不同标识分桶（user_id / device_id / 匿名 id），
  或盐不同，或每请求随机——同一用户各端落进不同桶，刷新还换边。
- **开关层**：前端 enabled、后端没开（或反过来）；拉不到配置时
  各端默认值相反，故障时行为打架。
- **缓存层**：关开关（kill switch）不失效缓存，TTL 内旧配置继续放行，
  关了等于没关。
- **配置层**：各端版本/放量比例不一致，有端还拿着上一版（30% vs 10%）。

## 守卫

1. **一个分桶函数**：桶号 = `hash(salt, flag, subject) % 10000`，
   全端共用同一标识和同一把盐；放量 10%→50% 只进不出，
   已进的人不会被踢出去。
2. **kill switch 优先于一切**（含白名单），且必须失效缓存。
3. **上线前对账**：`audit_surfaces()` 把 web/mobile/backend 的
   配置逐项比对，问题带稳定错误码并定位到层
   （bucketing/switch/cache/config），退出码 1 挂 CI。
4. **事后定位**：`audit_decisions()` 从决策日志里揪出三端
   不一致的具体用户。

## 实测

200 个用户 × 3 端，放量 30%（web 按 device_id 分桶、mobile 盐不同、
backend 还在上一版 10%）：

- 各端自己分桶：**113/200 个用户三端不一致**；
  统一分桶键+盐+版本：**0**。
- 出事关开关：缓存 TTL 600s 不失效，**114 人仍被放行**；
  关开关失效缓存：**0**。
- 12 组坏配置（分桶键/盐/随机分桶/开关/默认值/放量/版本/
  关开关缓存/TTL 过长…）全部检出并定位到层，
  8 组干净配置零误报。14 个测试全过。

## 跑

```bash
python3 flag_guard.py --demo
python3 flag_guard.py --audit examples/surfaces-bad.json    # 退出码 1，10 处问题定位到层
python3 flag_guard.py --audit examples/surfaces-clean.json  # 退出码 0
python3 -m unittest discover -s tests
```

## 边界

它保证"同一个用户在各端看到同一个开关结果"，不保证开关背后的
功能本身没 bug。匿名用户登录前后标识变化（anonymous_id → user_id）
仍会换桶，要靠登录时把匿名桶迁移/合并；配置下发通道本身的延迟
（推送没到某台机器）要靠版本对账报警、不能靠它消除。
