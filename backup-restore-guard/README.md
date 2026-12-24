# backup-restore-guard：绿色的“备份成功”，骗了我们一整年

备份任务天天打勾、文件大小也不为零，真出事那天一恢复：表是空的、
文件截断了、或者恢复出来的是上周的数据。“备份成功”只证明备份
命令跑完了，不证明备份能用。唯一的证明是真恢复一次。

守卫做恢复演练：把备份复制到隔离位置打开，对着源库当时留下的
清单逐项对账——结构指纹、每张表行数、每张表内容校验和、外键、
完整性、关键业务查询（比如已付订单总额）。任何一项对不上，
报出具体哪张表、差多少，退出码 1，可挂定时任务/CI。

## 实测

演示库 50 用户 / 200 订单，12 种坏备份（空表、缺表、删行、
金额被改 1 分、状态被翻、结构漂移、外键断裂、旧备份冒充、
文件截断、垃圾字节、零字节、合法文件但没表）：

```
$ python3 backup_guard.py --demo
clean                  log-check=GREEN restore=OK
empty_tables           log-check=GREEN restore=FAILED row_count_mismatch:orders:0!=200,...
amount_tampered        log-check=GREEN restore=FAILED checksum_mismatch:orders,...
truncated              log-check=GREEN restore=FAILED not_a_database_or_corrupt
...
bad backups: 12, log-only check called 11 of them GREEN,
restore drill caught 12/12, clean backup passed: True
```

只看“文件存在且非空”的检查，12 个坏备份里 11 个是绿的；
恢复演练 12/12 全抓，干净备份（含 4 种不同规模）不误伤。
12 个测试全过：`python3 -m unittest discover -s tests`

## 用法

```bash
# 备份时在源库上生成清单，和备份分开放（别让备份任务能改清单）
python3 backup_guard.py --make-manifest prod.db > manifest.json
# 每天/每周真恢复演练一次，失败退出码 1 告警
python3 backup_guard.py --verify backups/prod-2026-12-24.db manifest.json
```

```python
from backup_guard import make_manifest, verify_restore
manifest = make_manifest("prod.db", {"paid_total":
    "SELECT COALESCE(SUM(amount_cents),0) FROM orders WHERE status='paid'"})
ok, issues = verify_restore("backups/latest.db", manifest)
```

在线演示：https://tech-demos-17b.pages.dev/#backup

## 边界

- 这是 SQLite 版真演练。Postgres/MySQL 保留同一份清单格式，
  恢复步骤换成 `pg_restore`/`mysql` 到隔离实例再对账——别把
  SQLite 演练说成所有数据库都验过。
- 清单必须在备份时从源库生成、且备份任务改不了它；清单和备份
  一起被改，校验和就一起说谎。
- 校验和对账证明“恢复出来的和备份时一模一样”，不证明备份时
  的数据本身是对的。业务对错靠关键查询和对账工具。
- 大库全表校验和有成本：可以只对关键表做全量、其余抽样，
  但抽样就别声称全量验过。
