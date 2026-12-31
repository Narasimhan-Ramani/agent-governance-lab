"""Walk through the escalation policy scenarios and print the evidence.

Run from the repo root:  python scripts/demo_escalation_policy.py
In-memory SQLite and a fake clock: nothing is written to disk.
"""

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from event_dedupe.escalation_policy import (  # noqa: E402
    EscalationPolicy, NotAuthorizedError, SegregationOfDutiesError,
)

T0 = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
results = []


class FakeClock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)


def fresh():
    conn = sqlite3.connect(":memory:")
    clock = FakeClock()
    p = EscalationPolicy(conn, clock=clock, release_hash=lambda: "demo-release")
    p.seed_initial(30, "eng.lead", "fin.controller")
    return conn, clock, p


def change(p, minutes, by="eng.lead", approver="fin.controller"):
    pid = p.propose_change(minutes, by, f"set window to {minutes}")
    return p.approve_change(pid, approver)


def t(clock):
    return f"T+{int((clock.now - T0).total_seconds() // 60)}m"


def check(name, expected, actual):
    ok = expected == actual
    results.append((name, ok))
    print(f"   EXPECTED: {expected}")
    print(f"   ACTUAL:   {actual}")
    print(f"   -> {'PASS' if ok else 'FAIL'}\n")


def header(n, title):
    print("=" * 72)
    print(f"Scenario {n}: {title}")
    print("=" * 72)


def show_decision(d, clock):
    print(f"   [{t(clock)}] {d.payment_key}: entry v{d.entry_policy_version} "
          f"({d.entry_window_minutes}m), current v{d.sweep_policy_version} "
          f"({d.sweep_window_minutes}m) -> applied {d.applied_window_minutes}m, "
          f"due={d.due}")


header(1, "Tightening 30m -> 10m reaches a payment already waiting")
conn, clock, p = fresh()
p.record_entry("pay-1"); print(f"   [{t(clock)}] pay-1 goes Unknown under v1 (30m)")
clock.advance(15); change(p, 10); print(f"   [{t(clock)}] window tightened to 10m (v2)")
d = p.evaluate("pay-1"); show_decision(d, clock)
check("tighten applies to queue", (10, True), (d.applied_window_minutes, d.due))

header(2, "Loosening 30m -> 60m does NOT reach a payment already waiting")
conn, clock, p = fresh()
p.record_entry("pay-1"); print(f"   [{t(clock)}] pay-1 goes Unknown under v1 (30m)")
change(p, 60); print(f"   [{t(clock)}] window loosened to 60m (v2)")
clock.advance(31)
d = p.evaluate("pay-1"); show_decision(d, clock)
check("loosen does not apply to queue", (30, True), (d.applied_window_minutes, d.due))

header(3, "A payment arriving after loosening uses the new 60m window")
p.record_entry("pay-2"); print(f"   [{t(clock)}] pay-2 goes Unknown under v2 (60m)")
clock.advance(31)
d = p.evaluate("pay-2"); show_decision(d, clock)
check("loosen applies to new payments", (60, False), (d.applied_window_minutes, d.due))

header(4, "Escalation record carries the policy evidence")
conn, clock, p = fresh()
p.record_entry("pay-1"); clock.advance(15); change(p, 10)
[d] = p.due_for_escalation(["pay-1"])
rec = p.record_escalation(d)
row = conn.execute("SELECT * FROM governed_escalations").fetchone()
cols = [c[1] for c in conn.execute("PRAGMA table_info(governed_escalations)")]
for c, v in zip(cols, row):
    print(f"   {c:<24} {v}")
print()
check("evidence fields",
      (1, 30, 2, 10, 10, "demo-release"),
      (rec.entry_policy_version, rec.entry_window_minutes, rec.sweep_policy_version,
       rec.sweep_window_minutes, rec.applied_window_minutes, rec.release_hash))

header(5, "A payment is escalated only once")
again = p.due_for_escalation(["pay-1"])
print(f"   due_for_escalation after escalating: {again}")
check("no second escalation", [], again)

header(6, "Maker-checker: proposer cannot approve their own change")
conn, clock, p = fresh()
pid = p.propose_change(10, "eng.lead", "tighten before close")
try:
    p.approve_change(pid, "eng.lead"); outcome = "approved"
except SegregationOfDutiesError as e:
    outcome = "refused"; print(f"   refused: {e}")
print(f"   current window still {p.current().window_minutes}m")
check("self-approval refused", ("refused", 30), (outcome, p.current().window_minutes))

header(7, "Change trail: every version shows who proposed and approved it")
change(p, 10, by="treasury.lead", approver="fin.controller")
print(f"   {'ver':<4}{'window':<8}{'proposed_by':<16}{'approved_by':<16}reason")
for v in p.history():
    print(f"   {v.version:<4}{str(v.window_minutes)+'m':<8}{v.proposed_by:<16}"
          f"{v.approved_by:<16}{v.reason}")
print()
check("history length", 2, len(p.history()))

header(8, "Policy tables refuse UPDATE and DELETE")
outcomes = []
for sql in ("UPDATE policy_versions SET window_minutes = 999",
            "DELETE FROM policy_versions"):
    try:
        with conn:
            conn.execute(sql)
        outcomes.append("allowed")
    except sqlite3.IntegrityError as e:
        outcomes.append("blocked"); print(f"   {sql[:40]:<42} blocked: {e}")
print()
check("append-only", ["blocked", "blocked"], outcomes)

header(9, "Resolver authority")
conn, clock, p = fresh()
p.record_entry("pay-1"); clock.advance(30)
p.record_escalation(p.due_for_escalation(["pay-1"])[0])
p.grant_resolver("ops.analyst", "ops.manager")
p.grant_resolver("fin.controller", "ops.manager")
cases = [("ops.analyst", "allowed"),
         ("fin.controller", "SegregationOfDutiesError"),
         ("random.user", "NotAuthorizedError")]
actual = []
for who, _ in cases:
    try:
        p.authorize_resolver("pay-1", who); r = "allowed"
    except (SegregationOfDutiesError, NotAuthorizedError) as e:
        r = type(e).__name__; print(f"   {who:<16} {r}: {e}")
    else:
        print(f"   {who:<16} allowed")
    actual.append(r)
print()
check("resolver checks", [c[1] for c in cases], actual)

header(10, "Tightened to 10, then loosened to 60 before the sweep: the 10 still applies")
conn, clock, p = fresh()
p.record_entry("pay-1"); print(f"   [{t(clock)}] pay-1 goes Unknown under v1 (30m)")
clock.advance(5); change(p, 10); print(f"   [{t(clock)}] window tightened to 10m (v2)")
clock.advance(7); change(p, 60); print(f"   [{t(clock)}] window loosened to 60m (v3)")
clock.advance(3)
d = p.evaluate("pay-1"); show_decision(d, clock)
print(f"   the entry/current rule would have applied {min(d.entry_window_minutes, d.sweep_window_minutes)}m, "
      f"so the payment would not have been due")
print(f"   applied window is set by policy v{d.applied_policy_version}")
check("tightening survives a later loosening", (30, 60, 10, 2, True),
      (d.entry_window_minutes, d.sweep_window_minutes, d.applied_window_minutes,
       d.applied_policy_version, d.due))

print("=" * 72)
passed = sum(ok for _, ok in results)
for name, ok in results:
    print(f"   {'PASS' if ok else 'FAIL'}  {name}")
print(f"\n   {passed}/{len(results)} scenarios passed")
sys.exit(0 if passed == len(results) else 1)
