# sse-resume-guard · SSE 断流续传守卫

网只断了三秒，回答却要从头再来——流式 AI 聊天最常见的露馅。
断线后整段重发：用户看到重复文字，服务端重复生成、重复花钱；
不重发又缺一段，拼出来还乱序。

纯 Python 标准库、零依赖，三件套：

| 件 | 做什么 |
|---|---|
| `EventLog`（服务端） | 每段 token 带单调 id 进有界日志；重连带 `Last-Event-ID` 只补缺口；缺口超出保留期明确返回 `gap=True` 走 resync，绝不悄悄少给 |
| `ClientAssembler`（客户端） | 按 id 去重、乱序缓冲、只按连续序交付；`last_contiguous` 停在缺口前，重连从那续 |
| 线格式编解码 | `id/event/data` 多行、`: ping` 心跳注释、坏 id 不交付（宁可触发重连也不拼错） |

## 实测（同一故障脚本，种子固定可复现）

200 段回答，随机断连 10 次（断点 11/31/33/40/62/67/75/168/193/194），
服务端重连时还故意多回放 3 段验去重：

- 无脑从头重来：服务端共发 **1074 段**，用户多看 **3664 个重复字符**
- 续传版：服务端共发 **230 段**（含被去重的 30 段多回放），
  拼回全文 **892/892 字符，丢段/重段/乱序全为零**

## 怎么跑

```bash
python3 sse_resume.py                      # 故障模拟对比
python3 -m unittest discover -s tests -v   # 21 个测试
```

## 接进你的服务

服务端：生成每段先 `log.append(token)` 再 `encode_event(ev)` 发出；
重连请求读 `Last-Event-ID` 头，`replay_after(last)` 补缺口，
`gap=True` 时改发快照事件让客户端 `apply_resync()`。
客户端：收到段就 `assembler.feed(ev)`，只渲染它交付的连续段；
断线重连带 `Last-Event-ID: assembler.last_contiguous`。

## 边界（说清）

- 日志在内存里，进程重启就没了；真业务把 EventLog 换成 Redis Stream /
  数据库表，接口不变。保留期要盖住最长断线时长，否则频繁 resync。
- 快照 `snapshot()` 只含保留期内的段，演示协议形状；真业务快照应来自
  已落库全文。
- 只管「段」的完整性，不管语义：模型重新生成出不同文本不在本工具范围。
