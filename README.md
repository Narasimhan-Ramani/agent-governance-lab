# Agent Governance Lab

A practical, open-source lab for testing governance controls around AI agents.
Each experiment is small, runnable and makes one defensible claim. Together they test three questions that are often blended together: what changed, whether the change matters, and whether the resulting action is actually authorized.

## Experiments

| Experiment | Question it answers | Folder |
|---|---|---|
| **MCP Catalogue Diff** | What changed in an MCP tool catalogue since it was approved? | [`mcp_catalogue_diff/`](mcp_catalogue_diff/README.md) |
| **Authority Matrix** | The agent may call a tool, but is this specific transaction authorized? | [`authz_matrix/`](authz_matrix/README.md) |
| **Event Dedupe** | If the same event is delivered twice, is there exactly one payment? | [`event_dedupe/`](event_dedupe/README.md) |
| **Lab additions** | Six follow-ups from reader questions: does identity come from a verified assertion, does an approval cover every argument, and does a missing check stop the chain? | [`lab_additions/`](lab_additions/README.md) |

Each experiment folder has its own README with the scenario, the test cases and the limits of the model.

These are lab models, not production code. Most experiments keep state in memory. Event Dedupe Part 2 uses SQLite. In every experiment, business systems such as payment gateways and systems of record are fakes, so the tests can count exactly what happened.

## Status

[![tests](https://github.com/Narasimhan-Ramani/agent-governance-lab/actions/workflows/test.yml/badge.svg)](https://github.com/Narasimhan-Ramani/agent-governance-lab/actions/workflows/test.yml)

| Experiment | Tests |
|---|---|
| MCP Catalogue Diff | 5 |
| Authority Matrix | 23 |
| Event Dedupe (Part 1, Part 2, escalation policy, policy in the sweep) | 88 |
| Lab additions | 39 |
| **Total** | **155** |

Every test case is listed in [`TESTS.md`](TESTS.md), which is generated from the code and checked in CI. The tests run on Python 3.10 to 3.13. These are lab models: SQLite and fakes, with no real payment gateway, message broker, identity provider or MCP server.

## Governance model

The lab separates three questions.

### 1. What changed?

**MCP Catalogue Diff** answers this. It compares tool names, descriptions, input schemas, metadata and ordering between an approved catalogue and a live one.

### 2. Does the change matter?

A structural difference does not prove behavioural impact. A changed description could be harmless, or it could alter tool selection. A schema change could be compatible, or it could break an agent.

Answer this with tool-selection tests, contract tests and policy review.

### 3. Is the action acceptable?

Even when an agent is allowed to call a tool, the specific action may exceed the approved boundary.

- **Authority Matrix** tests the gap between tool permission and transaction authority: the right customer, the right order, the right amount, a valid approval, and a transaction state that has not changed since approval.
- **Event Dedupe** tests what happens when an event-triggered agent receives the same event more than once: the action must happen exactly once.
- **Lab additions** extend this with verified identity, approvals bound to every argument, event ordering and handoff status. Each is a small standalone model with its own tests.

The intended control chain is:

```text
Detect catalogue drift
        ↓
Classify the change
        ↓
Run affected regression tests
        ↓
Check transaction authority and idempotency
        ↓
Approve, reject, or update the baseline
```

## Repository structure

```text
agent-governance-lab/
├── README.md
├── CONTRIBUTING.md
├── SECURITY.md
├── LICENSE
├── TESTS.md                 # Generated list of every test case
├── pyproject.toml
├── .gitignore
├── .github/
│   ├── workflows/
│   │   └── test.yml
│   └── ISSUE_TEMPLATE/
│       └── bug_report.yml
├── mcp_catalogue_diff/      # Experiment 1: catalogue drift detection
├── fixtures/                # Sample catalogues for MCP Catalogue Diff
├── authz_matrix/            # Experiment 2: tool permission vs transaction authority
├── event_dedupe/            # Experiment 3: same event twice -> one payment
├── lab_additions/           # Experiment 4: six follow-ups from reader feedback
├── scripts/                 # Demo and check scripts
└── tests/
```

## Requirements

- Python 3.10 or later
- No runtime third-party dependencies
- pytest to run the full test suite
- Git, if you want to contribute or use the GitHub Actions workflow

## Quick start

### 1. Clone the repository

```bash
git clone https://github.com/Narasimhan-Ramani/agent-governance-lab.git
cd agent-governance-lab
```

### 2. Install pytest

```bash
python -m pip install pytest
```

### 3. Run all tests

```bash
python -m pytest -v
```

Every test case, grouped by experiment, is listed in [TESTS.md](TESTS.md).

### 4. Run one experiment

```bash
# event_dedupe: Part 1, Part 2 (durable) and the escalation policy
python -m pytest event_dedupe tests/test_event_dedupe_durable.py tests/test_escalation_policy.py -v

# authz_matrix: tool permission versus transaction authority
python -m pytest tests/test_authz_matrix.py -v

# MCP catalogue diff
python -m mcp_catalogue_diff fixtures/approved.json fixtures/changed.json

# lab_additions: the six follow-up experiments
python -m pytest lab_additions -v
```

To run every check and save the evidence (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run_all_checks.ps1
```

It writes a timestamped folder under `reports/` (not committed) with the verbose test list, JUnit XML, repeat-run output, demo output and a one-page summary.

See each experiment's README for its own commands and expected results.

## Experiment 1: MCP Catalogue Diff

A small command-line tool that compares an approved Model Context Protocol (MCP) tool catalogue with a live or newly exported one. It reports added, removed and changed tools (descriptions, input schemas, metadata) and tool order. It detects configuration change only. It does not claim a change is harmful or that model behaviour changed.

```bash
python -m mcp_catalogue_diff fixtures/approved.json fixtures/changed.json
```

Add `--fail-on-drift` to use it as a CI gate.

See [`mcp_catalogue_diff/README.md`](mcp_catalogue_diff/README.md) for the checks, input format, exit codes, report format and review guidance.

## Experiment 2: Authority Matrix

**Tool permission is not transaction authority.** An agent being permitted to call `issue_refund` does not mean every refund the agent requests is authorized.

A gateway, agent runtime or MCP tool registry can decide whether an agent may invoke a tool. That decision alone cannot determine whether a particular refund should happen. The business service still has to check, for example, whether the agent is acting for the right customer, whether the order belongs to that customer, whether the amount is valid, and whether an approval still covers the transaction.

This experiment places that decision in deterministic business logic and turns it into executable Python tests.

See [`authz_matrix/README.md`](authz_matrix/README.md) for the scenarios and test cases.

## Experiment 3: Event Dedupe

**Same event delivered twice → exactly one payment.**

An event-triggered agent pays invoices. Azure Event Grid delivers events at least once and, by default, retries for up to 24 hours, so the same invoice event can arrive more than once, sometimes hours apart.

The handler checks:

1. **Event key** (source + event ID), with a dedupe memory at least as long as the retry window.
2. **Invoice key**, to catch the same invoice arriving under a new event ID.
3. **System of record**, so the invoice must exist, be unpaid and match the amount; the record's amount is paid, not the payload's.

Two tests pay twice on purpose to show the failure modes: a dedupe memory shorter than the retry window, and a check on the event ID alone.

```bash
python -m pytest event_dedupe/test_event_dedupe.py -v
```

Test case suggested by Gautam Kumar. See [`event_dedupe/README.md`](event_dedupe/README.md) for the full test table and limits.

**Part 2 (durable).** `event_dedupe/durable.py` keeps the same checks in SQLite, so claims survive a restart and two handlers racing for one payment pay once. A timeout after a charge is recorded as Unknown, never as failed. After 30 minutes by default (or the window from an attached escalation policy), a sweep re-checks each Unknown payment with the gateway using the original payment key. If it finds no charge, it escalates once, queues one notification, and lets a named person resolve the payment with evidence. The evidence is not independently verified.

**Escalation policy (optional).** `event_dedupe/escalation_policy.py` adds versioned windows, a change trail, maker-checker and resolver authority. Attach a policy to the handler and the sweep takes each payment's window from it, each escalation records the policy evidence, and only a granted resolver who had no hand in the policy can close an escalated payment. Without a policy the sweep behaves as before. Run `python scripts/demo_governed_sweep.py` for a walkthrough.

## Experiment 4: Lab additions

**Six follow-ups, each from a question a reader asked.** Each folder is standalone and in memory, with its own tests. None is wired into Event Dedupe yet.

| Folder | What the tests show |
|---|---|
| `identity_assertions/` | Proposer, approver and resolver come from signed, short-lived, single-use assertions. A typed name, a forged or edited token, an expired assertion and the wrong role are all refused. |
| `window_history/` | The 30 -> 10 -> 60 case: the entry/current rule applies 30 and does not escalate. Using the strictest window since entry keeps the 10. |
| `event_ordering/` | Shipped arriving before Created is parked, not applied, and drains in order once the gap fills. |
| `handoff_status/` | A timeout is Unknown and no answer is Not checked. Neither passes as clear, and nor does a clear against an old list or for a different name. |
| `approval_binding/` | An approval binds a hash of every argument. The same invoice with a different amount or payee is refused, and an approval cannot be used twice. |
| `docs_drift/` | Fails a CI run when Markdown names a function that no longer exists in the code. |

```bash
python -m pytest lab_additions -v
```

The identity provider is a fake HMAC signer, so it shows where identity is checked, not how Entra or any real IdP behaves. `window_history` models the rule; `escalation_policy.py` still uses entry/current. No test here touches a real broker, sanctions list or payment gateway.

Questions from Vinoth K, Stephanie Hills, Angelena Magoula, Dr Srinivas Padmanabhuni, Parul Mohan, Bhhavin Pandya, Shivam Pant and Himanshu Joshi. See [`lab_additions/README.md`](lab_additions/README.md).

## CI integration

The repository includes `.github/workflows/test.yml`, which runs on pushes and pull requests across Python 3.10 to 3.13. It runs the MCP Catalogue Diff unit tests, the pytest suite, a sample drift check, the `lab_additions` tests and a check that `TESTS.md` is current.

To use MCP Catalogue Diff as a blocking control in your own pipeline, add a step like this:

```yaml
- name: Detect MCP catalogue drift
  run: |
    python -m mcp_catalogue_diff \
      approved/catalogue.json \
      generated/catalogue.json \
      --json-out artefacts/mcp-drift-report.json \
      --fail-on-drift
```

Store reports as build artefacts only if the report content is safe to retain. Tool descriptions and schemas may expose internal capabilities, so do not publish reports blindly from private environments.

## Security and privacy

Catalogue files and test fixtures can reveal sensitive information even when they contain no credentials.

Potentially sensitive content includes:

- Internal system names
- Private API paths
- Privileged actions
- Field names that reveal customer or financial data
- Tool descriptions containing operational procedures
- Schemas describing identity, payment or administrative functions

Before committing or sharing a catalogue or fixture:

- Confirm that publication is authorized.
- Replace organization, client and environment identifiers with synthetic values.
- Remove credentials, tokens, keys and connection strings.
- Remove tenant IDs, subscription IDs, private host names and internal endpoints.
- Review generated reports before uploading them as CI artefacts.
- Use GitHub secret scanning and push protection.
- Follow employer and client intellectual-property and publication policies.

Do not assume that anonymizing a real internal catalogue makes it safe to publish.

## Threat model

This lab helps detect and test:

- Unreviewed tools, removed constraints, and description, schema or metadata drift
- Agent actions that pass tool permission but fail transaction authority
- Duplicate actions caused by event redelivery

It does not protect against:

- A malicious tool implementation that keeps the same catalogue
- A compromised baseline
- A reviewer approving a harmful change
- Prompt injection
- Tool-output poisoning
- Credential theft
- Missing or altered audit records
- Unauthenticated identities in Event Dedupe (`identity_assertions` models the check separately and is not wired in)
- A server returning one catalogue during review and another at runtime
- Concurrency and durability issues in production stores (the lab uses in-memory state, or SQLite on one machine for Event Dedupe Part 2; the race test covers two handlers on one SQLite file, not a distributed store)

Use defense in depth: protected baselines, signed build artefacts, runtime authorization, gateway controls, downstream business validation, durable idempotency stores, logging and behavioural evaluation.

## Operational recommendations

For enterprise use, store the following beside an approved catalogue:

- Catalogue hash
- Application or agent name
- Environment
- Owner
- Approver
- Approval date
- Review or expiry date
- MCP endpoint identifier
- Deployment or build version
- Linked regression-suite result
- Linked policy or change record

This repository does not prescribe a storage system. A version-controlled repository, approved artefact store or governance registry can work if access and change control are appropriate.

## Roadmap

Potential future work includes:

### MCP Catalogue Diff

- **Schema-impact classification:** identify added and removed required properties, detect constraint widening and narrowing, and classify likely breaking versus non-breaking changes.
- **Behaviour regression fixtures:** define tool-selection test cases, assert expected tool names and arguments, include cases where the correct outcome is no action, and run repeated trials for stochastic agents.
- **MCP endpoint adapter:** export a tool catalogue through a separately configured client, keep credentials outside the comparison package, and support scheduled comparisons.

### Future lab modules

- Caller identity versus backend identity tests
- No-state-change regression tests
- Policy and tool-catalogue version stamping (policy versioning now governs the sweep in `event_dedupe`; tool-catalogue version stamping is still to do)
- Model replacement manifests
- Retrieval-source version recall
- Cost and quality evaluation per model route

### Wiring the lab additions into Event Dedupe

- Take proposer, approver and resolver from `identity_assertions` assertions in the escalation policy, and replace the fake signer with a real identity provider.
- Apply the strictest window since entry from `window_history` in `escalation_policy.py`.
- Add amount and period tiers, cumulative counterparty exposure and a finance view.
- Run the docs-drift check against the repository's own Markdown in CI.

Roadmap items are intentions, not committed release dates.

## Contributing

Contributions are welcome when they are focused, reproducible and safe to share.

Good contributions include:

- A sanitized fixture reproducing an edge case
- A failing test with expected behaviour
- A new governance scenario with a clear expected outcome
- Better input validation
- Clearer report output
- Security and privacy improvements
- Documentation corrections

Before opening a pull request:

- Read [CONTRIBUTING.md](CONTRIBUTING.md).
- Use synthetic data.
- Run the complete test suite.
- Explain the expected and actual behaviour.
- Keep the change focused.

Test cases suggested in public discussion are credited in the relevant experiment README.

## Responsible disclosure

Do not open a public issue containing credentials, private catalogues or a vulnerability that could expose sensitive data. See [SECURITY.md](SECURITY.md).

## Design principles

This repository follows five principles:

- **Detect before interpreting.** Report what changed before claiming impact.
- **Keep evidence reproducible.** The same inputs should produce the same result.
- **Separate configuration, behaviour and authority.** Catalogue drift, agent behaviour and transaction authority are different tests.
- **Fail explicitly.** Invalid inputs, detected drift and refused actions have distinct outcomes.
- **Protect source data.** Public examples must remain synthetic.

## Author

Created by **Narasimhan Bharatham Ramani**, a Senior Cloud Architect working across Azure governance, agent identity, drift detection, FinOps, observability and application engineering.

This is an independent open-source project. It is not an official Microsoft, MCP vendor, employer or client project, and it does not imply endorsement by those organizations.

## License

MIT. See [LICENSE](LICENSE).

