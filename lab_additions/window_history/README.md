[Agent Governance Lab](../../README.md) / [Lab additions](../README.md) / window_history

# Window history

**Question:** A window is tightened from 30 to 10 minutes, then loosened to 60 before the next sweep. Which window applies to a payment that was already waiting?

Credit: Angelena Magoula, whose point that relaxing a threshold should not give existing payments more time led to the in-flight rule. This case was the open edge case in the 24 December field note.

## Scenario

A payment goes Unknown at minute 0 under a 30-minute window. At minute 5 the window is tightened to 10. At minute 12 it is loosened to 60. The sweep runs at minute 15.

The rule that `event_dedupe/escalation_policy.py` applied until 31 December was the shorter of the entry window and the current window. Here that is min(30, 60) = 30, so the payment is not due. The 10 that was in force between minutes 5 and 12 is lost.

The alternative keeps the strictest window in force at any time since the payment entered Unknown: min(30, 10, 60) = 10, so the payment escalates.

## What is in this folder

| File | Purpose |
|---|---|
| [`windows.py`](windows.py) | `PolicyVersion`, `window_at()`, `applied_window_entry_current()` (the current rule), `applied_window_strictest_since_entry()` (the alternative) and `should_escalate()`. |
| [`test_window_history.py`](test_window_history.py) | The 6 tests. |

## Test cases (6)

1. The entry/current rule loses the intermediate tightening.
2. Strictest-since-entry keeps the 10 and escalates.
3. Both rules agree when there is no intermediate change.
4. Loosening never extends an existing payment beyond its entry window.
5. A change made before the payment entered Unknown does not count twice.
6. A payment that arrives after loosening gets the longer window.

## Run

```bash
python -m pytest lab_additions/window_history -v
```

Every test in the repository is listed in [TESTS.md](../../TESTS.md).

## Limits

- A standalone model. `event_dedupe/escalation_policy.py` now applies the same strictest-since-entry rule, and a test checks that the two agree.
- It models one Unknown episode per payment. The durable store can have several.

---

Back to [Lab additions](../README.md) | [Repository README](../../README.md) | [Test catalogue](../../TESTS.md)
