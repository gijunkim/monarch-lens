# Local Money Agent — Build Plan

Status: Phases 1 and 2 implemented and live encrypted-sync acceptance complete.
Phase 3's local deterministic baseline and diagnostic surface is implemented;
its account-scope review is complete. Phase 4's encrypted local proposal ledger
and draft budget engine are implemented; Phase 6's deterministic weekly and
monthly-close reports and Phase 8's read-only investment snapshot are also
implemented. No Monarch application or trade tool is enabled.

Security cutover decision (2026-07-26): path-scoped database-key identities
shipped before the first real encrypted database was created. The verified
preflight found no `.private/money.db`, so no legacy global-key migration is
needed. A hypothetical pre-cutover database fails closed rather than silently
reusing or replacing a key.

## 1. Outcome

Build a local, agent-first personal CFO for Codex that:

1. securely reads Monarch data;
2. builds a trustworthy 24-month financial baseline;
3. finds spending leaks, subscriptions, anomalies, duplicates, and classification problems;
4. tracks savings rate and wealth-building rate;
5. proposes an adaptive budget and 90-day savings target;
6. produces automated weekly reviews and monthly closes;
7. applies only explicitly approved, low-risk Monarch changes; and
8. provides investment monitoring and policy-driven recommendations without executing trades.

Version one is local-only. It does not include a public server, remote tunnel,
standalone dashboard, transfers, account changes, deletions, or trade execution.

## 2. Verified environment and starting facts

- The workspace is an empty Git repository with no commits.
- FileVault is enabled on this Mac.
- Codex, Python 3.12, `uv`, and the reviewed SQLCipher Python wheel are installed.
- Codex supports local STDIO MCP servers in project-scoped `.codex/config.toml`.
- Codex supports MCP tool allowlists and per-tool approval modes.
- Codex scheduled tasks can invoke a repository skill and run in the local project,
  but the computer and desktop app must be running for local scheduled work.
- Scheduled tasks run unattended. Any MCP tool that requires interactive approval
  must fail closed during a scheduled run.

### Upstream projects

- [robcerda/monarch-mcp-server](https://github.com/robcerda/monarch-mcp-server)
  is an alpha Python/FastMCP server with broad read and write capabilities.
- The inspected server commit is
  `ca6c1598c99a0ff1f7b7effbb2c9f518224eab44`.
- Its lockfile pins `monarchmoneycommunity` 1.4.0 even though the community library
  has continued to evolve.
- The upstream server registers all tool modules at startup, including destructive
  tools that this project must never expose.
- Its session manager can silently fall back from Keychain to a plaintext file.
  Open upstream issues document additional fallback-storage risks.
- [bradleyseanf/monarchmoneycommunity](https://github.com/bradleyseanf/monarchmoneycommunity)
  is active, but it accesses Monarch's private GraphQL API. API and authentication
  changes are therefore expected maintenance events.

These findings rule out exposing the upstream MCP server directly to Codex.

## 3. Architecture

```mermaid
flowchart LR
    C["Codex + money-agent skill"] --> M["Money-agent MCP facade"]
    M --> P["Policy and proposal engine"]
    M --> R["Deterministic reports and metrics"]
    M --> S["Encrypted local store"]
    M --> A["Hardened Monarch adapter"]
    A --> K["macOS Keychain"]
    A --> U["Pinned Monarch community client"]
    U --> MM["Monarch private API"]
    P --> A
    R --> S
```

### Boundary rules

- Codex never receives Monarch credentials.
- Authentication happens only in an interactive terminal command using `getpass`.
- The model never calculates authoritative financial metrics from raw prose or
  unstructured transaction dumps. Python code calculates and validates them.
- Codex sees high-level, bounded results and drill-down data only when requested.
- The money-agent MCP facade exposes only tools owned by this project.
- Upstream destructive tools are absent, not merely discouraged by instructions.
- Monarch remains the operational source of truth.
- The encrypted local database is the analytical and audit source of truth.

## 4. Proposed repository structure

```text
money/
├── .agents/
│   └── skills/
│       └── money-agent/
│           ├── SKILL.md
│           ├── agents/openai.yaml
│           └── references/
├── .codex/
│   └── config.toml
├── config/
│   ├── policy.example.yaml
│   └── report_thresholds.example.yaml
├── docs/
│   ├── architecture.md
│   ├── metric-contracts.md
│   ├── security.md
│   └── operations.md
├── migrations/
├── src/money_agent/
│   ├── auth/
│   ├── monarch/
│   ├── storage/
│   ├── sync/
│   ├── metrics/
│   ├── analytics/
│   ├── budgeting/
│   ├── investments/
│   ├── proposals/
│   ├── reports/
│   ├── mcp/
│   └── cli.py
├── tests/
│   ├── fixtures/
│   ├── unit/
│   ├── contract/
│   ├── integration/
│   └── security/
├── vendor/
│   └── monarch-mcp-server/
├── BUILD_PLAN.md
├── AGENTS.md
├── pyproject.toml
├── uv.lock
└── .gitignore
```

The following paths will be local-only and Git-ignored:

```text
.private/
├── money.db
├── reports/
├── exports/
└── backups/
```

## 5. Runtime components

### 5.1 Hardened Monarch adapter

Start from a locally pinned fork of the existing MCP server, but use only its
current authentication/client compatibility code.

Required hardening:

- pin the exact upstream commit;
- pin a tested `monarchmoneycommunity` release rather than using a lower-bounded
  floating dependency;
- remove plaintext credential fallback;
- refuse to start if macOS Keychain is unavailable;
- disable login, logout, and token-paste MCP tools;
- keep authentication in the terminal-only CLI;
- suppress GraphQL payload logging;
- never call the community client's pickle session persistence;
- add timeouts, bounded retries, pagination limits, and explicit schema errors; and
- add sanitized contract fixtures for upstream API-drift tests.

### 5.2 Money-agent MCP facade

Expose high-level tools rather than upstream primitives.

Read-only with respect to Monarch:

- `money_sync`
- `money_get_baseline`
- `money_get_weekly_review`
- `money_get_monthly_close`
- `money_get_metric_details`
- `money_get_spending_details`
- `money_get_subscription_review`
- `money_get_investment_snapshot`
- `money_list_proposals`
- `money_get_proposal`
- `money_get_sync_status`

Approval-gated Monarch writes:

- `money_apply_category_proposal`
- `money_apply_tag_proposal`
- `money_apply_rule_proposal`
- `money_apply_budget_proposal`

Never expose:

- transaction, rule, account, category, or tag deletion;
- arbitrary transaction creation or amount/date edits;
- account refresh by unattended automation;
- account creation, deletion, or balance-history uploads;
- receipt or attachment uploads;
- transfers; or
- brokerage trade execution.

### 5.3 Codex configuration

Use project-scoped `.codex/config.toml` so Monarch access exists only in this
trusted repository.

Configuration policy:

- STDIO server with an absolute command path and project working directory;
- `required = true`;
- explicit `enabled_tools`;
- read/report tools set to approval mode `approve`;
- all proposal-application tools set to approval mode `prompt`;
- no secrets in TOML or environment variables; and
- conservative startup and tool timeouts.

This creates two independent protections:

1. the server does not implement destructive tools; and
2. Codex configuration permits only the intended facade tools.

## 6. Encrypted storage

### 6.1 Encryption design

- Use SQLCipher for whole-database encryption if the Python 3.12 integration spike
  succeeds.
- Generate a random 256-bit database key.
- Store the key in macOS Keychain under a separate service identity from the
  Monarch session.
- Pass the key to SQLCipher as raw key material, never as a hard-coded passphrase.
- Verify encryption after database creation and in security tests.
- Keep FileVault enabled as the outer disk-encryption layer.

Acceptance checks:

- the database cannot be opened by ordinary SQLite;
- its header is not `SQLite format 3`;
- a wrong key fails;
- key rotation succeeds on a test database;
- no key or Monarch token appears in process logs, Git, reports, or fixtures.

If the SQLCipher Python binding is not reliable on this exact macOS/Python build,
stop the milestone and choose a reviewed alternative before storing real data.
Do not temporarily fall back to plaintext.

### 6.2 Core tables

Identity and sync:

- `schema_migrations`
- `sync_runs`
- `source_records`
- `data_quality_issues`

Financial source data:

- `accounts`
- `account_balance_snapshots`
- `transactions`
- `transaction_versions`
- `categories`
- `category_groups`
- `tags`
- `transaction_tags`
- `budgets`
- `holdings`
- `recurring_streams`
- `transaction_rules`

Personal analytical data:

- `transaction_overrides`
- `period_metrics`
- `anomalies`
- `subscriptions`
- `goals`
- `sinking_funds`
- `budget_models`
- `budget_lines`

Control and audit:

- `proposals`
- `proposal_items`
- `approvals`
- `write_audit`
- `report_runs`

Raw API payloads should not be retained by default. Keep normalized fields plus a
source hash and source timestamp. Store a raw payload only when needed to diagnose
an API contract change, and require an explicit diagnostic mode with short retention.

## 7. Metric contracts

Every metric must declare:

- date range;
- included and excluded account IDs;
- income definition;
- transfer treatment;
- pending-transaction treatment;
- data-quality warnings;
- formula version; and
- last successful sync.

### 7.1 Cash-flow savings rate

Primary behavioral score:

```text
(net income - non-transfer consumption expenses) / net income
```

Rules:

- exclude internal transfers;
- exclude market gains and losses;
- exclude reimbursements from income and offset them against the related expense
  when a reliable match exists;
- count payer-bears-the-cost shared purchases as the user's spending;
- separate refunds from income;
- report pending transactions separately until posted; and
- show `unknown` rather than a false percentage when income classification is
  materially incomplete.

### 7.2 Wealth-building rate

Destination-based score:

```text
(net liquid saving + net investment contributions + debt principal paid)
/ net income
```

Rules:

- exclude market gains and losses;
- exclude new borrowing;
- distinguish principal from interest when data supports it;
- flag unsupported principal calculations instead of estimating silently; and
- reconcile the direct-flow result against the cash-flow residual, explaining
  material timing or classification differences.

### 7.3 Net worth

- Use included account balances at a consistent observation time.
- Separate contributions, debt paydown, and market/valuation effects where possible.
- Report stale accounts and missing account history.
- Never imply that a one-period market gain is a savings achievement.

Metric formulas require unit tests with synthetic ledgers before real-data use.

## 8. Analytical workflows

### 8.1 Initial 24-month baseline

1. Authenticate manually.
2. Enumerate accounts and let the user confirm the included set.
3. Fetch 24 months of transactions using bounded pagination.
4. Fetch categories, tags, budgets, balances, holdings, recurring streams, and rules.
5. Normalize and idempotently upsert.
6. Run data-quality checks.
7. Detect transfers, refunds, reimbursements, pending items, and duplicates.
8. Calculate monthly metrics, weighting recent 12-month behavior more heavily in
   recommendations without deleting older history.
9. Generate the diagnostic report.
10. Stop for user review before any Monarch write tool is enabled.

The diagnostic report includes:

- account and data-quality inventory;
- income and spending trends;
- savings and wealth-building baselines;
- recurring charges and possible subscriptions;
- likely duplicates;
- unusual merchants and category drift;
- fixed versus variable spending;
- irregular-expense candidates for sinking funds;
- debt and cash-buffer observations;
- investment allocation snapshot;
- net-worth trend and drivers; and
- no more than three recommended first actions.

### 8.2 Adaptive budget

The budget model contains:

1. fixed obligations;
2. sinking funds for irregular but expected costs;
3. an approved savings allocation; and
4. one flexible discretionary pool.

The first 90-day target is derived from the verified baseline. It must be modest,
explicitly approved, and adjustable when actual life circumstances change.

Budget proposals include:

- current amount;
- proposed amount;
- evidence period;
- projected savings-rate effect;
- confidence;
- known tradeoff;
- whether the change affects only the current month; and
- expiry date.

Default all initial Monarch budget writes to the current month only.
Do not use `apply_to_future` until the user has completed at least one monthly close.

### 8.3 Shared-purchase policy

- The analysis is individual, not household-level.
- A purchase paid by the user counts as the user's spending unless an actual
  reimbursement exists.
- A `shared_benefit` label provides context without creating a fictitious receivable.
- Reimbursable transactions and received reimbursements can be explicitly paired.
- Do not estimate the fiancée's income, assets, liabilities, or spending.

### 8.4 Investment oversight

Version one:

- holdings and account-allocation snapshot;
- contribution trend;
- concentration and diversification observations;
- account fees when available;
- progress against the capital-allocation framework; and
- no trade recommendations that depend on unverified tax lots or cost basis.

Post-version-one:

- collect goals, time horizons, risk tolerance, tax constraints, and employer-plan details;
- define an approved investment policy statement;
- recommend contributions and rebalancing against that policy; and
- continue to require explicit approval outside the system for every trade.

## 9. Proposal and write protocol

Proposal states:

```text
draft -> presented -> approved -> applying -> verified
                              \-> failed
draft/presented -> expired
```

Every proposal stores:

- immutable proposal ID;
- exact target object and pre-change value;
- proposed value;
- rationale and evidence;
- expected financial effect;
- creation and expiry timestamps;
- approving user action;
- upstream request/response hashes; and
- verification result.

Write sequence:

1. Present the exact diff.
2. Obtain explicit approval for named proposal IDs.
3. Re-read current Monarch state.
4. Reject the write if the precondition has changed.
5. Apply one change.
6. Re-read and verify.
7. Append the audit record.
8. Stop the batch on the first failure and report partial completion.

No approval may be inferred from silence, prior approvals, or approval of a report.

## 10. Reports and accountability

### Weekly review

Schedule: Sunday, 6:00 PM America/New_York.

Contents:

1. month-to-date savings and wealth-building rates;
2. end-of-month projection;
3. spending pace versus adaptive budget;
4. material anomalies and new recurring charges;
5. pending classification work;
6. at most three recommended actions; and
7. links or IDs for any proposals requiring interactive review.

### Monthly close

Schedule: first Sunday after month-end, 6:00 PM America/New_York.

Contents:

1. closed-period metrics and reconciliation;
2. budget variance and explanation;
3. net-worth drivers;
4. subscription and anomaly review;
5. sinking-fund adjustments;
6. next-month budget proposal;
7. savings-target progression decision; and
8. investment-monitoring summary.

Tone: direct, quantitative, non-moralizing, and explicit about uncertainty.

Reports saved locally are redacted, owner-readable only, and Git-ignored. Account
numbers, tokens, full raw payloads, and unnecessary transaction identifiers are omitted.

## 11. Repository skill

Create `.agents/skills/money-agent/SKILL.md` to own the personal-CFO workflow.

The skill will require Codex to:

- sync before making time-sensitive claims;
- use deterministic metric/report tools;
- state dates, formulas, and data-quality caveats;
- give at most three actions in weekly reports;
- distinguish observations, projections, and recommendations;
- never request or display credentials;
- never call an approval-gated tool from a scheduled review;
- preview and confirm every low-risk write interactively;
- avoid trades, transfers, account changes, and destructive operations; and
- disclose when the private Monarch API has drifted or data is incomplete.

The scheduled-task prompts should explicitly invoke `$money-agent`.

## 12. Scheduled-task design

Create two standalone local-project scheduled tasks only after their prompts pass
manual rehearsal:

### Weekly

```text
RRULE:FREQ=WEEKLY;BYDAY=SU;BYHOUR=18;BYMINUTE=0
```

### Monthly

```text
RRULE:FREQ=MONTHLY;BYDAY=SU;BYSETPOS=1;BYHOUR=18;BYMINUTE=0
```

Use the America/New_York timezone in the scheduler.

Automation guardrails:

- run in the local project, not a disposable worktree, because the encrypted
  analytical history is shared state;
- use workspace-write rather than full filesystem access;
- permit only read/report MCP tools;
- write only to `.private/`;
- never attempt approval-gated Monarch tools;
- show a reconnect notice when authentication expires;
- fail visibly if Keychain, SQLCipher, the database, or required MCP startup fails;
- test the exact task prompts manually before scheduling; and
- inspect the first three runs before considering the automation stable.

## 13. Testing strategy

### Unit tests

- transfer and reimbursement classification;
- pending and posted transaction behavior;
- savings-rate and wealth-building formulas;
- monthly boundary and timezone behavior;
- anomaly and subscription detection;
- adaptive-budget calculations;
- proposal state transitions;
- report limits and redaction.

### Contract tests

- sanitized Monarch response fixtures;
- required fields and tolerated optional fields;
- pagination;
- API error normalization;
- upstream method signatures used by the adapter;
- tool schemas and structured outputs.

### Integration tests

- terminal auth writes only to Keychain;
- sync is idempotent;
- interrupted sync resumes safely;
- MCP facade lists only approved tools;
- proposal application performs precondition and postcondition reads;
- partial batch failure stops subsequent writes;
- scheduled-report workflow cannot reach write tools.

### Security tests

- Keychain unavailable means hard failure;
- no plaintext token fallback exists;
- ordinary SQLite cannot open the database;
- wrong database key fails;
- logs contain no cookie, token, account number, or raw GraphQL response;
- fixture and report redaction;
- Git secret scan;
- destructive upstream tools are absent from the MCP tool list;
- scheduled mode rejects approval-gated tools.

### Live smoke tests

Run manually with the user's Monarch account:

1. authenticate;
2. list account aliases and balances;
3. fetch a short transaction window;
4. run a full 24-month sync;
5. verify counts against Monarch;
6. generate the baseline;
7. create a harmless current-month budget proposal;
8. approve one controlled change;
9. verify it in Monarch; and
10. restore the original value through another approved proposal.

Never put live data in test fixtures.

## 14. Build phases and gates

### Phase 0 — Project and dependency foundation

Deliver:

- Python 3.12 managed through `uv`;
- pinned dependencies and reproducible lockfile;
- repository structure, `.gitignore`, `AGENTS.md`, formatting, typing, and test config;
- upstream license inventory and pinned fork provenance.

Gate:

- clean install in a new temporary environment;
- upstream and local unit tests pass;
- no secrets or private data exist.

### Phase 1 — Secure read-only vertical slice

Deliver:

- terminal-only authentication;
- Keychain hard-fail policy;
- hardened Monarch adapter;
- read-only money-agent MCP facade;
- project-scoped Codex configuration;
- account and recent-transaction smoke path.

Gate:

- Codex can answer a bounded account/transaction question;
- credentials never enter Codex or disk plaintext;
- only approved read tools appear.

### Phase 2 — Encrypted analytical store and sync

Deliver:

- SQLCipher spike and selected binding;
- migrations and Keychain database key;
- idempotent 24-month sync;
- data-quality and reconciliation checks.

Gate:

- encrypted storage tests pass;
- two consecutive syncs produce no unintended duplicates;
- source counts reconcile within documented limits.

### Phase 3 — Baseline and diagnostics

Deliver:

- metric contracts;
- cash-flow savings and net-worth calculations with explicit `unknown` states
  when flow, investment-contribution, or debt-principal classification is not
  supported; investment account balances remain in net worth while their
  transactions stay out of the default cash-flow score until classified;
- subscription, duplicate, anomaly, and category-quality detection;
- private account-scope overrides and potential investment-transfer diagnostics;
- initial diagnostic report.

Gate:

- synthetic-ledger tests pass;
- user reviews account scope, category assumptions, and baseline;
- no write tool is enabled before this review.

### Phase 4 — Adaptive budget and proposals

Deliver:

- fixed/sinking/savings/flexible budget model;
- 90-day target proposal;
- budget, category, tag, and rule proposal generation;
- proposal state machine and audit schema.

Current implementation status: deterministic local draft generation, encrypted
proposal persistence, immutable hashes, and state transitions are live. Monarch
budget application remains deferred to the explicit approval-gated write phase.

Gate:

- every proposal has an exact diff and financial rationale;
- no proposal can apply without an approval record.

### Phase 5 — Approval-gated Monarch writes

Deliver:

- apply-and-verify tools for category, tag, rule, and budget proposals;
- precondition checks, idempotency, stop-on-failure behavior, and audit log;
- Codex per-tool approval configuration.

Gate:

- controlled live write/verify/restore test succeeds;
- deletes and broad transaction/account mutations remain absent.

### Phase 6 — Money-agent skill and reports

Deliver:

- repository skill;
- weekly and monthly deterministic report generators;
- direct/non-moralizing recommendation rules;
- redacted local report artifacts.

Gate:

- three manual weekly rehearsals and one monthly-close rehearsal are useful,
  concise, numerically reproducible, and contain at most three actions.

Current implementation status: the repository skill, report contracts, and
encrypted-local weekly/monthly-close report generators are live. The MCP tools
are read-only; they expose the latest successful sync's scope, observations,
warnings, and at most three review actions.

### Phase 7 — Scheduled operation

Deliver:

- weekly and monthly scheduled tasks;
- reconnect and failure notices;
- operations guide for inspect, export, rotate keys, back up, and purge.

Gate:

- first three scheduled runs reviewed;
- unattended runs cannot invoke write tools;
- expected reports appear with correct timezone and period boundaries.

### Phase 8 — Investment-policy extension

Deliver after version one:

- goal and risk intake;
- investment policy statement;
- contribution and rebalance recommendations;
- concentration, diversification, fee, and progress monitoring.

Gate:

- recommendations cite the approved policy and available data;
- tax-lot or cost-basis uncertainty is explicit;
- no trade execution capability exists.

Current implementation status: the read-only investment snapshot is live. It
keeps included investment-account balances in net worth, excludes them from
default cash-flow review, and reports potential Fidelity contribution
candidates. Holdings, allocation, tax-lot analysis, and policy-level
recommendations remain explicitly unknown until their source entities and user
policy inputs are available.

## 15. Version-one cutoff

Version one is complete at the end of Phase 7 when:

- the baseline is trusted;
- the adaptive budget and 90-day target are approved;
- low-risk proposals can be safely applied and audited;
- weekly and monthly reports run automatically;
- an investment snapshot is included; and
- all security tests and live smoke gates pass.

Investment-policy management is the first post-version-one extension.

## 16. Main risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Monarch private API changes | Pinned dependency, adapter boundary, contract fixtures, clear drift errors |
| Session-cookie exposure | Keychain-only auth, terminal intake, no plaintext fallback |
| Destructive MCP capability | Safety facade, absent destructive tools, Codex allowlist |
| Incorrect financial metrics | Versioned formulas, synthetic-ledger tests, reconciliation and caveats |
| Transfer/reimbursement misclassification | Deterministic rules plus explicit user overrides |
| Large raw data sent to the model | Normalize locally; expose bounded summaries and drill-downs |
| Scheduled write attempt | Per-tool prompts plus unattended fail-closed behavior |
| SQLCipher driver instability | Dedicated Phase 2 spike; no plaintext temporary fallback |
| Stale or missing linked accounts | Sync freshness and data-quality warnings on every report |
| Advice exceeds available evidence | Separate observation, projection, and recommendation; cite uncertainty |

## 17. First implementation milestone

Start with **Phase 1: secure read-only vertical slice**, preceded by the minimum
Phase 0 bootstrap.

The first milestone should end with one demonstrable outcome:

> In this trusted repository, Codex can use a local MCP tool to retrieve a
> bounded, redacted list of Monarch accounts and a short recent-transaction
> window, while the Monarch session exists only in macOS Keychain and no write
> or destructive tool is present.

Do not build analytics, budgets, automations, or investment features until that
vertical slice passes its security gate.

## 18. Current official references

- [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp)
- [Codex scheduled tasks](https://learn.chatgpt.com/docs/automations)
- [Codex skills](https://learn.chatgpt.com/docs/build-skills)
- [Monarch MCP server](https://github.com/robcerda/monarch-mcp-server)
- [Monarch Money Community client](https://github.com/bradleyseanf/monarchmoneycommunity)
- [SQLCipher documentation](https://www.zetetic.net/sqlcipher/documentation/)
