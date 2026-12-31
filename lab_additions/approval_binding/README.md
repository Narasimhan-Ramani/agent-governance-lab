[Agent Governance Lab](../../README.md) / [Lab additions](../README.md) / approval_binding

# Approval binding

**Question:** An approval names invoice 101. Does it still hold when the payment is for a different amount or payee?

Credit: Dr Srinivas Padmanabhuni.

## Scenario

Checking that the approval and the action name the same invoice is not enough. Approve invoice 101 for 500, pay invoice 101 for 5,000, and the target still matches.

Here an approval stores a SHA-256 hash of the canonical arguments. The payment service recomputes it from the call it is about to make, so any change to an argument is refused.

## What is in this folder

| File | Purpose |
|---|---|
| [`binding.py`](binding.py) | `canonical_hash()` (sorted, canonical JSON), `Approval` and `PaymentService` with `approve()` and `pay()`. |
| [`test_approval_binding.py`](test_approval_binding.py) | The 6 tests. |

## Test cases (6)

1. The exact approved arguments pay.
2. The same invoice with a different amount is refused.
3. The same invoice with a different payee is refused.
4. Argument order does not matter.
5. An approval cannot be used twice.
6. An expired approval is refused.

## Run

```bash
python -m pytest lab_additions/approval_binding -v
```

Every test in the repository is listed in [TESTS.md](../../TESTS.md).

## Limits

- Only one action (`pay_invoice`) and in memory.
- Only the arguments you pass are bound. A field left out of the call is not protected.
- Approvals are not signed and the approver's identity is not checked. See `identity_assertions` for that separate piece.

---

Back to [Lab additions](../README.md) | [Repository README](../../README.md) | [Test catalogue](../../TESTS.md)
