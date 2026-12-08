# Event dedupe: same event delivered twice → one payment

An event-triggered agent pays invoices. Azure Event Grid delivers events **at least once**, so the same
invoice event can arrive more than once, sometimes hours apart. This experiment checks that the handler
makes **exactly one payment**, and shows what breaks when a protection is missing.

It has two parts, and each one is a small, dependency-free Python model:

| Part | File | What it models |
|---|---|---|
| 1. In-memory handler | `dedupe.py` | Event-key and invoice-key dedupe with a time-limited memory |
| 2. Durable handler | `durable.py` | A SQLite store, an atomic payment claim, an *unknown-outcome* state, a gateway that honours idempotency keys, and an audit log of rejected duplicates |

> **This is a lab model, not production code.** Part 2 uses SQLite and fakes on one machine. It has not been
> run against Azure, a real ERP or a real payment gateway. See [Limits](#limits).

Test case suggested by Gautam Kumar in the comments on my "event-triggered agent pays an invoice" post.

---

## Contents

1. [Quick start](#quick-start)
2. [The problem](#the-problem)
3. [Concepts in one minute](#concepts-in-one-minute)
4. [Files](#files)
5. [Part 1: `dedupe.py` (in-memory)](#part-1-dedupepy-in-memory)
6. [Part 2: `durable.py` (durable and atomic)](#part-2-durablepy-durable-and-atomic)
7. [Instant demo](#instant-demo)
8. [Using it from your own code](#using-it-from-your-own-code)
9. [Inspecting the database](#inspecting-the-database)
10. [Troubleshooting](#troubleshooting)
11. [From lab to production](#from-lab-to-production)
12. [Limits](#limits)
13. [Credits](#credits)

---

## Quick start

**You need:** Python 3.8 or newer, SQLite 3.24 or newer (for `ON CONFLICT ... DO NOTHING`), and `pytest`.
The two modules use only the Python standard library. Checked with Python 3.12 and SQLite 3.44.

Check your versions:

```
python --version
python -c "import sqlite3; print(sqlite3.sqlite_version)"
```

Get the code and install pytest (PowerShell shown, bash equivalents in the comments):

```
git clone https://github.com/Narasimhan-Ramani/agent-governance-lab.git
cd agent-governance-lab
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # bash: source .venv/bin/activate
python -m pip install pytest
```

Run things **from the repository root**, and use `python -m pytest`, not bare `pytest`. `python -m` puts
the current folder on `sys.path`, which is what lets the tests do `from event_dedupe.durable import ...`.

| Goal | Command | Expect |
|---|---|---|
| Run every test in the repo | `python -m pytest -v` | `52 passed` at the time of writing: 38 earlier tests plus the 14 for Part 2 |
| Run only Part 1 tests | `python -m pytest event_dedupe/test_event_dedupe.py -v` | 10 tests pass |
| Run only Part 2 tests | `python -m pytest tests/test_event_dedupe_durable.py -v` | `14 passed` |
| Watch Part 2 work, step by step | `python -m event_dedupe.demo_durable` | ends with `OK: three invoices, three charges, nothing paid twice.` |

---

## The problem

Azure Event Grid [tries to deliver each event at least once](https://learn.microsoft.com/en-us/azure/event-grid/delivery-and-retry).
If your endpoint does not acknowledge an event, Event Grid retries on a fixed schedule: 10 seconds, 30 seconds,
1 minute, 5 minutes, 10 minutes, 30 minutes, 1 hour, 3 hours, 6 hours, then every 12 hours up to 24 hours.
The retry policy can be customised per event subscription (maximum attempts and event time-to-live); the
default is 24 hours or 30 attempts, whichever comes first.

Three details matter for payments:

1. **Duplicates can still arrive after you answered.** If the endpoint responds within 3 minutes, Event Grid
   tries to remove the event from the retry queue, but this is best effort and duplicates might still be received.
2. **Order is not guaranteed.** Subscribers can receive events out of order.
3. **Your source system can re-publish.** The same invoice can arrive again under a brand-new event ID.

A handler that pays on every event will pay twice. A handler that only remembers event IDs will still pay
twice when the same invoice comes back under a new ID. And a handler that retries blindly after a gateway
timeout can pay twice because the first call may already have moved the money.

---

## Concepts in one minute

| Term | Meaning here |
|---|---|
| **At-least-once delivery** | The sender guarantees the event arrives, not that it arrives only once |
| **Event key** | `event:{source}:{event_id}`. Identifies one delivery attempt of one event |
| **Payment key** | `payment:{supplier_id}:{invoice_id}:{intent}`. Identifies one business payment, whatever event triggered it |
| **Idempotency key** | A value sent to the payment gateway so a repeated request returns the first result instead of charging again. Here it is the payment key |
| **Atomic claim** | "Check whether the key exists, and record it" done as one indivisible step, so two handlers cannot both win |
| **System of record** | The authoritative source for invoice state (the ERP). The handler reads it and never trusts the event payload |
| **Unknown outcome** | The gateway call timed out. The money may or may not have moved. Nobody knows yet |
| **Reconciliation** | Asking the gateway what actually happened for a key before deciding to charge again |
| **Dead-letter replay** | Re-sending events that were set aside after failing delivery. They can arrive long after the original |

---

## Files

| File | Purpose |
|---|---|
| `event_dedupe/dedupe.py` | Part 1. `DedupeStore`, `SystemOfRecord`, `FakePaymentGateway`, `InvoicePaymentHandler` |
| `event_dedupe/durable.py` | Part 2. `DurableStore`, `IdempotentGateway`, `DurablePaymentHandler` and the outcome constants |
| `event_dedupe/demo_durable.py` | One-command walkthrough of Part 2 against a real SQLite file |
| `event_dedupe/test_event_dedupe.py` | The 10 tests for Part 1 |
| `tests/test_event_dedupe_durable.py` | The 14 tests for Part 2 |
| `event_dedupe/README.md` | This file |

Keep exactly one copy of `test_event_dedupe_durable.py`, in `tests/`. A second copy would run twice and change every total in this README.

---

## Part 1: `dedupe.py` (in-memory)

### Components

| Class | Role |
|---|---|
| `DedupeStore(ttl, clock)` | Remembers claimed keys in a dict for a fixed time-to-live. `claim(key)` returns `True` if the key was free (or expired) and records it, `False` if it was claimed within the TTL. `release(key)` forgets it. Raises `ValueError` if `ttl` is not positive |
| `SystemOfRecord(invoices)` | Fake ERP. `get(invoice_id)` returns an `Invoice` or `None`. It is **not** updated when a payment is made, on purpose, to model reconciliation lag: the record can still say `unpaid` after the money has moved |
| `FakePaymentGateway` | Appends every call to `payments`. It does **not** deduplicate, on purpose, so the tests prove the *handler* prevents the double payment. Set `fail_next = True` to make the next call raise `RuntimeError` |
| `InvoicePaymentHandler(store, record, gateway, check_invoice_key=True)` | Runs the checks below. `handle(event)` returns an outcome string |

`EVENT_GRID_DEFAULT_RETRY_WINDOW` is a constant, `timedelta(hours=24)`, that names Event Grid's default retry window.

### Event shape

```python
{
    "id": "evt-1",                       # required
    "source": "/erp/invoices",           # or "topic"; may be empty
    "data": {"invoice_id": "INV-100",    # required
             "amount": 250.0},           # optional; if present it must match the record
}
```

### What the handler checks, in order

1. **Validate.** No `id` or no `data.invoice_id` → `invalid_event`.
2. **Event key** (`event:{source}:{event_id}`). Already claimed → `duplicate_event`. Catches redelivery of the same event. The dedupe memory must last at least as long as the retry window.
3. **Invoice key** (`invoice:{invoice_id}`). Already claimed → `duplicate_invoice`. Catches the same invoice under a new event ID. Skipped when `check_invoice_key=False`, which switches this protection off so you can demonstrate the event-ID-only failure mode.
4. **System of record.** The invoice must exist (`unknown_invoice`), be unpaid (`already_paid`), and match the event's amount when the event has one (`amount_mismatch`). The **record's** amount is what gets paid, never the payload's.
5. **Pay.** `gateway.pay(invoice_id, amount, idempotency_key=invoice_id)`. The invoice ID doubles as an idempotency key for gateways that support one.

If the payment call raises, **both keys are released** and the exception is re-raised, so a later redelivery can try again. The same release happens for `unknown_invoice` and `amount_mismatch`. It does **not** happen for `already_paid`.

### Outcomes

| Outcome | Meaning |
|---|---|
| `paid` | One payment was made |
| `duplicate_event` | Same event key seen within the TTL |
| `duplicate_invoice` | Same invoice under a different event ID |
| `unknown_invoice` | Invoice not in the system of record |
| `already_paid` | The record says the invoice is not `unpaid` |
| `amount_mismatch` | The event's amount differs from the record |
| `invalid_event` | Missing `id` or `invoice_id` |

### Test cases

| Test | Expected |
|---|---|
| Same event delivered twice | One payment |
| Same event redelivered 23 hours later | One payment |
| Dedupe memory of 5 minutes, redelivery after 1 hour | **Two payments** (failure mode) |
| Same invoice under a new event ID | One payment |
| Event ID–only dedupe, same invoice, new event ID | **Two payments** (failure mode) |
| Invoice already paid in the system of record | No payment |
| Amount in the event differs from the record | No payment |
| Unknown invoice / event missing invoice ID | No payment |
| Payment call fails, then the event is redelivered | One payment |

The two "failure mode" tests pass by *showing the double payment happens* when the protection is missing:
a memory shorter than the retry window, and a handler that only checks the event ID.

### The gap Part 2 closes

Part 1 releases the keys on **any** gateway exception. That is only safe when the failure is known not to
have charged. A **timeout after the money moved** is an unknown outcome, and releasing the keys lets the
redelivery pay again. Part 2 exists to model that case.

---

## Part 2: `durable.py` (durable and atomic)

### Architecture

```
 Event Grid ──► DurablePaymentHandler ──► DurableStore (SQLite file)
 (at least once)        │                    ├─ seen_events          event keys
                        │                    ├─ payments             one row per business payment, with a status
                        │                    └─ rejected_duplicates  audit log
                        │
                        ├──► SystemOfRecord        reads invoice state (fake ERP)
                        └──► IdempotentGateway     charges once per key (fake gateway), the last line
```

Why two places? The **store** stops two retries from *starting* the same payment. The **gateway** is the only
component that knows whether money actually moved, and anything that calls the payment API directly skips
the store. So the gateway, given the same key, is the last line of defence.

### Handler flow, step by step

`DurablePaymentHandler(store, record, gateway, intent="settle").handle(event)`:

```
 1. validate        id, data.invoice_id and data.supplier_id present?      no → invalid_event
 2. claim event     INSERT event key into seen_events (atomic)             taken → duplicate_event (logged)
 3. read record     invoice exists and supplier matches?                   no → unknown_invoice (event key released)
                    invoice status is "unpaid"?                            no → already_paid
                    event amount (if any) equals record amount?            no → amount_mismatch (event key released)
 4. claim payment   INSERT payment key with status "pending" (atomic)
        inserted ─────────────────────────────────────────────► go to 5
        already there → look at its status:
            paid     → duplicate_payment (logged)
            pending  → in_flight (logged, event key released)
            failed   → compare-and-set failed → pending, attempts + 1, go to 5
            unknown  → ask the gateway about the key:
                          it has a charge → set unknown → paid, reconciled_paid (logged)
                          no charge       → set unknown → pending, attempts + 1, go to 5
 5. pay             gateway.pay(payment key, invoice id, amount from the record)
                    success  → pending → paid                              paid
                    declined → pending → failed, event key released        payment_failed
                    timeout  → pending → unknown, event key released       outcome_unknown
```

The amount sent to the gateway always comes from the **system of record**, never from the event.

### Payment states

```mermaid
stateDiagram-v2
    [*] --> pending: atomic claim (insert)
    pending --> paid: gateway success
    pending --> failed: gateway declined, nothing charged
    pending --> unknown: gateway timeout, outcome not known
    failed --> pending: retry (attempts + 1)
    unknown --> paid: gateway has a charge for the key (reconcile)
    unknown --> pending: gateway has no record (retry, attempts + 1)
    paid --> [*]
```

| State | Meaning | What a retry does |
|---|---|---|
| `pending` | A handler claimed the payment and is calling the gateway | Rejected as `in_flight` |
| `paid` | Gateway confirmed the charge | Rejected as `duplicate_payment` |
| `failed` | Gateway declined. Nothing was charged | Moves back to `pending` and pays |
| `unknown` | The call timed out. Money may have moved | Asks the gateway first. Pays only if the gateway has no record |

### Outcomes

| Outcome | Meaning |
|---|---|
| `paid` | One payment was made |
| `reconciled_paid` | A retry found that the earlier, timed-out call had actually charged. No second charge |
| `duplicate_event` | Same event key seen before (no expiry, so this holds after 24 hours too) |
| `duplicate_payment` | Same supplier + invoice + intent already paid, under a different event ID |
| `in_flight` | Another handler holds the payment in `pending` right now |
| `payment_failed` | Gateway declined. Safe to retry on redelivery |
| `outcome_unknown` | Gateway timed out. The next delivery will reconcile |
| `unknown_invoice` | Invoice not found, or the supplier does not match |
| `already_paid` | The record says the invoice is not `unpaid` |
| `amount_mismatch` | The event's amount differs from the record |
| `invalid_event` | Missing `id`, `invoice_id` or `supplier_id` |

### The SQLite schema

```sql
CREATE TABLE seen_events (
    event_key  TEXT PRIMARY KEY,           -- "event:{source}:{event_id}"
    first_seen TEXT NOT NULL               -- ISO 8601 UTC, from the injected clock
);
CREATE TABLE payments (
    payment_key TEXT PRIMARY KEY,          -- "payment:{supplier}:{invoice}:{intent}"
    supplier_id TEXT NOT NULL,
    invoice_id  TEXT NOT NULL,
    intent      TEXT NOT NULL,             -- default "settle"
    amount      REAL NOT NULL,             -- taken from the system of record
    status      TEXT NOT NULL,             -- pending | paid | failed | unknown
    attempts    INTEGER NOT NULL,          -- starts at 1, +1 on every retry
    updated_at  TEXT NOT NULL
);
CREATE TABLE rejected_duplicates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL,
    reason      TEXT NOT NULL,             -- an outcome name
    event_id    TEXT,
    rejected_at TEXT NOT NULL
);
```

### How atomicity works

`DurableStore` opens SQLite with `isolation_level=None` (autocommit, so every statement is its own
transaction), a busy timeout of 10 seconds for ordinary statements, and `PRAGMA journal_mode=WAL`.
It uses two primitives, and each tells you whether *you* won through `cursor.rowcount`:

| Primitive | SQL | `rowcount` |
|---|---|---|
| Atomic claim (`claim_event`, `claim_payment`) | `INSERT ... ON CONFLICT(key) DO NOTHING` | `1` = you inserted it, `0` = it already existed |
| Atomic transition (`transition`) | `UPDATE payments SET status = ? ... WHERE payment_key = ? AND status = ?` | `1` = you moved it from the expected status, `0` = someone else got there first |

Because the check and the write are one statement, two handlers racing on the same payment key cannot both
win. The loser reads the status and returns `duplicate_payment` or `in_flight`.

`DurableStore` methods: `claim_event`, `release_event`, `claim_payment`, `transition`, `status`, `attempts`,
`log_rejection`, `rejections`, `close`. Use **one `DurableStore` per thread or process**, all pointing at the
same file, to model several handlers sharing one store.

**First-time setup is retried.** Switching a new file to WAL and creating the tables need locks that SQLite can
refuse at once with `database is locked` when another connection is opening the same file. `DurableStore`
therefore retries setup with a short backoff (every step is `CREATE ... IF NOT EXISTS`, so repeating it is
safe) and raises the `OperationalError` only after `init_timeout` seconds. Both timeouts are keyword arguments:

```python
DurableStore(path, clock, busy_timeout=10.0, init_timeout=10.0)
```

### The rejected-duplicate log

Every blocked repeat is written to `rejected_duplicates` with its reason, the event ID and a timestamp, so
finance and auditors can see what was stopped instead of it vanishing. It records `duplicate_event`,
`duplicate_payment`, `in_flight` and also `reconciled_paid` (a retry that found an earlier charge).
Read it with `store.rejections()`, which returns a list of dicts with keys `key`, `reason`, `event_id`
and `rejected_at`.

### The gateway stub

`IdempotentGateway` records each charge in `charges` and keeps a lock so threads can share it.
`pay(idempotency_key, invoice_id, amount)` returns the **original** charge if it has seen the key before.
`lookup(idempotency_key)` returns the charge for a key or `None`; the handler uses it to reconcile.

Queue failures with `gateway.next_failures = [...]`. Each call takes the first entry:

| Mode | What happens | Charged? |
|---|---|---|
| `"decline"` | Raises `GatewayDeclined` | No |
| `"timeout_before"` | Raises `GatewayTimeout` before charging | No |
| `"timeout_after"` | **Charges**, then raises `GatewayTimeout`. The hard case | **Yes** |

### Test cases (14)

Each test uses a fresh SQLite file under pytest's `tmp_path` and a fake clock.

| Test | What it proves |
|---|---|
| `test_single_event_pays_once` | One event gives `paid`, one charge, row status `paid` |
| `test_invalid_and_unknown_and_mismatch` | Missing fields, unknown invoice and amount mismatch each give their outcome and **no** charge |
| `test_already_paid_in_record` | An invoice the record marks paid is not paid again |
| `test_same_event_redelivered_after_25_hours` | After the clock moves 25 hours, redelivery is still `duplicate_event`. The store has no expiry, so the clock only stamps rows |
| `test_same_invoice_new_event_id_is_rejected` | A re-publish under a new event ID gives `duplicate_payment` and is logged |
| `test_claims_survive_restart` | Close the store, reopen the same file, and both the event and the payment are still blocked |
| `test_decline_then_retry_pays_once` | A decline leaves status `failed` with no charge. Redelivery pays once, `attempts` is 2 |
| `test_timeout_after_charge_reconciles_without_second_charge` | Timeout after charging gives `outcome_unknown` and status `unknown`. Redelivery asks the gateway, gets `reconciled_paid`, and the charge count stays 1 |
| `test_timeout_before_charge_retries_and_pays` | Timeout before charging gives `unknown` with no charge. Redelivery finds no record and pays once |
| `test_two_handlers_racing_pay_once` | Two threads, each with its own connection and a barrier, race on the same invoice. One charge. Results are `paid` plus `duplicate_payment` or `in_flight`. Every wait has a timeout and a failing thread aborts the barrier, so a problem shows up as a failed test, never a frozen run |
| `test_store_creation_waits_out_a_locked_database` | Another connection holds an exclusive lock on the file for 0.4 seconds. Creating the store retries and succeeds once the lock is released |
| `test_store_creation_gives_up_with_a_clear_error` | The lock outlasts `init_timeout`. Creating the store raises `sqlite3.OperationalError` mentioning `locked` instead of waiting forever |
| `test_gateway_is_last_line_when_store_is_bypassed` | Calling the gateway twice with the same key returns the same charge. One charge |
| `test_rejected_duplicates_are_logged_with_reason` | The log reads `duplicate_event`, then `duplicate_payment`, each with a timestamp |

---

## Instant demo

```
python -m event_dedupe.demo_durable
```

It uses a temporary SQLite file, replays the cases above and checks the result. Exit code is `0` on
success. Expected output:

```
1. INV-100, event e1, first delivery
   -> paid              (gateway charges so far: 1)
2. INV-100, event e1 redelivered 25 hours later
   -> duplicate_event   (gateway charges so far: 1)
3. INV-100 re-published under a new event ID e2
   -> duplicate_payment (gateway charges so far: 1)
4. INV-200, event e3: gateway charges, then the response times out
   -> outcome_unknown   (gateway charges so far: 2)
5. INV-200, event e3 redelivered: handler asks the gateway before paying
   -> reconciled_paid   (gateway charges so far: 2)
6. INV-300, event e4: gateway declines (nothing charged)
   -> payment_failed    (gateway charges so far: 2)
7. INV-300, event e4 redelivered: safe to retry
   -> paid              (gateway charges so far: 3)

Payments table
   payment:SUP-1:INV-100:settle       status=paid     attempts=1
   payment:SUP-1:INV-200:settle       status=paid     attempts=1
   payment:SUP-1:INV-300:settle       status=paid     attempts=2

Rejected-duplicate log (the audit trail)
   duplicate_event    event=e1  key=event:/erp/invoices:e1
   duplicate_payment  event=e2  key=payment:SUP-1:INV-100:settle
   reconciled_paid    event=e3  key=payment:SUP-1:INV-200:settle

Gateway charged: ['INV-100', 'INV-200', 'INV-300']
OK: three invoices, three charges, nothing paid twice.
```

Step 4 is the interesting one: the gateway **did** charge, then timed out, so the handler records
`unknown` and returns `outcome_unknown`. Step 5 is the redelivery. It asks the gateway about the key,
finds the charge, and records the payment as paid **without charging again**.

To keep the SQLite file so you can look inside it, pass a path that does not exist yet:

```
python -m event_dedupe.demo_durable --db demo.db
```

---

## Using it from your own code

```python
from event_dedupe.durable import (
    DurablePaymentHandler, DurableStore, IdempotentGateway, Invoice, SystemOfRecord,
)

store = DurableStore("payments.db")                       # created if missing
record = SystemOfRecord([Invoice("INV-1", "SUP-1", 250.0)])
gateway = IdempotentGateway()
handler = DurablePaymentHandler(store, record, gateway)  # intent defaults to "settle"

event = {"id": "e1", "source": "/erp/invoices",
         "data": {"invoice_id": "INV-1", "supplier_id": "SUP-1", "amount": 250.0}}

print(handler.handle(event))   # paid
print(handler.handle(event))   # duplicate_event
store.close()
```

Pass a second argument to `DurableStore(path, clock)` to inject a clock (any callable returning an aware
`datetime`). The tests and the demo use this to jump forward in time.

---

## Inspecting the database

Python's `sqlite3` module is enough; you do not need the `sqlite3` command-line tool.

```
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select payment_key, status, attempts from payments')]"
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select reason, event_id, rejected_at from rejected_duplicates')]"
```

WAL mode creates side files next to the database (`demo.db-wal` and `demo.db-shm`). Delete all three to
start clean. Avoid putting a database you keep inside a folder that a cloud-sync client is watching.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `ModuleNotFoundError: No module named 'event_dedupe'` | Run from the repository root and use `python -m pytest`. If it persists, create an empty `event_dedupe/__init__.py` |
| `ERROR: file or directory not found` from pytest | The path is relative to the repo root. `cd` there first |
| `no tests ran` for `python -m pytest event_dedupe -v` | The tests for Part 1 are not in that folder. Run `python -m pytest --collect-only -q` to see where they live |
| `sqlite3.OperationalError` mentioning a syntax error near `ON` | Your SQLite is probably older than 3.24, which lacks `ON CONFLICT ... DO NOTHING`. Check with the version command in [Quick start](#quick-start) |
| `sqlite3.OperationalError: database is locked` | Another process holds the file. Ordinary statements wait up to `busy_timeout` (10 s) and first-time setup retries for `init_timeout` (10 s). If it persists, close the other process or keep the database out of a cloud-synced folder |
| A test run stops printing and never finishes | Press `Ctrl+C`, then run it with `-o faulthandler_timeout=20` to print where each thread is stuck. Check you have a single, current copy of `tests/test_event_dedupe_durable.py` |
| Demo prints `error: demo.db already exists` | `--db` refuses to overwrite. Delete `demo.db`, `demo.db-wal` and `demo.db-shm`, or choose another path |
| Counts differ from this README | Run `git status` and `python -m pytest --collect-only -q`. An untracked or duplicated test file changes the totals |

---

## From lab to production

This is the design, not something the lab tests against real services.

| In the lab | In a real system |
|---|---|
| SQLite file | A shared durable database. The unique constraint or conditional write is the atomic claim |
| `IdempotentGateway` | The payment provider's idempotency-key support. Check how long the provider keeps a key, and send the same key on every retry |
| `SystemOfRecord` | A read from the ERP at the moment of payment |
| `seen_events` with no expiry | Keep records at least as long as the longest retry plus any dead-letter replay, then expire them deliberately |
| `rejected_duplicates` | An append-only audit log that finance and auditors can query |
| `amount REAL` | Integer minor units or a decimal type. Floats are for brevity here |
| Nothing for `pending` | A lease or timeout, so a crashed handler does not leave a payment stuck |
| Gateway `lookup` that always knows | A real status query, which may lag. Reconcile against settlement data as well |

---

## Limits

- **In-process model.** One SQLite file on one machine. Atomicity is demonstrated across threads that each have their own connection, not across machines.
- **Fakes.** The system of record and gateway are stand-ins. The gateway's `lookup` has perfect memory, which a real provider may not.
- **Stuck `pending`.** If a process dies after claiming but before recording an outcome, the row stays `pending` and later attempts return `in_flight`. There is no lease, timeout or sweeper. Only `GatewayDeclined` and `GatewayTimeout` are handled; any other exception leaves the row `pending`.
- **Locking is tested on Linux, not on Windows file locking.** The retry on first-time setup is tested by holding a real lock from another connection; whether it is enough under every Windows or network-drive locking behaviour is not shown here.
- **No expiry or cleanup.** `seen_events` and `payments` grow without bound.
- **Money as floats.** `amount` is a `REAL` for simplicity.
- **`already_paid` keeps the event key.** This matches Part 1: a later redelivery is `duplicate_event`.
- **Part 1 releases keys on any gateway exception.** That is the gap Part 2 addresses. It is left unchanged so the failure stays visible.
- **Event Grid settings vary.** The retry window is configurable per subscription; 24 hours is the default.
- **Not a security or compliance control by itself.** It shows where the checks sit. It is not evidence for any audit standard.

---

## Credits

- **Gautam Kumar** suggested the test case: the same event delivered twice should give one payment.
- **Pankaj Ikhar** recommended enforcing a unique payment intent at the database level with an atomic claim, and passing the same idempotency key to the payment provider.
- **Angelena Magoula** suggested logging rejected duplicates as audit exceptions instead of dropping them silently.
