# 🎮 在线演示：点开就能玩

**👉 https://tech-demos-17b.pages.dev**

四个真工具的浏览器演示，纯前端计算、不收集输入：密钥扫描（粘代码当场高亮疑似Key）、Clash转Surge（粘YAML直接转换，VLESS明确报错）、AI网关故障转移模拟、Telegram机器人下单流程点着走完。演示站源码与下面各工具代码都在本仓库。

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
