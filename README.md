# Agent Governance Lab

A practical, open-source lab for testing governance controls around AI agents.
Each experiment is small, runnable and makes one defensible claim. Together they test three questions that are often blended together: what changed, whether the change matters, and whether the resulting action is actually authorized.

## Experiments

| Experiment | Question it answers | Folder |
|---|---|---|
| **MCP Catalogue Diff** | What changed in an MCP tool catalogue since it was approved? | `mcp_catalogue_diff/` |
| **Authority Matrix** | The agent may call a tool, but is this specific transaction authorized? | `authz_matrix/` |
| **Event Dedupe** | If the same event is delivered twice, is there exactly one payment? | `event_dedupe/` |
| **Lab additions** | Six follow-ups from reader questions: does identity come from a verified assertion, does an approval cover every argument, and does a missing check stop the chain? | `lab_additions/` |

Each experiment folder has its own README with the scenario, the test cases and the limits of the model.

These are lab models, not production code. Most experiments keep state in memory. Event Dedupe Part 2 uses SQLite. In every experiment, business systems such as payment gateways and systems of record are fakes, so the tests can count exactly what happened.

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

### 4. Run one experiment

```bash
# event_dedupe: Part 1, Part 2 (durable) and the escalation policy
python -m pytest event_dedupe tests/test_event_dedupe_durable.py tests/test_escalation_policy.py -v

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

A small Python command-line tool that compares an approved Model Context Protocol (MCP) tool catalogue with a live or newly exported catalogue. It identifies structural drift before that drift is silently accepted by an agent, CI/CD pipeline, gateway, or operating team.

MCP Catalogue Diff is intentionally narrow. It detects **configuration change**. It does not claim that every change is harmful, that model behaviour changed, or that a security incident occurred. Those questions require separate behavioural and security tests.

### Why it exists

MCP makes it easier to expose tools and data to AI agents. That convenience also creates a governance problem: an MCP server can change independently of the agent that consumes it.

Examples include:

- A new write-capable tool appears in a server that previously exposed only read operations.
- A tool description is reworded and the model begins interpreting the tool differently.
- A required input parameter becomes optional.
- A numeric field loses its minimum or maximum constraint.
- A tool disappears but the agent still expects it.
- The server returns the same tools in a different order.
- Metadata changes without a corresponding review or deployment record.

A normal availability check will not detect most of these conditions. The server can remain healthy, the MCP connection can succeed, and the agent can continue responding while its effective operating environment has changed.

MCP Catalogue Diff provides a small control point:

```text
Approved catalogue ──┐
                     ├── Compare ──> Human report
Live catalogue ──────┘              JSON report
                                    CI exit code
```

The output can support a review, a CI gate, a scheduled drift check, or the first stage of a broader agent-governance workflow.

### Checks performed

The comparator detects:

- Added tools
- Removed tools
- Description changes
- Input-schema changes
- Other metadata changes
- Tool-order changes, reported separately
- Duplicate tool names
- Invalid JSON
- Missing or empty tool names

The comparator also produces:

- A SHA-256 hash for the approved catalogue
- A SHA-256 hash for the live catalogue
- Before and after hashes for each changed tool
- A deterministic JSON report
- An optional non-zero exit code for CI

### Checks deliberately not performed

Version 0.1 does not:

- Connect directly to a remote MCP server
- Authenticate to an MCP server
- Decide whether a schema change is backward compatible
- Reproduce a provider's prompt-cache key
- Prove that tool selection changed
- Prove that a security boundary was crossed
- Inspect tool implementation code
- Execute any tool
- Send data to an external service

These boundaries are deliberate. A small tool that makes one defensible claim is more useful than a broad tool that overstates what its results mean.

### Compare the sample catalogues

```bash
python -m mcp_catalogue_diff \
  fixtures/approved.json \
  fixtures/changed.json
```

Expected output:

```text
MCP catalogue drift detected
Approved catalogue SHA-256: b9119960ed68452243babeaca4272d1af3a4b172f531cabd8ec4bd0805b18b6e
Live catalogue SHA-256:     211105f9e750b5b58ae9338be52216fb398c84ef32325a7d3f2d40f097d398c9
Order changed: yes
Added tools: issue_refund
Removed tools: none
Changed tools:
  - get_invoice: description, inputSchema
Unchanged tools: search_policy
```

The exact hashes are deterministic for the provided fixtures.

### Command-line usage

```bash
python -m mcp_catalogue_diff APPROVED LIVE [options]
```

#### Positional arguments

| Argument | Description |
|---|---|
| `APPROVED` | Path to the reviewed or approved catalogue JSON file |
| `LIVE` | Path to the live, proposed or newly exported catalogue JSON file |

#### Options

| Option | Purpose |
|---|---|
| `--json-out PATH` | Writes the structured report to a JSON file |
| `--fail-on-drift` | Returns exit code 1 when any supported drift is detected |
| `--quiet` | Suppresses the human-readable console report |
| `-h`, `--help` | Displays command help |

#### Example: generate a report

```bash
python -m mcp_catalogue_diff \
  fixtures/approved.json \
  fixtures/changed.json \
  --json-out report.json
```

#### Example: use as a CI gate

```bash
python -m mcp_catalogue_diff \
  approved/catalogue.json \
  generated/catalogue.json \
  --json-out artefacts/mcp-drift-report.json \
  --fail-on-drift
```

#### Example: produce JSON without console output

```bash
python -m mcp_catalogue_diff \
  approved.json \
  live.json \
  --json-out report.json \
  --quiet
```

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Comparison completed. Either no drift was found, or drift was found without `--fail-on-drift` |
| `1` | Drift was found and `--fail-on-drift` was supplied |
| `2` | Invalid input, missing file, malformed JSON or another execution error |

This makes the tool straightforward to use in GitHub Actions, Azure Pipelines, GitLab CI, Jenkins or another build system.

### Input format

The comparator accepts either an MCP-style object with a `tools` array:

```json
{
  "tools": [
    {
      "name": "get_invoice",
      "description": "Read an invoice by invoice ID.",
      "inputSchema": {
        "type": "object",
        "properties": {
          "invoice_id": {
            "type": "string"
          }
        },
        "required": ["invoice_id"],
        "additionalProperties": false
      }
    }
  ]
}
```

or a top-level array:

```json
[
  {
    "name": "get_invoice",
    "description": "Read an invoice by invoice ID.",
    "inputSchema": {}
  }
]
```

#### Validation rules

- The catalogue must be valid JSON.
- The tool collection must be an array.
- Every tool must be an object.
- Every tool must have a non-empty string `name`.
- Tool names must be unique within a catalogue.

Unknown tool fields are allowed and compared as metadata.

### How comparison works

#### Canonical JSON

JSON objects are serialized with keys sorted. This avoids reporting drift when only object-key order changes.

For example, these are treated as equivalent:

```json
{"type": "object", "properties": {}}
{"properties": {}, "type": "object"}
```

#### Arrays remain ordered

Array order is preserved because it can carry meaning. For example, reordering an enum or a list of examples is reported as a schema change.

#### Tool order is separate

The comparator reports catalogue ordering independently from tool-definition changes.

This distinction matters because:

- A reordered catalogue may change its serialized prefix.
- A reordered catalogue does not mean the individual tools changed.
- The project does not claim that reordering necessarily causes a prompt-cache miss or behavioural change.

#### Added and removed tools

Tool identity is based on the unique `name` field.

A renamed tool therefore appears as:

- One removed tool
- One added tool

This is intentional because a rename can affect clients and prompts that refer to the original name.

#### Changed tools

For a tool present in both catalogues, the report classifies changes into:

- `description`
- `inputSchema`
- `metadata`

The report includes before and after hashes to support review and audit records.

### JSON report example

```json
{
  "approved_file": "fixtures/approved.json",
  "live_file": "fixtures/changed.json",
  "approved_catalogue_hash": "...",
  "live_catalogue_hash": "...",
  "exact_representation_changed": true,
  "order_changed": true,
  "added": ["issue_refund"],
  "removed": [],
  "unchanged": ["search_policy"],
  "changed": [
    {
      "name": "get_invoice",
      "description_changed": true,
      "input_schema_changed": true,
      "metadata_changed": false,
      "before_hash": "...",
      "after_hash": "..."
    }
  ],
  "has_drift": true
}
```

### Suggested governance workflow

#### Baseline creation

- Export the catalogue from the environment you intend to approve.
- Review the tool names, descriptions, schemas and metadata.
- Store the approved file in a protected location.
- Record the catalogue hash, owner, approval reference and date.

#### Proposed-change review

- Export the proposed or newly generated catalogue.
- Run MCP Catalogue Diff.
- Review added, removed and changed tools.
- Run behavioural tests for affected tools.
- Review changes that add write capability, remove constraints or broaden inputs.
- Approve the new catalogue or reject the change.
- Replace the approved baseline only after approval.

#### Scheduled drift detection

A scheduled job can export the live catalogue and compare it with the approved baseline. If drift is found, the job should create a review item rather than automatically approving the new state.

The comparator does not currently perform the export step. Keep authentication and secret handling in a separate, reviewed adapter or pipeline stage.

### Risk-based review guidance

The tool does not assign a formal risk score. The following review order is a practical starting point.

#### Review immediately

- A new write, delete, payment, refund, deployment or access-management tool
- A removed authorization-related parameter
- A schema change that makes a constrained field free-form
- A change from required approval input to optional input
- A tool description that broadens the stated action

#### Review before the next release

- New read-only tools
- New optional parameters
- Description clarifications
- Metadata or annotation changes

#### Investigate but do not infer impact

- Tool ordering changes
- Formatting-only changes
- Hash changes caused by newly added non-functional metadata

Always pair catalogue review with the business system's authorization controls. Permission to call a tool is not automatically permission to perform every business action behind it. The **Authority Matrix** experiment tests exactly that gap.

### Troubleshooting

#### File not found

Confirm the path is relative to the current directory or use an absolute path.

```bash
pwd
ls fixtures
```

#### Invalid JSON

Validate the file with Python:

```bash
python -m json.tool catalogue.json
```

#### Duplicate tool name

Every catalogue entry needs a unique `name`. Remove the duplicate or determine whether two implementations were incorrectly published under the same identity.

#### Drift reported only because order changed

The report sets `order_changed` independently. Review whether order is operationally relevant in your system. Do not automatically infer a behavioural or caching impact.

#### CI returns exit code 1

That is expected when `--fail-on-drift` is supplied and drift is found. Review the generated report and decide whether to approve the change.

#### CI returns exit code 2

The input was invalid or an execution error occurred. Check file paths and JSON validity first.

## Experiment 2: Authority Matrix

**Tool permission is not transaction authority.** An agent being permitted to call `issue_refund` does not mean every refund the agent requests is authorized.

A gateway, agent runtime or MCP tool registry can decide whether an agent may invoke a tool. That decision alone cannot determine whether a particular refund should happen. The business service still has to check, for example, whether the agent is acting for the right customer, whether the order belongs to that customer, whether the amount is valid, and whether an approval still covers the transaction.

This experiment places that decision in deterministic business logic and turns it into executable Python tests.

See `authz_matrix/README.md` for the scenarios and test cases.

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

Test case suggested by Gautam Kumar. See `event_dedupe/README.md` for the full test table and limits.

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

Questions from Vinoth K, Stephanie Hills, Angelena Magoula, Dr Srinivas Padmanabhuni, Parul Mohan, Bhhavin Pandya, Shivam Pant and Himanshu Joshi. See `lab_additions/README.md`.

## CI integration

The repository includes `.github/workflows/test.yml`, which runs on pushes and pull requests.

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

## Lab additions

Six standalone experiments from reader feedback, in `lab_additions/`: verified identity assertions, window history, event ordering, screening handoff status, argument-bound approvals and a docs-drift check. 39 tests, SQLite-free lab models. See lab_additions/README.md.
