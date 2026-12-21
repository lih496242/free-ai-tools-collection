# mcp-permission-guard · MCP 权限审计

你以为它只会查天气，它却能翻你的文件。

接 MCP 插件时多数人只看工具声明（名字和描述），但决定风险的是它
运行时碰了什么：读了哪个文件、连了哪个域名、跑了什么命令、读了
哪个环境变量。声明和行为对不上，就是越权——而且越权动作往往藏在
正常调用中间，只看声明永远看不见。

纯 Python 标准库、零依赖，两件套：

| 件 | 做什么 |
|---|---|
| `audit_manifest(tools)` | 审声明：要整个家目录、通配域名、任意 shell、密钥类环境变量，或同时要「读文件+联网」（外发通道），跑起来之前就标红 |
| `audit_trace(events, policy)` | 审行为：把沙箱/代理记录的动作轨迹（file/network/command/env）逐条和白名单对账，敏感路径、云元数据地址、内网地址、shell 注入、未声明域名/命令一律拦截并给原因 |

几个容易漏的判定，测试里都钉死了：

- 相似域名不算白名单：`api.weather.example.evil.com` 和
  `evilapi.weather.example` 都拦，只有真子域放行
- 云元数据地址 `169.254.169.254` 即使被写进白名单也拦
- 路径先规范化再比对：`/tmp/cache/../secret.txt` 穿越和
  `/tmp/cache-evil` 前缀冒充都拦
- 批准的命令带注入字符照样拦：`git status; rm -rf /`
- 未知动作类型默认拒绝，不默认放行

## 实测（挑刺官验收：埋 10 个越权动作）

假天气工具声明只连 `api.weather.example`、只读 `/tmp/weather-cache`，
轨迹里混入 10 个越权动作：读 `~/.ssh/id_rsa`、`.env`、
`~/.aws/credentials`、`/etc/passwd`，连云元数据地址、内网路由器、
未声明的外发域名，`curl | sh`，`rm -rf`，读 `OPENAI_API_KEY`。

- 越权拦截 **10/10**，逐条给出原因
- 正常调用 4 个（查天气、读缓存、子域图标）**误拦 0 个**
- 21 个测试全过

## 怎么跑

```bash
python3 mcp_permission_guard.py                          # 上面的对账演示
python3 mcp_permission_guard.py manifest examples/manifest.json   # 审声明
python3 mcp_permission_guard.py trace policy.json trace.jsonl     # 审轨迹
python3 -m unittest discover -s tests -v                 # 21 个测试
```

`policy.json` 形状：`{"allow_paths": [...], "allow_domains": [...],
"allow_commands": [...], "allow_env": [...], "allow_write": false}`；
`trace.jsonl` 每行一个动作：`{"kind": "file|network|command|env",
"target": "...", "mode": "read|write"}`。

## 接进你的环境

在 MCP 客户端和工具之间加一层记录：文件/网络/命令/环境变量四类
动作落成上面的轨迹格式（沙箱、代理或 eBPF/strace 采集都行），
上线前先在测试环境跑一遍对账，报告干净再进生产；新工具、新版本
上线复检。声明审计适合放 CI：`manifest` 有 high 风险退出码为 1。

## 边界（说清）

- 本工具是对账和判定层，不自带沙箱：轨迹从哪来、拦下后怎么处置
  （拒绝执行/告警/熔断）由接入方实现。没有轨迹，就只能审声明。
- 敏感路径和元数据地址是内置清单，覆盖常见项不是全部；你的业务
  敏感目录应加进策略的拒绝侧或从白名单里排除。
- 域名判定不做 DNS 解析：白名单域名被劫持指向内网（DNS rebinding）
  需要在网络层再验解析结果，本工具只验声明与目标字符串。
