#!/usr/bin/env python3
"""SSE 断流续传守卫：网只断了三秒，回答不该从头再来。

流式回答（AI 聊天标配）最常见的露馅：连接抖一下，客户端要么整段重来
（用户看到重复文字、服务端重复生成重复花钱），要么缺一段还拼错顺序。

这套东西三件套，纯标准库、零依赖：

1. EventLog（服务端）：每段 token 带单调递增 id 落进有界日志；
   客户端重连带 Last-Event-ID，服务端只补缺口；缺口已超出保留期
   明确返回 gap=True 让客户端走 resync，绝不悄悄少给一段。
2. ClientAssembler（客户端）：按 id 去重、乱序先缓冲、只按连续序交付；
   重复段计数可见，缺段时 last_contiguous 停在缺口前，重连就从那续。
3. SSE 线格式编解码：id/event/data 多行、注释心跳（: ping）、retry 字段。

验收标准（挑刺官定）：随机断连十次，丢段/重段/乱序全为零。
python3 sse_resume.py 直接跑故障模拟对比（无脑重来 vs 续传）。
"""
from __future__ import annotations

import random
import threading
from collections import deque
from dataclasses import dataclass, field


# ---------------------------------------------------------------- 线格式
@dataclass(frozen=True)
class Event:
    id: int
    data: str
    event: str = "message"


def encode_event(ev: Event) -> str:
    lines = [f"id: {ev.id}"]
    if ev.event != "message":
        lines.append(f"event: {ev.event}")
    for part in ev.data.split("\n"):
        lines.append(f"data: {part}")
    return "\n".join(lines) + "\n\n"


def encode_heartbeat() -> str:
    return ": ping\n\n"


def parse_sse(text: str) -> list[Event]:
    """解析一段 SSE 文本；注释行（心跳）忽略，多行 data 用 \\n 拼回。"""
    events: list[Event] = []
    cur_id: int | None = None
    cur_event = "message"
    data_lines: list[str] = []

    def flush() -> None:
        nonlocal cur_id, cur_event, data_lines
        if data_lines and cur_id is not None:
            events.append(Event(cur_id, "\n".join(data_lines), cur_event))
        cur_id, cur_event, data_lines = None, "message", []

    for raw in text.splitlines():
        if raw == "":
            flush()
            continue
        if raw.startswith(":"):
            continue  # 心跳注释
        name, _, value = raw.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "id":
            try:
                cur_id = int(value)
            except ValueError:
                cur_id = None  # 坏 id 不交付，宁可缺段触发重连也不拼错
        elif name == "event":
            cur_event = value
        elif name == "data":
            data_lines.append(value)
        # retry 等字段本实现忽略（重连节奏由客户端退避控制）
    flush()
    return events


# ---------------------------------------------------------------- 服务端
class EventLog:
    """有界事件日志：只保留最近 capacity 段，超出就明确报 gap。"""

    def __init__(self, capacity: int = 1000) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._capacity = capacity
        self._events: deque[Event] = deque(maxlen=capacity)
        self._next_id = 1
        self._lock = threading.Lock()

    def append(self, data: str, event: str = "message") -> Event:
        with self._lock:
            ev = Event(self._next_id, data, event)
            self._next_id += 1
            self._events.append(ev)
            return ev

    @property
    def latest_id(self) -> int:
        with self._lock:
            return self._next_id - 1

    @property
    def oldest_id(self) -> int | None:
        with self._lock:
            return self._events[0].id if self._events else None

    def replay_after(self, last_id: int) -> tuple[list[Event], bool]:
        """返回 (last_id 之后的事件, 是否有缺口)。

        缺口 = 客户端要的下一段已被挤出保留期，此时回放会少段，
        必须让客户端走 resync（拿快照），不能假装补齐。
        """
        with self._lock:
            if not self._events:
                return [], last_id > 0
            oldest = self._events[0].id
            gap = last_id + 1 < oldest
            return [e for e in self._events if e.id > last_id], gap

    def snapshot(self) -> tuple[str, int]:
        """resync 用：当前保留段拼成的文本 + 覆盖到的最新 id。

        注意：快照只含保留期内的段；真业务里快照应来自已落库的全文，
        这里演示协议形状——客户端拿到后把 last_contiguous 跳到 up_to。
        """
        with self._lock:
            text = "".join(e.data for e in self._events)
            return text, (self._events[-1].id if self._events else 0)


# ---------------------------------------------------------------- 客户端
@dataclass
class ClientAssembler:
    """去重 + 乱序缓冲 + 只按连续序交付。"""

    _next: int = 1                       # 下一个期望 id
    _buffer: dict[int, Event] = field(default_factory=dict)
    delivered: list[str] = field(default_factory=list)
    duplicates_dropped: int = 0
    out_of_order_buffered: int = 0

    @property
    def last_contiguous(self) -> int:
        """重连时带这个值做 Last-Event-ID。"""
        return self._next - 1

    @property
    def pending_gap(self) -> bool:
        return bool(self._buffer)

    def feed(self, ev: Event) -> list[str]:
        """喂一段，返回本次新交付（按序）的文本段。"""
        if ev.id < self._next or ev.id in self._buffer:
            self.duplicates_dropped += 1
            return []
        if ev.id > self._next:
            self._buffer[ev.id] = ev
            self.out_of_order_buffered += 1
            return []
        out = [ev.data]
        self.delivered.append(ev.data)
        self._next += 1
        while self._next in self._buffer:
            nxt = self._buffer.pop(self._next)
            out.append(nxt.data)
            self.delivered.append(nxt.data)
            self._next += 1
        return out

    def feed_many(self, events: list[Event]) -> list[str]:
        out: list[str] = []
        for ev in events:
            out.extend(self.feed(ev))
        return out

    def apply_resync(self, snapshot_text: str, up_to_id: int) -> None:
        """缺口超出保留期：用服务端快照整体替换，跳过缺口继续。"""
        self.delivered = [snapshot_text] if snapshot_text else []
        self._buffer = {i: e for i, e in self._buffer.items() if i > up_to_id}
        self._next = up_to_id + 1
        # 缓冲里若已有连续段，立即交付
        while self._next in self._buffer:
            nxt = self._buffer.pop(self._next)
            self.delivered.append(nxt.data)
            self._next += 1

    @property
    def text(self) -> str:
        return "".join(self.delivered)


# ---------------------------------------------------------------- 故障模拟
def simulate(seed: int = 42, n_tokens: int = 200, drops: int = 10,
             overlap: int = 3) -> dict:
    """同一故障脚本跑两遍：无脑从头重来 vs Last-Event-ID 续传。

    overlap：服务端重连时故意多回放 overlap 段（真实系统常见，
    客户端去重必须扛得住）。断点由 seed 固定，可复现。
    """
    rng = random.Random(seed)
    tokens = [f"[{i}]" for i in range(1, n_tokens + 1)]
    drop_points = sorted(rng.sample(range(5, n_tokens - 5), drops))

    # --- 续传版 ---
    log = EventLog(capacity=n_tokens * 2)
    for t in tokens:
        log.append(t)
    client = ClientAssembler()
    sent_resume = 0
    cursor = 0  # 已从日志取到的位置（模拟连接进度）
    for dp in drop_points + [n_tokens]:
        # 连接存活期间逐段收，收到 dp 处断线
        while cursor < dp:
            cursor += 1
            ev = log.replay_after(cursor - 1)[0][0]
            client.feed(ev)
            sent_resume += 1
        if dp < n_tokens:
            # 重连：带 last_contiguous，服务端回放（故意 overlap 多给）
            replay, gap = log.replay_after(
                max(0, client.last_contiguous - overlap))
            assert not gap
            # 只取到断点后一小段就再次进入正常流；这里把回放中
            # 已收过的喂给客户端验去重，新段留待正常推进
            for ev in replay:
                if ev.id <= dp:
                    client.feed(ev)
                    sent_resume += 1
    resume_ok = client.text == "".join(tokens)

    # --- 无脑版：断线就从头重发，用户看到重复前缀 ---
    sent_naive = 0
    seen_chars = 0
    prev = 0
    for dp in drop_points + [n_tokens]:
        sent_naive += dp          # 每次都从第 1 段重发到断点
        seen_chars += sum(len(t) for t in tokens[:dp])
        prev = dp
    dup_chars = seen_chars - sum(len(t) for t in tokens)

    return {
        "tokens": n_tokens, "drops": drops, "drop_points": drop_points,
        "resume_sent": sent_resume, "resume_ok": resume_ok,
        "resume_duplicates_dropped": client.duplicates_dropped,
        "resume_final_len": len(client.text),
        "naive_sent": sent_naive, "naive_duplicate_chars": dup_chars,
        "expected_len": sum(len(t) for t in tokens),
    }


def main() -> None:
    r = simulate()
    print(f"故障脚本：{r['tokens']} 段回答，随机断连 {r['drops']} 次"
          f"（断点 {r['drop_points']}）")
    print(f"无脑从头重来：服务端共发 {r['naive_sent']} 段，"
          f"用户多看 {r['naive_duplicate_chars']} 个重复字符")
    print(f"续传版：服务端共发 {r['resume_sent']} 段"
          f"（含故意多回放被去重的 {r['resume_duplicates_dropped']} 段），"
          f"拼回全文 {'完整无缺无重' if r['resume_ok'] else '出错！'}"
          f"（{r['resume_final_len']}/{r['expected_len']} 字符）")


if __name__ == "__main__":
    main()
