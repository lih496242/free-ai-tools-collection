"""Unit tests for bot.py. Telegram API is mocked via an injectable transport.

Run from the template root:
    python3 -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import (  # noqa: E402
    Bot,
    Config,
    InvalidTransition,
    Order,
    OrderStatus,
    Store,
    TelegramClient,
    can_transition,
    t,
)

ADMIN = 999
USER = 111


def make_bot(tmpdir, admin=ADMIN, group=None):
    """Bot wired to a mock Telegram client; sent messages land in `sent`."""
    sent = []  # (chat_id, text)
    removed = []

    client = MagicMock(spec=TelegramClient)
    client.send_message.side_effect = (
        lambda chat_id, text, reply_markup=None: sent.append((chat_id, text))
    )
    client.remove_member.side_effect = (
        lambda group_id, user_id: removed.append((group_id, user_id))
    )
    config = Config(token="test-token-not-real", admin_chat_id=admin,
                    group_chat_id=group, remind_days=3)
    store = Store(Path(tmpdir) / "data.json")
    return Bot(client, store, config), client, sent, removed


def msg_update(update_id, chat_id, text):
    return {"update_id": update_id,
            "message": {"chat": {"id": chat_id}, "text": text}}


def lang_callback(update_id, chat_id, code):
    return {"update_id": update_id,
            "callback_query": {"id": "cb1", "data": f"lang:{code}",
                               "message": {"chat": {"id": chat_id}}}}


class TestStateMachine(unittest.TestCase):
    def test_happy_path(self):
        order = Order(order_id="a1", chat_id=USER, item="svc")
        order.transition(OrderStatus.PENDING_CONFIRMATION)
        order.transition(OrderStatus.CONFIRMED)
        order.transition(OrderStatus.DELIVERED)
        self.assertEqual(order.status, OrderStatus.DELIVERED)
        self.assertEqual(len(order.history), 3)

    def test_cancel_from_each_non_terminal(self):
        for path in ([], [OrderStatus.PENDING_CONFIRMATION],
                     [OrderStatus.PENDING_CONFIRMATION, OrderStatus.CONFIRMED]):
            order = Order(order_id="a1", chat_id=USER, item="svc")
            for step in path:
                order.transition(step)
            order.transition(OrderStatus.CANCELLED)
            self.assertEqual(order.status, OrderStatus.CANCELLED)

    def test_invalid_transitions_raise(self):
        order = Order(order_id="a1", chat_id=USER, item="svc")
        with self.assertRaises(InvalidTransition):
            order.transition(OrderStatus.DELIVERED)  # skip states
        with self.assertRaises(InvalidTransition):
            order.transition(OrderStatus.CONFIRMED)
        order.transition(OrderStatus.PENDING_CONFIRMATION)
        order.transition(OrderStatus.CONFIRMED)
        order.transition(OrderStatus.DELIVERED)
        with self.assertRaises(InvalidTransition):
            order.transition(OrderStatus.CANCELLED)  # terminal
        self.assertFalse(can_transition(OrderStatus.CANCELLED,
                                        OrderStatus.CREATED))

    def test_order_roundtrip(self):
        order = Order(order_id="a1", chat_id=USER, item="svc")
        order.transition(OrderStatus.PENDING_CONFIRMATION)
        clone = Order.from_dict(order.to_dict())
        self.assertEqual(clone.status, OrderStatus.PENDING_CONFIRMATION)
        self.assertEqual(clone.history, order.history)


class TestLanguageSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot, self.client, self.sent, _ = make_bot(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_start_without_language_shows_keyboard(self):
        self.bot.handle_update(msg_update(1, USER, "/start"))
        # send_message called with an inline keyboard of 5 languages
        _, kwargs = self.client.send_message.call_args
        buttons = kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(buttons), 5)
        codes = [b[0]["callback_data"] for b in buttons]
        self.assertEqual(codes, ["lang:zh", "lang:en", "lang:pt",
                                 "lang:ru", "lang:es"])

    def test_choose_portuguese_then_replies_in_portuguese(self):
        self.bot.handle_update(lang_callback(1, USER, "pt"))
        self.assertEqual(self.bot.lang_of(USER), "pt")
        self.bot.handle_update(msg_update(2, USER, "/help"))
        self.assertIn("Comandos", self.sent[-1][1])

    def test_language_command_reselect(self):
        self.bot.handle_update(lang_callback(1, USER, "zh"))
        self.bot.handle_update(msg_update(2, USER, "/language"))
        _, kwargs = self.client.send_message.call_args
        self.assertIn("reply_markup", kwargs)
        self.bot.handle_update(lang_callback(3, USER, "ru"))
        self.assertEqual(self.bot.lang_of(USER), "ru")

    def test_invalid_language_code_ignored(self):
        self.bot.handle_update(lang_callback(1, USER, "xx"))
        self.assertEqual(self.bot.lang_of(USER), "en")  # default

    def test_all_languages_have_all_keys(self):
        from bot import LANGUAGES, STRINGS
        keys = set(STRINGS["en"])
        for lang in LANGUAGES:
            self.assertEqual(set(STRINGS[lang]), keys, lang)
        self.assertIn("Bem-vindo", t("pt", "welcome"))


class TestOrderFlowAndAdmin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot, self.client, self.sent, _ = make_bot(self.tmp.name)
        self.bot.handle_update(lang_callback(1, USER, "en"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_order_creates_pending_and_notifies_admin(self):
        self.bot.handle_update(msg_update(2, USER, "/order premium plan"))
        admin_msgs = [text for chat, text in self.sent if chat == ADMIN]
        self.assertEqual(len(admin_msgs), 1)
        self.assertIn("new order", admin_msgs[0])
        self.assertIn("premium plan", admin_msgs[0])
        orders = list(self.bot.store.data["orders"].values())
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["status"], "pending_confirmation")

    def test_admin_confirm_and_deliver_notifies_customer(self):
        order = self.bot.create_order(USER, "svc")
        self.bot.handle_update(
            msg_update(2, ADMIN, f"/confirm {order.order_id}"))
        self.assertEqual(self.bot.store.get_order(order.order_id).status,
                         OrderStatus.CONFIRMED)
        self.bot.handle_update(
            msg_update(3, ADMIN, f"/deliver {order.order_id}"))
        self.assertEqual(self.bot.store.get_order(order.order_id).status,
                         OrderStatus.DELIVERED)
        customer_msgs = [text for chat, text in self.sent if chat == USER]
        self.assertTrue(any("delivered" in m for m in customer_msgs))

    def test_non_admin_cannot_confirm(self):
        order = self.bot.create_order(USER, "svc")
        self.bot.handle_update(msg_update(2, USER, f"/confirm {order.order_id}"))
        self.assertEqual(self.bot.store.get_order(order.order_id).status,
                         OrderStatus.PENDING_CONFIRMATION)

    def test_invalid_admin_transition_reported_not_applied(self):
        order = self.bot.create_order(USER, "svc")  # pending_confirmation
        self.bot.handle_update(
            msg_update(2, ADMIN, f"/deliver {order.order_id}"))  # skip confirm
        self.assertEqual(self.bot.store.get_order(order.order_id).status,
                         OrderStatus.PENDING_CONFIRMATION)
        self.assertTrue(any("Invalid" in text for _, text in self.sent))

    def test_status_only_for_owner(self):
        order = self.bot.create_order(USER, "svc")
        self.bot.handle_update(msg_update(2, 222, f"/status {order.order_id}"))
        self.assertIn("not found", self.sent[-1][1])
        self.bot.handle_update(msg_update(3, USER, f"/status {order.order_id}"))
        self.assertIn("pending_confirmation", self.sent[-1][1])


class TestDedup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot, self.client, self.sent, _ = make_bot(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_duplicate_update_answered_once(self):
        update = msg_update(42, USER, "/help")
        self.assertTrue(self.bot.handle_update(update))
        self.assertFalse(self.bot.handle_update(update))  # same update_id
        help_msgs = [text for _, text in self.sent if "Commands" in text]
        self.assertEqual(len(help_msgs), 1)

    def test_offset_advances_past_seen_updates(self):
        self.bot.handle_update(msg_update(10, USER, "/help"))
        self.bot.handle_update(msg_update(12, USER, "/help"))
        self.assertEqual(self.bot.store.offset, 13)

    def test_dedup_survives_restart(self):
        self.bot.handle_update(msg_update(7, USER, "/help"))
        # New Store over the same file = process restart.
        store2 = Store(Path(self.tmp.name) / "data.json")
        self.assertTrue(store2.is_processed(7))
        self.assertEqual(store2.offset, 8)


class TestMembership(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot, self.client, self.sent, self.removed = make_bot(
            self.tmp.name, group=-100123)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_remind_once_before_expiry(self):
        self.bot.set_membership(USER, self.now + timedelta(days=2))
        actions = self.bot.check_memberships(now=self.now)
        self.assertEqual(actions[0]["action"], "remind")
        # Second run: no duplicate reminder for the same expiry.
        self.assertEqual(self.bot.check_memberships(now=self.now), [])

    def test_no_remind_when_far_from_expiry(self):
        self.bot.set_membership(USER, self.now + timedelta(days=30))
        self.assertEqual(self.bot.check_memberships(now=self.now), [])

    def test_expire_removes_member_and_notifies(self):
        self.bot.set_membership(USER, self.now - timedelta(hours=1))
        actions = self.bot.check_memberships(now=self.now)
        self.assertEqual(actions[0]["action"], "expire")
        self.assertEqual(self.removed, [(-100123, USER)])
        self.assertTrue(self.bot.store.get_user(USER)["expired"])
        # Idempotent: already-expired members are not processed again.
        self.assertEqual(self.bot.check_memberships(now=self.now), [])

    def test_renewal_resets_reminder(self):
        self.bot.set_membership(USER, self.now + timedelta(days=2))
        self.bot.check_memberships(now=self.now)
        self.bot.set_membership(USER, self.now + timedelta(days=32))
        actions = self.bot.check_memberships(
            now=self.now + timedelta(days=30))
        self.assertEqual(actions[0]["action"], "remind")


class TestClientTransport(unittest.TestCase):
    def test_client_uses_injected_transport(self):
        calls = []

        def fake_transport(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": [{"update_id": 1}]}

        client = TelegramClient("test-token-not-real",
                                transport=fake_transport)
        updates = client.get_updates(offset=5, timeout=1)
        self.assertEqual(updates, [{"update_id": 1}])
        self.assertEqual(calls[0][0], "getUpdates")
        self.assertEqual(calls[0][1]["offset"], 5)

    def test_client_raises_on_api_error(self):
        client = TelegramClient(
            "test-token-not-real",
            transport=lambda m, p: {"ok": False, "description": "bad"})
        with self.assertRaises(RuntimeError):
            client.send_message(USER, "hi")

    def test_client_requires_token(self):
        with self.assertRaises(ValueError):
            TelegramClient("")


if __name__ == "__main__":
    unittest.main()
