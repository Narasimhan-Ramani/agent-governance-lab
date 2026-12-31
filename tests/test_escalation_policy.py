import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from event_dedupe.escalation_policy import (
    EscalationPolicy, NotAuthorizedError, PolicyError, SegregationOfDutiesError,
)

T0 = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)


class EscalationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.clock = FakeClock()
        self.p = EscalationPolicy(self.conn, clock=self.clock,
                                  release_hash=lambda: "abc123")
        self.p.seed_initial(30, proposed_by="eng.lead", approved_by="fin.controller")

    def tearDown(self):
        self.conn.close()

    def change_window(self, minutes, by="eng.lead", approver="fin.controller"):
        pid = self.p.propose_change(minutes, by, f"set window to {minutes}")
        return self.p.approve_change(pid, approver)

    # ---- versioned policy -------------------------------------------------
    def test_tightening_applies_to_payments_already_waiting(self):
        self.p.record_entry("pay-1")
        self.clock.advance(15)
        self.change_window(10)
        d = self.p.evaluate("pay-1")
        self.assertEqual((d.entry_window_minutes, d.sweep_window_minutes,
                          d.applied_window_minutes), (30, 10, 10))
        self.assertTrue(d.due)

    def test_loosening_does_not_apply_to_payments_already_waiting(self):
        self.p.record_entry("pay-1")
        self.change_window(60)
        self.clock.advance(31)
        d = self.p.evaluate("pay-1")
        self.assertEqual(d.applied_window_minutes, 30)
        self.assertTrue(d.due)

    def test_loosening_applies_to_new_payments(self):
        self.change_window(60)
        self.p.record_entry("pay-2")
        self.clock.advance(31)
        d = self.p.evaluate("pay-2")
        self.assertEqual(d.applied_window_minutes, 60)
        self.assertFalse(d.due)

    def test_not_due_before_window(self):
        self.p.record_entry("pay-1")
        self.clock.advance(29)
        self.assertFalse(self.p.evaluate("pay-1").due)
        self.clock.advance(1)
        self.assertTrue(self.p.evaluate("pay-1").due)

    def test_entry_is_recorded_once(self):
        self.p.record_entry("pay-1")
        self.change_window(10)
        self.p.record_entry("pay-1")  # ignored
        d = self.p.evaluate("pay-1")
        self.assertEqual((d.entry_policy_version, d.entry_window_minutes), (1, 30))

    def test_escalation_record_carries_policy_evidence(self):
        self.p.record_entry("pay-1")
        self.clock.advance(15)
        self.change_window(10)
        [d] = self.p.due_for_escalation(["pay-1"])
        rec = self.p.record_escalation(d)
        stored = self.p.escalation("pay-1")
        self.assertEqual(stored, rec)
        self.assertEqual(stored.entry_policy_version, 1)
        self.assertEqual(stored.sweep_policy_version, 2)
        self.assertEqual((stored.entry_window_minutes, stored.sweep_window_minutes,
                          stored.applied_window_minutes), (30, 10, 10))
        self.assertEqual(stored.release_hash, "abc123")
        self.assertEqual(stored.escalated_at, self.clock.now)

    def test_escalates_only_once(self):
        self.p.record_entry("pay-1")
        self.clock.advance(30)
        [d] = self.p.due_for_escalation(["pay-1"])
        self.p.record_escalation(d)
        self.assertEqual(self.p.due_for_escalation(["pay-1"]), [])
        with self.assertRaises(PolicyError):
            self.p.record_escalation(d)

    def test_cannot_escalate_when_not_due(self):
        self.p.record_entry("pay-1")
        d = self.p.evaluate("pay-1")
        with self.assertRaises(PolicyError):
            self.p.record_escalation(d)

    # ---- change trail and maker-checker ----------------------------------
    def test_proposer_cannot_approve_own_change(self):
        pid = self.p.propose_change(10, "eng.lead", "tighten before close")
        with self.assertRaises(SegregationOfDutiesError):
            self.p.approve_change(pid, "eng.lead")
        self.assertEqual(self.p.current().window_minutes, 30)

    def test_proposal_cannot_be_approved_twice(self):
        pid = self.p.propose_change(10, "eng.lead", "tighten")
        self.p.approve_change(pid, "fin.controller")
        with self.assertRaises(PolicyError):
            self.p.approve_change(pid, "cfo")

    def test_initial_policy_needs_two_people(self):
        conn = sqlite3.connect(":memory:")
        p = EscalationPolicy(conn, clock=self.clock)
        with self.assertRaises(SegregationOfDutiesError):
            p.seed_initial(30, "eng.lead", "eng.lead")
        conn.close()

    def test_invalid_windows_rejected(self):
        for bad in (0, -5, 1.5):
            with self.assertRaises(ValueError):
                self.p.propose_change(bad, "eng.lead", "bad")

    def test_history_shows_who_changed_what(self):
        self.change_window(10)
        h = self.p.history()
        self.assertEqual([(v.version, v.window_minutes, v.proposed_by, v.approved_by)
                          for v in h],
                         [(1, 30, "eng.lead", "fin.controller"),
                          (2, 10, "eng.lead", "fin.controller")])

    def test_tables_are_append_only(self):
        for sql in ("UPDATE policy_versions SET window_minutes = 999",
                    "DELETE FROM policy_versions",
                    "DELETE FROM policy_proposals"):
            with self.assertRaises(sqlite3.IntegrityError):
                with self.conn:
                    self.conn.execute(sql)
        self.assertEqual(self.p.current().window_minutes, 30)

    def test_no_policy_means_no_decisions(self):
        conn = sqlite3.connect(":memory:")
        p = EscalationPolicy(conn, clock=self.clock)
        with self.assertRaises(PolicyError):
            p.record_entry("pay-1")
        conn.close()

    # ---- resolver authority ----------------------------------------------
    def _escalate(self, key="pay-1"):
        self.p.record_entry(key)
        self.clock.advance(30)
        [d] = self.p.due_for_escalation([key])
        return self.p.record_escalation(d)

    def test_granted_independent_resolver_allowed(self):
        self._escalate()
        self.p.grant_resolver("ops.analyst", granted_by="ops.manager")
        self.p.authorize_resolver("pay-1", "ops.analyst")  # no error

    def test_resolver_without_grant_refused(self):
        self._escalate()
        with self.assertRaises(NotAuthorizedError):
            self.p.authorize_resolver("pay-1", "someone.else")

    def test_policy_approver_cannot_resolve(self):
        self._escalate()
        self.p.grant_resolver("fin.controller", granted_by="ops.manager")
        with self.assertRaises(SegregationOfDutiesError):
            self.p.authorize_resolver("pay-1", "fin.controller")

    def test_proposer_of_tightened_policy_cannot_resolve(self):
        self.p.record_entry("pay-1")
        self.clock.advance(15)
        self.change_window(10, by="treasury.lead", approver="fin.controller")
        [d] = self.p.due_for_escalation(["pay-1"])
        self.p.record_escalation(d)
        self.p.grant_resolver("treasury.lead", granted_by="ops.manager")
        with self.assertRaises(SegregationOfDutiesError):
            self.p.authorize_resolver("pay-1", "treasury.lead")

    def test_cannot_grant_self(self):
        with self.assertRaises(SegregationOfDutiesError):
            self.p.grant_resolver("ops.analyst", granted_by="ops.analyst")

    def test_cannot_authorize_unescalated_payment(self):
        self.p.record_entry("pay-1")
        self.p.grant_resolver("ops.analyst", granted_by="ops.manager")
        with self.assertRaises(PolicyError):
            self.p.authorize_resolver("pay-1", "ops.analyst")


class StrictestWindowTests(unittest.TestCase):
    """The 30 -> 10 -> 60 case from lab_additions/window_history, on the real code."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.clock = FakeClock()
        self.p = EscalationPolicy(self.conn, clock=self.clock, release_hash=lambda: "abc123")
        self.p.seed_initial(30, proposed_by="eng.lead", approved_by="fin.controller")

    def tearDown(self):
        self.conn.close()

    def change_window(self, minutes):
        pid = self.p.propose_change(minutes, "eng.lead", f"set window to {minutes}")
        return self.p.approve_change(pid, "fin.controller")

    def test_a_tightening_reversed_before_the_sweep_still_applies(self):
        self.p.record_entry("pay-1")            # minute 0, window 30
        self.clock.advance(5)
        self.change_window(10)                  # minute 5, tightened to 10
        self.clock.advance(7)
        self.change_window(60)                  # minute 12, loosened to 60
        self.clock.advance(3)                   # minute 15
        d = self.p.evaluate("pay-1")
        self.assertEqual((d.entry_window_minutes, d.sweep_window_minutes), (30, 60))
        self.assertEqual(d.applied_window_minutes, 10)
        self.assertEqual(d.applied_policy_version, 2)
        self.assertTrue(d.due)

    def test_the_old_rule_would_have_missed_it(self):
        self.p.record_entry("pay-1")
        self.clock.advance(5)
        self.change_window(10)
        self.clock.advance(7)
        self.change_window(60)
        self.clock.advance(3)
        d = self.p.evaluate("pay-1")
        old_rule = min(d.entry_window_minutes, d.sweep_window_minutes)
        self.assertEqual(old_rule, 30)
        self.assertGreater(old_rule, d.applied_window_minutes)

    def test_a_change_before_entry_does_not_count(self):
        self.change_window(10)                  # v2, in force before the payment arrives
        self.clock.advance(20)
        self.change_window(60)                  # v3, loosened before the payment arrives
        self.clock.advance(5)
        self.p.record_entry("pay-1")            # stamped with v3 (60)
        self.clock.advance(70)
        d = self.p.evaluate("pay-1")
        self.assertEqual((d.entry_policy_version, d.entry_window_minutes), (3, 60))
        self.assertEqual((d.applied_window_minutes, d.applied_policy_version), (60, 3))

    def test_a_payment_stamped_late_counts_versions_since_it_went_unknown(self):
        self.clock.advance(10)
        self.change_window(10)                  # v2 at minute 10
        self.clock.advance(10)
        self.change_window(60)                  # v3 at minute 20
        went_unknown = T0 - timedelta(minutes=5)
        self.p.record_entry("pay-L", unknown_since=went_unknown)   # stamped now, with v3
        d = self.p.evaluate("pay-L")
        self.assertEqual((d.entry_policy_version, d.entry_window_minutes), (3, 60))
        self.assertEqual((d.applied_window_minutes, d.applied_policy_version), (10, 2))
        self.assertTrue(d.due)

    def test_a_change_at_the_same_instant_as_entry_still_counts(self):
        self.p.record_entry("pay-1")
        self.change_window(10)                  # same fake instant, after the stamp
        d = self.p.evaluate("pay-1")
        self.assertEqual((d.applied_window_minutes, d.applied_policy_version), (10, 2))

    def test_the_record_names_the_version_that_set_the_applied_window(self):
        self.p.record_entry("pay-1")
        self.clock.advance(5)
        self.change_window(10)
        self.clock.advance(7)
        self.change_window(60)
        self.clock.advance(3)
        [d] = self.p.due_for_escalation(["pay-1"])
        self.p.record_escalation(d)
        rec = self.p.escalation("pay-1")
        self.assertEqual((rec.applied_window_minutes, rec.applied_policy_version), (10, 2))
        self.assertEqual(rec.sweep_policy_version, 3)

    def test_a_tie_names_the_earliest_version(self):
        self.p.record_entry("pay-1")
        self.clock.advance(1)
        self.change_window(60)
        self.clock.advance(1)
        self.change_window(30)
        d = self.p.evaluate("pay-1")
        self.assertEqual((d.applied_window_minutes, d.applied_policy_version), (30, 1))

    def test_it_agrees_with_the_window_history_model(self):
        """Mirrors rule B in lab_additions/window_history/windows.py."""
        def model(history, entered_at, sweep_at):
            def window_at(at):
                live = [h for h in history if h[0] <= at]
                return max(live, key=lambda h: h[0])[1]
            in_force = [window_at(entered_at)] + [
                w for (eff, w) in history if entered_at < eff <= sweep_at]
            return min(in_force)

        scenarios = [
            [],                                  # no change
            [(5, 10)],                           # tighten
            [(5, 60)],                           # loosen
            [(5, 10), (12, 60)],                 # the edge case
            [(5, 60), (12, 10)],                 # loosen then tighten
            [(3, 10), (6, 20), (9, 5), (14, 45)],
        ]
        for steps in scenarios:
            with self.subTest(steps=steps):
                conn = sqlite3.connect(":memory:")
                clock = FakeClock()
                pol = EscalationPolicy(conn, clock=clock)
                pol.seed_initial(30, "eng.lead", "fin.controller")
                history = [(clock.now, 30)]
                pol.record_entry("pay-1")
                entered_at = clock.now
                for minute, window in steps:
                    clock.now = T0 + timedelta(minutes=minute)
                    pid = pol.propose_change(window, "eng.lead", "change")
                    pol.approve_change(pid, "fin.controller")
                    history.append((clock.now, window))
                clock.now = T0 + timedelta(minutes=15)
                expected = model(history, entered_at, clock.now)
                self.assertEqual(pol.evaluate("pay-1").applied_window_minutes, expected)
                conn.close()

    def test_a_database_from_before_the_new_column_is_upgraded_in_place(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE governed_escalations (
                payment_key TEXT PRIMARY KEY, reason TEXT NOT NULL,
                entry_policy_version INTEGER NOT NULL, entry_window_minutes INTEGER NOT NULL,
                sweep_policy_version INTEGER NOT NULL, sweep_window_minutes INTEGER NOT NULL,
                applied_window_minutes INTEGER NOT NULL, release_hash TEXT NOT NULL,
                escalated_at TEXT NOT NULL);
            INSERT INTO governed_escalations VALUES
                ('old-1', 'unknown_past_threshold', 1, 30, 2, 10, 10, 'abc',
                 '2026-12-22T09:15:00+00:00');
        """)
        pol = EscalationPolicy(conn, clock=self.clock)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(governed_escalations)")}
        self.assertIn("applied_policy_version", cols)
        old = pol.escalation("old-1")
        self.assertEqual((old.applied_window_minutes, old.applied_policy_version), (10, None))
        EscalationPolicy(conn, clock=self.clock)   # a second open changes nothing
        conn.close()


if __name__ == "__main__":
    unittest.main()
