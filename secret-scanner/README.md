# secret-scanner

AI 帮你写完代码，顺手把 API Key 也推上去了？

提交前扫出写死在代码里的 API Key / token / 密码，**脱敏报告**
（只露头尾，报告本身不泄密），发现就以退出码 1 **拦下提交**。
纯 Python 标准库，不联网，零依赖。

Scan for hardcoded API keys/tokens/passwords before you commit.
Redacted report (head/tail only), exit code 1 blocks the commit.
Pure Python standard library, no network, zero dependencies.

## 怎么跑 / Usage

```bash
# 扫当前目录（或指定路径）
python3 secret_scanner.py .

# 只扫暂存区新增行（pre-commit 钩子用的就是这个）
python3 secret_scanner.py --staged

# 装 pre-commit 钩子，之后每次 git commit 自动扫
python3 secret_scanner.py install-hook

# 机器可读报告 / 按检出的变量名生成 .env.example
python3 secret_scanner.py --json .
python3 secret_scanner.py --write-env-example .
```

实测输出（演示项目里埋了 3 个假密钥、1 个干净文件）：

```text
BLOCKED: 3 possible hardcoded secret(s) found (values redacted):
  ./app.py:2  openai-api-key  sk-A...Ef6h (len=51)
  ./app.py:3  hardcoded-credential [db_password]  Tr0u...!mQ7 (len=18)
  ./bot.py:1  telegram-bot-token  1234...Fg3h (len=44)
```

退出码 1；干净文件（`os.environ[...]` 读密钥、占位符）不误报。
扫本仓库全部工具目录约 0.1 秒。

## 能验出什么 / Detectors

| 类型 | 形式 |
|---|---|
| OpenAI / Anthropic key | `sk-...` / `sk-ant-...`（含 `sk-proj-`） |
| GitHub token | `ghp_/gho_/...`、`github_pat_...` |
| AWS Access Key ID | `AKIA...` / `ASIA...` |
| Google API key | `AIza...` |
| Slack / Stripe / Telegram bot token | `xoxb-...` / `sk_live_...` / `123456789:AA...` |
| JWT、私钥头 | `eyJ....eyJ....`、`-----BEGIN ... PRIVATE KEY-----` |
| 写死的凭据赋值 | `db_password = "..."` 这类：变量名含 api_key/secret/token/password 且值长、无空格、高熵（Shannon 熵 ≥ 3.0） |

## 误报怎么压 / False positives

- 占位符不报：`your-api-key-here`、`xxx`、`changeme`、`<...>`、
  `${...}`、`not-a-real-...`、含 test/fake/dummy/sample 的假值
- UUID、32–64 位纯十六进制哈希不报（它们长得像密钥但不是）
- 从环境变量读的不报；带空格的人话短语（如密码提示）不报
- 单行豁免：在行尾加注释 `# secret-scan: allow`

## 踩坑记录 / Pitfalls found while building

1. **报告不能把完整密钥打出来**——扫描工具自己成了泄密渠道。
   所以只输出头 4 + 尾 4 + 长度，测试里专门断言完整值不出现在报告中。
2. **只扫 `sk-` 开头是糊弄**：写死的 `db_password`、Telegram bot
   token、私钥头同样致命，所以加了赋值检测 + 熵判断。
3. 第一版扫自家仓库，把示例配置里的 `not-a-real-node` 误报成密码；
   占位符规则补上 `not-a-real` 后自扫干净。本仓库的测试假密钥全部
   运行时拼接生成，仓库本身能通过自己的扫描。
4. 钩子只判暂存区**新增行**（`git diff --cached`），老文件里的
   历史问题不会每次提交都拦你；全仓体检用目录扫描模式。

## 边界 / Limits

- 只能拦住「提交前」；已经推上 GitHub 的密钥必须**轮换**，删提交没用。
- 正则+熵判断不是证明：无特征前缀的短密码可能漏检，
  它是提交前的一道闸，不是审计替代品。
- 二进制文件和超过 1MB 的文件跳过。

## 测试 / Tests

```bash
python3 -m unittest discover -s tests -v   # 18 tests
```

覆盖：8 类密钥检出、报告脱敏、占位符/假Key/UUID/哈希不误报、
`.env.example` 生成、pre-commit 钩子真拦下带密钥的暂存区、
改成环境变量后放行。

---

同仓库其他工具：AI API 网关、clash2surge、Telegram 机器人模板。
频道「AI工具精选」https://t.me/Hongshange · 客服机器人 https://t.me/xiaoxiao_service_bot
