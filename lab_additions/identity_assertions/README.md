[Agent Governance Lab](../../README.md) / [Lab additions](../README.md) / identity_assertions

# Identity assertions

**Question:** Where does a proposer, approver or resolver identity come from: a name someone types, or a signed assertion the service verifies?

Credit: Vinoth K, Stephanie Hills, Ph.D. and Angelena Magoula.

## Scenario

In the escalation policy, `proposer`, `approver` and `resolver` are plain strings. Separation of duties between three names nobody verifies proves very little.

This model replaces the names with assertions. A fake identity provider signs a short-lived claim that names a principal and a role. The store reads identity only from a verified assertion.

## What is in this folder

| File | Purpose |
|---|---|
| [`fake_idp.py`](fake_idp.py) | `FakeIdentityProvider`: `issue()` signs a claim (issuer, subject, role, expiry, unique id) with HMAC-SHA256. `verify()` checks the signature, issuer, expiry and role. |
| [`governed_actions.py`](governed_actions.py) | `GovernedStore`: `propose()`, `approve()` and `resolve()` take a token, never a name. Each assertion can be used once, resolver grants are checked, and every refusal is written to an audit list with its reason. |
| [`test_identity_assertions.py`](test_identity_assertions.py) | The 10 tests. |

## Test cases (10)

1. A bare name instead of an assertion is refused.
2. An assertion signed by a different issuer is refused.
3. A token edited after signing is refused.
4. An expired assertion is refused.
5. A valid assertion for the wrong role is refused.
6. An assertion used a second time is refused.
7. A proposer cannot approve their own change, even with valid tokens.
8. An approver who also holds a resolver grant still cannot resolve.
9. A verified, independent, granted resolver succeeds and is audited.
10. Every refusal is recorded with its reason.

## Run

```bash
python -m pytest lab_additions/identity_assertions -v
```

Every test in the repository is listed in [TESTS.md](../../TESTS.md).

## Limits

- The signer is a shared-secret HMAC. It shows where identity is checked, not how Entra or any real identity provider behaves.
- Key rotation, revocation and clock skew are not modelled. Single-use tracking is in memory.
- This is a separate model. `event_dedupe/escalation_policy.py` still takes plain-string identities.

---

Back to [Lab additions](../README.md) | [Repository README](../../README.md) | [Test catalogue](../../TESTS.md)
