# Lab additions (standalone, not yet wired into event_dedupe)

Six small experiments from reader feedback. Python 3.10+, standard library only, pytest for tests.
Each folder is self-contained: SQLite and real services are not used. These are lab models.

| Folder | Question | Credit |
|---|---|---|
| identity_assertions | Proposer, approver and resolver come from signed, short-lived, single-use assertions, not typed names | Vinoth K, Stephanie Hills, Angelena Magoula |
| window_history | The 30 -> 10 -> 60 edge case: entry/current loses the 10; "strictest since entry" keeps it | open item from the 24 Dec field note |
| event_ordering | Shipped arrives before Created: park by version, drain when the gap fills | Bhhavin Pandya, Shivam Pant |
| handoff_status | "No hit", "not checked" and "timed out" are different results; only a completed clear continues | Parul Mohan |
| approval_binding | Approval binds a hash of every argument; same invoice with a different amount or payee is refused | Dr Srinivas Padmanabhuni |
| docs_drift | CI fails when Markdown names a function that no longer exists | Himanshu Joshi |

Run: `python -m pytest lab_additions -q` from the repo root (39 tests).

Limits: the identity provider is a fake HMAC signer, so it shows where the check happens, not how Entra
or any real IdP behaves. window_history is a model of the rule, not yet a change to escalation_policy.py.
No ordering, screening or payment test touches a real broker, list provider or gateway.
