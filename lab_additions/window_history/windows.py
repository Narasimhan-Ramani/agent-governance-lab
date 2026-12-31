"""The 30 -> 10 -> 60 edge case, modelled on its own.

Rule A (the rule in the published post): applied = min(entry_window, current_window).
Rule B (fix): applied = min(entry_window, strictest window in force at any time
               since the payment entered Unknown).

This is a standalone model. It is not wired into escalation_policy.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class PolicyVersion:
    version: int
    window_minutes: int
    effective_from: datetime


def window_at(history: list[PolicyVersion], at: datetime) -> PolicyVersion:
    live = [p for p in history if p.effective_from <= at]
    if not live:
        raise ValueError("no policy in force")
    return max(live, key=lambda p: p.effective_from)


def applied_window_entry_current(history, entered_at, sweep_at) -> int:
    return min(window_at(history, entered_at).window_minutes,
               window_at(history, sweep_at).window_minutes)


def applied_window_strictest_since_entry(history, entered_at, sweep_at) -> int:
    in_force = [window_at(history, entered_at)] + [
        p for p in history if entered_at < p.effective_from <= sweep_at]
    return min(p.window_minutes for p in in_force)


def should_escalate(rule, history, entered_at, sweep_at) -> bool:
    return sweep_at - entered_at >= timedelta(minutes=rule(history, entered_at, sweep_at))

