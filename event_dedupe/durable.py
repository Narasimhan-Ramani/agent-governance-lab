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
   cannot both start a payment.
3. Payment states: pending -> paid, failed or unknown.
   - failed  = the gateway said no and nothing was charged. Safe to retry.
   - unknown = the call timed out. Money may have moved. A retry must ask
               the gateway about the key before charging again.
4. A gateway stub that honours the idempotency key. It is the last line:
   even a caller that skips the store cannot charge the same key twice.
5. A log of rejected duplicates with a reason, so blocked repeats leave
   evidence instead of being silently dropped.

It is still a lab model. SQLite stands in for a real durable store; the
gateway and system of record are fakes so tests can count charges.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Union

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


class GatewayDeclined(Exception):
    """The gateway refused the payment. Nothing was charged."""


class GatewayTimeout(Exception):
    """No response. The charge may or may not have happened."""


# ---------------------------------------------------------------------------
# Durable store
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_events (
    event_key  TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    payment_key TEXT PRIMARY KEY,
    supplier_id TEXT NOT NULL,
    invoice_id  TEXT NOT NULL,
    intent      TEXT NOT NULL,
    amount      REAL NOT NULL,
    status      TEXT NOT NULL,
    attempts    INTEGER NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rejected_duplicates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL,
    reason      TEXT NOT NULL,
    event_id    TEXT,
    rejected_at TEXT NOT NULL
);
"""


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
        """Open (and if needed create) the store.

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
        """Switch to WAL and create the tables, retrying while the file is locked.

        Every step is idempotent (CREATE ... IF NOT EXISTS), so retrying is safe.
        """
        deadline = time.monotonic() + init_timeout
        delay = 0.01
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.executescript(_SCHEMA)
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.25)

    def close(self) -> None:
        self._conn.close()

    def _now(self) -> str:
        return self._clock().isoformat()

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
        self, payment_key: str, supplier_id: str, invoice_id: str, intent: str, amount: float
    ) -> bool:
        """Atomic conditional insert. True if this caller now owns the payment."""
        cur = self._conn.execute(
            "INSERT INTO payments "
            "(payment_key, supplier_id, invoice_id, intent, amount, status, attempts, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?) "
            "ON CONFLICT(payment_key) DO NOTHING",
            (payment_key, supplier_id, invoice_id, intent, amount, PENDING, self._now()),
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

    # -- audit log ----------------------------------------------------------

    def log_rejection(self, key: str, reason: str, event_id: Optional[str]) -> None:
        self._conn.execute(
            "INSERT INTO rejected_duplicates (key, reason, event_id, rejected_at) "
            "VALUES (?, ?, ?, ?)",
            (key, reason, event_id, self._now()),
        )

    def rejections(self) -> List[Dict[str, Optional[str]]]:
        rows = self._conn.execute(
            "SELECT key, reason, event_id, rejected_at FROM rejected_duplicates ORDER BY id"
        ).fetchall()
        return [
            {"key": r[0], "reason": r[1], "event_id": r[2], "rejected_at": r[3]} for r in rows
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
    """

    def __init__(
        self,
        store: DurableStore,
        record: SystemOfRecord,
        gateway: IdempotentGateway,
        intent: str = "settle",
    ) -> None:
        self._store = store
        self._record = record
        self._gateway = gateway
        self._intent = intent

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

        if not self._store.claim_payment(key, supplier_id, invoice_id, self._intent, invoice.amount):
            status = self._store.status(key)
            if status == PAID_STATE:
                self._store.log_rejection(key, DUPLICATE_PAYMENT, event_id)
                return DUPLICATE_PAYMENT
            if status == PENDING:
                self._store.log_rejection(key, IN_FLIGHT, event_id)
                self._store.release_event(event_key)
                return IN_FLIGHT
            if status == UNKNOWN:
                # Reconcile before doing anything else.
                if self._gateway.lookup(key) is not None:
                    if self._store.transition(key, UNKNOWN, PAID_STATE):
                        self._store.log_rejection(key, RECONCILED_PAID, event_id)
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
            return OUTCOME_UNKNOWN
        self._store.transition(key, PENDING, PAID_STATE)
        return PAID

    def _lost_race(self, key: str, event_key: str, event_id: str) -> str:
        self._store.log_rejection(key, IN_FLIGHT, event_id)
        self._store.release_event(event_key)
        return IN_FLIGHT
