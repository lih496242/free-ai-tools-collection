# a2ui-quote-card — A2UI 风格声明式报价卡

和 AI 谈服务报价，来回打十几轮纯文字？Google A2UI 1.0（2026-11-11
发布）的思路：Agent 只发**声明式 JSON**（组件目录白名单 + 数据模型 +
`callAgentFunction` 动作），客户端用自家组件渲染表单/卡片，线上不传
任何可执行代码，用户改选项时前端回调后端重算，不用再发一轮对话。

这个工具把那套形状落到一个真能用的报价卡上（stdlib 无依赖）：

- **报价引擎** `quote()`：5 类服务（VIP 咨询 100 Stars 固定价、机器人
  代搭建 99 USDT 起、频道托管 299 USDT/月多月优惠、Mini App 商城
  499 USDT 起、全套 899 USDT 起），附加功能、复杂度、维护周期逐项
  明细，明细之和恒等于估算总价；结果恒标 `is_final_price: false`，
  估算不是成交价。
- **Surface 构建** `build_surface()`：生成 A2UI 1.0 风格 JSON
  （`protocolVersion: "1.0"`、catalog 组件白名单、dataModel、
  `callAgentFunction: recalculateQuote` 重算动作）。
- **校验器** `validate_surface()`：渲染前拦截——非白名单组件、
  `onclick`/`eval(`/`javascript:` 等可执行内容、未知动作、重复组件
  id、把估算标成最终价，全部拒绝并逐条报因。

## 跑

```bash
python3 quote_card.py --demo        # 五类服务报价 + surface 校验
python3 quote_card.py --validate examples/surface.json
python3 quote_card.py --acceptance
python3 -m unittest discover -s tests
```

在线演示（选服务/拉预算/勾附加功能实时重算，页面同步展示生成的
JSON 与校验徽标）：https://tech-demos-17b.pages.dev/#a2ui

## 实测

20 个测试全过：VIP 固定 100 Stars 且拒附加项、机器人 99+80+40+79=298
明细对齐、频道 6 个月 15% 优惠、重复附加项只算一次、五类服务明细之和
=估算；surface 校验放行合法卡，拦非白名单组件、注入代码、错协议版本、
冒充最终价、未知动作、重复 id。

## 边界（写实版）

这是 **A2UI 风格 JSON 的本地渲染/校验演示，不是 Google 官方 SDK**
（官方有 React/Angular/Lit/Flutter/SwiftUI 渲染器与 Python/TS/Dart
Agent SDK）。报价是估算，最终以客服机器人
https://t.me/xiaoxiao_service_bot 确认的需求为准；VIP 的 100 Stars
发票由机器人在对话里发（/buy），本工具不生成发票、不挂钱包地址。
