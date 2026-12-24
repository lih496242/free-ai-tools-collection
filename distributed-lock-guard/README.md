# distributed-lock-guard — 锁都过期了，他还在扣库存

在线演示：https://tech-demos-17b.pages.dev/#fencing

## 问题

工人 A 拿了带 TTL 的分布式锁，然后被 GC 停顿 / 虚拟机冻结 / 网络卡住，停过 TTL。工人 B 合法拿到锁并写入新数据。A 醒来还以为自己持有锁，把旧快照写回去，覆盖 B 的写入。

只靠锁挡不住：A 醒来根本不会重新检查锁。续租、看门狗都只是缩小窗口，不能消除。

## 守卫：fencing token

每次拿锁发一个严格递增的 token，**被写的存储层**记住见过的最高 token，拒绝更小 token 的写入。旧工人的迟到写入在存储层被拒，绕不过去。

- `LockService`：递增 token、TTL 过期可被接管、过期后不许续租、非持有者不许释放。
- `FencedStore`：按资源记最高 token，旧 token 写入拒绝并留痕；同一持有者多次写入正常。
- `audit_writes`：审计已有写入日志，找出被接受的旧 token 写入，退出码 1 可挂 CI / 定时任务。

## 实测

库存 100，A 拿锁（token 1）后暂停 10 秒，B 接管（token 2）写 90，A 醒来写旧值 99：

- 无守卫：99 被接受，B 的写入丢失。
- 守卫：99 被拒绝，最终 90。

12 组不同 TTL/暂停时长的坏场景：无守卫全部覆盖，守卫全部拒绝；8 组干净流程（顺序接管、续租、同持有者多次写）零误拒。16 个测试全过。

## 跑

```bash
python3 lock_guard.py --demo
python3 lock_guard.py --audit examples/stale-write-log.json
python3 -m unittest discover -s tests
```

## 边界

确定性时钟模型：真实系统里 token 必须由锁服务原子递增发放（Redis INCR / etcd revision / 数据库序列），存储层校验必须和写入在同一事务/条件更新里（如 `UPDATE ... WHERE fencing_token <= ?`），先查后写有竞态。存储层不支持条件写时，fencing 落不了地，只能靠缩短暂停窗口。
