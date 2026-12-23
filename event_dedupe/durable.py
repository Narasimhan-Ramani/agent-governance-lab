"""Durable, atomic payment claims with an explicit unknown-outcome state.

This extends the in-memory model in ``dedupe.py``. It answers one question:
where should the "one invoice -> one payment" lock live, and what happens
when the gateway call times out after the money may already have moved?

What this module models:

1. A durable store (SQLite) that survives a restart. Event keys and payment
   keys are kept, not expired, so they outlast Event Grid's 24-hour retry
   window and any dead-letter replay.
2. An atomic claim on the business key (supplier + invoice + payment intent),
   done with a conditional insert. Two handlers racing on the same invoice
   cannot both start a payment. The event that won the claim is recorded.
3. Payment states: pending -> paid, failed or unknown.
   - failed  = the gateway said no and nothing was charged. Safe to retry.
   - unknown = the call timed out. Money may have moved. A retry must ask
               the gateway about the key before charging again.
4. A gateway stub that honours the idempotency key. It is the last line:
   even a caller that skips the store cannot charge the same key twice.
5. A log of rejected duplicates with a reason and the winning event, so
   blocked repeats leave evidence instead of being silently dropped. The log
   and two related tables are guarded against UPDATE and DELETE by triggers.
6. A sweep for stale unknowns. ``DurablePaymentHandler.sweep`` re-checks every
   unknown older than a threshold against the gateway: if the gateway has the
   charge it is marked paid, and if the gateway has no record it is escalated
   once. The sweep never marks an unknown payment failed and never charges.
7. A notification outbox. Each escalation queues one notification that
   ``deliver_notifications`` sends through any callable, retrying failures.
8. Manual resolution. A named person can resolve an unknown payment as paid
   or failed, with evidence, and the decision is recorded.
9. ``SweepRunner``: runs the sweep and the delivery on a timer in a thread.
10. An optional governed escalation policy (``escalation_policy.py``). When a
    policy is attached, the sweep takes its window from the policy instead of
    a fixed 30 minutes: each payment is stamped with the policy in force when
    it became unknown, the applied window is the shorter of that and the
    current window, each escalation records the policy evidence, and manual
    resolution needs a grant from someone who had no hand in the policy. With
    no policy attached, everything above behaves exactly as before.

It is still a lab model. SQLite stands in for a real durable store; the
gateway and system of record are fakes so tests can count charges.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Union

from event_dedupe.escalation_policy import (
    EscalationDecision,
    EscalationPolicy,
    PolicyError,
    get_release_hash,
)

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# Payment states.
PENDING = "pending"
PAID_STATE = "paid"
FAILED = "failed"
UNKNOWN = "unknown"

# Outcomes returned by the handler.
PAID = "paid"
RECONCILED_PAID = "reconciled_paid"
DUPLICATE_EVENT = "duplicate_event"
DUPLICATE_PAYMENT = "duplicate_payment"
IN_FLIGHT = "in_flight"
PAYMENT_FAILED = "payment_failed"
OUTCOME_UNKNOWN = "outcome_unknown"
UNKNOWN_INVOICE = "unknown_invoice"
ALREADY_PAID = "already_paid"
AMOUNT_MISMATCH = "amount_mismatch"
INVALID_EVENT = "invalid_event"

# Reasons written by the sweep.
SWEPT_PAID = "reconciled_by_sweep"
ESCALATED_UNKNOWN = "unknown_past_threshold"

# The window the sweep uses when no escalation policy is attached.
DEFAULT_SWEEP_WINDOW = timedelta(minutes=30)

# Notification states.
NOTIFY_PENDING = "pending"
NOTIFY_SENT = "sent"
NOTIFY_FAILED = "failed"
NOTIFY_SKIPPED = "skipped"


class GatewayDeclined(Exception):
    """The gateway refused the payment. Nothing was charged."""


class GatewayTimeout(Exception):
    """No response. The charge may or may not have happened."""


# ---------------------------------------------------------------------------
# Durable store
# ---------------------------------------------------------------------------

# Tables that are only ever inserted into. A trigger on each one refuses
# UPDATE and DELETE. This is a guard against mistakes and casual edits, not
# a security control: whoever owns the database file can drop the triggers.
APPEND_ONLY_TABLES = ("rejected_duplicates", "escalations", "resolutions")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_events (
    event_key  TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    payment_key         TEXT PRIMARY KEY,
    supplier_id         TEXT NOT NULL,
    invoice_id          TEXT NOT NULL,
    intent              TEXT NOT NULL,
    amount              REAL NOT NULL,
    status              TEXT NOT NULL,
    attempts            INTEGER NOT NULL,
    updated_at          TEXT NOT NULL,
    claimed_by_event_id TEXT
);

CREATE TABLE IF NOT EXISTS rejected_duplicates (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    key              TEXT NOT NULL,
    reason           TEXT NOT NULL,
    event_id         TEXT,
    rejected_at      TEXT NOT NULL,
    winning_event_id TEXT
);

CREATE TABLE IF NOT EXISTS escalations (
    payment_key  TEXT PRIMARY KEY,
    reason       TEXT NOT NULL,
    escalated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resolutions (
    payment_key TEXT PRIMARY KEY,
    resolution  TEXT NOT NULL,
    resolved_by TEXT NOT NULL,
    evidence    TEXT NOT NULL,
    resolved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    payment_key TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    attempts    INTEGER NOT NULL,
    last_error  TEXT,
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);

CREATE TRIGGER IF NOT EXISTS rejected_duplicates_no_update BEFORE UPDATE ON rejected_duplicates
BEGIN SELECT RAISE(ABORT, 'rejected_duplicates is append-only: UPDATE refused'); END;
CREATE TRIGGER IF NOT EXISTS rejected_duplicates_no_delete BEFORE DELETE ON rejected_duplicates
BEGIN SELECT RAISE(ABORT, 'rejected_duplicates is append-only: DELETE refused'); END;
CREATE TRIGGER IF NOT EXISTS escalations_no_update BEFORE UPDATE ON escalations
BEGIN SELECT RAISE(ABORT, 'escalations is append-only: UPDATE refused'); END;
CREATE TRIGGER IF NOT EXISTS escalations_no_delete BEFORE DELETE ON escalations
BEGIN SELECT RAISE(ABORT, 'escalations is append-only: DELETE refused'); END;
CREATE TRIGGER IF NOT EXISTS resolutions_no_update BEFORE UPDATE ON resolutions
BEGIN SELECT RAISE(ABORT, 'resolutions is append-only: UPDATE refused'); END;
CREATE TRIGGER IF NOT EXISTS resolutions_no_delete BEFORE DELETE ON resolutions
BEGIN SELECT RAISE(ABORT, 'resolutions is append-only: DELETE refused'); END;
"""

# Columns added after the first version of the schema. A database created by
# an older version gets them added in place.
_ADDED_COLUMNS = (
    ("payments", "claimed_by_event_id"),
    ("rejected_duplicates", "winning_event_id"),
)


class DurableStore:
    """SQLite-backed store. Each instance owns one connection.

    Use one instance per thread or process, all pointing at the same file,
    to model several handlers sharing one durable store.
    """

    def __init__(
        self,
        path: Union[str, Path],
        clock: Clock = utc_now,
        *,
        busy_timeout: float = 10.0,
        init_timeout: float = 10.0,
    ) -> None:
        """Open (and if needed create or upgrade) the store.

        busy_timeout: seconds SQLite waits for a lock on ordinary statements.
        init_timeout: seconds to keep retrying first-time setup. Switching the
            file to WAL and creating the tables need locks that can be refused
            at once ("database is locked") when another connection is opening
            the same new file, so setup is retried instead of failing.
        """
        self._clock = clock
        # isolation_level=None: we control transactions explicitly.
        self._conn = sqlite3.connect(str(path), timeout=busy_timeout, isolation_level=None)
        try:
            self._initialise(init_timeout)
        except BaseException:
            self._conn.close()
            raise

    def _initialise(self, init_timeout: float) -> None:
        """Switch to WAL, create the tables and triggers, add missing columns.

        Every step is idempotent, so retrying while the file is locked is safe.
        """
        deadline = time.monotonic() + init_timeout
        delay = 0.01
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.executescript(_SCHEMA)
                self._add_missing_columns()
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.25)

    def _add_missing_columns(self) -> None:
        for table, column in _ADDED_COLUMNS:
            existing = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if column in existing:
                continue
            try:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            except sqlite3.OperationalError as exc:
                # Another connection added it between our check and our ALTER.
                if "duplicate column" not in str(exc).lower():
                    raise

    def close(self) -> None:
        self._conn.close()

    def _now(self) -> str:
        return self._clock().isoformat()

    def escalation_policy(
        self, release_hash: Callable[[], str] = get_release_hash
    ) -> EscalationPolicy:
        """An escalation policy that shares this store's connection and clock.

        Its tables are created in the same database file. Create one per
        store (and so per thread): a SQLite connection belongs to the thread
        that opened it. Attach it to a handler with ``policy=``.
        """
        return EscalationPolicy(self._conn, self._clock, release_hash)

    # -- events -------------------------------------------------------------

    def claim_event(self, event_key: str) -> bool:
        """Atomic: True only for the first caller to record this event key."""
        cur = self._conn.execute(
            "INSERT INTO seen_events (event_key, first_seen) VALUES (?, ?) "
            "ON CONFLICT(event_key) DO NOTHING",
            (event_key, self._now()),
        )
        return cur.rowcount == 1

    def release_event(self, event_key: str) -> None:
        """Forget an event so a redelivery is processed again."""
        self._conn.execute("DELETE FROM seen_events WHERE event_key = ?", (event_key,))

    # -- payments -----------------------------------------------------------

    def claim_payment(
        self,
        payment_key: str,
        supplier_id: str,
        invoice_id: str,
        intent: str,
        amount: float,
        claimed_by_event_id: Optional[str] = None,
    ) -> bool:
        """Atomic conditional insert. True if this caller now owns the payment.

        ``claimed_by_event_id`` records which event won the claim. It is written
        once, when the row is created, and never changed by later retries.
        """
        cur = self._conn.execute(
            "INSERT INTO payments "
            "(payment_key, supplier_id, invoice_id, intent, amount, status, attempts, "
            "updated_at, claimed_by_event_id) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?) "
            "ON CONFLICT(payment_key) DO NOTHING",
            (payment_key, supplier_id, invoice_id, intent, amount, PENDING, self._now(),
             claimed_by_event_id),
        )
        return cur.rowcount == 1

    def transition(self, payment_key: str, from_status: str, to_status: str) -> bool:
        """Atomic compare-and-set on the status. True if this caller won."""
        bump = 1 if to_status == PENDING else 0
        cur = self._conn.execute(
            "UPDATE payments SET status = ?, attempts = attempts + ?, updated_at = ? "
            "WHERE payment_key = ? AND status = ?",
            (to_status, bump, self._now(), payment_key, from_status),
        )
        return cur.rowcount == 1

    def status(self, payment_key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT status FROM payments WHERE payment_key = ?", (payment_key,)
        ).fetchone()
        return row[0] if row else None

    def attempts(self, payment_key: str) -> int:
        row = self._conn.execute(
            "SELECT attempts FROM payments WHERE payment_key = ?", (payment_key,)
        ).fetchone()
        return row[0] if row else 0

    def claimed_by(self, payment_key: str) -> Optional[str]:
        """The ID of the event that won the claim for this payment, if recorded."""
        row = self._conn.execute(
            "SELECT claimed_by_event_id FROM payments WHERE payment_key = ?", (payment_key,)
        ).fetchone()
        return row[0] if row else None

    def payment_details(self, payment_key: str) -> Optional[Dict[str, object]]:
        row = self._conn.execute(
            "SELECT supplier_id, invoice_id, amount, status, attempts, updated_at, "
            "claimed_by_event_id FROM payments WHERE payment_key = ?",
            (payment_key,),
        ).fetchone()
        if row is None:
            return None
        return {
            "supplier_id": row[0],
            "invoice_id": row[1],
            "amount": row[2],
            "status": row[3],
            "payment_attempts": row[4],
            "unknown_since": row[5],
            "claimed_by_event_id": row[6],
        }

    # -- unknown payments, escalation and resolution -------------------------

    def unknown_payments(self) -> List[Dict[str, object]]:
        """Every payment currently in the unknown state, oldest first."""
        rows = self._conn.execute(
            "SELECT payment_key, supplier_id, invoice_id, amount, attempts, updated_at "
            "FROM payments WHERE status = ? ORDER BY updated_at, payment_key",
            (UNKNOWN,),
        ).fetchall()
        return [
            {
                "payment_key": r[0],
                "supplier_id": r[1],
                "invoice_id": r[2],
                "amount": r[3],
                "attempts": r[4],
                "updated_at": r[5],
            }
            for r in rows
        ]

    def stale_unknowns(self, older_than: timedelta) -> List[Dict[str, object]]:
        """Unknown payments whose last status change is at least ``older_than`` ago."""
        cutoff = self._clock() - older_than
        return [
            row
            for row in self.unknown_payments()
            if datetime.fromisoformat(str(row["updated_at"])) <= cutoff
        ]

    def escalate(
        self,
        payment_key: str,
        reason: str,
        *,
        policy: Optional[EscalationPolicy] = None,
        decision: Optional[EscalationDecision] = None,
        release_hash: str = "unknown",
    ) -> bool:
        """Atomic: True only the first time this payment is escalated.

        The escalation and its queued notification are written in one
        transaction, so neither exists without the other. When a ``policy``
        and its ``decision`` are given, the policy evidence is written in the
        same transaction, so all three exist together or not at all.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self._conn.execute(
                "INSERT INTO escalations (payment_key, reason, escalated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(payment_key) DO NOTHING",
                (payment_key, reason, self._now()),
            )
            first = cur.rowcount == 1
            if first:
                self._conn.execute(
                    "INSERT INTO notifications "
                    "(payment_key, status, attempts, last_error, created_at, sent_at) "
                    "VALUES (?, ?, 0, NULL, ?, NULL) ON CONFLICT(payment_key) DO NOTHING",
                    (payment_key, NOTIFY_PENDING, self._now()),
                )
                if policy is not None and decision is not None:
                    policy.record_escalation_in_transaction(decision, reason, release_hash)
            self._conn.execute("COMMIT")
            return first
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def escalations(self) -> List[Dict[str, str]]:
        rows = self._conn.execute(
            "SELECT payment_key, reason, escalated_at FROM escalations ORDER BY escalated_at, payment_key"
        ).fetchall()
        return [{"payment_key": r[0], "reason": r[1], "escalated_at": r[2]} for r in rows]

    def resolve_unknown(
        self, payment_key: str, outcome: str, resolved_by: str, evidence: str
    ) -> bool:
        """Record a person's decision on an unknown payment.

        ``outcome`` is ``paid`` or ``failed``. The status change and the
        resolution row are written in one transaction. Returns False, and
        changes nothing, if the payment is not currently unknown (for example
        because a redelivery or the sweep already resolved it).

        The store trusts the person: it checks that a name and some evidence
        were given, not that the evidence is true.
        """
        if outcome not in (PAID_STATE, FAILED):
            raise ValueError("outcome must be 'paid' or 'failed'")
        if not resolved_by.strip():
            raise ValueError("resolved_by must name a person")
        if not evidence.strip():
            raise ValueError("evidence must say how the outcome was established")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self._conn.execute(
                "UPDATE payments SET status = ?, updated_at = ? "
                "WHERE payment_key = ? AND status = ?",
                (outcome, self._now(), payment_key, UNKNOWN),
            )
            if cur.rowcount != 1:
                self._conn.execute("ROLLBACK")
                return False
            self._conn.execute(
                "INSERT INTO resolutions (payment_key, resolution, resolved_by, evidence, resolved_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (payment_key, outcome, resolved_by.strip(), evidence.strip(), self._now()),
            )
            self._conn.execute("COMMIT")
            return True
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def resolutions(self) -> List[Dict[str, str]]:
        rows = self._conn.execute(
            "SELECT payment_key, resolution, resolved_by, evidence, resolved_at "
            "FROM resolutions ORDER BY resolved_at, payment_key"
        ).fetchall()
        return [
            {
                "payment_key": r[0],
                "resolution": r[1],
                "resolved_by": r[2],
                "evidence": r[3],
                "resolved_at": r[4],
            }
            for r in rows
        ]

    # -- notification outbox ---------------------------------------------------

    def pending_notifications(self) -> List[Dict[str, object]]:
        rows = self._conn.execute(
            "SELECT n.payment_key, n.attempts, e.reason, e.escalated_at "
            "FROM notifications n JOIN escalations e ON e.payment_key = n.payment_key "
            "WHERE n.status = ? ORDER BY e.escalated_at, n.payment_key",
            (NOTIFY_PENDING,),
        ).fetchall()
        return [
            {"payment_key": r[0], "attempts": r[1], "reason": r[2], "escalated_at": r[3]}
            for r in rows
        ]

    def notifications(self) -> List[Dict[str, object]]:
        rows = self._conn.execute(
            "SELECT payment_key, status, attempts, last_error, created_at, sent_at "
            "FROM notifications ORDER BY created_at, payment_key"
        ).fetchall()
        return [
            {
                "payment_key": r[0],
                "status": r[1],
                "attempts": r[2],
                "last_error": r[3],
                "created_at": r[4],
                "sent_at": r[5],
            }
            for r in rows
        ]

    def mark_notified(self, payment_key: str) -> bool:
        cur = self._conn.execute(
            "UPDATE notifications SET status = ?, attempts = attempts + 1, last_error = NULL, "
            "sent_at = ? WHERE payment_key = ? AND status = ?",
            (NOTIFY_SENT, self._now(), payment_key, NOTIFY_PENDING),
        )
        return cur.rowcount == 1

    def mark_notification_failed(self, payment_key: str, error: str, max_attempts: int) -> bool:
        """Count a failed attempt. After ``max_attempts`` the notification is given up on."""
        cur = self._conn.execute(
            "UPDATE notifications SET attempts = attempts + 1, last_error = ?, "
            "status = CASE WHEN attempts + 1 >= ? THEN ? ELSE ? END "
            "WHERE payment_key = ? AND status = ?",
            (error[:500], max_attempts, NOTIFY_FAILED, NOTIFY_PENDING, payment_key, NOTIFY_PENDING),
        )
        return cur.rowcount == 1

    def mark_notification_skipped(self, payment_key: str) -> bool:
        cur = self._conn.execute(
            "UPDATE notifications SET status = ? WHERE payment_key = ? AND status = ?",
            (NOTIFY_SKIPPED, payment_key, NOTIFY_PENDING),
        )
        return cur.rowcount == 1

    # -- audit log ----------------------------------------------------------

    def log_rejection(
        self,
        key: str,
        reason: str,
        event_id: Optional[str],
        winning_event_id: Optional[str] = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO rejected_duplicates (key, reason, event_id, rejected_at, winning_event_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, reason, event_id, self._now(), winning_event_id),
        )

    def rejections(self) -> List[Dict[str, Optional[str]]]:
        rows = self._conn.execute(
            "SELECT key, reason, event_id, rejected_at, winning_event_id "
            "FROM rejected_duplicates ORDER BY id"
        ).fetchall()
        return [
            {
                "key": r[0],
                "reason": r[1],
                "event_id": r[2],
                "rejected_at": r[3],
                "winning_event_id": r[4],
            }
            for r in rows
        ]


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

@dataclass
class Invoice:
    invoice_id: str
    supplier_id: str
    amount: float
    status: str = "unpaid"


class SystemOfRecord:
    """Fake ERP. Like dedupe.py, it is not updated when a payment is made,
    to model reconciliation lag: the record can still say 'unpaid' after the
    money has moved."""

    def __init__(self, invoices: Optional[List[Invoice]] = None) -> None:
        self._invoices = {i.invoice_id: i for i in (invoices or [])}

    def get(self, invoice_id: str) -> Optional[Invoice]:
        return self._invoices.get(invoice_id)


@dataclass
class Charge:
    idempotency_key: str
    invoice_id: str
    amount: float


@dataclass
class IdempotentGateway:
    """Payment gateway stub that honours idempotency keys.

    A repeat call with a key it has already charged returns the original
    charge instead of charging again. Failure modes can be queued with
    ``next_failures``:

    - "decline":         raise GatewayDeclined, nothing charged
    - "timeout_before":  raise GatewayTimeout, nothing charged
    - "timeout_after":   charge, then raise GatewayTimeout (the hard case)
    """

    charges: List[Charge] = field(default_factory=list)
    next_failures: List[str] = field(default_factory=list)
    _by_key: Dict[str, Charge] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def pay(self, idempotency_key: str, invoice_id: str, amount: float) -> Charge:
        with self._lock:
            existing = self._by_key.get(idempotency_key)
            if existing is not None:
                return existing
            mode = self.next_failures.pop(0) if self.next_failures else None
            if mode == "decline":
                raise GatewayDeclined("declined")
            if mode == "timeout_before":
                raise GatewayTimeout("no response")
            charge = Charge(idempotency_key, invoice_id, amount)
            self.charges.append(charge)
            self._by_key[idempotency_key] = charge
            if mode == "timeout_after":
                raise GatewayTimeout("no response")
            return charge

    def lookup(self, idempotency_key: str) -> Optional[Charge]:
        """Ask the gateway what happened for a key. Used to reconcile."""
        with self._lock:
            return self._by_key.get(idempotency_key)


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def payment_key_for(supplier_id: str, invoice_id: str, intent: str) -> str:
    return f"payment:{supplier_id}:{invoice_id}:{intent}"


@dataclass
class SweepResult:
    """What one sweep did. Every field is a list of payment keys."""

    reconciled: List[str] = field(default_factory=list)  # gateway had the charge, now paid
    escalated: List[str] = field(default_factory=list)  # newly escalated this sweep
    already_escalated: List[str] = field(default_factory=list)  # still unknown, escalated earlier
    not_stale: List[str] = field(default_factory=list)  # unknown, but not old enough yet


class DurablePaymentHandler:
    """Pays an invoice once, across redeliveries, re-publishes and restarts.

    Order of checks:

    1. Event key (source + event ID) in the durable store: redelivery.
    2. System of record: invoice exists, is unpaid, amount matches.
    3. Atomic claim on the payment key (supplier + invoice + intent).
       If the key already exists, the stored status decides:
         paid    -> reject as duplicate
         pending -> another handler is mid-payment, reject as in flight
         failed  -> known nothing was charged, retry
         unknown -> ask the gateway first; only charge if it has no record
    4. Call the gateway with the payment key as the idempotency key.

    ``sweep`` handles unknown payments that no redelivery has come back for,
    and ``resolve_unknown`` lets a named person close one by hand.

    Pass ``policy=store.escalation_policy()`` to govern both. The policy must
    come from the same store, so its writes join the store's transactions.
    """

    def __init__(
        self,
        store: DurableStore,
        record: SystemOfRecord,
        gateway: IdempotentGateway,
        intent: str = "settle",
        *,
        policy: Optional[EscalationPolicy] = None,
    ) -> None:
        if policy is not None and policy.connection is not store._conn:
            raise ValueError(
                "policy must come from store.escalation_policy() so that it "
                "shares the store's connection"
            )
        self._store = store
        self._record = record
        self._gateway = gateway
        self._intent = intent
        self._policy = policy

    def handle(self, event: dict) -> str:
        event_id = event.get("id")
        source = event.get("source") or event.get("topic") or ""
        data = event.get("data") or {}
        invoice_id = data.get("invoice_id")
        supplier_id = data.get("supplier_id")
        if not event_id or not invoice_id or not supplier_id:
            return INVALID_EVENT
        event_key = f"event:{source}:{event_id}"
        if not self._store.claim_event(event_key):
            self._store.log_rejection(event_key, DUPLICATE_EVENT, event_id)
            return DUPLICATE_EVENT
        invoice = self._record.get(invoice_id)
        if invoice is None or invoice.supplier_id != supplier_id:
            self._store.release_event(event_key)
            return UNKNOWN_INVOICE
        if invoice.status != "unpaid":
            return ALREADY_PAID
        if data.get("amount") is not None and data["amount"] != invoice.amount:
            self._store.release_event(event_key)
            return AMOUNT_MISMATCH
        key = payment_key_for(supplier_id, invoice_id, self._intent)
        if not self._store.claim_payment(
            key, supplier_id, invoice_id, self._intent, invoice.amount, event_id
        ):
            status = self._store.status(key)
            if status == PAID_STATE:
                self._store.log_rejection(key, DUPLICATE_PAYMENT, event_id, self._store.claimed_by(key))
                return DUPLICATE_PAYMENT
            if status == PENDING:
                self._store.log_rejection(key, IN_FLIGHT, event_id, self._store.claimed_by(key))
                self._store.release_event(event_key)
                return IN_FLIGHT
            if status == UNKNOWN:
                # Reconcile before doing anything else.
                if self._gateway.lookup(key) is not None:
                    if self._store.transition(key, UNKNOWN, PAID_STATE):
                        self._store.log_rejection(
                            key, RECONCILED_PAID, event_id, self._store.claimed_by(key)
                        )
                        return RECONCILED_PAID
                    return self._lost_race(key, event_key, event_id)
                if not self._store.transition(key, UNKNOWN, PENDING):
                    return self._lost_race(key, event_key, event_id)
            elif status == FAILED:
                if not self._store.transition(key, FAILED, PENDING):
                    return self._lost_race(key, event_key, event_id)
            else:  # pragma: no cover - defensive
                return self._lost_race(key, event_key, event_id)
        return self._pay(key, invoice, event_key)

    def sweep(
        self,
        older_than: Optional[timedelta] = None,
        on_escalate: Optional[Callable[[str], None]] = None,
    ) -> SweepResult:
        """Resolve or escalate unknown payments that nothing has come back for.

        For each unknown payment older than the window:

        - the gateway has a charge for its key: mark it paid (reason
          ``reconciled_by_sweep`` in the log). No charge is made.
        - the gateway has no record: leave it unknown and escalate it once.
          It is not marked failed, because "no record yet" is not proof that
          nothing was charged, and a later redelivery can still resolve it.

        The window is ``older_than``, which defaults to 30 minutes. If an
        escalation policy is attached, the window comes from the policy, one
        per payment, and passing ``older_than`` is an error so that nobody has
        to guess which of the two applied.

        Each escalation also queues one notification in the outbox; send them
        with ``deliver_notifications``. ``on_escalate(payment_key)`` is an
        optional immediate callback, called once per escalation, for callers
        who do not use the outbox. Unknown payments younger than the window
        are left alone.
        """
        if self._policy is not None:
            if older_than is not None:
                raise ValueError(
                    "an escalation policy is attached: the window comes from the "
                    "policy, so do not pass older_than"
                )
            return self._sweep_governed(self._policy, on_escalate)
        window = DEFAULT_SWEEP_WINDOW if older_than is None else older_than
        result = SweepResult()
        stale_keys = {str(r["payment_key"]) for r in self._store.stale_unknowns(window)}
        escalated_before = {e["payment_key"] for e in self._store.escalations()}

        for row in self._store.unknown_payments():
            key = str(row["payment_key"])
            if key not in stale_keys:
                result.not_stale.append(key)
                continue
            if self._gateway.lookup(key) is not None:
                if self._store.transition(key, UNKNOWN, PAID_STATE):
                    self._store.log_rejection(key, SWEPT_PAID, None, self._store.claimed_by(key))
                    result.reconciled.append(key)
                continue  # lost the race to a handler: nothing more to do
            if key in escalated_before:
                result.already_escalated.append(key)
                continue
            if self._store.escalate(key, ESCALATED_UNKNOWN):
                result.escalated.append(key)
                if on_escalate is not None:
                    on_escalate(key)
        return result

    def _sweep_governed(
        self,
        policy: EscalationPolicy,
        on_escalate: Optional[Callable[[str], None]],
    ) -> SweepResult:
        """The same sweep, with each payment's window taken from the policy.

        Raises PolicyError if no policy has been approved yet. That is
        deliberate: a sweep that quietly fell back to a fixed window would be
        exactly the unreviewed rule the policy exists to prevent.
        """
        result = SweepResult()
        escalated_before = {e["payment_key"] for e in self._store.escalations()}

        for row in self._store.unknown_payments():
            key = str(row["payment_key"])
            since = datetime.fromisoformat(str(row["updated_at"]))
            # Payments that went unknown before the policy existed, or whose
            # entry could not be stamped, are stamped now. First record wins.
            policy.record_entry(key, unknown_since=since)
            decision = policy.evaluate(key, since=since)
            if not decision.due:
                result.not_stale.append(key)
                continue
            if self._gateway.lookup(key) is not None:
                if self._store.transition(key, UNKNOWN, PAID_STATE):
                    self._store.log_rejection(key, SWEPT_PAID, None, self._store.claimed_by(key))
                    result.reconciled.append(key)
                continue  # lost the race to a handler: nothing more to do
            if key in escalated_before:
                result.already_escalated.append(key)
                continue
            # Compute the release hash before the transaction opens, so no
            # subprocess runs while the write lock is held.
            release_hash = policy.release_hash()
            if self._store.escalate(
                key,
                ESCALATED_UNKNOWN,
                policy=policy,
                decision=decision,
                release_hash=release_hash,
            ):
                result.escalated.append(key)
                if on_escalate is not None:
                    on_escalate(key)
        return result

    def resolve_unknown(self, payment_key: str, outcome: str, resolved_by: str, evidence: str) -> bool:
        """Let a named person close an unknown payment as ``paid`` or ``failed``.

        Mark it ``failed`` only after confirming outside this system that
        nothing was charged. A later redelivery will then retry it, and the
        gateway's idempotency key is the last line if that check was wrong.

        With an escalation policy attached, the payment must already have been
        escalated, the person must hold a resolver grant, and they must have
        had no hand in the policy versions that applied to it. A refusal
        raises, and nothing is changed.
        """
        if self._policy is not None:
            self._policy.authorize_resolver(payment_key, resolved_by)
        return self._store.resolve_unknown(payment_key, outcome, resolved_by, evidence)

    def _pay(self, key: str, invoice: Invoice, event_key: str) -> str:
        try:
            # Amount comes from the system of record, never the payload.
            self._gateway.pay(key, invoice.invoice_id, invoice.amount)
        except GatewayDeclined:
            self._store.transition(key, PENDING, FAILED)
            self._store.release_event(event_key)
            return PAYMENT_FAILED
        except GatewayTimeout:
            self._store.transition(key, PENDING, UNKNOWN)
            self._store.release_event(event_key)
            self._stamp_unknown_entry(key)
            return OUTCOME_UNKNOWN
        self._store.transition(key, PENDING, PAID_STATE)
        return PAID

    def _stamp_unknown_entry(self, key: str) -> None:
        """Record which policy was in force when this payment became unknown.

        This runs after the state change and the event release, so bookkeeping
        can never stop the payment from being recorded as unknown. If no policy
        has been approved yet there is nothing to stamp; the governed sweep
        stamps the payment later and raises, so the gap is not silent.
        """
        if self._policy is None:
            return
        details = self._store.payment_details(key)
        since = datetime.fromisoformat(str(details["unknown_since"])) if details else None
        try:
            self._policy.record_entry(key, unknown_since=since)
        except PolicyError:
            pass

    def _lost_race(self, key: str, event_key: str, event_id: str) -> str:
        self._store.log_rejection(key, IN_FLIGHT, event_id, self._store.claimed_by(key))
        self._store.release_event(event_key)
        return IN_FLIGHT


# ---------------------------------------------------------------------------
# Notifications and the timer
# ---------------------------------------------------------------------------

def deliver_notifications(
    store: DurableStore,
    sender: Callable[[Dict[str, object]], None],
    max_attempts: int = 5,
) -> Dict[str, List[str]]:
    """Send every queued notification through ``sender``, retrying failures.

    ``sender`` receives one dict per escalated payment (payment key, supplier,
    invoice, amount, since when it has been unknown, and why it was escalated)
    and must raise to signal failure. A failed notification stays queued and is
    tried again on the next call, until ``max_attempts`` is reached, after
    which it is marked ``failed`` and stays visible in ``store.notifications()``.

    Delivery is at least once: if two callers deliver at the same moment, the
    same notification can be sent twice. A notification for a payment that has
    been resolved in the meantime is skipped, not sent.
    """
    sent: List[str] = []
    failed: List[str] = []
    skipped: List[str] = []
    for row in store.pending_notifications():
        key = str(row["payment_key"])
        details = store.payment_details(key) or {}
        if details.get("status") not in (None, UNKNOWN):
            store.mark_notification_skipped(key)
            skipped.append(key)
            continue
        message = {
            "payment_key": key,
            "reason": row["reason"],
            "escalated_at": row["escalated_at"],
            **details,
        }
        try:
            sender(message)
        except Exception as exc:  # noqa: BLE001 - any sender failure is a failed attempt
            store.mark_notification_failed(key, repr(exc), max_attempts)
            failed.append(key)
        else:
            store.mark_notified(key)
            sent.append(key)
    return {"sent": sent, "failed": failed, "skipped": skipped}


class WebhookNotifier:
    """Sends a notification as a JSON POST to a URL.

    The body is the notification dict plus a ``text`` field with a one-line
    summary, which many chat webhooks accept. It raises on any HTTP error or
    timeout, so ``deliver_notifications`` counts it as a failed attempt.

    It has been tested against a local test server only, not against Teams,
    Slack or any real service, whose payload formats differ.
    """

    def __init__(self, url: str, timeout: float = 5.0) -> None:
        self._url = url
        self._timeout = timeout

    def __call__(self, message: Dict[str, object]) -> None:
        text = (
            f"Unknown payment needs review: {message.get('payment_key')} "
            f"(supplier {message.get('supplier_id')}, invoice {message.get('invoice_id')}, "
            f"amount {message.get('amount')}), unknown since {message.get('unknown_since')}"
        )
        body = json.dumps({"text": text, **message}).encode("utf-8")
        request = urllib.request.Request(
            self._url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(request, timeout=self._timeout) as response:
            if response.status >= 300:
                raise RuntimeError(f"webhook returned HTTP {response.status}")


class SweepRunner:
    """Runs the sweep, then the notification delivery, every ``interval`` seconds.

    It runs in one background thread with its own ``DurableStore`` connection,
    because a SQLite connection belongs to the thread that opened it. An error
    in one tick is recorded in ``last_error`` and the loop carries on.

    With ``use_policy=True`` the thread builds its own escalation policy on its
    own connection and the window comes from the policy; ``older_than`` must
    then be left out. The policy itself (its approved versions) lives in the
    database file, so it only has to be set up once, from any connection.

    This is an in-process timer for the lab. It is not a deployed scheduler:
    if the process stops, so does the sweeping.
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        record: SystemOfRecord,
        gateway: IdempotentGateway,
        *,
        interval: float = 60.0,
        older_than: Optional[timedelta] = None,
        sender: Optional[Callable[[Dict[str, object]], None]] = None,
        clock: Clock = utc_now,
        max_attempts: int = 5,
        intent: str = "settle",
        use_policy: bool = False,
        release_hash: Callable[[], str] = get_release_hash,
    ) -> None:
        if use_policy and older_than is not None:
            raise ValueError(
                "use_policy=True takes the window from the policy: do not pass older_than"
            )
        self._db_path = db_path
        self._record = record
        self._gateway = gateway
        self._interval = interval
        self._older_than = DEFAULT_SWEEP_WINDOW if older_than is None else older_than
        self._sender = sender
        self._clock = clock
        self._max_attempts = max_attempts
        self._intent = intent
        self._use_policy = use_policy
        self._release_hash = release_hash
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.ticks = 0
        self.last_error: Optional[str] = None
        self.last_result: Optional[SweepResult] = None

    def start(self) -> "SweepRunner":
        if self._thread is not None:
            raise RuntimeError("runner already started")
        self._thread = threading.Thread(target=self._loop, name="sweep-runner", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _loop(self) -> None:
        try:
            store = DurableStore(self._db_path, self._clock)
        except Exception as exc:  # noqa: BLE001
            self.last_error = repr(exc)
            return
        try:
            try:
                policy = store.escalation_policy(self._release_hash) if self._use_policy else None
                handler = DurablePaymentHandler(
                    store, self._record, self._gateway, self._intent, policy=policy
                )
            except Exception as exc:  # noqa: BLE001
                self.last_error = repr(exc)
                return
            while not self._stop.is_set():
                try:
                    if policy is not None:
                        self.last_result = handler.sweep()
                    else:
                        self.last_result = handler.sweep(self._older_than)
                    if self._sender is not None:
                        deliver_notifications(store, self._sender, self._max_attempts)
                    self.ticks += 1
                except Exception as exc:  # noqa: BLE001 - keep sweeping after one bad tick
                    self.last_error = repr(exc)
                self._stop.wait(self._interval)
        finally:
            store.close()
