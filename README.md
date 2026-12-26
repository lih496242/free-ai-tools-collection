# 37 个能跑的开发者工具 · 点开就能玩

不是资料合集。每个工具都有可运行代码、测试（合计 616 个，全过）；演示站点开就能试（纯前端，不收集、不上传你粘贴的内容）。

👉 在线演示：https://tech-demos-17b.pages.dev

| 工具 | 解决什么 | 实测 | 演示 |
| --- | --- | --- | --- |
| mcp-permission-guard | MCP 工具越权：声明审计 + 行为轨迹对账 | 埋 10 个越权拦截 10/10，正常调用误拦 0，21 测试 | /#mcp |
| secret-scanner | 代码里漏出的密钥扫描 | 埋入假密钥全检出，占位符/UUID 不误报，18 测试 | 演示站 01 |
| webhook-guard | 支付回调丢单/重投/伪造 | 故障注入下两笔订单各只开通一次，13 测试 | /#webhook |
| queue-idempotency-guard | 队列重复消费、重复扣款 | 12 组坏投递全只落账应落笔数，8 组干净误拦 0，14 测试 | 演示站 18 |
| long-task-cancel-guard | 长任务点了停止还在扣额度/写库 | 12 组坏取消写库/扣费全 0，8 组干净误杀 0，15 测试 | /#cancel |
| ledger-reconcile-guard | 订单对账：漏单/重单/金额差/退款冲正 | 埋 20 处差异检出 20/20，误报 0，21 测试 | /#ledger |
| jwt-rotation-guard | JWT 密钥轮换把有效令牌误杀 | 12 组坏轮换检出 12/12，8 组干净误拦 0，13 测试 | /#jwt |
| openapi-breaking-guard | OpenAPI 破坏性变更上线才发现 | 埋 12 处破坏检出 12/12，8 组干净误拦 0，12 测试 | /#openapi |
| pagination-drift-guard | 分页翻页时数据漂移、重复漏看 | 12 组漂移检出 12/12，游标法零重复零漏，18 测试 | /#pagination |
| structured-drift-guard | 上游返回结构悄悄变了 | 埋 15 处漂移检出 15/15，10 组干净误拦 0，16 测试 | /#drift |
| phish-link-guard | 仿冒域名/钓鱼链接 | 仿冒 30/30 检出，正常 20 条误拦 0，17 测试 | /#phish |
| checkpoint-resume-guard | 长任务中断重跑、重复付费 | 200 项杀 3 次重复 0（裸重跑重复 386），17 测试 | /#checkpoint |
| rag-citation-guard | RAG 回答编造引用 | 改数字/日期/编句子 15/15 检出，正确改写误拦 0，20 测试 | /#rag |
| token-budget-guard | LLM 成本失控熔断 | 40 线程竞态只放行 5；失控循环 $1 预算只花 $0.9870，14 测试 | /#budget |
| retry-storm-guard | 重试风暴打爆下游 | 无脑重试 5780 请求/40 成功 → 守卫 129/100 成功，20 测试 | /#retry |
| sse-resume-guard | SSE 断流丢字/重复 | 随机断连 10 次，续传零丢零重，21 测试 | /#sse |
| AI API 网关 | 免费模型 429/超时故障转移 | Groq/OpenRouter/Gemini 三上游切换，12 测试 | 演示站 03 |
| clash2surge | Clash 订阅转 Surge | Trojan/SS/AnyTLS/VMess/Hysteria2，VLESS 逐条报错跳过，21 测试 | 演示站 02 |
| telegram-bot-template | 客服机器人骨架 | 五语言、订单状态机、会员到期，24 测试 | 演示站 04 |

| migration-rollback-guard | 数据库迁移回滚残留、旧代码读不了 | 4 故障点注入，守卫残留 0、旧代码读 250 行，15 测试 | /#rollback |
| context-compression-guard | 上下文压缩丢禁区/标识 | 20 事实 6 轮守卫禁区丢 0，15 测试 | /#context |
| revocation-delay-guard | 人离职了旧 Key 还能跑 | 撤销后 20 次尝试守卫放行 0/20，14 测试 | /#revoke |
| kb-delete-guard | 知识库删了文件 AI 还在引用旧版 | 只删文档行残留 8 处仍引旧版，墓碑守卫 0，16 测试 | /#kbdelete |
| a2ui-quote-card | AI 报价只会打字：A2UI 风格声明式报价卡 | 选服务实时估算、JSON 白名单校验拦注入，20 测试 | /#a2ui |
| approval-ticket-guard | 批一次 Agent 删五次：审批票据重放/换参数/跨工具 | 一次批准五次尝试只执行 1 次、攻击拦 4/4，12 组坏尝试全拦 8 组干净误拦 0，19 测试 | /#ticket |
| cache-stampede-guard | 热 key 过期瞬间请求全冲源站（缓存击穿） | 200 并发无保护回源 200 次超时 140，单飞守卫回源 1 次全成功，16 测试 | /#stampede |
| pool-exhaustion-guard | 一个慢租户占满连接池、其他租户全超时 | 池子10慢30+正常20：无隔离正常0/20，舱壁隔离正常20/20，16 测试 | /#pool |
| backup-restore-guard | 备份天天显示成功、真恢复是空表 | 12 种坏备份恢复演练全抓，只看日志 11 个还绿，12 测试 | /#backup |
| event-order-guard | 回调乱序：退款先到、付款后到，终态被旧事件拉回 | 24 种排列无脑处理 23 种倒退/18 种终态错，守卫 24/24 正确，17 测试 | /#eventorder |

| distributed-lock-guard | 锁过期后旧工人迟到写入覆盖新数据 | 12 组坏暂停无守卫全覆盖、fencing 守卫全拒，8 组干净零误拒，16 测试 | /#fencing |
| deploy-version-guard | 滚动发布版本错配：老前端撞新接口、新前端撞老实例 | 1000 请求无守卫失败 500，2x2 矩阵守卫 0，14 测试 | /#version |
| audit-log-guard | 审计日志被悄悄改/删/砍尾/重算冒充 | 12 组篡改全检出定位，8 组干净零误报，18 测试 | /#auditlog |
| feature-flag-guard | 灰度开关三端不一致：手机新版网页旧版、关开关缓存还放行 | 200用户×3端各端自己分桶113人不一致、关开关后仍放行114人，统一守卫0/0，14 测试 | /#flag |

| zip-slip-guard | 解压穿越：../、绝对路径、反斜杠、符号链接两步走写到目录外 | 12 组坏包无脑解压全落目录外、守卫全拦定位，8 组干净零误拦，15 测试 | /#zipslip |
| concurrent-overwrite-guard | 两人同改一张单都保存成功、内容却没了（丢更新） | 10 人同改无守卫丢 9/10、乐观锁+字段合并丢 0，12 组抢写审计全定位 8 组顺序零误报，16 测试 | /#overwrite |

| open-redirect-guard | 登录跳转被送去假网站：双斜杠/反斜杠/编码/@混淆/全角斜杠 | 12 组坏跳转朴素前缀检查放行 8/12、守卫全拦定位，8 组干净零误拦，20 测试 | /#redirect |

| dns-rebind-guard | DNS重绑定：查时公网、连时内网（链接抓取/Webhook/远程导入） | 12 组坏解析守卫从不连内网、8 组干净零误拦，16 测试 | /#dnsrebind |

更新和新工具发在 Telegram：AI工具精选 @Hongshange ｜ 海外赚钱情报站 @xiaoxiao7758

---

# free-ai-gateway：OpenAI 兼容的免费 AI API 网关

一个接口，背后接 Groq、OpenRouter、Gemini 三家免费层 API。任何一家被限流（429）、挂了（5xx）或超时，自动切下一家，调用方只看到一个稳定的 OpenAI 格式端点。纯 JS、零依赖，跑在 Cloudflare Workers 上；也可以直接读源码改到自己的运行时。

## 架构

```
调用方（任何 OpenAI SDK / curl）
        │  POST /v1/chat/completions   model: "free-fast" | "free-smart"
        ▼
┌──────────────────────────────────────────────┐
│ 网关 (src/worker.js)                          │
│  1. 可选网关鉴权 GATEWAY_API_KEY               │
│  2. 按 IP 限流（内存计数，单实例）             │
│  3. 模型别名映射 free-fast/free-smart          │
│     → 各上游具体模型（CONFIG 集中配置）         │
│  4. 按顺序试上游，429/5xx/超时自动故障转移      │
│  5. 响应归一化为 OpenAI chat.completion 格式   │
└──────┬──────────────┬──────────────┬─────────┘
       ▼              ▼              ▼
   Groq           OpenRouter      Gemini
   (OpenAI 兼容)   (OpenAI 兼容)   (OpenAI 兼容端点)
```

接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI 兼容聊天补全，支持 `stream: true` 透传 |
| GET | `/v1/models` | 列出可用别名 |
| GET | `/health` | 各上游是否已配置 Key（不返回 Key 本身） |

模型别名（改 `src/worker.js` 里的 `CONFIG` 即可换模型/顺序/超时）：

| 别名 | Groq | OpenRouter | Gemini |
|---|---|---|---|
| `free-fast` | llama-3.1-8b-instant | meta-llama/llama-3.3-70b-instruct:free | gemini-2.0-flash-lite |
| `free-smart` | llama-3.3-70b-versatile | deepseek/deepseek-chat-v3-0324:free | gemini-2.0-flash |

上游免费模型上下线频繁，某个模型报 404/400 时改 CONFIG 里的映射即可；网关对 429/5xx/超时自动转移，对其它 4xx 直接返回上游错误，方便定位是请求问题还是模型问题。

## 部署（Cloudflare Workers）

```bash
npm install -g wrangler        # 或 npx wrangler
wrangler login
wrangler secret put GROQ_API_KEY        # 至少配一家，三家都配才有故障转移
wrangler secret put OPENROUTER_API_KEY
wrangler secret put GEMINI_API_KEY
wrangler secret put GATEWAY_API_KEY     # 可选：给网关本身加一道鉴权
wrangler deploy
```

本地开发：复制 `.dev.vars.example` 为 `.dev.vars` 填自己的 Key，然后 `wrangler dev`。`.dev.vars` 已在 `.gitignore` 里，不要提交真实 Key。

## 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `GROQ_API_KEY` | 至少一家 | console.groq.com 申请 |
| `OPENROUTER_API_KEY` | 至少一家 | openrouter.ai 申请 |
| `GEMINI_API_KEY` | 至少一家 | aistudio.google.com 申请 |
| `GATEWAY_API_KEY` | 否 | 设置后调用方必须带 `Authorization: Bearer <它>` |
| `RATE_LIMIT_PER_MINUTE` | 否 | 每 IP 每分钟上限，默认 60 |

## 调用示例

```bash
curl https://<你的worker域名>/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -d '{
    "model": "free-fast",
    "messages": [{"role": "user", "content": "用一句话介绍你自己"}]
  }'
```

响应是标准 OpenAI `chat.completion` 格式，额外带 `x_gateway_upstream` 字段和同名响应头，标明实际由哪家上游回答，方便排查。现有 OpenAI SDK 把 `base_url` 指向网关、模型名换成别名即可，不用改其它代码。

## 测试

```bash
node --test
```

12 个单元测试，mock fetch，不需要任何 Key、不真调用上游：覆盖别名解析、路由与模型映射、429/5xx/超时故障转移、全挂返回 502 且不泄露 Key、未配置上游跳过、限流窗口、健康检查、OpenAI 格式归一化、参数校验与网关鉴权。

## 和直接调单家 API 的区别

直接调单家：免费额度用完或被限流，程序就报错停摆；换一家要改 base URL、模型名和错误处理。网关把三家免费额度叠在一起轮换，单家限流自动绕开，调用方代码零改动；代价是多一跳延迟，且不同上游模型输出风格不完全一致——对草稿、分类、摘要这类任务无所谓，对要求输出严格一致的场景请固定单家。

## 限制（写实版）

- 限流是单实例内存计数，Workers 多实例时每个实例各算各的，只能防单点滥用，不是全局精确限流；要精确限流需接 KV/Durable Objects。
- 免费额度、可用模型、限流规则由各上游决定且经常变，本项目不承诺任何额度或可用性。
- 流式响应是透传上游 SSE；流已经开始后上游中断，无法中途转移到另一家。
- 只做聊天补全，不做 embedding、图片、音频等其它 OpenAI 接口。
- 网关不存储请求内容；但请求会经过你部署的 Worker，上游各自的数据政策以其条款为准。

---

维护者频道：AI工具精选 https://t.me/Hongshange · 海外赚钱情报站 https://t.me/xiaoxiao7758 · 客服机器人 https://t.me/xiaoxiao_service_bot
