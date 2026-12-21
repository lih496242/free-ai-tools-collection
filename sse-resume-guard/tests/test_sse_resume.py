import random
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sse_resume import (ClientAssembler, Event, EventLog, encode_event,
                        encode_heartbeat, parse_sse, simulate)


class WireFormat(unittest.TestCase):
    def test_roundtrip(self):
        ev = Event(7, "你好", "token")
        self.assertEqual(parse_sse(encode_event(ev)), [ev])

    def test_multiline_data(self):
        ev = Event(1, "第一行\n第二行")
        self.assertEqual(parse_sse(encode_event(ev))[0].data, "第一行\n第二行")

    def test_heartbeat_ignored(self):
        text = encode_heartbeat() + encode_event(Event(1, "a")) + encode_heartbeat()
        self.assertEqual([e.data for e in parse_sse(text)], ["a"])

    def test_bad_id_not_delivered(self):
        self.assertEqual(parse_sse("id: abc\ndata: x\n\n"), [])

    def test_data_without_id_not_delivered(self):
        self.assertEqual(parse_sse("data: x\n\n"), [])

    def test_multiple_events_one_chunk(self):
        text = "".join(encode_event(Event(i, str(i))) for i in range(1, 6))
        self.assertEqual([e.id for e in parse_sse(text)], [1, 2, 3, 4, 5])


class EventLogTest(unittest.TestCase):
    def test_ids_monotonic(self):
        log = EventLog()
        self.assertEqual([log.append(x).id for x in "abc"], [1, 2, 3])

    def test_replay_only_gap(self):
        log = EventLog()
        for x in "abcde":
            log.append(x)
        evs, gap = log.replay_after(3)
        self.assertEqual([e.data for e in evs], ["d", "e"])
        self.assertFalse(gap)

    def test_replay_at_head_empty_no_gap(self):
        log = EventLog()
        log.append("a")
        self.assertEqual(log.replay_after(1), ([], False))

    def test_gap_beyond_retention_reported(self):
        log = EventLog(capacity=3)
        for x in "abcde":
            log.append(x)
        evs, gap = log.replay_after(1)  # 需要第2段，已被挤掉
        self.assertTrue(gap)
        self.assertEqual([e.id for e in evs], [3, 4, 5])

    def test_capacity_evicts_oldest(self):
        log = EventLog(capacity=2)
        for x in "abc":
            log.append(x)
        self.assertEqual(log.oldest_id, 2)
        self.assertEqual(log.latest_id, 3)

    def test_concurrent_append_unique_ids(self):
        log = EventLog(capacity=10000)
        threads = [threading.Thread(
            target=lambda: [log.append("x") for _ in range(250)])
            for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        evs, gap = log.replay_after(0)
        self.assertEqual(len(evs), 2000)
        self.assertEqual([e.id for e in evs], list(range(1, 2001)))
        self.assertFalse(gap)


class AssemblerTest(unittest.TestCase):
    def test_in_order(self):
        c = ClientAssembler()
        c.feed_many([Event(i, str(i)) for i in range(1, 5)])
        self.assertEqual(c.text, "1234")
        self.assertEqual(c.last_contiguous, 4)

    def test_duplicates_dropped(self):
        c = ClientAssembler()
        c.feed_many([Event(1, "a"), Event(2, "b"), Event(1, "a"), Event(2, "b")])
        self.assertEqual(c.text, "ab")
        self.assertEqual(c.duplicates_dropped, 2)

    def test_out_of_order_buffered_then_delivered(self):
        c = ClientAssembler()
        self.assertEqual(c.feed(Event(2, "b")), [])
        self.assertTrue(c.pending_gap)
        self.assertEqual(c.feed(Event(1, "a")), ["a", "b"])
        self.assertEqual(c.text, "ab")
        self.assertFalse(c.pending_gap)

    def test_gap_holds_last_contiguous(self):
        c = ClientAssembler()
        c.feed_many([Event(1, "a"), Event(3, "c"), Event(4, "d")])
        self.assertEqual(c.last_contiguous, 1)  # 重连从 1 续，不跳过 2
        c.feed(Event(2, "b"))
        self.assertEqual(c.text, "abcd")

    def test_resync_replaces_and_continues(self):
        c = ClientAssembler()
        c.feed_many([Event(1, "旧"), Event(5, "e")])
        c.apply_resync("快照全文", up_to_id=4)
        self.assertEqual(c.text, "快照全文e")
        self.assertEqual(c.last_contiguous, 5)

    def test_random_shuffle_with_duplicates(self):
        rng = random.Random(7)
        evs = [Event(i, f"[{i}]") for i in range(1, 101)]
        wire = evs + rng.sample(evs, 30)  # 30 段重复投递
        rng.shuffle(wire)
        c = ClientAssembler()
        c.feed_many(wire)
        self.assertEqual(c.text, "".join(f"[{i}]" for i in range(1, 101)))
        self.assertEqual(c.duplicates_dropped, 30)


class SimulateTest(unittest.TestCase):
    def test_ten_random_drops_zero_loss(self):
        r = simulate(seed=42, n_tokens=200, drops=10)
        self.assertTrue(r["resume_ok"])
        self.assertEqual(r["resume_final_len"], r["expected_len"])

    def test_resume_sends_far_less_than_naive(self):
        r = simulate(seed=42, n_tokens=200, drops=10)
        self.assertLess(r["resume_sent"], r["naive_sent"] // 3)
        self.assertGreater(r["naive_duplicate_chars"], 0)

    def test_many_seeds_all_resume_clean(self):
        for seed in range(20):
            r = simulate(seed=seed, n_tokens=120, drops=8)
            self.assertTrue(r["resume_ok"], f"seed={seed}")


if __name__ == "__main__":
    unittest.main()
