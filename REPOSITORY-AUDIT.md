# Repository audit and backend completion plan

Audit date: 4 December 2026. Source baseline: `d653751` (`Expose actionable gold import validation errors`).

Review roles: Codebase Onboarding Engineer, Software Architect, Senior Project Manager. This is an implementation audit, not a profitability assessment or production certification. Application code was not changed by this audit.

Review completion: the Software Architect was re-invoked at the owner's request and its completed second-pass response was incorporated on 4 December 2026. The second pass checked the report against current source; it did not execute additional runtime tests. All three role reviews are now consolidated below.

## 1. Where the project stands

The repository is a working **single-user research application**, with useful offline trading components. It is not yet an integrated automated trading backend.

The most important distinction is the execution path:

```text
Browser Research lab
  -> FastAPI -> SQLite/PostgreSQL job store -> worker
  -> custom gold candle breakout -> saved report/history/comparison

Historical provider -> cached raw hours -> paired ticks -> candle projection
                                             |
                                             -> custom tick replay CLI

Pinned open-source reference -> signal parity verifier CLI

Rust stdin order validator -> paper validation result (submitted: false)
```

The last three paths are implemented separately. The worker does not yet run the paired-tick engine, selected upstream strategy, or Rust validator. Building that connection is the next complete backend feature.

### Built capabilities and verification boundaries

| Area | What exists | Status and boundary | Evidence |
|---|---|---|---|
| Research API | Validate/import gold CSV, register/list datasets, quality/date filtering, split plans, submit/recover/cancel jobs, history and comparison | Connected to worker; unauthenticated development API | `src/tradinglab/api.py:34` |
| Durable jobs | Exact-config idempotency, claims, leases, heartbeat/progress, terminal status guards | Implemented; SQLite tested locally; PostgreSQL Compose path exists | `src/tradinglab/store.py:49`, `src/tradinglab/worker.py:10` |
| Gold candle strategy | London range breakout, completed-bar signal, next-bar entry, long/short, stop/target/session exit, one entry per session | Connected custom baseline; not the upstream strategy | `src/tradinglab/gold.py:79`, `src/tradinglab/replay.py:39` |
| Sizing and costs | Decimal calculations, lot flooring, risk/notional caps, declared commission, spread and adverse slippage | Research assumptions; not account/broker risk enforcement | `src/tradinglab/gold.py:61` |
| Reports | Trade ledger, net result, fees, win rate, closed-trade curves/drawdown, signal evidence, no-trade explanations | Actual worker results; drawdown excludes open positions | `src/tradinglab/gold.py:79` |
| Dataset library | SHA-256-addressed CSV/manifests, integrity checks, 20 MB / 200,000-candle registration | Candle storage; no user ownership or tick registration | `src/tradinglab/datasets.py:11` |
| Comparisons | Completed gold runs with matching data/date scope, setting differences | Basic pair comparison, not experiment management | `src/tradinglab/comparison.py:4` |
| Historical adapter | XAUUSD hourly download/decode, bounded payloads, retries, cache, raw hashes, offline reproduction | CLI; 1–24 hours per acquisition; commercial qualification unresolved | `src/tradinglab/dukascopy.py:20` |
| Paired-tick replay | Executable bid/ask fills, lot sizing, rounded protection, quote ordering, stop/target/session exits and evidence | CLI only; custom strategy; no latency/depth/partial fills | `src/tradinglab/tick_replay.py:10` |
| Upstream reproduction | Pinned source/license/hash, independent signal port, comparison with reviewed reference functions | Signal parity only; no upstream strategy-to-order workflow | `src/tradinglab/upstream_verification.py:11` |
| Rust | Strict paper intent validation, freshness/expiry/geometry and fixed limits; shared vectors | Standalone CLI; EUR/USD and GBP/USD only; no XAU/USD or broker | `execution/src/main.rs:12` |
| Development delivery | Compose database/migration/API/worker/web, non-root Python image, persistent volumes, CI definitions | Development setup; CI definition is not evidence of its latest result | `compose.yaml`, `Dockerfile`, `.github/workflows/checks.yml` |
| Frontend | Backend-connected Research lab; other dashboard/trading screens | Most other screens use illustrative browser state | `prototype/dist/gold.js:19`, `prototype/dist/research.js:21`, `prototype/dist/app.js:26` |

### Checks executed for this audit

| Check | Observed result | What it establishes |
|---|---|---|
| `python -m pytest -q` with plugin autoload disabled | **50 passed** | Existing Python regressions pass in the installed local environment |
| `python scripts/verify_upstream_strategy.py --output output/audit-upstream-parity.json` | **Parity passed**: long 2, short 2, overshoot 0 signals | Reference/port signal agreement on supplied fixtures |
| `node --check` for app.js, research.js, gold.js | **Passed** | JavaScript syntax, not browser interaction correctness |
| Rust / Docker / current EC2 | **Not rerun** | Cargo and Docker unavailable locally; no current remote execution performed |

Earlier EC2 parity and synthetic HTTP smoke passes were supplied by the owner in chat. They are historical evidence, not new audit runs. Python tests predominantly use SQLite; this pass does not establish PostgreSQL contention, current provider availability, pinned-container dependency parity, or live trading correctness.

## 2. Partial implementations and missing backend modules

### Immediate integration and correctness gaps

| Priority | Finding | Consequence / completion required |
|---|---|---|
| P1 | Three distinct strategy paths: custom candles, custom ticks, upstream signals (`worker.py:24`, `gold.py:79`, `scripts/verify_upstream_strategy.py:17`) | A dashboard gold report cannot be described as upstream tick-strategy evaluation. Add explicit engine/strategy identities and dispatch. |
| P1 | API is explicitly unauthenticated; jobs/datasets lack ownership (`api.py:1`, `migrations/001_research_jobs.sql:1`) | Keep development access restricted. Shared use requires authentication and ownership enforcement on every read/write/cancel/compare and worker boundary. |
| P1 | Historical sample and contract values are not qualified broker execution inputs (`dukascopy.py`, `gold.py:108`) | Technical ingestion success does not establish market coverage, commercial rights, symbol specifications, or a trading edge. |
| P1 | Split plan is a suggestion, not an enforced evaluation workflow (`datasets.py:67`) | No locked experiments, walk-forward runner, untouched holdout protocol, or promotion decision exists. |
| P2 | Direct request identifies gold strategy v0.1, stored request v0.2, while engine reports v0.2 (`api.py:112`, `api.py:124`, `gold.py:99`) | Normalize versioned contracts while preserving legacy result identity. Persist code/config/data/engine identities together. |
| P2 | Candle replay leaves range stops and reward targets unrounded to the configured tick (`replay.py:70–82`) | Reports can contain off-grid theoretical protective prices. Define directional rounding and geometry checks, recalculate sizing after rounding, and test the resulting cost/risk behavior before treating these as executable instructions. |
| P2 | History returns full configurations, including inline CSV (`store.py:77–82`, `api.py:159–161`) | A 100-job page can contain approximately 50 million CSV characters before JSON overhead. Return compact summaries and retrieve input separately by authorized job ID; add a response-size regression. |
| P2 | Worker turns exceptions into `replay_failed`; heartbeat errors silently stop renewal (`worker.py:15–18`, `worker.py:38–40`) | Add safe structured error codes, correlated server-side tracebacks and explicit lease-loss signaling to stop computation. `Store.finish()` already guards stale/cancelled publication; continued computation does not imply late results are necessarily published. |
| P2 | Strategy configuration hash does not bind implementation revision or dependencies (`gold.py:98–104`) | Treat `strategy_config_sha256` as configuration identity only. A full reproducibility manifest must also identify source revision, engine/adapter versions and dependency environment. |
| P2 | Expired jobs fail rather than resume (`store.py:93`); migration runner splits one SQL file (`store.py:38`) | Explicitly define retry/recovery policy; add versioned migrations and crash/restart acceptance. |
| P2 | Nginx proxy can retain the previous API address after container replacement (`infra/nginx.conf`) | Owner observed 502 resolved by web restart. Verify a durable reconnect solution with a recreate test. |
| P2 | Queue and result payloads have no per-user resource quotas or retention policy | Large shared workloads need bounded admission, storage budgets, cancellation latency and cleanup. |
| P2 | Latest normal tests use SQLite; Compose smoke is synthetic EUR research | Add real PostgreSQL concurrency and registered gold/tick API-to-worker acceptance. |
| P2 | Closed-trade drawdown only; candle ask reconstructed with constant spread | Do not label this full equity risk. Add mark-to-market metrics and reconcile candle versus tick differences. |

Priority describes implementation order and consequence, not a claim that a vulnerability was exploited.

### Backend capability gaps by domain

| Domain | Partial / missing |
|---|---|
| Market data | Multi-session batch acquisition, managed ingestion jobs, registered tick format, stronger coverage/scale qualification, instrument calendar, live streaming, reconnect and stale-price handling |
| Strategy research | Typed signal interface, upstream adapter connected to execution, explicit gold adaptation, experiment registry, partition enforcement, parameter search accounting, walk-forward/cost sensitivity and promotion gates |
| Simulation | Intratrade equity, margin/financing, execution latency/depth, partial fills, broker-specific protection and rejection rules; each must be modeled or explicitly excluded |
| Accounts and security | Identity, sessions/MFA, user/account ownership, credential encryption/rotation, access audit events, quotas and private API authorization |
| Risk | Account equity/margin source, atomic risk reservation, portfolio/currency exposure, daily loss limits, concurrent orders, kill switch and approval bound to exact order intent |
| Execution | Broker demo adapter, Rust service integration, XAU contract support, persistent order state machine, idempotent submission, unknown outcomes, partial fills, reconciliation and recovery |
| Operations | Migration ledger, coordinated database plus dataset backups/restore, worker readiness, structured diagnostics, metrics/alerts, production configuration and disaster recovery evidence |
| Product services | Real account/position/activity APIs, notifications, subscription/billing and administrative controls |
| AI | No LLM integration or tool authorization boundary. Later proposals must enter the same reproducible evaluation process; no direct authority over orders. |

Rust currently validates small paper messages. No microsecond end-to-end execution has been implemented or measured. Broker transport and order acknowledgement need separate latency measurements.

### Documentation drift

`ROADMAP.md:144` still calls FastAPI proposed, and `ROADMAP.md:164` recommends a research workflow already built. The current table at `WORK-QUEUE.md:5` conflicts with later completion records. `DATASET-LIBRARY.md:35` says no tick replay/downloader exists, although separate CLI implementations now exist. Historical business cost/revenue scenarios are assumptions, not validated operating forecasts. Use source plus dated acceptance results as the current status until these documents are reconciled.

## 3. Phased backend build plan

Each task should be a small reviewable change. Split any task that combines unrelated contracts, migrations and behavior. Complete a phase's acceptance before moving to the dependent phase. Do not estimate completion from file counts or feature percentages.

### Target module boundaries

Keep the first implementation in the existing Python application rather than introducing additional services prematurely:

- **Data adapters and registry:** provider bytes, immutable normalized data, provenance, coverage and format identity.
- **Strategy signals:** versioned causal decisions; no database calls or broker submission inside strategy rules.
- **Simulation engine:** executable quotes, sizing, costs, position transitions and replay ledger shared across evaluations.
- **Evaluation orchestration:** experiment partitions, request validation, queue dispatch, progress and result envelopes.
- **Persistence:** jobs, datasets, experiments, ownership and migration versions behind explicit storage methods.
- **Risk and execution:** a later deterministic Rust boundary for validated intents and broker lifecycle, with persistent Python orchestration and explicit account ownership.

The API should validate and enqueue; workers should orchestrate; strategy and simulation modules should remain directly testable without HTTP or a database. Extract common calculations only when tests establish the intended behavior of both candle and tick paths.

### Phase 0 — Establish unambiguous contracts

1. **Reconcile current status.** Update ROADMAP/WORK-QUEUE/library limitations against this audit; retain dated history. Acceptance: one current task list with verified versus pending checks.
2. **Name every strategy and engine.** Keep unchanged upstream reference and custom gold adaptations distinct. Acceptance: explicit strategy ID/version, timezone/session rules and documented first evaluation target; old saved runs remain intelligible.
3. **Define evaluation request/report schemas.** Include data format/hash, engine/strategy version, code revision, parameters, contract/cost assumptions and partition. Acceptance: unsupported combinations fail before queueing; round-trip compatibility tests pass.
4. **Bound history responses.** Replace full configuration payloads with a compact job summary. Acceptance: inline CSV never appears in list responses; page-size regression covers maximum allowed input and pagination; authorized job-detail access remains compatible.
5. **Normalize candle protective prices.** Specify directional tick rounding, post-rounding geometry and sizing. Acceptance: every emitted stop/target is on the configured price grid; risk/fee calculations reconcile after rounding, including half-tick range boundaries. Version the behavior change so old results retain their original interpretation.

### Phase 1 — Complete one integrated XAU/USD tick research feature

Depends on phase 0. This is the next implementation milestone.

1. **Register immutable paired-tick datasets.** Add explicit tick/candle format discrimination; retain raw provenance and normalized hashes. Acceptance: a tick file cannot enter the candle parser accidentally; mutation is detected.
2. **Report tick quality with bounded work.** Reuse parser rules for ordering, equal-time records, crossed quotes, gaps and session coverage. Acceptance: valid equal-time source order is preserved; malformed/oversized inputs have actionable errors.
3. **Add a strategy signal interface.** Adapt the selected upstream rules without altering the pinned parity reference; label any gold-specific transformation as a new version. Acceptance: causal long/short/flat/overshoot/forced-close fixtures and unchanged reference parity.
4. **Connect signals to quote execution.** Separate strategy decisions from fill/sizing/exit logic. Acceptance: exact expected quote sides, timestamps, quantities, rounding, costs and gap behavior on small deterministic fixtures.
5. **Dispatch typed tick jobs through the worker.** Keep existing candle jobs supported. Acceptance: registered tick request progresses queued -> running -> completed; invalid engine/strategy pairs rejected.
6. **Persist a reproducibility envelope and ledger.** Acceptance: reopened report identifies exact data/config/code/strategy/engine; repeat evaluation is identical for identical inputs.
7. **Exercise cancellation, timeout and recovery.** Acceptance: cancelled jobs cannot complete later; a browser timeout recovers the same idempotent job; worker loss produces an explicit terminal/retry outcome.
8. **Run PostgreSQL and EC2 acceptance.** Acceptance: actual registered tick job, concurrent claims and saved results survive stack recreation; database and dataset volume remain consistent.

Phase complete means **one API-to-worker-to-saved-result tick evaluation**, not merely a new CLI command or UI control. The unchanged upstream strategy may legitimately return zero signals; do not force trades to make a demonstration look successful.

### Phase 2 — Establish credible strategy evaluation

1. Add resumable bounded multi-day acquisition, retaining missing-hour receipts and offline replay.
2. Record technical source qualification separately from commercial permission and broker contract validation. External permission remains unresolved until evidence exists.
3. Persist chronological development/validation/holdout partitions against immutable dataset identity. Test non-overlap and actual filtering; a visible boundary alone is insufficient.
4. Add a partition-aware evaluator and aggregate metrics reconciled to every trade and fee.
5. Record all parameter trials and spread/slippage/commission sensitivity; do not report only the winning configuration.
6. Add walk-forward evaluation and a documented untouched holdout procedure. Predeclare minimum evidence and continue/revise/reject criteria before viewing holdout results.
7. Produce a reproducible evaluation decision with coverage, sample size and modeling limits. A loss or rejection is a valid outcome.

Acceptance: independently rerunnable report whose conclusion follows the recorded data and experiment history. One day and one trade cannot establish profitability.

### Phase 3 — Make the backend safe for shared development

Can proceed alongside phase 2 after phase 1 contracts settle; must finish before multi-user exposure or broker credentials.

1. Introduce versioned migrations with upgrade/failure tests.
2. Add authentication and user/account ownership fields; enforce ownership through API, storage and worker.
3. Add cross-user denial tests for get/list/cancel/compare/dataset access, including guessed IDs.
4. Add admission quotas, bounded execution/storage, retention and explicit retry policy.
5. Add safe structured errors, correlated logs, worker freshness/readiness and operational metrics. Signal heartbeat/lease loss to computation explicitly; test that work stops and that cancelled/expired jobs cannot publish a result. Keep failure details in server diagnostics without exposing credentials in API errors.
6. Fix and test proxy reconnection across API container recreation; remove development reload/bind mounts from the production profile.
7. Back up and restore database plus dataset files together. Verify restored references/hashes and a reproducible saved run.
8. Align dependency declarations and test the pinned container environment, Rust build and complete PostgreSQL workflow in CI.

Acceptance: isolated users, observable failures, repeatable migrations/restarts and demonstrated restore. Compose remains suitable for this stage; Kubernetes is not a completion prerequisite.

### Phase 4 — Broker demo execution and enforced risk

Depends on qualified broker/product selection, phase 3, and a versioned strategy evaluation decision.

1. Define broker-neutral instruments, quotes, balances, positions and order events; map the selected gold contract explicitly.
2. Implement read-only demo connectivity first: encrypted server-held credentials, instrument specs, balance/position snapshots and stale quote rejection.
3. Extend Rust with typed XAU intents and a service boundary; test common Python/Rust contract vectors and measure actual latency.
4. Persist the order state machine, client IDs and idempotency before submitting any demo orders.
5. Add atomic account risk reservation, margin/exposure and daily loss checks, protective-order rules and kill switch.
6. Bind manual approval to the exact account, quote validity, size, stop, target and expiry; changed intent requires new approval.
7. Implement demo submission, acknowledgement, rejection, cancellation, partial fill and unknown-outcome reconciliation, one failure case at a time.
8. Add reconciliation after network/worker restart; never blindly resend an uncertain submission.
9. Connect manual-approved strategy execution, then automatic demo mode with the same enforced gates.

Acceptance: fault-injected demo lifecycle with reconciled broker/account state and no duplicate submissions. Historical backtests alone do not satisfy this gate.

### Phase 5 — AI-assisted research and business services

1. Add bounded AI research/explanation tools with recorded inputs/outputs and evaluation provenance.
2. Require proposed rules to pass phase 2 before any promotion; keep order authority in deterministic risk/execution services.
3. Add real portfolio/activity APIs, operational notifications, subscriptions and administration in separate increments.
4. Run sustained demo acceptance, capacity/security review and incident/restore drills before deciding live rollout scope.

## 4. How to test the current baseline

Run from the repository root in **local Git Bash**. These commands test existing features; they do not implement the missing integrated tick job.

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q
python scripts/verify_upstream_strategy.py --output output/audit-upstream-parity.json
node --check prototype/dist/app.js
node --check prototype/dist/research.js
node --check prototype/dist/gold.js
```

Expected at the audited baseline: 50 tests pass; upstream long/short/overshoot parity passes; syntax checks exit successfully. No CSV upload is required for these fixtures.

### Actual provider sample, separately from fixtures

If the sample is absent, acquire it explicitly (network required):

```bash
python scripts/acquire_xau_sample.py \
  --start 2024-01-15T07:00:00+00:00 --hours 10 \
  --price-scale 1000 --output output/market-data/xauusd-2024-01-15
python scripts/replay_xau_ticks.py \
  --config contracts/gold-tick-replay.example.json
```

Input is actual provider `output/market-data/xauusd-2024-01-15/ticks.csv`, 15 January 2024, 07:00–16:59 UTC. The CLI uses this default path. The example configuration specifies tick 0.001 USD/oz, 100 oz/lot, lot step/minimum 0.01, commission 7 USD/lot/side, risk budget 25 USD, notional cap 10,000 USD, buffer 5 ticks, reward multiple 2 and slippage 1 tick. These are declared research settings, not verified broker defaults.

Previously observed sample regression: **47,580 ticks, one custom-strategy trade, reproduced_identically**. This audit did not redownload or rerun that sample. If provider bytes differ, inspect hashes/provenance before accepting a changed baseline. The unchanged upstream signal strategy previously produced zero signals on this sample; these are different strategies.

For the existing browser workflow, upload **candles.csv**, not ticks.csv. Register it in the dataset library, then select the registered dataset for a run. Direct CSV jobs remain capped at 500,000 characters / 3,000 rows; registration allows 20 MB / 200,000 candles. Browser results still use the custom candle engine. Leave dates blank for the whole sample or use 2024-01-15 for both dates. Declare the actual source and research permission accurately; do not describe this technical sample as fully qualified commercial data.

### EC2 acceptance boundary

After implementation and local acceptance, commit/push locally, pull on EC2, rebuild/start Compose and test the owner's actual loopback port (currently **4174**):

```bash
docker compose up -d --build --wait
python3 scripts/smoke_research.py --base-url http://127.0.0.1:4174
docker compose run --rm api python scripts/verify_upstream_strategy.py \
  --output /tmp/upstream-parity.json
```

The smoke test currently exercises synthetic research, not a registered tick evaluation. Add that acceptance in phase 1. Preserve EC2's port configuration when pulling. Ignored `output/` data is not delivered by Git: acquire or explicitly transfer it on EC2. Do not remove persistent volumes to resolve startup issues. Every future feature handoff must follow `TESTING-HANDOFF.md`, including exact input dates/files/settings, rejected cases, expected results and who actually ran each check.

## Scope and limits

Reviewed application modules, research/execution paths, tests, scripts, vendored reference boundary, infrastructure, CI and primary delivery documents. Ignored environments, generated data and downloaded third-party research archives were not exhaustively audited. Business projections were not recalculated; dependencies were not vulnerability-scanned. No current cloud runtime, broker API, live provider availability or GitHub CI run was inspected. This report supplies a grounded build sequence, not a guarantee that all defects have been found.
