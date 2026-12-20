# token-budget-guard

A pre-deduction budget gate for LLM API calls. Pure Python standard
library, SQLite ledger, zero dependencies.

**在线演示（点开就能玩）：https://tech-demos-17b.pages.dev/#budget**

## The failure it prevents

An agent loop, a retry storm, or a leaked key burns a day's API budget
overnight and you find out from the invoice. Checking spend *after* each
call does not save you: with 50 requests in flight, they all read "under
budget" at the same moment and all go through.

This gate works like a hotel credit-card hold:

1. **`reserve()` before the call** — estimate worst-case cost
   (input tokens + `max_output_tokens` at the model's price) and hold it
   against the project's daily budget. If settled + held + estimate would
   exceed the budget, raise `BudgetExceeded` *before* spending a cent.
2. **`settle()` after the call** — charge actual usage, refund the rest
   of the hold. Idempotent: settling twice charges once.
3. **`release()`** if the call never happened.
4. **`sweep_expired()`** frees holds whose caller died mid-flight (TTL).

Money is integer micro-USD end to end — no float drift in the ledger.
Every mutation runs under `BEGIN IMMEDIATE` with one connection per
thread, so racing callers can never collectively hold more than the
budget (verified by a 40-thread race test: budget fits exactly 5 holds,
exactly 5 get in, 35 are rejected and counted).

## Usage

```python
from token_budget_guard import BudgetGuard, BudgetExceeded

guard = BudgetGuard("budget-ledger.db")
guard.set_budget("support-bot", 5.00)          # $5/day hard cap

try:
    hold = guard.reserve("support-bot", "claude-sonnet",
                         input_tokens=4000, max_output_tokens=1000)
except BudgetExceeded:
    return fallback_reply()                    # never called the API

resp = call_llm(...)
guard.settle(hold.id, resp.usage.input_tokens, resp.usage.output_tokens)
print(guard.report("support-bot"))
# {'budget_usd': 5.0, 'spent_usd': ..., 'held_usd': ..., 'remaining_usd': ...,
#  'settled_calls': ..., 'open_calls': ..., 'blocked_calls': ...}
```

Prices default to a small built-in table (USD per 1M tokens) and can be
overridden: `BudgetGuard(db, prices={"my-model": (in_price, out_price)})`.
Unknown models and unset budgets raise instead of guessing — a budget
gate that guesses is not a gate.

Edge cases handled: actual usage exceeding the hold (charged and reported
as `overage_micro`, next calls blocked), double-settle, settle-after-
release, per-project and per-day isolation, expired holds, lock-conflict
retries on shared-cache in-memory databases.

## Run it

```bash
python3 token_budget_guard.py simulate
# scenario: agent loop gone wrong, 500 calls attempted, budget $1.00/day
# with gate:    47 calls ran, 453 rejected BEFORE spending, spent $0.9870
# without gate: 500 calls x $0.0210 = $10.50 on the invoice

python3 -m unittest discover -s tests   # 14 tests
```

## Honest limits

- Single-process / single-host ledger (SQLite). For multi-host fleets put
  the same reserve/settle protocol on Postgres with `SELECT ... FOR UPDATE`.
- It caps what *your code* spends through the gate. A leaked key used
  outside your code still needs provider-side limits and key rotation.
- Estimates are only as good as your `max_output_tokens`; set it on the
  API call too, or overage will eat the next calls' budget (by design).
