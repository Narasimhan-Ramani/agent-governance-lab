# MCP Catalogue Diff

Part of the [Agent Governance Lab](../README.md). Run the commands below from the repository root. Its tests are in `tests/test_core.py` and are listed in [TESTS.md](../TESTS.md).

A small Python command-line tool that compares an approved Model Context Protocol (MCP) tool catalogue with a live or newly exported catalogue. It identifies structural drift before that drift is silently accepted by an agent, CI/CD pipeline, gateway, or operating team.

MCP Catalogue Diff is intentionally narrow. It detects **configuration change**. It does not claim that every change is harmful, that model behaviour changed, or that a security incident occurred. Those questions require separate behavioural and security tests.

## Contents

<!-- nav:contents -->
- [Why it exists](#why-it-exists)
- [Checks performed](#checks-performed)
- [Checks deliberately not performed](#checks-deliberately-not-performed)
- [Compare the sample catalogues](#compare-the-sample-catalogues)
- [Command-line usage](#command-line-usage)
- [Exit codes](#exit-codes)
- [Input format](#input-format)
- [How comparison works](#how-comparison-works)
- [JSON report example](#json-report-example)
- [Suggested governance workflow](#suggested-governance-workflow)
- [Risk-based review guidance](#risk-based-review-guidance)
- [Troubleshooting](#troubleshooting)

## Why it exists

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

## Checks performed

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

## Checks deliberately not performed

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

## Compare the sample catalogues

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

## Command-line usage

```bash
python -m mcp_catalogue_diff APPROVED LIVE [options]
```

### Positional arguments

| Argument | Description |
|---|---|
| `APPROVED` | Path to the reviewed or approved catalogue JSON file |
| `LIVE` | Path to the live, proposed or newly exported catalogue JSON file |

### Options

| Option | Purpose |
|---|---|
| `--json-out PATH` | Writes the structured report to a JSON file |
| `--fail-on-drift` | Returns exit code 1 when any supported drift is detected |
| `--quiet` | Suppresses the human-readable console report |
| `-h`, `--help` | Displays command help |

### Example: generate a report

```bash
python -m mcp_catalogue_diff \
  fixtures/approved.json \
  fixtures/changed.json \
  --json-out report.json
```

### Example: use as a CI gate

```bash
python -m mcp_catalogue_diff \
  approved/catalogue.json \
  generated/catalogue.json \
  --json-out artefacts/mcp-drift-report.json \
  --fail-on-drift
```

### Example: produce JSON without console output

```bash
python -m mcp_catalogue_diff \
  approved.json \
  live.json \
  --json-out report.json \
  --quiet
```

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Comparison completed. Either no drift was found, or drift was found without `--fail-on-drift` |
| `1` | Drift was found and `--fail-on-drift` was supplied |
| `2` | Invalid input, missing file, malformed JSON or another execution error |

This makes the tool straightforward to use in GitHub Actions, Azure Pipelines, GitLab CI, Jenkins or another build system.

## Input format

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

### Validation rules

- The catalogue must be valid JSON.
- The tool collection must be an array.
- Every tool must be an object.
- Every tool must have a non-empty string `name`.
- Tool names must be unique within a catalogue.

Unknown tool fields are allowed and compared as metadata.

## How comparison works

### Canonical JSON

JSON objects are serialized with keys sorted. This avoids reporting drift when only object-key order changes.

For example, these are treated as equivalent:

```json
{"type": "object", "properties": {}}
{"properties": {}, "type": "object"}
```

### Arrays remain ordered

Array order is preserved because it can carry meaning. For example, reordering an enum or a list of examples is reported as a schema change.

### Tool order is separate

The comparator reports catalogue ordering independently from tool-definition changes.

This distinction matters because:

- A reordered catalogue may change its serialized prefix.
- A reordered catalogue does not mean the individual tools changed.
- The project does not claim that reordering necessarily causes a prompt-cache miss or behavioural change.

### Added and removed tools

Tool identity is based on the unique `name` field.

A renamed tool therefore appears as:

- One removed tool
- One added tool

This is intentional because a rename can affect clients and prompts that refer to the original name.

### Changed tools

For a tool present in both catalogues, the report classifies changes into:

- `description`
- `inputSchema`
- `metadata`

The report includes before and after hashes to support review and audit records.

## JSON report example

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

## Suggested governance workflow

### Baseline creation

- Export the catalogue from the environment you intend to approve.
- Review the tool names, descriptions, schemas and metadata.
- Store the approved file in a protected location.
- Record the catalogue hash, owner, approval reference and date.

### Proposed-change review

- Export the proposed or newly generated catalogue.
- Run MCP Catalogue Diff.
- Review added, removed and changed tools.
- Run behavioural tests for affected tools.
- Review changes that add write capability, remove constraints or broaden inputs.
- Approve the new catalogue or reject the change.
- Replace the approved baseline only after approval.

### Scheduled drift detection

A scheduled job can export the live catalogue and compare it with the approved baseline. If drift is found, the job should create a review item rather than automatically approving the new state.

The comparator does not currently perform the export step. Keep authentication and secret handling in a separate, reviewed adapter or pipeline stage.

## Risk-based review guidance

The tool does not assign a formal risk score. The following review order is a practical starting point.

### Review immediately

- A new write, delete, payment, refund, deployment or access-management tool
- A removed authorization-related parameter
- A schema change that makes a constrained field free-form
- A change from required approval input to optional input
- A tool description that broadens the stated action

### Review before the next release

- New read-only tools
- New optional parameters
- Description clarifications
- Metadata or annotation changes

### Investigate but do not infer impact

- Tool ordering changes
- Formatting-only changes
- Hash changes caused by newly added non-functional metadata

Always pair catalogue review with the business system's authorization controls. Permission to call a tool is not automatically permission to perform every business action behind it. The **Authority Matrix** experiment tests exactly that gap.

## Troubleshooting

### File not found

Confirm the path is relative to the current directory or use an absolute path.

```bash
pwd
ls fixtures
```

### Invalid JSON

Validate the file with Python:

```bash
python -m json.tool catalogue.json
```

### Duplicate tool name

Every catalogue entry needs a unique `name`. Remove the duplicate or determine whether two implementations were incorrectly published under the same identity.

### Drift reported only because order changed

The report sets `order_changed` independently. Review whether order is operationally relevant in your system. Do not automatically infer a behavioural or caching impact.

### CI returns exit code 1

That is expected when `--fail-on-drift` is supplied and drift is found. Review the generated report and decide whether to approve the change.

### CI returns exit code 2

The input was invalid or an execution error occurred. Check file paths and JSON validity first.

---

<!-- nav:footer -->
Back to [Repository README](../README.md) | [Test catalogue](../TESTS.md)

Related: [Authority Matrix](../authz_matrix/README.md)
