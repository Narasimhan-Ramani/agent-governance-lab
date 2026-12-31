[Agent Governance Lab](../../README.md) / [Lab additions](../README.md) / handoff_status

# Handoff status

**Question:** A screening step returns "no hit". Can the next agent tell clear from not checked, timed out or checked against an old list?

Credit: Parul Mohan.

## Scenario

In a chain of agents, a bare "no hit" can mean the screening ran and came back clean, ran against an old list, or never completed. The next step cannot tell which.

Here the screener returns a status: clear, hit, not checked or unknown. The result also carries the subject it screened, the list version and whether the check completed. The gate continues only on a completed clear for the same subject against a current list.

## What is in this folder

| File | Purpose |
|---|---|
| [`handoff.py`](handoff.py) | `Status`, `ScreeningResult`, `screen()` (turns a screener's answer or failure into a result) and `gate()` (raises `ChainStopped` unless the result is a completed, current clear for the expected subject). |
| [`test_handoff_status.py`](test_handoff_status.py) | The 6 tests. |

## Test cases (6)

1. A completed clear passes the gate.
2. A timeout is Unknown and stops the chain.
3. No answer is Not checked, not clear, and stops the chain.
4. A hit stops the chain.
5. A clear against an old list stops the chain.
6. A clear for a different subject stops the chain.

## Run

```bash
python -m pytest lab_additions/handoff_status -v
```

Every test in the repository is listed in [TESTS.md](../../TESTS.md).

## Limits

- The screener is a fake. There is no real sanctions list or provider.
- List versions are compared as strings, which works for ISO dates such as `2026-12-01`.
- Subjects must match exactly. There is no fuzzy name matching.

---

Back to [Lab additions](../README.md) | [Repository README](../../README.md) | [Test catalogue](../../TESTS.md)
