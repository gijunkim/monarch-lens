# Local Money Agent

A local, approval-gated personal CFO for Monarch Money and Codex.

The first four milestones provide a secure, local analytical foundation:

- terminal-only Monarch authentication;
- macOS Keychain-only session storage;
- a bounded read-only Monarch adapter;
- a safe MCP facade for Codex;
- an encrypted 24-month local sync with idempotent source-state upserts; and
- deterministic cash-flow, net-worth, spending, subscription, duplicate, and
  anomaly diagnostics;
- encrypted adaptive-budget and 90-day savings draft proposals;
- deterministic weekly and monthly-close review reports; and
- no destructive or write tools.

See [BUILD_PLAN.md](BUILD_PLAN.md) for the complete architecture and roadmap.

## Current status

Phase 1 authentication and the live read-only account/transaction gate are
complete. Phase 2 encrypted-sync acceptance is also complete. Its SQLCipher
analytical store uses an independent random 256-bit key held only in macOS
Keychain. Historical synchronization is calendar-windowed, bounded, repeated
for consistency, reconciled before publication, and idempotent for normalized
source state. Phase 3 adds local, deterministic baseline and diagnostic reports;
their account scope remains deliberately provisional until you review it. A
user-owned `.private/scope_policy.json` can record explicit account exclusions
without putting account names in the repository.

The current build inventories sanitized accounts, exposes bounded transaction
reads, synchronizes up to 24 calendar months into `.private/money.db`, and
reports a versioned cash-flow savings-rate baseline, current net worth, category
spending, recurring-charge candidates, possible duplicates, and anomalies.
It deliberately withholds wealth-building rate when investment contributions or
debt principal cannot be classified, and keeps investment-account transactions
out of the default cash-flow score while retaining their balances in net worth.
Recurring brokerage transfers are surfaced only as potential contribution
candidates when the source exposes a reliable investment-side transfer; the
agent does not estimate them from a cash-side transaction alone. The investment
snapshot keeps included investment balances in net worth while explicitly
withholding holdings, allocation, and tax-lot analysis until those entities are
synchronized. Budget proposals are drafts only and require a future explicit
proposal approval before any application capability is considered. Weekly and
monthly reports are read-only local summaries with at most three suggested
actions.

## Development setup

```bash
uv sync --extra dev
uv run money-agent configure-codex
uv run money-agent sync
uv run money-agent sync-status
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```

Do not enter Monarch credentials until the security tests pass and the manual
authentication handoff says to proceed.

After verification, follow [docs/operations.md](docs/operations.md) for the
terminal-only browser-session handoff and local MCP startup.
