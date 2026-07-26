# Local operations

The money agent accepts Monarch authentication material only through a hidden
terminal prompt. Do not paste a Cookie header into Codex, another chat, a source
file, an environment variable, or a command-line argument.

## One-time setup

From this repository:

```bash
uv sync --extra dev
uv run money-agent configure-codex
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```

Do not continue if any security or tool-surface test fails.
Run `configure-codex` again after moving or cloning the repository; the MCP
command and working directory are deliberately absolute. The generator refuses
to overwrite a `.codex/config.toml` it does not own.

## Authenticate

1. Sign in at `https://app.monarch.com` in your normal browser. SSO is
   supported because the agent reuses the already-authenticated browser session.
2. Open the browser's Developer Tools, select **Network**, then reload Monarch.
3. Select a request to Monarch's GraphQL API and open **Request Headers**.
4. Copy only the value of the `Cookie` request header.
5. Immediately run:

   ```bash
   uv run money-agent auth
   ```

6. Paste the Cookie header at the hidden prompt and press Return. The command
   first proves the session can read accounts, then stores a versioned JSON
   session in macOS Keychain. It has no plaintext fallback.
7. Clear your clipboard:

   ```bash
   pbcopy </dev/null
   ```

8. Confirm safe metadata:

   ```bash
   uv run money-agent auth-status
   ```

The authentication command must report successful read access. It never prints
the Cookie header. If the authentication probe fails, nothing is stored.
`auth-status` checks only for a well-formed stored session; live validity is
confirmed by the next account or transaction read.

## Load the local MCP server

Start a new Codex task with `/Users/junekim/Documents/money` as the project
directory after authentication. Project-scoped `.codex/config.toml` starts the
local STDIO server and permits exactly these bounded tools:

- `money_check_auth`
- `money_get_status`
- `money_get_accounts`
- `money_get_transactions`
- `money_sync`
- `money_get_sync_status`
- `money_get_baseline`
- `money_get_metric_details`
- `money_get_spending_details`
- `money_get_subscription_review`
- `money_get_investment_snapshot`
- `money_get_weekly_review`
- `money_get_monthly_close`
- `money_prepare_budget_proposal`
- `money_list_proposals`
- `money_get_proposal`

`money_sync` reads Monarch and writes only to the local encrypted database. It
cannot change Monarch, but its MCP annotation correctly declares the local
write. Every other tool above is read-only.

The first useful prompt is:

> Use $money-agent to synchronize my history, inspect the sync status, then
> produce a 24-month baseline. Show its evidence header, proposed account scope,
> metric status, and data-quality warnings. Do not write to Monarch.

The current phase cannot change Monarch data, move money, or trade.

Budget preparation creates a draft only in the encrypted local proposal ledger.
It does not write a Monarch budget. Review the evidence period, scope, line
amounts, savings target, projected effect, proposal ID, and expiry before any
future approval-gated application step.

The weekly and monthly-close tools are deterministic, local-only review
wrappers. They include the latest successful sync's freshness, account-scope
status, observations, data-quality warnings, and no more than three suggested
actions. They never create or apply a Monarch change. The investment snapshot
reports included balances and potential contribution candidates; holdings,
allocation, and tax-lot analysis remain `unknown` until those source entities
are synchronized.

## Build the encrypted history

From the repository, the equivalent terminal workflow is:

```bash
uv run money-agent sync
uv run money-agent sync-status
```

The initial default covers the current partial month plus the preceding 23
calendar months. Each source page is capped, monthly windows are fetched and
re-fetched, the whole history is repeated for consistency, and publication is
atomic only after counts reconcile.

The database is `.private/money.db`, with directory mode `0700` and database
mode `0600`. SQLCipher encrypts the entire database. Its random 256-bit key uses
a separate macOS Keychain service from the Monarch browser session and is scoped
to a hash of the database's canonical path. Raw filesystem paths are not used as
Keychain labels. Ordinary SQLite, a wrong key, a missing key, a schema mismatch,
or a failed integrity check all fail closed; there is no plaintext fallback.
Keep the repository at the same canonical path after the first sync. Moving it
deliberately selects a different Keychain identity, so the existing database
will fail closed until the repository is restored to its original path.

The local-only `.private/scope_policy.json` file can hold explicit account-label
exclusions and brokerage merchant hints chosen during scope review. It is ignored
by Git. Account exclusions are applied before cash-flow and net-worth metrics;
brokerage hints create potential-transfer diagnostics only. Baselines report
`scope_overrides_active` and mark each excluded account; review the resulting
report after changing it.

`sync-status` prints only run metadata and counts. It does not expose balances,
transactions, source identifiers, database keys, or authentication material.

## Session lifecycle

Browser sessions eventually expire. If a read reports
`authentication_required`, repeat the authentication steps with a fresh Cookie
header.

To remove the stored session:

```bash
uv run money-agent clear-auth
```

The command asks for confirmation and deletes only the local Keychain entry.

## Failure behavior

- **Keychain unavailable:** access fails closed; no file fallback is created.
- **Invalid or expired Cookie header:** the live read probe fails and no session
  is stored.
- **MCP timeout or upstream schema change:** the tool returns a generic,
  sanitized error without upstream exception text.
- **Codex does not see the tools:** finish `uv sync`, authenticate, then start a
  new task from the repository so project MCP configuration reloads.

Never copy authentication material into a bug report. Reproduce failures with
synthetic data and safe status output only.
