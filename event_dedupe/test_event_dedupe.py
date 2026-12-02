"""Lab tests: same event delivered twice -> exactly one payment.

Test case suggested by Gautam Kumar in the comments on the
"event-triggered agent pays an invoice" post.

Run from the repository root:
    python -m pytest event_dedupe -v
"""

from datetime import datetime, timedelta, timezone

import pytest

from event_dedupe.dedupe import (
    ALREADY_PAID,
    AMOUNT_MISMATCH,
    DUPLICATE_EVENT,
    DUPLICATE_INVOICE,
    EVENT_GRID_DEFAULT_RETRY_WINDOW,
    INVALID_EVENT,
    PAID,
    UNKNOWN_INVOICE,
    DedupeStore,
    FakePaymentGateway,
    Invoice,
    InvoicePaymentHandler,
    SystemOfRecord,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def make_event(event_id: str, invoice_id: str = "INV-1001", amount: float = 500.0) -> dict:
    return {
        "id": event_id,
        "source": "/erp/invoices",
        "type": "Invoice.Approved",
        "data": {"invoice_id": invoice_id, "amount": amount},
    }


def build(ttl=EVENT_GRID_DEFAULT_RETRY_WINDOW, check_invoice_key=True, invoices=None):
    clock = FakeClock()
    store = DedupeStore(ttl=ttl, clock=clock)
    record = SystemOfRecord(invoices or [Invoice("INV-1001", 500.0)])
    gateway = FakePaymentGateway()
    handler = InvoicePaymentHandler(store, record, gateway, check_invoice_key)
    return handler, gateway, clock


# --- The core case -----------------------------------------------------------

def test_same_event_delivered_twice_pays_once():
    handler, gateway, _ = build()
    event = make_event("evt-1")

    assert handler.handle(event) == PAID
    assert handler.handle(event) == DUPLICATE_EVENT
    assert len(gateway.payments) == 1


def test_redelivery_23_hours_later_still_pays_once():
    handler, gateway, clock = build()
    event = make_event("evt-1")

    handler.handle(event)
    clock.advance(timedelta(hours=23))

    assert handler.handle(event) == DUPLICATE_EVENT
    assert len(gateway.payments) == 1


def test_short_dedupe_memory_pays_twice():
    """Failure mode: a dedupe window shorter than the retry window."""
    handler, gateway, clock = build(ttl=timedelta(minutes=5))
    event = make_event("evt-1")

    handler.handle(event)
    clock.advance(timedelta(hours=1))
    handler.handle(event)

    assert len(gateway.payments) == 2  # double payment


# --- Same invoice, new event ID ----------------------------------------------

def test_same_invoice_under_new_event_id_pays_once():
    handler, gateway, _ = build()

    assert handler.handle(make_event("evt-1")) == PAID
    assert handler.handle(make_event("evt-2")) == DUPLICATE_INVOICE
    assert len(gateway.payments) == 1


def test_event_id_only_dedupe_pays_twice():
    """Failure mode: deduplicating on the event ID alone."""
    handler, gateway, _ = build(check_invoice_key=False)

    handler.handle(make_event("evt-1"))
    handler.handle(make_event("evt-2"))

    assert len(gateway.payments) == 2  # double payment


# --- System of record, not the payload --------------------------------------

def test_invoice_already_paid_in_record_is_not_paid_again():
    handler, gateway, _ = build(invoices=[Invoice("INV-1001", 500.0, status="paid")])

    assert handler.handle(make_event("evt-1")) == ALREADY_PAID
    assert gateway.payments == []


def test_amount_in_event_must_match_record():
    handler, gateway, _ = build()

    assert handler.handle(make_event("evt-1", amount=5000.0)) == AMOUNT_MISMATCH
    assert gateway.payments == []


def test_unknown_invoice_is_not_paid():
    handler, gateway, _ = build()

    assert handler.handle(make_event("evt-1", invoice_id="INV-9999")) == UNKNOWN_INVOICE
    assert gateway.payments == []


def test_event_without_invoice_id_is_rejected():
    handler, gateway, _ = build()

    assert handler.handle({"id": "evt-1", "data": {}}) == INVALID_EVENT
    assert gateway.payments == []


# --- Failures must not block a later retry -----------------------------------

def test_failed_payment_lets_redelivery_pay():
    handler, gateway, _ = build()
    event = make_event("evt-1")

    gateway.fail_next = True
    with pytest.raises(RuntimeError):
        handler.handle(event)

    assert handler.handle(event) == PAID
    assert len(gateway.payments) == 1
