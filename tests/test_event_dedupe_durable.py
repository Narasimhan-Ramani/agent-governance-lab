"""Tests for event_dedupe.durable.

Each test uses a fresh SQLite file under pytest's tmp_path.
"""

from __future__ import annotations

import http.server
import json
import sqlite3
import threading
import time
import urllib.error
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
    NOTIFY_FAILED,
    NOTIFY_PENDING,
    NOTIFY_SENT,
    NOTIFY_SKIPPED,
    OUTCOME_UNKNOWN,
    PAID,
    PAID_STATE,
    PAYMENT_FAILED,
    PENDING,
    RECONCILED_PAID,
    SWEPT_PAID,
    UNKNOWN,
    UNKNOWN_INVOICE,
    DurablePaymentHandler,
    DurableStore,
    IdempotentGateway,
    Invoice,
    SweepRunner,
    SystemOfRecord,
    WebhookNotifier,
    deliver_notifications,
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


def make_stale_unknown(handler, gateway, clock, mode="timeout_before"):
    """Leave one payment unknown and old enough for the default sweep."""
    gateway.next_failures = [mode]
    assert handler.handle(make_event("e1")) == OUTCOME_UNKNOWN
    clock.advance(timedelta(minutes=31))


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


# --- the log is append-only ------------------------------------------------------

# Columns we try to change, per guarded table.
_GUARDED = {
    "rejected_duplicates": "reason",
    "escalations": "reason",
    "resolutions": "resolution",
}


def _fill_log_tables(store):
    """Put one row in each append-only table, using the store's own methods."""
    store.log_rejection("k1", DUPLICATE_EVENT, "e1")
    store.escalate("p1", "unknown_past_threshold")
    store.claim_payment("p2", SUPPLIER, "INV-2", "settle", 1.0, "e9")
    store.transition("p2", PENDING, UNKNOWN)
    assert store.resolve_unknown("p2", PAID_STATE, "ops", "bank statement shows the debit")


def test_log_tables_refuse_update_and_delete(store, db, clock):
    _fill_log_tables(store)
    before = (len(store.rejections()), len(store.escalations()), len(store.resolutions()))
    raw = sqlite3.connect(str(db), isolation_level=None)
    try:
        for table, column in _GUARDED.items():
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                raw.execute(f"UPDATE {table} SET {column} = 'tampered'")
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                raw.execute(f"DELETE FROM {table}")
    finally:
        raw.close()
    after = (len(store.rejections()), len(store.escalations()), len(store.resolutions()))
    assert after == before
    assert store.rejections()[0]["reason"] == DUPLICATE_EVENT


def test_append_only_guard_is_not_security(store, db):
    # Whoever owns the file can drop the trigger. The guard stops mistakes and
    # casual edits; real append-only needs database permissions or write-once storage.
    store.log_rejection("k1", DUPLICATE_EVENT, "e1")
    raw = sqlite3.connect(str(db), isolation_level=None)
    try:
        raw.execute("DROP TRIGGER rejected_duplicates_no_delete")
        raw.execute("DELETE FROM rejected_duplicates")
    finally:
        raw.close()
    assert store.rejections() == []


# --- the winning event is recorded -------------------------------------------------


def test_payment_records_the_event_that_won_the_claim(handler, store):
    assert handler.handle(make_event("e1")) == PAID
    assert store.claimed_by(KEY) == "e1"
    assert store.payment_details(KEY)["claimed_by_event_id"] == "e1"


def test_rejections_name_the_winning_event(handler, store):
    assert handler.handle(make_event("e1")) == PAID
    assert handler.handle(make_event("e2")) == DUPLICATE_PAYMENT

    row = store.rejections()[-1]
    assert row["reason"] == DUPLICATE_PAYMENT
    assert row["event_id"] == "e2"  # the event that was turned away
    assert row["winning_event_id"] == "e1"  # the event that won the claim


def test_retry_by_another_event_keeps_the_original_winner(handler, gateway, store):
    gateway.next_failures = ["decline"]
    assert handler.handle(make_event("e1")) == PAYMENT_FAILED
    assert handler.handle(make_event("e2")) == PAID  # a different event retries and pays

    assert store.status(KEY) == PAID_STATE
    assert store.claimed_by(KEY) == "e1"  # the claim was won once, by e1


def test_old_database_is_migrated_in_place(db, clock):
    # A database created before the winner columns, escalations, resolutions
    # and notifications existed, with a row in it.
    old = sqlite3.connect(str(db), isolation_level=None)
    old.executescript(
        """
        CREATE TABLE seen_events (event_key TEXT PRIMARY KEY, first_seen TEXT NOT NULL);
        CREATE TABLE payments (
            payment_key TEXT PRIMARY KEY, supplier_id TEXT NOT NULL, invoice_id TEXT NOT NULL,
            intent TEXT NOT NULL, amount REAL NOT NULL, status TEXT NOT NULL,
            attempts INTEGER NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE rejected_duplicates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, reason TEXT NOT NULL,
            event_id TEXT, rejected_at TEXT NOT NULL
        );
        """
    )
    old.execute(
        "INSERT INTO payments VALUES ('p-old', 'S', 'I', 'settle', 5.0, 'paid', 1, '2026-12-01T00:00:00+00:00')"
    )
    old.execute(
        "INSERT INTO rejected_duplicates (key, reason, event_id, rejected_at) "
        "VALUES ('k-old', 'duplicate_event', 'e0', '2026-12-01T00:00:00+00:00')"
    )
    old.close()

    store = DurableStore(db, clock)
    try:
        assert store.status("p-old") == PAID_STATE  # the old row survived
        assert store.claimed_by("p-old") is None  # and has no recorded winner
        old_row = store.rejections()[0]
        assert old_row["key"] == "k-old" and old_row["winning_event_id"] is None
        assert store.notifications() == [] and store.resolutions() == []  # new tables exist
        raw = sqlite3.connect(str(db), isolation_level=None)
        try:
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                raw.execute("DELETE FROM rejected_duplicates")  # the guard was added too
        finally:
            raw.close()
        # Opening it a second time must not fail on the already-added columns.
        DurableStore(db, clock).close()
    finally:
        store.close()


# --- manual resolution ---------------------------------------------------------


def test_resolve_unknown_as_paid(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    assert handler.sweep().escalated == [KEY]

    assert handler.resolve_unknown(KEY, PAID_STATE, "a.finance", "bank statement shows the debit")

    assert store.status(KEY) == PAID_STATE
    assert gateway.charges == []  # a decision was recorded; nothing was charged
    (row,) = store.resolutions()
    assert row["resolution"] == PAID_STATE and row["resolved_by"] == "a.finance"
    assert "bank statement" in row["evidence"]
    assert handler.sweep().escalated == []  # no longer unknown, so the sweep leaves it


def test_resolve_unknown_as_failed_then_redelivery_pays_once(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    assert handler.resolve_unknown(KEY, FAILED, "a.finance", "bank shows no debit for this invoice")
    assert store.status(KEY) == FAILED

    assert handler.handle(make_event("e1")) == PAID  # redelivery retries
    assert len(gateway.charges) == 1
    assert store.status(KEY) == PAID_STATE


def test_resolution_needs_a_named_person_and_evidence(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    with pytest.raises(ValueError):
        handler.resolve_unknown(KEY, "maybe", "a.finance", "x")  # not paid or failed
    with pytest.raises(ValueError):
        handler.resolve_unknown(KEY, PAID_STATE, "   ", "x")  # nobody named
    with pytest.raises(ValueError):
        handler.resolve_unknown(KEY, PAID_STATE, "a.finance", "")  # no evidence
    assert store.status(KEY) == UNKNOWN and store.resolutions() == []


def test_only_an_unknown_payment_can_be_resolved_and_only_once(handler, gateway, store, clock):
    assert handler.handle(make_event("e1")) == PAID  # paid, never unknown
    assert handler.resolve_unknown(KEY, FAILED, "a.finance", "x") is False
    assert store.status(KEY) == PAID_STATE and store.resolutions() == []

    # A second payment: resolved once, and a second attempt changes nothing.
    gateway2 = IdempotentGateway()
    record2 = SystemOfRecord([Invoice("INV-9", SUPPLIER, 9.0)])
    h2 = DurablePaymentHandler(store, record2, gateway2)
    gateway2.next_failures = ["timeout_before"]
    assert h2.handle(make_event("e9", invoice_id="INV-9", amount=9.0)) == OUTCOME_UNKNOWN
    key9 = payment_key_for(SUPPLIER, "INV-9", "settle")
    assert h2.resolve_unknown(key9, PAID_STATE, "a.finance", "confirmed with the bank")
    assert h2.resolve_unknown(key9, FAILED, "b.finance", "changed my mind") is False
    assert store.status(key9) == PAID_STATE and len(store.resolutions()) == 1


# --- notification outbox ---------------------------------------------------------


def test_escalation_queues_one_notification(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    handler.sweep()
    handler.sweep()  # a second sweep must not queue another

    (row,) = store.notifications()
    assert row["payment_key"] == KEY and row["status"] == NOTIFY_PENDING and row["attempts"] == 0

    received: list = []
    result = deliver_notifications(store, received.append)
    assert result == {"sent": [KEY], "failed": [], "skipped": []}
    (message,) = received
    assert message["payment_key"] == KEY and message["supplier_id"] == SUPPLIER
    assert message["invoice_id"] == INVOICE and message["amount"] == 250.0
    assert message["reason"] == "unknown_past_threshold"
    assert store.notifications()[0]["status"] == NOTIFY_SENT

    assert deliver_notifications(store, received.append)["sent"] == []  # nothing left to send
    assert len(received) == 1


def test_failed_notification_is_retried_and_then_sent(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    handler.sweep()
    calls = {"n": 0}

    def flaky(message):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("chat service is down")

    first = deliver_notifications(store, flaky, max_attempts=3)
    assert first["failed"] == [KEY] and first["sent"] == []
    row = store.notifications()[0]
    assert row["status"] == NOTIFY_PENDING and row["attempts"] == 1
    assert "chat service is down" in row["last_error"]

    second = deliver_notifications(store, flaky, max_attempts=3)
    assert second["sent"] == [KEY]
    assert store.notifications()[0]["status"] == NOTIFY_SENT and calls["n"] == 2


def test_notification_is_given_up_after_max_attempts(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    handler.sweep()

    def always_down(message):
        raise ConnectionError("down")

    deliver_notifications(store, always_down, max_attempts=2)
    deliver_notifications(store, always_down, max_attempts=2)
    row = store.notifications()[0]
    assert row["status"] == NOTIFY_FAILED and row["attempts"] == 2  # visible, not silently dropped

    received: list = []
    assert deliver_notifications(store, received.append, max_attempts=2)["sent"] == []
    assert received == []


def test_notification_for_an_already_resolved_payment_is_skipped(handler, gateway, store, clock):
    make_stale_unknown(handler, gateway, clock)
    handler.sweep()
    assert handler.resolve_unknown(KEY, PAID_STATE, "a.finance", "bank statement shows the debit")

    received: list = []
    result = deliver_notifications(store, received.append)
    assert result == {"sent": [], "failed": [], "skipped": [KEY]}
    assert received == [] and store.notifications()[0]["status"] == NOTIFY_SKIPPED


class _Collector(http.server.BaseHTTPRequestHandler):
    bodies: list = []
    status = 200

    def do_POST(self):  # noqa: N802 - http.server naming
        length = int(self.headers["Content-Length"])
        _Collector.bodies.append(json.loads(self.rfile.read(length)))
        self.send_response(_Collector.status)
        self.end_headers()

    def log_message(self, *args):  # keep the test output quiet
        pass


def test_webhook_notifier_posts_json_and_raises_on_http_errors():
    _Collector.bodies = []
    _Collector.status = 200
    server = http.server.HTTPServer(("127.0.0.1", 0), _Collector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        notifier = WebhookNotifier(f"http://127.0.0.1:{server.server_address[1]}/hook", timeout=5)
        message = {"payment_key": KEY, "supplier_id": SUPPLIER, "invoice_id": INVOICE,
                   "amount": 250.0, "unknown_since": "2026-12-01T09:00:00+00:00"}
        notifier(message)
        (body,) = _Collector.bodies
        assert body["payment_key"] == KEY and body["amount"] == 250.0
        assert KEY in body["text"] and "needs review" in body["text"]

        _Collector.status = 500
        with pytest.raises(urllib.error.HTTPError):
            notifier(message)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --- the sweep on a timer ---------------------------------------------------------


def test_runner_sweeps_on_a_timer_and_notifies_once(db, store, handler, record, gateway, clock):
    make_stale_unknown(handler, gateway, clock)
    received: list = []
    runner = SweepRunner(
        db, record, gateway, interval=0.05, sender=received.append, clock=clock
    ).start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (received and runner.ticks >= 3):
            time.sleep(0.02)
    finally:
        runner.stop()

    assert not runner.running
    assert runner.last_error is None
    assert runner.ticks >= 3  # it swept several times...
    assert len(received) == 1  # ...and notified only once
    assert [e["payment_key"] for e in store.escalations()] == [KEY]
    assert store.status(KEY) == UNKNOWN and gateway.charges == []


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
