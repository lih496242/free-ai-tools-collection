# audit-log-guard — 日志还在，证据没了

在线演示：https://tech-demos-17b.pages.dev/#auditlog

## 问题

审计日志就是一张普通表的话，谁能 `UPDATE` 一行，谁就能改历史，
改完日志看起来一切正常。更阴的是两种"看起来做了防篡改"的半成品：

- 只做哈希链：攻击者改完金额，把整条链重新算一遍，校验照样全绿。
- 哈希链+HMAC 但没有外部锚点：把尾巴砍掉几条，剩下的短链依然合法。

## 守卫：三层，每层堵上一层的洞

1. **哈希链**：每条记录的哈希包含上一条的哈希。改、删、调序，
   链在那一处断开并定位到 seq。
2. **HMAC 签名**：用数据库里没有的密钥签（`AUDIT_LOG_KEY` 环境变量）。
   没密钥的人重算整条链，签名对不上。
3. **外部锚点**：定期把 `{count, head}` 存到日志写不进去的地方
   （另一个系统、工单、邮件）。砍尾巴时条数对不上锚点。

`verify()` 返回带稳定错误码和 seq 的问题清单；`--audit` 退出码 1，
可挂 CI 或每晚定时对账。

## 实测

8 条审计记录（下单→退款审批→打款…），4 种攻击：

- 改 seq=4 审批金额 129900→12900：普通表无从查起；守卫
  `hash_mismatch seq=4` 当场定位。
- 删 seq=5 打款记录：`seq_gap_or_order` + `prev_mismatch` 定位。
- 砍尾到 6 条：只有链时校验 CLEAN（洞是真的，测试里证明）；
  加锚点报 `truncated`。
- 改金额后重算整条普通哈希链：普通链校验 CLEAN（洞是真的）；
  HMAC+锚点 8 条签名全对不上 + `head_mismatch`。

12 组篡改（改金额/改操作者/删中间/插入伪造/调序/砍尾/重复/
改时间/无密钥重算/错密钥伪造/删后重编号/改 prev 指针）全部检出
并定位，8 组干净日志零误报。18 个测试全过。

## 跑

```bash
python3 audit_log_guard.py --demo
AUDIT_LOG_KEY=demo-key-not-a-real-secret python3 audit_log_guard.py \
  --audit examples/log-tampered.jsonl --anchor examples/anchor.json  # 退出码 1
AUDIT_LOG_KEY=demo-key-not-a-real-secret python3 audit_log_guard.py \
  --audit examples/log-clean.jsonl --anchor examples/anchor.json     # 退出码 0
python3 -m unittest discover -s tests
```

## 边界

密钥和锚点必须真的放在日志写权限够不着的地方：密钥跟数据库同机
同权限、锚点跟日志同库，三层就塌回一层。锚点两次checkpoint之间
砍尾再补齐条数，靠 HMAC 兜（补的条目签不出）；但如果攻击者同时
拿到密钥，本工具无能为力——那要靠密钥托管/KMS 和职责分离。
它证明"记录没被改过"，不证明"记录当初写的是真话"。
