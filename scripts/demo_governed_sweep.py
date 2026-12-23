"""Walk one payment through the governed sweep and print the evidence.

Run from the repo root:  python scripts/demo_governed_sweep.py

A real SQLite file in a temporary folder and a fake clock, so the times are
repeatable and nothing is left behind. Each step prints what happened and an
EXPECTED vs ACTUAL line, then a PASS/FAIL summary.
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from event_dedupe.durable import (  # noqa: E402
    DurablePaymentHandler, DurableStore, IdempotentGateway, Invoice,
    SystemOfRecord, deliver_notifications, payment_key_for,
)
from event_dedupe.escalation_policy import (  # noqa: E402
    NotAuthorizedError, SegregationOfDutiesError,
)

T0 = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
KEY = payment_key_for("SUP-1", "INV-500", "settle")
EVENT = {"id": "e6", "source": "/erp/invoices",
         "data": {"invoice_id": "INV-500", "supplier_id": "SUP-1", "amount": 60.0}}
results = []


class FakeClock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)


def at(clock):
    return f"T+{int((clock.now - T0).total_seconds() // 60)}m"


def check(name, expected, actual):
    ok = expected == actual
    results.append((name, ok))
    print(f"   EXPECTED: {expected}")
    print(f"   ACTUAL:   {actual}")
    print(f"   -> {'PASS' if ok else 'FAIL'}\n")


def step(n, title):
    print("=" * 72)
    print(f"Step {n}: {title}")
    print("=" * 72)


tmp = tempfile.TemporaryDirectory()
clock = FakeClock()
store = DurableStore(Path(tmp.name) / "demo.db", clock)
gateway = IdempotentGateway()
record = SystemOfRecord([Invoice("INV-500", "SUP-1", 60.0)])
policy = store.escalation_policy(release_hash=lambda: "demo-release")
handler = DurablePaymentHandler(store, record, gateway, policy=policy)

step(1, "Finance and engineering approve the first policy: 30 minutes")
v1 = policy.seed_initial(30, "eng.lead", "fin.controller", "first policy")
print(f"   version {v1.version}: {v1.window_minutes}m, proposed by {v1.proposed_by}, "
      f"approved by {v1.approved_by}")
check("first policy", (1, 30), (v1.version, v1.window_minutes))

step(2, "The gateway times out before charging: the payment is Unknown")
gateway.next_failures = ["timeout_before"]
outcome = handler.handle(EVENT)
entry = policy.evaluate(KEY)
print(f"   [{at(clock)}] outcome={outcome}, status={store.status(KEY)}")
print(f"   stamped with policy v{entry.entry_policy_version} "
      f"({entry.entry_window_minutes}m) when it became Unknown")
check("unknown and stamped", ("outcome_unknown", "unknown", 1, 30),
      (outcome, store.status(KEY), entry.entry_policy_version, entry.entry_window_minutes))

step(3, "15 minutes later the window is tightened to 10 minutes (v2)")
clock.advance(15)
pid = policy.propose_change(10, "treasury.lead", "tighten before month-end close")
v2 = policy.approve_change(pid, "fin.controller")
print(f"   [{at(clock)}] version {v2.version}: {v2.window_minutes}m, proposed by "
      f"{v2.proposed_by}, approved by {v2.approved_by}")
check("second policy", (2, 10), (v2.version, v2.window_minutes))

step(4, "The sweep runs: tightening reaches the payment already waiting")
result = handler.sweep()
rec = policy.escalation(KEY)
print(f"   [{at(clock)}] escalated={result.escalated}")
for name in ("entry_policy_version", "entry_window_minutes", "sweep_policy_version",
             "sweep_window_minutes", "applied_window_minutes", "release_hash", "escalated_at"):
    print(f"   {name:<24} {getattr(rec, name)}")
print()
check("escalated with evidence", ([KEY], 1, 30, 2, 10, 10, "demo-release"),
      (result.escalated, rec.entry_policy_version, rec.entry_window_minutes,
       rec.sweep_policy_version, rec.sweep_window_minutes, rec.applied_window_minutes,
       rec.release_hash))

step(5, "The legacy escalation row and one notification were written with it")
sent = []
delivered = deliver_notifications(store, sent.append)
print(f"   escalations table: {[e['reason'] for e in store.escalations()]}")
print(f"   notifications delivered: {len(delivered['sent'])}")
check("one escalation, one notification", (1, 1), (len(store.escalations()), len(sent)))

step(6, "A second sweep does not escalate again")
again = handler.sweep()
print(f"   escalated={again.escalated} already_escalated={again.already_escalated}")
check("no second escalation", ([], [KEY]), (again.escalated, again.already_escalated))

step(7, "Who may close it: only a granted resolver with no hand in the policy")
policy.grant_resolver("treasury.lead", "ops.manager")
policy.grant_resolver("ops.analyst", "ops.manager")
actual = []
for who in ("random.user", "treasury.lead", "ops.analyst"):
    try:
        handler.resolve_unknown(KEY, "failed", who, "Bank statement shows no debit for INV-500")
        r = "resolved"
    except (NotAuthorizedError, SegregationOfDutiesError) as e:
        r = type(e).__name__
        print(f"   {who:<14} {r}: {e}")
    else:
        print(f"   {who:<14} resolved as failed, with evidence")
    actual.append(r)
print()
check("resolver authority",
      ["NotAuthorizedError", "SegregationOfDutiesError", "resolved"], actual)

step(8, "The redelivery retries and pays exactly once")
paid = handler.handle({**EVENT, "id": "e7"})
print(f"   outcome={paid}, gateway charges={len(gateway.charges)}")
check("paid once", ("paid", 1), (paid, len(gateway.charges)))

print("=" * 72)
passed = sum(ok for _, ok in results)
for name, ok in results:
    print(f"   {'PASS' if ok else 'FAIL'}  {name}")
print(f"\n   {passed}/{len(results)} steps passed")
store.close()
tmp.cleanup()
sys.exit(0 if passed == len(results) else 1)
