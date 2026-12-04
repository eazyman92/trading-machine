# Resilient paper integration adapter

Implemented 4 December 2026, reviewed using API Platform Engineer, Backend Architect and Site Reliability Engineer roles. All three returned findings; implementation regressions cover their concrete decimal, intent-matching, circuit concurrency and pre-dispatch-state findings.

## What this change connects

There was no existing authenticated broker/exchange connector, order store, WebSocket client or webhook receiver. The existing external adapter downloads public Dukascopy historical data. No real broker authentication or payload compatibility could therefore be repaired or verified.

This change adds an executable, provider-neutral **paper-only integration service**, durable order journal and offline provider simulator. It does not connect the Research lab, Rust execution, a real broker, or a public order endpoint. Those boundaries require provider selection, documented payload/auth mapping, account authorization and enforced risk controls. No live orders are enabled.

```text
Trusted caller -> IntegrationAdapter -> injected ProviderTransport
                     |                       |
                 OrderJournal           actual provider driver
                     |                  (not implemented yet)
              SQLite / PostgreSQL

Tests / smoke -> same adapter -> offline PaperTransport
```

## Modules and behavior

| Module | Responsibility |
|---|---|
| `src/tradinglab/integrations/contracts.py` | Immutable intent/snapshot contracts, exact bounded decimal strings, payload fingerprints and safe errors |
| `reliability.py` | Shared per-instance admission throttle, request timeout, bounded exponential jitter, Retry-After cooldown, circuit breaker |
| `journal.py` | Provider/account/client-ID uniqueness, immutable payload digest, monotonic snapshots and transactional event checkpoint |
| `service.py` | Submission/reconciliation, verified event ingestion, periodic polling and reconnect supervisor |
| `paper.py` | Offline simulator, injectable lost acknowledgements and dropped streams; simulator-only signed events |
| `migrations/002_integration_journal.sql` | Separate order/checkpoint tables; does not overload research jobs |
| `scripts/smoke_integrations.py` | Repeatable offline failure/restart test using SQLite or Compose PostgreSQL |

`Store.migrate()` now runs all numbered idempotent SQL files in order. This is still not a tracked migration-version system; future non-idempotent changes need that separate improvement. Transactions remain scoped within each journal call. Async service calls offload these synchronous transactions to threads so a database wait does not block stream reception on the event loop.

### Throttling, retries and degraded APIs

- Default: 5 requests/second per adapter instance, three safe-read attempts, 5-second call timeout, 20-second operation budget, capped exponential jitter up to 5 seconds.
- Valid Retry-After seconds are a minimum cooldown, including already waiting callers. A wait exceeding the operation budget fails instead of retrying early. Provider drivers convert HTTP-date headers into seconds.
- 401/403 and definitive payload errors are not retried. HTTP 408 and 5xx are transient; ambiguous status codes are protocol errors rather than assumed rejection.
- Three transient failures open the circuit for 15 seconds. Open circuits block sends; after cooldown only one safe read may probe. An old in-flight success cannot close a newer circuit.
- No alternate broker or fabricated successful order is used as fallback. Durable uncertain state plus failed-closed admission is the fallback.
- Bounds are configurable through `RetryPolicy`. The limiter/circuit are process-local, not a distributed provider quota. Share one instance for a provider/account within a process; multi-process global quotas remain future work.

### Idempotency and order states

Scope is `(provider, account, client_order_id)`. Reserve a canonical intent digest transactionally before invoking transport. Same ID and same intent returns/reconciles the existing order; a changed intent conflicts before sending. Equivalent decimal spelling canonicalizes without losing precision. Supported input precision is bounded to 18 fractional digits and magnitude at most 10^18; an actual driver may impose stricter product increments.

```text
new -> submitting -> accepted -> partial -> filled
           |             |         |
           |             +---------+-> cancelled
           +-> rejected       (definitive provider rejection)
           +-> unknown        (dispatch began; acknowledgement uncertain)
           +-> not_sent       (transport provably never invoked)
```

Only `not_sent` may be claimed for an explicit retry of the same intent. Automatic transport retries apply to reads, not order creation. A timeout after acceptance reconciles via stable client ID; it never blindly sends another create.

After a crash, a reserved `submitting` intent is uncertain. A successful not-found lookup is **not** proof that an order was never accepted. It remains `unknown`, blocks readiness, and requires authoritative reconciliation/manual resolution; this service does not expose an unsafe force-resend method. This deliberately favors preventing duplicates over automatically making progress on every ambiguous order.

Cancellation while an offloaded database reservation is executing can also leave `submitting` even if transport was never invoked: the caller cannot safely infer the transaction outcome. It follows the same conservative reconciliation path.

Normalized snapshots include an immutable intent digest calculated from the provider's observed order fields. The driver must reconstruct symbol, side, total quantity, type, limit and time-in-force, not blindly echo the submitted digest. Mismatch, overfill, decreasing fill, stale state regressions and contradictory terminal updates are rejected. Latest snapshots and durable checkpoints are stored; a complete append-only execution/financial audit ledger is not implemented.

### Streams and webhooks

- A driver supplies cancellable `open_stream`, `receive` and `close` methods, handling its actual WebSocket handshake, authentication renewal and wire parsing.
- Startup/reconnect marks the service unready, backfills replayable order updates and looks up locally pending orders before resuming submissions.
- The current contract requires a contiguous account-level order-event sequence and authoritative paginated backfill. Providers without those features need a documented snapshot/recovery implementation; sequence numbers must not be invented from arrival order.
- Event state plus checkpoint advance in the same transaction. Repeated or old events do not double-count fills. Sequence gaps trigger backfill, including gaps received through authenticated webhooks.
- Every polling interval (default 10 seconds), authoritative updates/lookup repair events missing from both stream and webhook delivery. Polling still occurs on an active stream.
- Reconnection uses bounded exponential jitter, honors circuit cooldown, closes old streams and cancels receive/stop child tasks. Default reconnect budget is five failures per `run()` invocation; exhaustion raises for a supervisor to alert/restart. It is not an infinite silent loop.
- A provider-specific `verify_webhook` hook must verify signature, authentication scope and replay rules before returning a normalized event. Invalid bodies do not drive recovery calls. The offline simulator's HMAC envelope is not a universal broker signing format; it uses sequence deduplication and has no real provider timestamp-window implementation.
- Recovery here covers **orders submitted through this journal** and the account's order-event cursor. Full account balance/position reconciliation, risk reservations, cancel/replace and trade accounting are separate modules not represented as complete by this adapter.

### Errors and logs

Logs are JSON records using allowlisted event/operation/provider/client-order IDs, attempt/delay, circuit, sequence/state and latency. Raw bodies, headers, credentials and arbitrary exception messages are never logged. Transport errors are normalized into stable categories. Public HTTP endpoints for orders/webhooks are intentionally absent; account scope must be supplied by trusted service code until authentication/ownership is implemented.

The public historical Dukascopy GET adapter now honors numeric/date Retry-After, adds jitter and stops scheduled retries that exceed its 90-second retry budget. Its existing three-attempt policy, response-size checks, structural validation and offline cache behavior remain. Its blocking socket calls retain their 30-second per-call timeout; it does not share the new async order-service circuit or provide a strict wall-clock download deadline.

## Test locally — Git Bash

From the repository root, with project dependencies installed:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q
python scripts/smoke_integrations.py
# Optional allowlisted structured diagnostics:
python scripts/smoke_integrations.py --verbose
```

**No CSV upload, date range, API key, broker account or network connection is required.** These tests use an offline simulator. The smoke writes a unique test account to ignored `output/integration-smoke.db` unless `DATABASE_URL` is set; it never overwrites research jobs. Clear an unrelated DATABASE_URL from your shell if you intend to use local SQLite.

Expected smoke output:

```json
{
  "status": "paper_integration_smoke_passed",
  "network_used": false,
  "provider_submit_calls": 1,
  "final_state": "filled",
  "durable_event_cursor": 3,
  "database": "sqlite"
}
```

The smoke covers lost acknowledgement, duplicate submit, partial/full-fill recovery, a replayed notification, and a new service/journal instance reading persisted state. Automated tests additionally cover concurrent reservation, scope separation, retry/circuit boundaries, old in-flight success, half-open probes, precise/bounded quantities, mismatched order responses, cancelled calls, stream disconnect/reconnect, sequence gaps, polling missed notifications and secret-free logs. The simulator's provider state stays in memory; this is service-restart recovery, not a simulated provider database restart.

Verified locally on 4 December 2026: **80 Python tests passed**, and the SQLite smoke returned the expected result. API Platform Engineer and SRE spot-checks confirmed their requested fixes after implementation; the Backend Architect's atomic journal review was also incorporated. Docker/PostgreSQL, current EC2 behavior, real broker transport and Rust were not executed in this environment. Reviewers' source checks are distinct from the root agent's test runs.

## Test on EC2 after reviewing and pushing changes

Keep the EC2 port override (4174) and existing volumes. From `~/trading-machine` after pulling the reviewed commit:

```bash
docker compose up -d --build --wait
docker compose run --rm api python scripts/smoke_integrations.py --verbose
python3 scripts/smoke_research.py --base-url http://127.0.0.1:4174
```

Expected integration smoke is the same except `database` is `postgresql`; `network_used: false` means no external broker traffic (the journal does use the internal database network). No browser refresh or file upload is involved. The research smoke must still pass. CI now runs the offline SQLite smoke and the PostgreSQL Compose smoke. Their definitions are not proof that the remote run has passed.

Do not put database URLs with credentials in logs, screenshots or command arguments. Compose already supplies DATABASE_URL to the container. This change does not push GitHub or access EC2 automatically.

## Provider driver acceptance before claiming a broker is connected

1. Select a concrete demo provider/product and verify current official auth, payload, client-ID, rate-limit and recovery contracts.
2. Implement server-side credential acquisition/refresh/revocation, field mapping and strict response bounds. Test expired credentials and mismatched payloads against the provider sandbox.
3. Establish authoritative order lookup/backfill and authenticated events, including provider-specific signature/replay windows.
4. Add full positions/balances reconciliation and connect persistent order lifecycle, approval and risk reservations before strategy authority.
5. Verify real demo transport drop, timeout-after-acceptance, restart and reconciliation; measure actual latency. No live rollout follows automatically from passing simulator tests.
