# kb-delete-guard — 知识库删除残留守卫

文件早删了，AI 还在拿它回答？管理员点「删除」只删了文档行，另外四处
副本检索照样够得着：向量分块（索引还返回已删文本）、查询缓存（引用
已删文档的旧答案原样端出）、主题摘要（蒸馏进去的事实还在）、引用
（旧答案的出处链接还解析得出全文）。

守卫两部分（stdlib 无第三方依赖，确定性可回放）：

- **墓碑删除** `KnowledgeBase(guarded=True).delete()`：写墓碑、清该
  文档全部分块、失效所有引用过它的缓存、从摘要里剔除它的事实、
  引用解析为「已删除」。同名新文档换新 id 正常入库，墓碑 id 永不复活。
- **残留审计** `audit(kb, deleted_ids)`：扫四处存储，逐条定位残留
  （哪处、哪个 key、哪篇文档），有残留退出码 1，可挂 CI 卡删除流程。

## 跑

```bash
python3 delete_guard.py --demo
# [naive delete-row-only] residue 8 ({'chunks': 3, 'cache': 2, 'summary': 1, 'citations': 2}), still answers from deleted doc: True
# [guarded tombstone+purge] residue 0 ({}), still answers from deleted doc: False
python3 delete_guard.py --audit examples/audit.json  # 有残留退出码 1
python3 delete_guard.py --acceptance
python3 -m unittest discover -s tests
```

在线演示：https://tech-demos-17b.pages.dev/#kbdelete

## 实测

16 个测试全过。演示：旧退款政策（7 天）与新版（30 天）并存、先问两句
把缓存和引用焐热，再删旧版——只删文档行的系统残留 **8 处**（分块 3、
缓存 2、摘要 1、引用 2），再问「退款期限」仍引用已删旧版回答；
墓碑守卫残留 **0**，回答只剩新版。验收：12 组不同形状的坏删除
（分块数/缓存冷热/摘要/引用各异）无守卫全泄漏、守卫全干净；8 组干净
用例（他人文档不受影响、新版事实保留、删不存在的文档、同名换 id 重加、
墓碑不复活、引用解析为已删除）误拦 0。

## 边界

这是四处存储的确定性模型，不是你的向量库：真实系统里把分块表、缓存、
摘要、引用四处的实际存储导出成 `--audit` 的 JSON 形状再扫。已经被人
截图、导出、进了模型微调数据的副本收不回来——守卫只保证删除后检索
链路不再够得着，并把够得着的每一处定位出来。备份与冷存储的删除
周期要单独核，不在本工具范围。
