# retry-storm-guard

Backoff + full jitter + `Retry-After` + circuit breaker for API clients,
plus a deterministic fault-injection simulator to prove the policy before
you ship it. Pure Python standard library, zero dependencies.

**在线演示（点开就能玩）：https://tech-demos-17b.pages.dev/#retry**

## The failure it prevents

An upstream blips for ten seconds. Every client retries on the same fixed
schedule, so the retry wave arrives in lockstep, saturates the recovering
service, and keeps it down far longer than the original fault — while
multiplying your request bill. On a metered LLM API, every one of those
extra requests is money.

## Measured (same fault script, both policies, seed 42)

Scenario: 100 clients at t=0, upstream down 10s (`503 + Retry-After: 2`),
then recovers with 20 req/s capacity. Naive = retry every 0.2s, up to 60
attempts, no jitter, ignores `Retry-After`.

```
naive   (fixed 0.2s retry)           requests= 5780 (x57.8/client) success= 40/100 peak=600/s
guarded (backoff+jitter+breaker)     requests=  129 (x1.3/client)  success=100/100 peak= 25/s
```

98% fewer requests, and everyone eventually succeeds. The honest
trade-off: guarded p95 latency is *worse* (20.3s vs 11.2s) — but the naive
p95 only counts the 40 lucky clients; the other 60 burned 60 attempts each
and failed. Spreading retries out is slower per lucky request and far
cheaper per successful one. If your latency budget cannot afford the
spread, tune `base_delay`/`cooldown` down and re-run the simulator; that
is what it is for.

Two design decisions the simulation forced:

- **429 counts toward the circuit breaker.** A saturated upstream needs
  the fleet to back off collectively. Exempting 429 (treating it as pure
  flow control) let every client flood on each half-open probe:
  307 requests, peak 100/s, vs 129 requests, peak 25/s with it counted.
- **Non-retryable 4xx never trips the breaker and is never retried.**
  A 400 will fail identically every time; retrying it only spends money,
  and opening the breaker over one caller's bug punishes everyone else.

## Usage

```python
from retry_guard import RetryPolicy, CircuitBreaker, call_with_guard, CircuitOpen

breaker = CircuitBreaker(failure_threshold=5, cooldown=30)
policy = RetryPolicy(base_delay=0.5, max_delay=30, max_attempts=6, max_elapsed=120)

def attempt():
    resp = http_post(...)            # your client here
    return resp.status, resp.headers, resp.body

try:
    result = call_with_guard(attempt, policy, breaker)
except CircuitOpen:
    result = fallback()              # network not touched at all
```

`attempt` may also raise `TimeoutError`/`ConnectionError`; those are
treated as retryable transport failures. Share one `CircuitBreaker` per
upstream across callers in the process — that sharing is what turns
100 independent retry loops into one coordinated backoff.

## Run it

```bash
python3 retry_guard.py                 # the simulation above
python3 -m unittest discover -s tests  # 20 tests
```

## Honest limits

- The breaker is in-process. A fleet of hosts each has its own; they
  still coordinate indirectly via jitter + `Retry-After`, but for strict
  fleet-wide backoff put the breaker state in Redis/Postgres.
- The simulator models capacity as a per-second bucket and a clean
  outage/recovery. Real upstreams degrade messier; use it to compare
  policies, not to predict exact production numbers.
- Retrying is only safe for idempotent operations (or requests carrying
  an idempotency key). This guard decides *when* to retry, not whether
  retrying your operation is safe.
