# Telegram Business Bot Template

A reusable, **stdlib-only** Python skeleton for a Telegram business/service
bot: multilingual onboarding, orders with a validated state machine, admin
notifications, and membership expiry handling. No third-party dependencies
(`urllib` talks to the Bot API; no `requests` needed).

Extracted from the patterns used by a live five-language service bot
(language-first onboarding, one reply per message, admin handoff) and
generalised so a new bot starts from working structure instead of a blank file.

## Architecture

```
Telegram  --getUpdates (long polling)-->  Bot.run()
                                            |
                                     handle_update()   <- dedup: offset +
                                            |              processed-id record
                          +-----------------+------------------+
                          |                                    |
                   message handler                     callback handler
                   /start /help /contact               lang:zh|en|pt|ru|es
                   /language /order /status
                   /confirm /deliver /cancel (admin)
                          |
        +-----------------+-------------------+------------------+
        |                 |                   |                  |
   Order state       Admin notify       Membership check   PaymentProvider
   machine           (ADMIN_CHAT_ID)    remind / expire    (interface only)
        |                                     |
        +------------------ Store ------------+
                     JSON file, atomic replace
                     (users / orders / offset / processed ids)
```

Components in `bot.py`:

| Piece | Responsibility |
|---|---|
| `STRINGS` / `t()` / `language_keyboard()` | zh/en/pt/ru/es UI text, inline language picker |
| `Order` + `TRANSITIONS` | Order state machine, transition validation, history log |
| `Store` | JSON persistence: users, orders, polling offset, dedup record |
| `TelegramClient` | Bot API over `urllib`; transport is injectable for tests |
| `PaymentProvider` / `StubPaymentProvider` | Payment extension point (no real charging) |
| `Bot` | Update dispatch, commands, admin flow, membership checks, polling loop |
| `Config.from_env()` | All configuration from environment variables |

## Order state machine

```
                 /order                /confirm              /deliver
  (new) ──▶ created ──────▶ pending_confirmation ──────▶ confirmed ──────▶ delivered (terminal)
                │                      │                       │
                └──────────┬───────────┴───────────┬───────────┘
                           ▼                       ▼
                        cancelled (terminal)    /cancel (admin, any non-terminal state)
```

Allowed transitions (enforced by `Order.transition()`, anything else raises
`InvalidTransition` and is reported back, never silently applied):

| From | To |
|---|---|
| `created` | `pending_confirmation`, `cancelled` |
| `pending_confirmation` | `confirmed`, `cancelled` |
| `confirmed` | `delivered`, `cancelled` |
| `delivered` / `cancelled` | — (terminal) |

`/order <item>` creates the order and moves it to `pending_confirmation`,
then notifies the admin with ready-to-send `/confirm <id>` / `/cancel <id>`
commands. Every transition is appended to the order's `history`.

## Message deduplication

Two guards, so a restart or a Telegram redelivery never double-replies:

1. **Offset** — `getUpdates(offset=…)`; the offset is persisted and advanced
   past every handled update, which also confirms updates to Telegram.
2. **Processed-id record** — each `update_id` is recorded (capped at 2000)
   *before* dispatch; `handle_update()` returns `False` for a repeat.
   At-most-once reply is deliberate: for a service bot, a lost reply on a
   mid-handler crash is better than duplicate replies.

## Membership expiry

- `Bot.set_membership(chat_id, expires_at)` — call from your payment-success
  hook to grant/extend.
- `Bot.check_memberships(now=None)` — run periodically (the polling loop runs
  it hourly). Members expiring within `MEMBERSHIP_REMIND_DAYS` get one
  reminder per expiry date; lapsed members are marked expired, notified,
  reported to admin, and — if `GROUP_CHAT_ID` is set — removed from the group
  (`banChatMember` + `unbanChatMember`, so they can rejoin after renewing;
  the bot must be a group admin with ban permission).
- Idempotent: repeated checks don't re-remind or re-expire.

## Environment variables

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `BOT_TOKEN` | yes | — | Bot token from @BotFather. **Never commit it.** |
| `ADMIN_CHAT_ID` | no | — | Chat that receives new-order / contact / expiry notifications and may run `/confirm` `/deliver` `/cancel` |
| `GROUP_CHAT_ID` | no | — | Membership group to remove expired members from (negative id) |
| `DATA_FILE` | no | `data.json` | JSON data file path |
| `POLL_TIMEOUT` | no | `30` | Long-polling timeout, seconds |
| `MEMBERSHIP_REMIND_DAYS` | no | `3` | Remind this many days before expiry |

Copy `.env.example` to `.env` for reference, then export the variables in
your shell / service manager — the bot reads the process environment only
(it does not parse `.env` itself, keeping the zero-dependency promise).

## Run

```bash
export BOT_TOKEN="123456:replace-with-your-own-token"
export ADMIN_CHAT_ID="123456789"        # your chat id with the bot
python3 bot.py
```

Requires Python 3.10+. No `pip install` step.

Then in Telegram: `/start` → pick a language → `/order test item` → the admin
chat gets the notification → admin sends `/confirm <id>`, then `/deliver <id>`.

## Tests

Telegram is mocked (injectable transport + `unittest.mock`), no network, no
real token:

```bash
python3 -m unittest discover -s tests -v
```

Covers: state-machine happy path / cancel paths / invalid transitions,
language selection + `/language` re-select + string-table completeness,
order creation + admin notification + admin-only transitions + owner-only
`/status`, update deduplication (including across a simulated restart),
membership remind-once / expire-and-remove / renewal, and client transport.

## Extending payment (interface only)

This template **does not charge anyone**. `StubPaymentProvider` returns no
invoice, so orders wait for manual admin confirmation. To add real payment:

1. Subclass `PaymentProvider`:
   - `create_invoice(order) -> str` — return a payment link/instructions
     (Stripe Checkout, a USDT address + amount, Telegram Payments invoice…).
     It is already called in the `/order` flow and sent to the customer.
   - `verify_payment(order, proof) -> bool` — confirm settlement (webhook,
     on-chain watcher, provider API poll).
2. On verified payment, drive the state machine:
   `order.transition(OrderStatus.CONFIRMED)` (and `set_membership(...)` for
   subscription products), persist via `store.put_order(order); store.save()`.
3. Keep secrets (provider keys, wallet addresses) in environment variables,
   same as `BOT_TOKEN`. Confirm amount + order id before confirming an order;
   never trust a customer-supplied screenshot as proof.

## Data layer notes

JSON file with atomic replace (`os.replace`) — fine for a single-process bot
with modest volume, and trivially inspectable/backed-up. `Store`'s interface
is intentionally small (`get_user/set_user`, `put_order/get_order`,
`is_processed/mark_processed`, `offset`): swap in `sqlite3` (also stdlib)
behind the same methods when you need concurrent writers or queryable order
history. Do not run two bot processes against one data file.

## Limitations

- Long polling only (no webhook mode); one process per bot token.
- JSON store: no concurrent writers, whole file rewritten per save.
- Membership removal needs group-admin + ban permission; without
  `GROUP_CHAT_ID` expiry only marks + notifies.
- No rate limiting / anti-spam, no media handling, text commands only.
- Admin is a single chat id; multi-admin needs a small `Config` change.
- At-most-once replies (see deduplication): a crash mid-handler can drop one
  reply rather than risk duplicates.
