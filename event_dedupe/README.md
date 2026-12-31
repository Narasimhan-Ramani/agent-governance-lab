[Agent Governance Lab](../README.md) / Event Dedupe <!-- nav:top -->

# Event dedupe: same event delivered twice → one payment

An event-triggered agent pays invoices. Azure Event Grid delivers events **at least once**, so the same
invoice event can arrive more than once, sometimes hours apart. This experiment checks that the handler
makes **exactly one payment**, and shows what breaks when a protection is missing.

It has two parts, and each one is a small, dependency-free Python model:

| Part | File | What it models |
|---|---|---|
| 1. In-memory handler | `dedupe.py` | Event-key and invoice-key dedupe with a time-limited memory |
| 2. Durable handler | `durable.py` | A SQLite store, an atomic payment claim that records the winning event, an *unknown-outcome* state, a gateway that honours idempotency keys, an append-only-guarded audit log, a sweep that resolves or escalates unknown payments, a notification outbox with retry, manual resolution by a named person, and a timer that runs the sweep |

> **This is a lab model, not production code.** Part 2 uses SQLite and fakes on one machine. It has not been
> run against Azure, a real ERP, a real payment gateway, Teams or any other real service. See [Limits](#limits).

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
10. [Escalation policy: versioned windows, change trail, maker-checker](#escalation-policy-versioned-windows-change-trail-maker-checker)
11. [Troubleshooting](#troubleshooting)
12. [From lab to production](#from-lab-to-production)
13. [Limits](#limits)
14. [Credits](#credits)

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
| Run every test in the repo | `python -m pytest -v` | `167 passed` at the time of writing: 10 for Part 1, 36 for Part 2, 30 for the escalation policy, 24 for the policy wired into the sweep, 23 for the authority matrix, 5 for the catalogue diff and 39 in `lab_additions` |
| Run only Part 1 tests | `python -m pytest event_dedupe/test_event_dedupe.py -v` | 10 tests pass |
| Run only Part 2 tests | `python -m pytest tests/test_event_dedupe_durable.py -v` | `36 passed` |
| Run only the escalation policy tests | `python -m pytest tests/test_escalation_policy.py -v` | `30 passed` |
| Run only the policy-in-the-sweep tests | `python -m pytest tests/test_durable_with_policy.py -v` | `24 passed` |
| Watch Part 2 work, step by step | `python -m event_dedupe.demo_durable` | ends with `OK: five invoices charged once each; the unresolved timeout was escalated, notified once, closed by a named person, then paid once.` |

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

Fixing the third problem creates a fourth and a fifth:

- **An unknown outcome resolves only if the event comes back.** If nothing is redelivered, the payment sits
  unknown. Handlers react to what arrives; something else has to find work that has stopped progressing.
- **Someone has to be told, and someone has to be able to close it.** An unresolved payment needs a person, a
  record of who decided what and why, and a way to know which event originally won the claim.

Part 2 covers all five.

---

## Concepts in one minute

| Term | Meaning here |
|---|---|
| **At-least-once delivery** | The sender guarantees the event arrives, not that it arrives only once |
| **Event key** | `event:{source}:{event_id}`. Identifies one delivery attempt of one event |
| **Payment key** | `payment:{supplier_id}:{invoice_id}:{intent}`. Identifies one business payment, whatever event triggered it |
| **Idempotency key** | A value sent to the payment gateway so a repeated request returns the first result instead of charging again. Here it is the payment key |
| **Atomic claim** | "Check whether the key exists, and record it" done as one indivisible step, so two handlers cannot both win |
| **Winning event** | The event whose ID was recorded when the payment's row was first created. Later retries by other events do not change it |
| **System of record** | The authoritative source for invoice state (the ERP). The handler reads it and never trusts the event payload |
| **Unknown outcome** | The gateway call timed out. The money may or may not have moved. Nobody knows yet |
| **Reconciliation** | Asking the gateway what actually happened for a key before deciding to charge again |
| **Sweep** | A pass over unknown payments that re-checks the gateway and escalates anything still unresolved past a threshold |
| **Escalation** | A one-time record that an unresolved unknown payment needs a person |
| **Notification outbox** | A queue of notifications, one per escalation, that is sent through any callable and retried on failure |
| **Resolution** | A named person's recorded decision to close an unknown payment as paid or failed, with evidence |
| **Append-only guard** | Database triggers that refuse UPDATE and DELETE on the log tables. A guard against mistakes, not a security control |
| **Dead-letter replay** | Re-sending events that were set aside after failing delivery. They can arrive long after the original |

---

## Files

| File | Purpose |
|---|---|
| `event_dedupe/dedupe.py` | Part 1. `DedupeStore`, `SystemOfRecord`, `FakePaymentGateway`, `InvoicePaymentHandler` |
| `event_dedupe/durable.py` | Part 2. `DurableStore`, `IdempotentGateway`, `DurablePaymentHandler`, `SweepResult`, `deliver_notifications`, `WebhookNotifier`, `SweepRunner` and the outcome constants |
| `event_dedupe/demo_durable.py` | One-command walkthrough of Part 2 against a real SQLite file |
| `event_dedupe/test_event_dedupe.py` | The 10 tests for Part 1 |
| `tests/test_event_dedupe_durable.py` | The 36 tests for Part 2 |
| `tests/test_escalation_policy.py` | The 30 tests for the escalation policy |
| `tests/test_durable_with_policy.py` | The 24 tests for the policy wired into the sweep |
| `event_dedupe/escalation_policy.py` | Versioned windows, change trail, maker-checker. Optional: attach it to the handler with `policy=` |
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
redelivery pay again. Part 2 exists to model that case, and what has to happen when no redelivery comes.

---

## Part 2: `durable.py` (durable and atomic)

### Architecture

```
 Event Grid ──► DurablePaymentHandler ──► DurableStore (SQLite file)
 (at least once)        │                    ├─ seen_events          event keys
                        │                    ├─ payments             one row per business payment, with a status
                        │                    │                       and the event that won the claim
                        │                    ├─ rejected_duplicates  audit log            (append-only guard)
                        │                    ├─ escalations          unresolved unknowns  (append-only guard)
                        │                    ├─ resolutions          people's decisions   (append-only guard)
                        │                    └─ notifications        outbox, with retry state
                        │
                        ├──► SystemOfRecord        reads invoice state (fake ERP)
                        └──► IdempotentGateway     charges once per key (fake gateway), the last line

 SweepRunner (thread, own connection)
     every `interval`: handler.sweep()  ──►  deliver_notifications(sender)

 sender: any callable, for example WebhookNotifier(url)        a named person: handler.resolve_unknown(...)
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
 4. claim payment   INSERT payment key with status "pending" and this event's ID as the winner (atomic)
        inserted ─────────────────────────────────────────────► go to 5
        already there → look at its status:
            paid     → duplicate_payment (logged, with the winning event)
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
    unknown --> paid: gateway has a charge for the key (redelivery or sweep)
    unknown --> pending: gateway has no record (redelivery, attempts + 1)
    unknown --> paid: a person confirms it was paid
    unknown --> failed: a person confirms nothing was charged
    paid --> [*]
```

| State | Meaning | What a retry does |
|---|---|---|
| `pending` | A handler claimed the payment and is calling the gateway | Rejected as `in_flight` |
| `paid` | Gateway confirmed the charge, or a person confirmed it | Rejected as `duplicate_payment` |
| `failed` | Gateway declined, or a person confirmed nothing was charged | Moves back to `pending` and pays |
| `unknown` | The call timed out. Money may have moved | Asks the gateway first. Pays only if the gateway has no record |

Escalation is **not** a state. An escalated payment is still `unknown`; the `escalations` table records that
a person has been told.

### Which event won the claim

`payments.claimed_by_event_id` records the ID of the event that created the payment's row. It is written once,
when the claim is won, and never changed: a later retry by a different event (for example after a decline) pays
the invoice, but the claim was still won by the first event. `store.claimed_by(payment_key)` reads it.

Every log row written for a payment-level rejection (`duplicate_payment`, `in_flight`, `reconciled_paid`,
`reconciled_by_sweep`) carries it as `winning_event_id`, next to `event_id`, the event that was turned away. So an
auditor can answer "this event was rejected, which event won?" from the log alone. For `duplicate_event` rows it is
empty, because the key that matched is the event itself, not a payment.

The lab has one identifier for "the winning transaction": the event ID. It has no separate gateway transaction ID.

### Sweeping unknown payments

Before the sweep, an `unknown` payment resolved only when its event was redelivered. If the event never came
back, nothing happened. `DurablePaymentHandler.sweep(older_than, on_escalate)` closes that gap.

```python
from datetime import timedelta

result = handler.sweep(older_than=timedelta(minutes=30))
```

For each payment that has been `unknown` for at least the window (`older_than`, default 30 minutes; with an escalation policy attached the window comes from the policy instead, see "Escalation policy" below):

| Gateway says | Sweep does | Logged as |
|---|---|---|
| It has a charge for the payment key | Marks the payment `paid`. **No charge is made.** | `reconciled_by_sweep` in `rejected_duplicates` |
| It has no record | Leaves the payment `unknown` and **escalates it once** | A row in `escalations`, and one queued notification |

Design choices worth knowing:

- **It never marks a payment `failed`.** "The gateway has no record" is not proof that nothing was charged: a real
  gateway can lag. A later redelivery can still resolve an escalated payment, and does so correctly (a test covers it).
- **It never charges.** Retrying is the redelivery path's job, and it asks the gateway first.
- **Escalation happens once per payment.** The write to `escalations` is an atomic insert, so sweeping again, or two
  sweeps running together, cannot escalate the same payment twice.
- **The escalation and its notification are written together.** One transaction inserts both, so neither exists
  without the other.
- **It races safely with the handler.** Both use a compare-and-set on the status. If a redelivery wins, the sweep skips
  that payment.

`sweep()` returns a `SweepResult` whose fields are lists of payment keys: `reconciled`, `escalated`,
`already_escalated` and `not_stale`. The optional `on_escalate(payment_key)` callback is called once per new
escalation, for callers who do not want the outbox below.

### Notifications

Each new escalation queues one row in `notifications`. `deliver_notifications(store, sender, max_attempts=5)` sends
every queued notification through `sender`, which is any callable that takes one dict and raises to signal failure.

```python
from event_dedupe.durable import deliver_notifications

result = deliver_notifications(store, my_sender)   # {"sent": [...], "failed": [...], "skipped": [...]}
```

The dict has `payment_key`, `reason`, `escalated_at`, `supplier_id`, `invoice_id`, `amount`, `status`,
`payment_attempts`, `unknown_since` and `claimed_by_event_id`.

- **A failed send stays queued** with its attempt count and last error, and is tried again on the next call.
- **After `max_attempts` it is marked `failed`.** It is not deleted, so `store.notifications()` still shows the
  payment that nobody was told about.
- **A notification for a payment that has since been resolved is skipped, not sent.**
- **Delivery is at least once.** If two callers deliver at the same moment, the same notification can go out twice.
  Sending and marking it sent are two steps, not one.

`WebhookNotifier(url, timeout=5.0)` is a ready-made sender. It POSTs the dict as JSON, with a one-line `text` field
added, and raises on any HTTP error or timeout. **It has only been tested against a local test server.** It has not
been tried against Teams, Slack or any other real service, whose payload formats differ.

### Resolving an escalated payment by hand

An escalated payment stays `unknown` until something resolves it. A person can close it:

```python
handler.resolve_unknown(payment_key, "failed", "a.finance", "Bank statement shows no debit for INV-500")
```

| Argument | Rule |
|---|---|
| `outcome` | `"paid"` or `"failed"`. Anything else raises `ValueError` |
| `resolved_by` | Must name someone. An empty or blank name raises `ValueError` |
| `evidence` | Must say how the outcome was established. Empty raises `ValueError` |

The status change and the row in `resolutions` are written in one transaction. It returns `False`, and changes
nothing, if the payment is not currently `unknown`, so a payment can be resolved only once and a person cannot
overwrite a redelivery's result.

Two things to know. The store **trusts the person**: it checks that a name and some evidence were given, not that
the evidence is true. And resolving as `failed` means the next redelivery will retry the payment. That is only safe
if nothing was in fact charged, and the gateway's idempotency key is the last line if that check was wrong.

### Running the sweep on a timer

`SweepRunner` runs the sweep, then the notification delivery, every `interval` seconds in a background thread.

```python
from datetime import timedelta
from event_dedupe.durable import SweepRunner, WebhookNotifier

runner = SweepRunner(
    "payments.db", record, gateway,
    interval=60, older_than=timedelta(minutes=30),
    sender=WebhookNotifier("https://example.invalid/hook"),   # a placeholder URL
).start()
...
runner.stop()
```

It opens its own `DurableStore` inside the thread, because a SQLite connection belongs to the thread that opened it.
An error in one tick is stored in `runner.last_error` and the loop carries on. `runner.ticks` counts completed ticks.

This is an **in-process timer for the lab**. It is not a deployed scheduler: if the process stops, so does the
sweeping. In a real system the same two calls would run from a job, a timer-triggered function or a scheduler.

### The append-only guard

`rejected_duplicates`, `escalations` and `resolutions` are only ever inserted into. A trigger on each one refuses
`UPDATE` and `DELETE` with an `IntegrityError` that says the table is append-only.

This is a **guard, not a security control**. Whoever owns the database file can drop the triggers, and a test shows
exactly that. It stops mistakes, buggy code and casual edits. Real append-only needs database permissions that do not
allow the application to update or delete, or write-once storage underneath.

`payments`, `seen_events` and `notifications` are not guarded, because they legitimately change.

### Outcomes

| Outcome | Meaning |
|---|---|
| `paid` | One payment was made |
| `reconciled_paid` | A retry found that the earlier, timed-out call had actually charged. No second charge |
| `duplicate_event` | Same event key seen before (no expiry, so this holds after 24 hours too) |
| `duplicate_payment` | Same supplier + invoice + intent already paid, under a different event ID |
| `in_flight` | Another handler holds the payment in `pending` right now |
| `payment_failed` | Gateway declined. Safe to retry on redelivery |
| `outcome_unknown` | Gateway timed out. The next delivery, the sweep, or a person will resolve it |
| `unknown_invoice` | Invoice not found, or the supplier does not match |
| `already_paid` | The record says the invoice is not `unpaid` |
| `amount_mismatch` | The event's amount differs from the record |
| `invalid_event` | Missing `id`, `invoice_id` or `supplier_id` |

The sweep writes two reasons of its own: `reconciled_by_sweep` (in `rejected_duplicates`) and
`unknown_past_threshold` (in `escalations`).

### The SQLite schema

```sql
CREATE TABLE seen_events (
    event_key  TEXT PRIMARY KEY,           -- "event:{source}:{event_id}"
    first_seen TEXT NOT NULL               -- ISO 8601 UTC, from the injected clock
);
CREATE TABLE payments (
    payment_key         TEXT PRIMARY KEY,  -- "payment:{supplier}:{invoice}:{intent}"
    supplier_id         TEXT NOT NULL,
    invoice_id          TEXT NOT NULL,
    intent              TEXT NOT NULL,     -- default "settle"
    amount              REAL NOT NULL,     -- taken from the system of record
    status              TEXT NOT NULL,     -- pending | paid | failed | unknown
    attempts            INTEGER NOT NULL,  -- starts at 1, +1 on every retry
    updated_at          TEXT NOT NULL,     -- when the status last changed
    claimed_by_event_id TEXT               -- the event that won the claim; written once
);
CREATE TABLE rejected_duplicates (         -- append-only guard
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    key              TEXT NOT NULL,
    reason           TEXT NOT NULL,        -- an outcome name, or reconciled_by_sweep
    event_id         TEXT,                 -- the event turned away; NULL when the sweep wrote the row
    rejected_at      TEXT NOT NULL,
    winning_event_id TEXT                  -- the event that won the claim, for payment-level rejections
);
CREATE TABLE escalations (                 -- append-only guard
    payment_key  TEXT PRIMARY KEY,         -- one row per payment: escalated at most once
    reason       TEXT NOT NULL,            -- unknown_past_threshold
    escalated_at TEXT NOT NULL
);
CREATE TABLE resolutions (                 -- append-only guard
    payment_key TEXT PRIMARY KEY,          -- one row per payment: resolved at most once
    resolution  TEXT NOT NULL,             -- paid | failed
    resolved_by TEXT NOT NULL,
    evidence    TEXT NOT NULL,
    resolved_at TEXT NOT NULL
);
CREATE TABLE notifications (
    payment_key TEXT PRIMARY KEY,
    status      TEXT NOT NULL,             -- pending | sent | failed | skipped
    attempts    INTEGER NOT NULL,
    last_error  TEXT,
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);
```

A database created by an older version is upgraded in place when `DurableStore` opens it: the missing columns are
added, the missing tables and triggers are created, and existing rows are kept. Old rows simply have no recorded
winner.

### How atomicity works

`DurableStore` opens SQLite with `isolation_level=None` (autocommit, so every statement is its own
transaction unless a method opens one explicitly), a busy timeout of 10 seconds for ordinary statements, and
`PRAGMA journal_mode=WAL`. It uses three primitives:

| Primitive | SQL | What it tells you |
|---|---|---|
| Atomic claim (`claim_event`, `claim_payment`) | `INSERT ... ON CONFLICT(key) DO NOTHING` | `rowcount` 1 = you inserted it, 0 = it already existed |
| Atomic transition (`transition`) | `UPDATE payments SET status = ? ... WHERE payment_key = ? AND status = ?` | `rowcount` 1 = you moved it from the expected status, 0 = someone else got there first |
| Small transactions (`escalate`, `resolve_unknown`) | `BEGIN IMMEDIATE` ... `COMMIT`, with `ROLLBACK` on any error | Two writes succeed together or not at all |

Because the check and the write are one statement, two handlers racing on the same payment key cannot both
win. The loser reads the status and returns `duplicate_payment` or `in_flight`.

Use **one `DurableStore` per thread or process**, all pointing at the same file, to model several handlers
sharing one store.

**First-time setup is retried.** Switching a new file to WAL and creating the tables need locks that SQLite can
refuse at once with `database is locked` when another connection is opening the same file. `DurableStore`
therefore retries setup with a short backoff (every step is idempotent, so repeating it is safe) and raises the
`OperationalError` only after `init_timeout` seconds. Both timeouts are keyword arguments:

```python
DurableStore(path, clock, busy_timeout=10.0, init_timeout=10.0)
```

### The rejected-duplicate log

Every blocked repeat is written to `rejected_duplicates` with its reason, the event ID, the winning event ID where
there is one, and a timestamp, so finance and auditors can see what was stopped instead of it vanishing. It records
`duplicate_event`, `duplicate_payment`, `in_flight`, `reconciled_paid` (a retry that found an earlier charge) and
`reconciled_by_sweep` (a sweep that did the same). Read it with `store.rejections()`, which returns a list of dicts
with keys `key`, `reason`, `event_id`, `rejected_at` and `winning_event_id`.

It is written by code that only inserts into it, and guarded by triggers. See [the append-only guard](#the-append-only-guard)
for what that does and does not give you.

### The gateway stub

`IdempotentGateway` records each charge in `charges` and keeps a lock so threads can share it.
`pay(idempotency_key, invoice_id, amount)` returns the **original** charge if it has seen the key before.
`lookup(idempotency_key)` returns the charge for a key or `None`; the handler and the sweep use it to reconcile.

Queue failures with `gateway.next_failures = [...]`. Each call takes the first entry:

| Mode | What happens | Charged? |
|---|---|---|
| `"decline"` | Raises `GatewayDeclined` | No |
| `"timeout_before"` | Raises `GatewayTimeout` before charging | No |
| `"timeout_after"` | **Charges**, then raises `GatewayTimeout`. The hard case | **Yes** |

### Test cases (36)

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
| `test_stale_unknowns_only_after_threshold` | An unknown payment is not stale at 0 or 29 minutes, and is stale after 31 |
| `test_sweep_reconciles_when_gateway_has_the_charge` | Timeout after charging, then a sweep after 31 minutes: the payment becomes `paid`, it is logged as `reconciled_by_sweep`, and the charge count stays 1 |
| `test_sweep_escalates_once_when_gateway_has_no_record` | Timeout before charging, then two sweeps: escalated once, the callback fires once, the status stays `unknown`, nothing is charged |
| `test_sweep_leaves_fresh_unknowns_alone` | An unknown payment only 5 minutes old is reported as `not_stale` and is not touched |
| `test_redelivery_after_sweep_is_a_duplicate_not_a_second_charge` | After the sweep marks a payment paid, the redelivered event is `duplicate_payment` and the charge count stays 1 |
| `test_escalated_unknown_still_resolves_on_redelivery` | An escalated payment is later paid by a redelivery. One charge, status `paid` |
| `test_log_tables_refuse_update_and_delete` | Through a separate connection, `UPDATE` and `DELETE` on all three guarded tables are refused with "append-only", and the rows are unchanged |
| `test_append_only_guard_is_not_security` | A connection that drops the trigger can then delete the rows. The guard stops mistakes, not an owner |
| `test_payment_records_the_event_that_won_the_claim` | After `e1` pays, the payment row records `e1` as the winner |
| `test_rejections_name_the_winning_event` | A re-publish `e2` is rejected, and the log row names `e2` as the rejected event and `e1` as the winner |
| `test_retry_by_another_event_keeps_the_original_winner` | `e1` is declined and `e2` retries and pays. The winner stays `e1` |
| `test_old_database_is_migrated_in_place` | A database from before the new columns and tables is upgraded on open. Old rows survive with no winner, the guard is added, and opening it again does not fail |
| `test_resolve_unknown_as_paid` | A person resolves an escalated payment as paid. Status `paid`, a resolution row with name and evidence, no charge, and the sweep leaves it alone |
| `test_resolve_unknown_as_failed_then_redelivery_pays_once` | A person resolves it as failed. The redelivery retries and pays once |
| `test_resolution_needs_a_named_person_and_evidence` | An invalid outcome, a blank name and empty evidence each raise `ValueError` and change nothing |
| `test_only_an_unknown_payment_can_be_resolved_and_only_once` | A paid payment cannot be resolved, and a second resolution of the same payment returns `False` and changes nothing |
| `test_escalation_queues_one_notification` | Two sweeps queue one notification. Delivery sends the full message once and a second delivery sends nothing |
| `test_failed_notification_is_retried_and_then_sent` | A sender that fails once leaves the notification pending with the error recorded. The next delivery sends it |
| `test_notification_is_given_up_after_max_attempts` | A sender that always fails marks the notification `failed` after the limit, still visible, and it is not retried further |
| `test_notification_for_an_already_resolved_payment_is_skipped` | A payment resolved before delivery is skipped, not sent |
| `test_webhook_notifier_posts_json_and_raises_on_http_errors` | Against a local test server, the notifier POSTs the JSON, and an HTTP 500 raises |
| `test_runner_sweeps_on_a_timer_and_notifies_once` | A runner on a 50 ms timer sweeps at least three times, escalates once and notifies once, with no error and no charge |
| `test_two_handlers_racing_pay_once` | Two threads, each with its own connection and a barrier, race on the same invoice. One charge. Every wait has a timeout and a failing thread aborts the barrier, so a problem shows up as a failed test, never a frozen run |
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

Two timeouts that nobody redelivers
8. INV-400, event e5: gateway charges, then times out
   -> outcome_unknown   (gateway charges so far: 4)
9. INV-500, event e6: gateway times out before charging
   -> outcome_unknown   (gateway charges so far: 4)

Sweep, 31 minutes later (threshold 30 minutes)
   reconciled by asking the gateway: ['payment:SUP-1:INV-400:settle']
   escalated to a named person:      ['payment:SUP-1:INV-500:settle']
Sweep again, straight after
   escalated: none   already escalated: ['payment:SUP-1:INV-500:settle']

Notification outbox
   NOTIFY ops: invoice INV-500, amount 60.0, unknown since 2026-12-02T10:00:00+00:00
   delivered: 1, delivered on a second call: 0

A person closes the escalated payment
   a.finance resolved INV-500 as failed, with evidence
10. INV-500, event e6 redelivered: the retry pays, because the person confirmed nothing was charged
   -> paid              (gateway charges so far: 5)

Payments table
   payment:SUP-1:INV-100:settle       status=paid     attempts=1 won by e1
   payment:SUP-1:INV-200:settle       status=paid     attempts=1 won by e3
   payment:SUP-1:INV-300:settle       status=paid     attempts=2 won by e4
   payment:SUP-1:INV-400:settle       status=paid     attempts=1 won by e5
   payment:SUP-1:INV-500:settle       status=paid     attempts=2 won by e6

Rejected-duplicate log (the audit trail; append-only)
   duplicate_event      event=e1  winner=-   key=event:/erp/invoices:e1
   duplicate_payment    event=e2  winner=e1  key=payment:SUP-1:INV-100:settle
   reconciled_paid      event=e3  winner=e3  key=payment:SUP-1:INV-200:settle
   reconciled_by_sweep  event=-   winner=e5  key=payment:SUP-1:INV-400:settle

Escalations
   unknown_past_threshold key=payment:SUP-1:INV-500:settle

Resolutions
   failed  by a.finance  key=payment:SUP-1:INV-500:settle
           evidence: Bank statement shows no debit for INV-500

Notifications
   sent    attempts=1 key=payment:SUP-1:INV-500:settle

Gateway charged: ['INV-100', 'INV-200', 'INV-300', 'INV-400', 'INV-500']
OK: five invoices charged once each; the unresolved timeout was escalated, notified once, closed by a named person, then paid once.
```

Steps 4 and 5 show a timeout that a redelivery resolves. Steps 8 and 9 show two timeouts that nobody
redelivers. In step 8 the gateway **did** charge, so the sweep finds the charge and marks the payment paid
without charging again. In step 9 the gateway has no record, so the sweep cannot tell whether anything
happened. It leaves the payment `unknown`, escalates it once and queues one notification. After a person
confirms from outside the system that nothing was charged, the payment is closed as failed and the redelivery
pays it, once. The log shows which event won each claim.

To keep the SQLite file so you can look inside it, pass a path that does not exist yet:

```
python -m event_dedupe.demo_durable --db demo.db
```

---

## Using it from your own code

```python
from datetime import timedelta
from event_dedupe.durable import (
    DurablePaymentHandler, DurableStore, IdempotentGateway, Invoice, SystemOfRecord,
    deliver_notifications,
)

store = DurableStore("payments.db")                       # created or upgraded if needed
record = SystemOfRecord([Invoice("INV-1", "SUP-1", 250.0)])
gateway = IdempotentGateway()
handler = DurablePaymentHandler(store, record, gateway)  # intent defaults to "settle"

event = {"id": "e1", "source": "/erp/invoices",
         "data": {"invoice_id": "INV-1", "supplier_id": "SUP-1", "amount": 250.0}}

print(handler.handle(event))   # paid
print(handler.handle(event))   # duplicate_event

# Run these two on a timer (or use SweepRunner).
result = handler.sweep(older_than=timedelta(minutes=30))
print(result.reconciled, result.escalated)
print(deliver_notifications(store, print))   # any callable works as the sender
store.close()
```

Pass a second argument to `DurableStore(path, clock)` to inject a clock (any callable returning an aware
`datetime`). The tests and the demo use this to jump forward in time.

---

## Inspecting the database

Python's `sqlite3` module is enough; you do not need the `sqlite3` command-line tool.

```
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select payment_key, status, attempts, claimed_by_event_id from payments')]"
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select reason, event_id, winning_event_id, rejected_at from rejected_duplicates')]"
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select * from escalations')]"
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select * from resolutions')]"
python -c "import sqlite3; c=sqlite3.connect('demo.db'); [print(r) for r in c.execute('select payment_key, status, attempts, last_error from notifications')]"
```

WAL mode creates side files next to the database (`demo.db-wal` and `demo.db-shm`). Delete all three to
start clean. Avoid putting a database you keep inside a folder that a cloud-sync client is watching.

---

## Escalation policy: versioned windows, change trail, maker-checker

**Status:** optional and off by default. Create a policy with `store.escalation_policy()`, seed it, and pass it to the handler: `DurablePaymentHandler(store, record, gateway, policy=policy)`. With a policy attached, the sweep takes each payment's window from the policy, every escalation records the policy evidence, and `resolve_unknown` needs a resolver grant. Without a policy, the sweep keeps its fixed 30-minute default and its escalation records hold only the payment key, a reason and a timestamp. Tests: `tests/test_escalation_policy.py` (30, the module) and `tests/test_durable_with_policy.py` (24, the module wired into the sweep). Run `python scripts/demo_governed_sweep.py` for an end-to-end walkthrough.

What the module adds:

| Rule | Behaviour |
|---|---|
| Versioned policy | Each approved window change is a new, append-only version |
| Entry stamp | A payment records the policy version and window in force when it first became Unknown. The first record wins |
| Applied window | The strictest window in force at any time since the payment first became Unknown: the window it was stamped with and every policy version approved after that. Tightening reaches payments already waiting, and loosening never gives an existing payment more time, even if a tightening was reversed before the next sweep |
| Escalation evidence | Entry window, sweep window, applied window, both policy versions, the policy version that set the applied window, release hash and time of decision. One escalation per payment |
| Maker-checker | A policy change needs a proposer and a different approver. Even the first policy needs two people |
| Resolver authority | Resolvers need a grant from someone else. Anyone who proposed or approved a policy version applied to an escalation cannot resolve it |

Run the walkthrough, which prints expected and actual values for nine scenarios:

```bash
python scripts/demo_escalation_policy.py
```

Run only the policy tests:

```bash
python -m pytest tests/test_escalation_policy.py -v
```

Limits:

- SQLite and fake services. Not tested on Azure or against a real gateway.
- Identities are plain strings that nothing authenticates. Signed, short-lived assertions are modelled separately in [`lab_additions/identity_assertions/`](../lab_additions/identity_assertions/README.md), not wired in here.
- The append-only triggers are a guard against normal SQL. They are not tamper-proofing.
- The release hash records the code, not the deployed environment.
- Not yet built: amount or period tiers, cumulative counterparty exposure, separate alert timing, and a finance view.
- The applied window is min(entry, current), so 30 -> 10 -> 60 before a sweep applies 30 and the 10 is lost. [`lab_additions/window_history/`](../lab_additions/window_history/README.md) models a strictest-since-entry rule; this module does not use it yet.

Design points came from comments on the earlier posts: Angelena Magoula (asymmetric in-flight rule, maker-checker, audit fields), Mann Limbachiya (immediate flag versus sweep), Gautam Kumar (finance visibility) and Pankaj Ikhar (reconcile past a threshold).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `ModuleNotFoundError: No module named 'event_dedupe'` | Run from the repository root and use `python -m pytest`. If it persists, create an empty `event_dedupe/__init__.py` |
| `ERROR: file or directory not found` from pytest | The path is relative to the repo root. `cd` there first |
| `no tests ran` for `python -m pytest event_dedupe/test_event_dedupe.py -v` | The tests for Part 1 are not in that file on your copy. Run `python -m pytest --collect-only -q` to see where they live |
| `sqlite3.OperationalError` mentioning a syntax error near `ON` | Your SQLite is probably older than 3.24, which lacks `ON CONFLICT ... DO NOTHING`. Check with the version command in [Quick start](#quick-start) |
| `sqlite3.OperationalError: database is locked` | Another process holds the file. Ordinary statements wait up to `busy_timeout` (10 s) and first-time setup retries for `init_timeout` (10 s). If it persists, close the other process or keep the database out of a cloud-synced folder |
| `sqlite3.IntegrityError: ... is append-only: UPDATE refused` (or `DELETE`) | The guard is working. `rejected_duplicates`, `escalations` and `resolutions` can only be inserted into. Do not edit them |
| A notification stays `pending` | No one has called `deliver_notifications` since the escalation, or the sender keeps failing. Check `last_error` in `notifications`. After `max_attempts` it becomes `failed` |
| A notification is `skipped` | The payment was resolved before the notification was sent, so nothing needed sending |
| `resolve_unknown` returns `False` | The payment is not `unknown` (a redelivery, the sweep or another person already resolved it). Check `store.status(key)` |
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
| Triggers on the log tables | Database permissions that do not let the application update or delete those rows, or write-once storage. Triggers can be dropped by the file's owner |
| `event_id` as the winner | The payment provider's own transaction ID as well, once there is a real one |
| `SweepRunner` thread | A timer-triggered function, job or scheduler, with its own monitoring. Pick the threshold from the gateway's real settlement lag, not from a guess |
| `WebhookNotifier` | A sender for the real channel (ticket, queue, chat or page), tested against it, with the sender's own authentication and payload format |
| Outbox delivered at least once | Idempotent notifications, or a de-duplicating consumer, so a repeat is harmless |
| `resolve_unknown` trusting the person | Authenticated identities, an access check tied to them, and evidence that is checked or attached, not just typed. The optional policy adds a grant check on plain-string names, which models the control and is not the control |
| `amount REAL` | Integer minor units or a decimal type. Floats are for brevity here |
| Nothing for `pending` | A lease or timeout, so a crashed handler does not leave a payment stuck |
| Gateway `lookup` that always knows | A real status query, which may lag. Reconcile against settlement data as well |

---

## Limits

- **In-process model.** One SQLite file on one machine. Atomicity is demonstrated across threads that each have their own connection, not across machines.
- **Fakes.** The system of record and gateway are stand-ins. The gateway's `lookup` has perfect memory, which a real provider may not.
- **The append-only guard is not security.** The triggers can be dropped by whoever owns the file, and a test shows it. It stops mistakes and casual edits only. There is also no hash chain, so tampering is not detectable.
- **The sweep needs something to run it.** `SweepRunner` is an in-process thread. If the process stops, sweeping stops. The threshold is a parameter you must choose: too short and you escalate payments a slow gateway would have confirmed; too long and an unresolved payment waits.
- **Notifications are at least once.** Sending and marking sent are two steps, so two concurrent deliverers can send the same notification twice. `WebhookNotifier` has been tested only against a local test server, not against Teams, Slack or any real service.
- **Manual resolution trusts the person unless a policy is attached.** Without an escalation policy, the store checks that a name and some evidence were given, not that either is true, and it has no check on who is allowed to resolve. With a policy attached, a resolver grant and segregation-of-duties checks are enforced, but identities are still plain strings that nothing authenticates, and the evidence is still not verified.
- **The winner is recorded for new payments only.** Payments created before the column existed have none. The winning ID is an event ID; there is no separate gateway transaction ID. `duplicate_event` rows have no winner.
- **Stuck `pending`.** If a process dies after claiming but before recording an outcome, the row stays `pending` and later attempts return `in_flight`. There is no lease, timeout or sweeper for `pending`. The sweep covers only `unknown`. Only `GatewayDeclined` and `GatewayTimeout` are handled; any other exception leaves the row `pending`.
- **Locking is tested on Linux and one Windows machine, not across every file system.** The retry on first-time setup is tested by holding a real lock from another connection; whether it is enough under every Windows or network-drive locking behaviour is not shown here.
- **No expiry or cleanup.** `seen_events`, `payments`, the log tables and `notifications` grow without bound.
- **Money as floats.** `amount` is a `REAL` for simplicity.
- **`already_paid` keeps the event key.** This matches Part 1: a later redelivery is `duplicate_event`.
- **Part 1 releases keys on any gateway exception.** That is the gap Part 2 addresses. It is left unchanged so the failure stays visible.
- **Event Grid settings vary.** The retry window is configurable per subscription; 24 hours is the default.
- **Not a security or compliance control by itself.** It shows where the checks sit. It is not evidence for any audit standard.

---
- The escalation policy is optional and off by default. Identities are plain strings that nothing authenticates, and the release hash is read from `git` in the process's working directory.
- Windows are counted from the first time a payment went Unknown, even if it goes Unknown again. A tightening that is reversed before the next sweep still applies, so a mistaken tightening can make some waiting payments escalate earlier than before. That is the fail-safe direction, and it is a rule to know about, not a bug.

## Credits

- **Gautam Kumar** suggested the test case: the same event delivered twice should give one payment.
- **Pankaj Ikhar** recommended enforcing a unique payment intent at the database level with an atomic claim, passing the same idempotency key to the payment provider, and reconciling payments that stay unknown beyond a threshold.
- **Angelena Magoula** suggested logging rejected duplicates as audit exceptions, keeping that log append-only, recording the winning transaction ID, and routing unresolved unknown timeouts to an exception queue for finance.
- **Mann Limbachiya** asked whether an unknown payment should raise a human-intervention flag or wait for the next sweep, which led to the sweep, the escalation and the notification outbox.

---

<!-- nav:footer -->
Back to [Repository README](../README.md) | [Test catalogue](../TESTS.md)

Related: [Authority Matrix](../authz_matrix/README.md) | [Lab additions](../lab_additions/README.md)


