[Agent Governance Lab](../../README.md) / [Lab additions](../README.md) / docs_drift

# Docs drift

**Question:** Does any Markdown file name a function that no longer exists in the code?

Credit: Himanshu Joshi.

## Scenario

Documentation drifts when code changes and the Markdown does not. A reviewer rarely notices a function name in a README that was removed weeks ago.

This checker lists every `name()` in backticks in a `.md` file that is not defined in any `.py` file, and exits 1 so it can fail a CI job.

## What is in this folder

| File | Purpose |
|---|---|
| [`check_docs.py`](check_docs.py) | `defined_names()`, `referenced_names()`, `find_drift()` and a command-line entry point with an `--allow` list for names that are meant to be external. |
| [`test_docs_drift.py`](test_docs_drift.py) | The 5 tests. |

## Test cases (5)

1. A removed function is reported with its file and line.
2. An existing function, or a dotted path to one, passes.
3. Backticks without a call are ignored.
4. The allowlist skips deliberate external names.
5. The command-line exit codes are 1 on drift and 0 otherwise.

## Run

```bash
cd lab_additions && python -m docs_drift.check_docs .. --allow timedelta on_escalate
```

Every test in the repository is listed in [TESTS.md](../../TESTS.md).

## Limits

- It only matches `name()` in backticks. It does not check parameters, file paths or prose.
- It is not yet a step in `.github/workflows/test.yml`.

---

Back to [Lab additions](../README.md) | [Repository README](../../README.md) | [Test catalogue](../../TESTS.md)
