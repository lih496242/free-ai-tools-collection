import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from webhook_guard import WebhookGuard, sign, verify  # noqa: E402

SECRET = "whsec_test_secret"


def body(event_id="evt_1", amount=100):
    return json.dumps({"id": event_id, "amount": amount}).encode()


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.guard = WebhookGuard(":memory:", SECRET)
        self.handled = []
        self.now = int(time.time())

    def handler(self, event):
        self.handled.append(event["id"])

    def receive(self, raw, secret=SECRET, ts=None):
        return self.guard.receive(
            raw, sign(secret, ts or self.now, raw), self.handler)

    def test_valid_event_processed_once(self):
        r = self.receive(body())
        self.assertEqual(r.status, "processed")
        self.assertEqual(self.handled, ["evt_1"])

    def test_duplicate_delivery_not_reprocessed(self):
        self.receive(body())
        r = self.receive(body())
        self.assertEqual(r.status, "duplicate")
        self.assertEqual(self.handled, ["evt_1"])  # still once

    def test_forged_signature_rejected(self):
        r = self.receive(body(), secret="whsec_attacker")
        self.assertEqual(r.status, "rejected")
        self.assertEqual(self.handled, [])

    def test_tampered_body_rejected(self):
        raw = body(amount=100)
        header = sign(SECRET, self.now, raw)
        r = self.guard.receive(body(amount=999999), header, self.handler)
        self.assertEqual(r.status, "rejected")
        self.assertEqual(self.handled, [])

    def test_old_timestamp_rejected_as_replay(self):
        r = self.receive(body(), ts=self.now - 3600)
        self.assertEqual(r.status, "rejected")
        self.assertIn("window", r.detail)

    def test_malformed_header_rejected_not_crash(self):
        for header in ("", "garbage", "t=abc,v1=00", "v1=only"):
            r = self.guard.receive(body(), header, self.handler)
            self.assertEqual(r.status, "rejected", header)

    def test_same_id_different_payload_rejected(self):
        self.receive(body(amount=100))
        r = self.receive(body(amount=200))
        self.assertEqual(r.status, "rejected")
        self.assertIn("reused", r.detail)
        self.assertEqual(self.handled, ["evt_1"])

    def test_handler_failure_goes_to_dead_letter_then_replay(self):
        def down(event):
            raise RuntimeError("db down")
        raw = body()
        r = self.guard.receive(raw, sign(SECRET, self.now, raw), down)
        self.assertEqual(r.status, "dead_lettered")
        self.assertEqual(len(self.guard.dead_letters()), 1)
        results = self.guard.replay(self.handler)
        self.assertEqual([x.status for x in results], ["processed"])
        self.assertEqual(self.handled, ["evt_1"])
        self.assertEqual(self.guard.dead_letters(), [])

    def test_duplicate_while_dead_lettered_not_double_stored(self):
        def down(event):
            raise RuntimeError("db down")
        raw = body()
        self.guard.receive(raw, sign(SECRET, self.now, raw), down)
        r = self.guard.receive(raw, sign(SECRET, self.now, raw), down)
        self.assertEqual(r.status, "duplicate")
        self.assertEqual(len(self.guard.dead_letters()), 1)

    def test_gives_up_after_max_attempts(self):
        def down(event):
            raise RuntimeError("still down")
        raw = body()
        self.guard.receive(raw, sign(SECRET, self.now, raw), down)
        for _ in range(10):
            self.guard.replay(down)
        rows = self.guard.dead_letters()
        self.assertEqual(rows[0]["status"], "given_up")
        self.assertEqual(rows[0]["attempts"], 5)

    def test_backoff_schedule_respected_in_due_mode(self):
        def down(event):
            raise RuntimeError("db down")
        raw = body()
        self.guard.receive(raw, sign(SECRET, self.now, raw), down)
        # Not due yet (30s backoff): cron-mode replay must skip it.
        self.assertEqual(self.guard.replay(self.handler, only_due=True), [])
        self.assertEqual(self.handled, [])

    def test_non_json_and_missing_id_rejected(self):
        for raw in (b"not json", json.dumps({"amount": 1}).encode()):
            r = self.guard.receive(raw, sign(SECRET, self.now, raw),
                                   self.handler)
            self.assertEqual(r.status, "rejected")

    def test_verify_roundtrip(self):
        raw = body()
        ok, _ = verify(SECRET, raw, sign(SECRET, self.now, raw), self.now)
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
