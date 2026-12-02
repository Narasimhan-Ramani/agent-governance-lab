"""Same event delivered twice -> exactly one payment.

Azure Event Grid delivers events at least once and, by default, keeps retrying
for up to 24 hours. A handler that pays invoices must therefore expect:

1. The same event to arrive more than once, possibly hours apart.
2. The same invoice to arrive again under a brand-new event ID
   (for example, the source system re-publishes it).

This module is a small, dependency-free model of the checks a payment handler
needs. It is a lab model, not production code:

- The dedupe store is in memory. In production it must be durable, and
  claiming a key must be atomic (for example, a conditional insert).
- The system of record and the payment gateway are fakes so the tests can
  count exactly how many payments were made.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

# Event Grid's default retry window (event time-to-live).
EVENT_GRID_DEFAULT_RETRY_WINDOW = timedelta(hours=24)

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DedupeStore:
    """Remembers claimed keys for a fixed window (the TTL)."""

    def __init__(self, ttl: timedelta, clock: Clock = utc_now) -> None:
        if ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        self._ttl = ttl
        self._clock = clock
        self._claimed: Dict[str, datetime] = {}

    def claim(self, key: str) -> bool:
        """Return True if the key was free and is now claimed.

        Return False if the key was already claimed within the TTL.
        """
        now = self._clock()
        claimed_at = self._claimed.get(key)
        if claimed_at is not None and now - claimed_at < self._ttl:
            return False
        self._claimed[key] = now
        return True

    def release(self, key: str) -> None:
        """Free a key so a later delivery can try again."""
        self._claimed.pop(key, None)


@dataclass
class Invoice:
    invoice_id: str
    amount: float
    status: str = "unpaid"  # "unpaid" or "paid"


class SystemOfRecord:
    """Fake ERP. The handler reads from it but never trusts the event payload.

    Note: the handler does not mark invoices as paid here. In many real setups
    the ERP is updated later by reconciliation, so for a while the record still
    says "unpaid" after the money has moved. That gap is what the invoice-level
    dedupe check covers.
    """

    def __init__(self, invoices: Optional[List[Invoice]] = None) -> None:
        self._invoices: Dict[str, Invoice] = {}
        for invoice in invoices or []:
            self._invoices[invoice.invoice_id] = invoice

    def get(self, invoice_id: str) -> Optional[Invoice]:
        return self._invoices.get(invoice_id)


@dataclass
class Payment:
    invoice_id: str
    amount: float
    idempotency_key: str


@dataclass
class FakePaymentGateway:
    """Records every payment. It does NOT deduplicate on purpose, so the tests
    prove the handler itself prevents double payment."""

    payments: List[Payment] = field(default_factory=list)
    fail_next: bool = False

    def pay(self, invoice_id: str, amount: float, idempotency_key: str) -> None:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("payment gateway unavailable")
        self.payments.append(Payment(invoice_id, amount, idempotency_key))


# Outcomes returned by the handler.
PAID = "paid"
DUPLICATE_EVENT = "duplicate_event"
DUPLICATE_INVOICE = "duplicate_invoice"
UNKNOWN_INVOICE = "unknown_invoice"
ALREADY_PAID = "already_paid"
AMOUNT_MISMATCH = "amount_mismatch"
INVALID_EVENT = "invalid_event"


class InvoicePaymentHandler:
    """Pays an invoice when an 'invoice approved' event arrives.

    Checks, in order:
    1. Event key (source + event ID): catches redelivery of the same event.
    2. Invoice key: catches the same invoice arriving under a new event ID.
    3. System of record: the invoice must exist, be unpaid, and match the
       amount in the event. The record's amount is what gets paid.
    """

    def __init__(
        self,
        store: DedupeStore,
        record: SystemOfRecord,
        gateway: FakePaymentGateway,
        check_invoice_key: bool = True,
    ) -> None:
        self._store = store
        self._record = record
        self._gateway = gateway
        self._check_invoice_key = check_invoice_key

    def handle(self, event: dict) -> str:
        event_id = event.get("id")
        source = event.get("source") or event.get("topic") or ""
        data = event.get("data") or {}
        invoice_id = data.get("invoice_id")
        if not event_id or not invoice_id:
            return INVALID_EVENT

        event_key = f"event:{source}:{event_id}"
        invoice_key = f"invoice:{invoice_id}"

        if not self._store.claim(event_key):
            return DUPLICATE_EVENT

        if self._check_invoice_key and not self._store.claim(invoice_key):
            return DUPLICATE_INVOICE

        invoice = self._record.get(invoice_id)
        if invoice is None:
            self._release(event_key, invoice_key)
            return UNKNOWN_INVOICE
        if invoice.status != "unpaid":
            return ALREADY_PAID
        if data.get("amount") is not None and data["amount"] != invoice.amount:
            self._release(event_key, invoice_key)
            return AMOUNT_MISMATCH

        try:
            # Pay the amount from the system of record, not the payload.
            # The invoice ID doubles as an idempotency key for gateways
            # that support one.
            self._gateway.pay(invoice_id, invoice.amount, idempotency_key=invoice_id)
        except Exception:
            # Let a later redelivery try again.
            self._release(event_key, invoice_key)
            raise
        return PAID

    def _release(self, event_key: str, invoice_key: str) -> None:
        self._store.release(event_key)
        if self._check_invoice_key:
            self._store.release(invoice_key)
