"""End-to-end tests: the escalation policy wired into the durable sweep.

Every test uses a real SQLite file under pytest's tmp_path and a fake clock.
"""
import time
from datetime import datetime, timedelta, timezone

import pytest

from event_dedupe.durable import (
    ESCALATED_UNKNOWN, OUTCOME_UNKNOWN, PAID, UNKNOWN,
    DurablePaymentHandler, DurableStore, IdempotentGateway, Invoice,
    SweepRunner, SystemOfRecord, payment_key_for,
)
from event_dedupe.escalation_policy import (
    NotAuthorizedError, PolicyError, SegregationOfDutiesError,
)

T0 = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
KEY = payment_key_for("SUP-1", "INV-1", "settle")
EVENT = {"id": "e1", "source": "/erp/invoices",
         "data": {"invoice_id": "INV-1", "supplier_id": "SUP-1", "amount": 60.0}}


class FakeClock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    store = DurableStore(tmp_path / "lab.db", clock)
    gateway = IdempotentGateway()
    record = SystemOfRecord([Invoice("INV-1", "SUP-1", 60.0)])
    policy = store.escalation_policy(release_hash=lambda: "rel-1")
    policy.seed_initial(30, "eng.lead", "fin.controller")
    handler = DurablePaymentHandler(store, record, gateway, policy=policy)
    yield type("Env", (), dict(clock=clock, store=store, gateway=gateway, record=record,
                               policy=policy, handler=handler, db=tmp_path / "lab.db"))
    store.close()


def change_window(env, minutes, by="eng.lead", approver="fin.controller"):
    pid = env.policy.propose_change(minutes, by, f"set window to {minutes}")
    return env.policy.approve_change(pid, approver)


def go_unknown(env, mode="timeout_before"):
    env.gateway.next_failures = [mode]
    assert env.handler.handle(EVENT) == OUTCOME_UNKNOWN
    assert env.store.status(KEY) == UNKNOWN


def governed_rows(env):
    return env.store._conn.execute("SELECT COUNT(*) FROM governed_escalations").fetchone()[0]


# ---- the window comes from the policy -------------------------------------

def test_timeout_stamps_the_policy_in_force(env):
    go_unknown(env)
    change_window(env, 10)
    env.policy.record_entry(KEY)  # a later call must not rewrite the stamp
    d = env.policy.evaluate(KEY)
    assert (d.entry_policy_version, d.entry_window_minutes) == (1, 30)


def test_tightening_reaches_a_payment_already_waiting(env):
    go_unknown(env)
    env.clock.advance(15)
    change_window(env, 10)
    result = env.handler.sweep()
    assert result.escalated == [KEY]
    rec = env.policy.escalation(KEY)
    assert (rec.entry_policy_version, rec.entry_window_minutes) == (1, 30)
    assert (rec.sweep_policy_version, rec.sweep_window_minutes) == (2, 10)
    assert rec.applied_window_minutes == 10
    assert rec.release_hash == "rel-1"


def test_loosening_does_not_reach_a_payment_already_waiting(env):
    go_unknown(env)
    change_window(env, 60)
    env.clock.advance(31)
    assert env.handler.sweep().escalated == [KEY]
    assert env.policy.escalation(KEY).applied_window_minutes == 30


def test_loosening_applies_to_a_payment_that_arrives_later(env):
    change_window(env, 60)
    go_unknown(env)
    env.clock.advance(31)
    result = env.handler.sweep()
    assert result.not_stale == [KEY] and result.escalated == []
    env.clock.advance(30)
    assert env.handler.sweep().escalated == [KEY]


def test_not_due_until_the_window_has_passed(env):
    go_unknown(env)
    env.clock.advance(29)
    assert env.handler.sweep().not_stale == [KEY]
    env.clock.advance(1)
    assert env.handler.sweep().escalated == [KEY]


def test_second_unknown_episode_is_measured_from_its_own_start(env):
    go_unknown(env)
    env.clock.advance(20)
    env.gateway.next_failures = ["timeout_before"]
    assert env.handler.handle({**EVENT, "id": "e2"}) == OUTCOME_UNKNOWN  # retry times out again
    env.clock.advance(15)  # 35 minutes since the first, 15 since the second
    assert env.handler.sweep().not_stale == [KEY]
    env.clock.advance(15)
    assert env.handler.sweep().escalated == [KEY]


# ---- evidence and atomicity -----------------------------------------------

def test_escalation_writes_the_legacy_row_notification_and_policy_evidence(env):
    go_unknown(env)
    env.clock.advance(30)
    env.handler.sweep()
    assert [e["reason"] for e in env.store.escalations()] == [ESCALATED_UNKNOWN]
    assert len(env.store.pending_notifications()) == 1
    assert env.policy.escalation(KEY).reason == ESCALATED_UNKNOWN


def test_a_second_sweep_does_not_escalate_again(env):
    go_unknown(env)
    env.clock.advance(30)
    env.handler.sweep()
    again = env.handler.sweep()
    assert again.escalated == [] and again.already_escalated == [KEY]
    assert governed_rows(env) == 1 and len(env.store.escalations()) == 1


def test_escalation_is_all_or_nothing(env, monkeypatch):
    go_unknown(env)
    env.clock.advance(30)

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(env.policy, "record_escalation_in_transaction", boom)
    with pytest.raises(RuntimeError):
        env.handler.sweep()
    assert env.store.escalations() == [] and env.store.notifications() == []
    assert governed_rows(env) == 0
    monkeypatch.undo()
    assert env.handler.sweep().escalated == [KEY]
    assert governed_rows(env) == 1


def test_sweep_reconciles_a_charge_the_gateway_has(env):
    go_unknown(env, "timeout_after")
    env.clock.advance(31)
    result = env.handler.sweep()
    assert result.reconciled == [KEY] and result.escalated == []
    assert env.store.status(KEY) == "paid" and governed_rows(env) == 0
    assert len(env.gateway.charges) == 1


# ---- guard rails on the wiring --------------------------------------------

def test_passing_a_window_with_a_policy_is_refused(env):
    with pytest.raises(ValueError):
        env.handler.sweep(timedelta(minutes=30))


def test_a_policy_from_another_connection_is_refused(env, tmp_path):
    other = DurableStore(tmp_path / "other.db", env.clock)
    try:
        with pytest.raises(ValueError):
            DurablePaymentHandler(env.store, env.record, env.gateway,
                                  policy=other.escalation_policy())
    finally:
        other.close()


def test_a_timeout_is_recorded_even_when_no_policy_exists_yet(tmp_path):
    clock = FakeClock()
    store = DurableStore(tmp_path / "np.db", clock)
    try:
        gateway = IdempotentGateway(next_failures=["timeout_before"])
        record = SystemOfRecord([Invoice("INV-1", "SUP-1", 60.0)])
        handler = DurablePaymentHandler(store, record, gateway,
                                        policy=store.escalation_policy())
        assert handler.handle(EVENT) == OUTCOME_UNKNOWN
        assert store.status(KEY) == UNKNOWN
        clock.advance(31)
        with pytest.raises(PolicyError):  # loud, not a silent fixed window
            handler.sweep()
    finally:
        store.close()


def test_payments_that_went_unknown_before_the_policy_are_stamped_at_first_sweep(tmp_path):
    clock = FakeClock()
    store = DurableStore(tmp_path / "legacy.db", clock)
    try:
        gateway = IdempotentGateway(next_failures=["timeout_before"])
        record = SystemOfRecord([Invoice("INV-1", "SUP-1", 60.0)])
        assert DurablePaymentHandler(store, record, gateway).handle(EVENT) == OUTCOME_UNKNOWN
        clock.advance(31)
        policy = store.escalation_policy(lambda: "rel-L")
        policy.seed_initial(30, "eng.lead", "fin.controller")
        handler = DurablePaymentHandler(store, record, gateway, policy=policy)
        assert handler.sweep().escalated == [KEY]
        rec = policy.escalation(KEY)
        assert (rec.entry_policy_version, rec.entry_window_minutes) == (1, 30)
    finally:
        store.close()


def test_without_a_policy_the_sweep_is_unchanged(tmp_path):
    clock = FakeClock()
    store = DurableStore(tmp_path / "fixed.db", clock)
    try:
        gateway = IdempotentGateway(next_failures=["timeout_before"])
        record = SystemOfRecord([Invoice("INV-1", "SUP-1", 60.0)])
        handler = DurablePaymentHandler(store, record, gateway)
        handler.handle(EVENT)
        clock.advance(29)
        assert handler.sweep().not_stale == [KEY]
        assert handler.sweep(timedelta(minutes=10)).escalated == [KEY]
        clock.advance(2)
        assert handler.sweep().already_escalated == [KEY]
    finally:
        store.close()


# ---- who may resolve --------------------------------------------------------

def escalate(env):
    go_unknown(env)
    env.clock.advance(30)
    assert env.handler.sweep().escalated == [KEY]


def test_an_unescalated_payment_cannot_be_resolved_by_hand(env):
    go_unknown(env)
    env.policy.grant_resolver("ops.analyst", "ops.manager")
    with pytest.raises(PolicyError):
        env.handler.resolve_unknown(KEY, "failed", "ops.analyst", "bank statement")
    assert env.store.status(KEY) == UNKNOWN and env.store.resolutions() == []


def test_a_resolver_without_a_grant_is_refused(env):
    escalate(env)
    with pytest.raises(NotAuthorizedError):
        env.handler.resolve_unknown(KEY, "failed", "random.user", "bank statement")
    assert env.store.status(KEY) == UNKNOWN


def test_the_policy_approver_cannot_resolve(env):
    escalate(env)
    env.policy.grant_resolver("fin.controller", "ops.manager")
    with pytest.raises(SegregationOfDutiesError):
        env.handler.resolve_unknown(KEY, "failed", "fin.controller", "bank statement")
    assert env.store.status(KEY) == UNKNOWN and env.store.resolutions() == []


def test_a_granted_independent_resolver_closes_it_and_the_retry_pays_once(env):
    escalate(env)
    env.policy.grant_resolver("ops.analyst", "ops.manager")
    assert env.handler.resolve_unknown(KEY, "failed", "ops.analyst", "no debit on statement")
    assert [r["resolved_by"] for r in env.store.resolutions()] == ["ops.analyst"]
    assert env.handler.handle({**EVENT, "id": "e9"}) == PAID
    assert len(env.gateway.charges) == 1


# ---- the timer --------------------------------------------------------------

def test_the_runner_uses_the_policy(env):
    go_unknown(env)
    env.clock.advance(31)
    sent = []
    runner = SweepRunner(env.db, env.record, env.gateway, interval=0.02, use_policy=True,
                         release_hash=lambda: "rel-R", sender=sent.append, clock=env.clock).start()
    try:
        deadline = time.monotonic() + 5
        while not sent and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        runner.stop()
    assert runner.last_error is None
    assert len(sent) == 1
    rec = env.policy.escalation(KEY)
    assert rec.release_hash == "rel-R" and rec.applied_window_minutes == 30


def test_the_runner_refuses_a_window_when_a_policy_is_used(env):
    with pytest.raises(ValueError):
        SweepRunner(env.db, env.record, env.gateway, use_policy=True,
                    older_than=timedelta(minutes=5))


# ---- 30 -> 10 -> 60 through the real sweep -----------------------------------

def test_a_tightening_reversed_before_the_sweep_still_escalates(env):
    go_unknown(env)                 # minute 0, window 30
    env.clock.advance(5)
    change_window(env, 10)          # minute 5, tightened
    env.clock.advance(7)
    change_window(env, 60)          # minute 12, loosened
    env.clock.advance(3)            # minute 15
    result = env.handler.sweep()
    assert result.escalated == [KEY]
    rec = env.policy.escalation(KEY)
    assert (rec.entry_window_minutes, rec.sweep_window_minutes) == (30, 60)
    assert (rec.applied_window_minutes, rec.applied_policy_version) == (10, 2)


def test_without_the_intermediate_tightening_the_same_sweep_waits(env):
    go_unknown(env)
    env.clock.advance(5)
    change_window(env, 60)          # only a loosening
    env.clock.advance(10)           # minute 15
    result = env.handler.sweep()
    assert result.not_stale == [KEY] and result.escalated == []


def test_windows_count_from_the_first_entry_and_age_from_the_latest_episode(env):
    go_unknown(env)                                   # episode 1, minute 0
    env.clock.advance(3)
    env.gateway.next_failures = ["timeout_before"]
    assert env.handler.handle({**EVENT, "id": "e2"}) == OUTCOME_UNKNOWN   # episode 2, minute 3
    env.clock.advance(2)
    change_window(env, 10)                            # minute 5
    env.clock.advance(2)
    change_window(env, 60)                            # minute 7
    env.clock.advance(7)                              # minute 14: 11 minutes into episode 2
    result = env.handler.sweep()
    assert result.escalated == [KEY]
    assert env.policy.escalation(KEY).applied_window_minutes == 10
