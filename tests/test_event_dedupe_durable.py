"""Tests for event_dedupe.durable.

Each test uses a fresh SQLite file under pytest's tmp_path.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from event_dedupe.durable import (
    ALREADY_PAID,
    AMOUNT_MISMATCH,
    DUPLICATE_EVENT,
    DUPLICATE_PAYMENT,
    FAILED,
    IN_FLIGHT,
    INVALID_EVENT,
    OUTCOME_UNKNOWN,
    PAID,
    PAID_STATE,
    PAYMENT_FAILED,
    RECONCILED_PAID,
    SWEPT_PAID,
    UNKNOWN,
    UNKNOWN_INVOICE,
    DurablePaymentHandler,
    DurableStore,
    IdempotentGateway,
    Invoice,
    SystemOfRecord,
    payment_key_for,
)

SUPPLIER = "SUP-1"
INVOICE = "INV-100"
KEY = payment_key_for(SUPPLIER, INVOICE, "settle")


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def make_event(event_id: str, invoice_id: str = INVOICE, amount: float = 250.0,
               supplier_id: str = SUPPLIER) -> dict:
    return {
        "id": event_id,
        "source": "/erp/invoices",
        "data": {"invoice_id": invoice_id, "supplier_id": supplier_id, "amount": amount},
    }


@pytest.fixture
def db(tmp_path):
    return tmp_path / "payments.db"


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def record():
    return SystemOfRecord([Invoice(INVOICE, SUPPLIER, 250.0)])


@pytest.fixture
def gateway():
    return IdempotentGateway()


@pytest.fixture
def store(db, clock):
    s = DurableStore(db, clock)
    yield s
    s.close()


@pytest.fixture
def handler(store, record, gateway):
    return DurablePaymentHandler(store, record, gateway)


# --- basics ----------------------------------------------------------------


def test_single_event_pays_once(handler, gateway, store):
    assert handler.handle(make_event("e1")) == PAID
    assert len(gateway.charges) == 1
    assert store.status(KEY) == PAID_STATE


def test_invalid_and_unknown_and_mismatch(handler, gateway):
    assert handler.handle({"id": "e0", "data": {}}) == INVALID_EVENT
    assert handler.handle(make_event("e1", invoice_id="NOPE")) == UNKNOWN_INVOICE
    assert handler.handle(make_event("e2", amount=999.0)) == AMOUNT_MISMATCH
    assert gateway.charges == []


def test_already_paid_in_record(store, gateway):
    rec = SystemOfRecord([Invoice(INVOICE, SUPPLIER, 250.0, status="paid")])
    h = DurablePaymentHandler(store, rec, gateway)
    assert h.handle(make_event("e1")) == ALREADY_PAID
    assert gateway.charges == []


# --- redelivery and re-publish -----------------------------------------------


def test_same_event_redelivered_after_25_hours(handler, gateway, clock):
    assert handler.handle(make_event("e1")) == PAID
    clock.advance(timedelta(hours=25))  # past Event Grid's 24h retry window
    assert handler.handle(make_event("e1")) == DUPLICATE_EVENT
    assert len(gateway.charges) == 1


def test_same_invoice_new_event_id_is_rejected(handler, gateway, store):
    assert handler.handle(make_event("e1")) == PAID
    assert handler.handle(make_event("e2")) == DUPLICATE_PAYMENT
    assert len(gateway.charges) == 1
    reasons = [r["reason"] for r in store.rejections()]
    assert DUPLICATE_PAYMENT in reasons


def test_claims_survive_restart(db, clock, record, gateway):
    first = DurableStore(db, clock)
    assert DurablePaymentHandler(first, record, gateway).handle(make_event("e1")) == PAID
    first.close()

    restarted = DurableStore(db, clock)  # new process, same durable file
    try:
        h = DurablePaymentHandler(restarted, record, gateway)
        assert h.handle(make_event("e1")) == DUPLICATE_EVENT
        assert h.handle(make_event("e2")) == DUPLICATE_PAYMENT
    finally:
        restarted.close()
    assert len(gateway.charges) == 1


# --- failures ----------------------------------------------------------------


def test_decline_then_retry_pays_once(handler, gateway, store):
    gateway.next_failures = ["decline"]
    assert handler.handle(make_event("e1")) == PAYMENT_FAILED
    assert store.status(KEY) == FAILED
    assert gateway.charges == []

    assert handler.handle(make_event("e1")) == PAID  # redelivery retries
    assert len(gateway.charges) == 1
    assert store.attempts(KEY) == 2


def test_timeout_after_charge_reconciles_without_second_charge(handler, gateway, store):
    gateway.next_failures = ["timeout_after"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    assert store.status(KEY) == UNKNOWN
    assert len(gateway.charges) == 1  # money moved, handler did not know

    assert handler.handle(make_event("e1")) == RECONCILED_PAID
    assert store.status(KEY) == PAID_STATE
    assert len(gateway.charges) == 1


def test_timeout_before_charge_retries_and_pays(handler, gateway, store):
    gateway.next_failures = ["timeout_before"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    assert gateway.charges == []

    assert handler.handle(make_event("e1")) == PAID
    assert len(gateway.charges) == 1
    assert store.status(KEY) == PAID_STATE


# --- stale unknowns: sweep and escalation --------------------------------------


def test_stale_unknowns_only_after_threshold(handler, gateway, store, clock):
    gateway.next_failures = ["timeout_before"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN

    assert store.stale_unknowns(timedelta(minutes=30)) == []  # just became unknown
    clock.advance(timedelta(minutes=29))
    assert store.stale_unknowns(timedelta(minutes=30)) == []  # not old enough yet
    clock.advance(timedelta(minutes=2))
    stale = store.stale_unknowns(timedelta(minutes=30))
    assert [r["payment_key"] for r in stale] == [KEY]


def test_sweep_reconciles_when_gateway_has_the_charge(handler, gateway, store, clock):
    gateway.next_failures = ["timeout_after"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    clock.advance(timedelta(minutes=31))

    result = handler.sweep()

    assert result.reconciled == [KEY]
    assert result.escalated == []
    assert store.status(KEY) == PAID_STATE
    assert len(gateway.charges) == 1  # the sweep never charges
    assert SWEPT_PAID in [r["reason"] for r in store.rejections()]


def test_sweep_escalates_once_when_gateway_has_no_record(handler, gateway, store, clock):
    gateway.next_failures = ["timeout_before"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    clock.advance(timedelta(minutes=31))
    notified: list = []

    first = handler.sweep(on_escalate=notified.append)
    assert first.escalated == [KEY]
    assert notified == [KEY]
    assert store.status(KEY) == UNKNOWN  # not marked failed: no record is not proof
    assert gateway.charges == []

    second = handler.sweep(on_escalate=notified.append)
    assert second.escalated == []
    assert second.already_escalated == [KEY]
    assert notified == [KEY]  # escalated exactly once
    assert [e["payment_key"] for e in store.escalations()] == [KEY]


def test_sweep_leaves_fresh_unknowns_alone(handler, gateway, store, clock):
    gateway.next_failures = ["timeout_after"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    clock.advance(timedelta(minutes=5))

    result = handler.sweep()

    assert result.not_stale == [KEY]
    assert result.reconciled == [] and result.escalated == []
    assert store.status(KEY) == UNKNOWN


def test_redelivery_after_sweep_is_a_duplicate_not_a_second_charge(handler, gateway, store, clock):
    gateway.next_failures = ["timeout_after"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    clock.advance(timedelta(minutes=31))
    assert handler.sweep().reconciled == [KEY]

    assert handler.handle(make_event("e1")) == DUPLICATE_PAYMENT
    assert len(gateway.charges) == 1


def test_escalated_unknown_still_resolves_on_redelivery(handler, gateway, store, clock):
    gateway.next_failures = ["timeout_before"]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    clock.advance(timedelta(minutes=31))
    assert handler.sweep().escalated == [KEY]

    assert handler.handle(make_event("e1")) == PAID  # redelivery retries and pays
    assert store.status(KEY) == PAID_STATE
    assert len(gateway.charges) == 1


# --- concurrency and last line -------------------------------------------------


def test_two_handlers_racing_pay_once(db, clock, record, gateway):
    # Create the schema and switch the file to WAL before any thread starts,
    # so the race below is about the payment claim, not about first-time setup.
    DurableStore(db, clock).close()

    # Every wait has a timeout, and a failing thread aborts the barrier, so a
    # problem in one thread shows up as a failed test instead of a frozen run.
    barrier = threading.Barrier(2, timeout=10)
    results: list = []
    errors: list = []

    def run(event_id: str) -> None:
        s = None
        try:
            s = DurableStore(db, clock)  # one connection per thread
            h = DurablePaymentHandler(s, record, gateway)
            barrier.wait()
            results.append(h.handle(make_event(event_id)))
        except BaseException as exc:  # noqa: BLE001 - report anything, never hang
            errors.append(f"{event_id}: {exc!r}")
            barrier.abort()
        finally:
            if s is not None:
                s.close()

    threads = [threading.Thread(target=run, args=(eid,), daemon=True) for eid in ("e1", "e2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not any(t.is_alive() for t in threads), "a handler thread is stuck"
    assert errors == [], f"a handler thread failed: {errors}"
    assert len(gateway.charges) == 1
    assert sorted(results) in (sorted([PAID, DUPLICATE_PAYMENT]), sorted([PAID, IN_FLIGHT]))


def _hold_exclusive_lock(db, seconds: float) -> threading.Thread:
    """Hold an exclusive lock on the database file for a while, in a helper thread."""
    locked = threading.Event()

    def hold() -> None:
        conn = sqlite3.connect(str(db), isolation_level=None)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS holder (x)")
            conn.execute("BEGIN EXCLUSIVE")
            locked.set()
            time.sleep(seconds)
            conn.execute("ROLLBACK")
        finally:
            conn.close()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert locked.wait(5), "helper thread never took the lock"
    return thread


def test_store_creation_waits_out_a_locked_database(db, clock):
    # While another connection holds the file, first-time setup is refused at once
    # ("database is locked"). The store must retry until the lock is released.
    holder = _hold_exclusive_lock(db, seconds=0.4)
    store = DurableStore(db, clock, busy_timeout=0.05, init_timeout=10)
    try:
        assert store.claim_event("event:/s:e1") is True
    finally:
        store.close()
        holder.join(timeout=5)


def test_store_creation_gives_up_with_a_clear_error(db, clock):
    holder = _hold_exclusive_lock(db, seconds=1.5)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            DurableStore(db, clock, busy_timeout=0.05, init_timeout=0.3)
    finally:
        holder.join(timeout=5)


def test_gateway_is_last_line_when_store_is_bypassed(gateway):
    first = gateway.pay(KEY, INVOICE, 250.0)
    second = gateway.pay(KEY, INVOICE, 250.0)  # caller skipped the store
    assert first is second
    assert len(gateway.charges) == 1


def test_rejected_duplicates_are_logged_with_reason(handler, store):
    handler.handle(make_event("e1"))
    handler.handle(make_event("e1"))
    handler.handle(make_event("e2"))
    reasons = [r["reason"] for r in store.rejections()]
    assert reasons == [DUPLICATE_EVENT, DUPLICATE_PAYMENT]
    assert all(r["rejected_at"] for r in store.rejections())
