from datetime import datetime, timedelta, timezone

from window_history.windows import (PolicyVersion, applied_window_entry_current,
                                    applied_window_strictest_since_entry,
                                    should_escalate)

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
m = lambda n: timedelta(minutes=n)  # noqa: E731

# Payment enters Unknown at T0 under 30. Tightened to 10 at +5, loosened to 60 at +12.
HISTORY = [PolicyVersion(1, 30, T0 - m(60)), PolicyVersion(2, 10, T0 + m(5)),
           PolicyVersion(3, 60, T0 + m(12))]
SWEEP = T0 + m(15)


def test_entry_current_rule_loses_the_intermediate_tightening():
    assert applied_window_entry_current(HISTORY, T0, SWEEP) == 30
    assert should_escalate(applied_window_entry_current, HISTORY, T0, SWEEP) is False


def test_strictest_since_entry_keeps_the_ten():
    assert applied_window_strictest_since_entry(HISTORY, T0, SWEEP) == 10
    assert should_escalate(applied_window_strictest_since_entry, HISTORY, T0, SWEEP) is True


def test_both_rules_agree_when_there_is_no_intermediate_change():
    simple = [PolicyVersion(1, 30, T0 - m(60)), PolicyVersion(2, 10, T0 + m(5))]
    for rule in (applied_window_entry_current, applied_window_strictest_since_entry):
        assert rule(simple, T0, SWEEP) == 10


def test_loosening_never_extends_an_existing_payment():
    looser = [PolicyVersion(1, 30, T0 - m(60)), PolicyVersion(2, 60, T0 + m(5))]
    assert applied_window_strictest_since_entry(looser, T0, T0 + m(31)) == 30


def test_a_change_before_entry_does_not_count_twice():
    history = [PolicyVersion(1, 5, T0 - m(120)), PolicyVersion(2, 30, T0 - m(60))]
    assert applied_window_strictest_since_entry(history, T0, SWEEP) == 30


def test_new_payment_after_loosening_gets_the_longer_window():
    later = T0 + m(20)
    assert applied_window_strictest_since_entry(HISTORY, later, later + m(30)) == 60
