# Local operations

Authenticate only through the terminal CLI. Do not paste a Cookie header into Codex, another chat, a source
file, an environment variable, or a command-line argument.

## One-time setup

Follow the [quick start](../README.md#quick-start) on macOS. Run commands
from the repository root. The session is shared across checkouts under the same
macOS user, while the database key is specific to its path. Use one Monarch
account per macOS user. Switching sessions does not clear existing history.
If you upgraded in place, regenerate your client configuration and keep the
existing ledger where it is. Sign in only if your session is missing or expired.

## Authenticate

Run `uv run monarch-lens auth --login` from a terminal for direct login.
Enter email, password and an optional current MFA/TOTP code at the hidden
prompts. Leave the code blank if MFA is disabled. A challenge uses trusted-device
authentication. The client disables both saved-session loading and saving.
Only a verified token and optional device UUID go into versioned Keychain JSON.
A successful login replaces the stored session in the same Keychain entry.

### Google SSO on macOS (recommended browser flow)

Use `uv run monarch-lens auth --clipboard` (or `-c`) to bypass the 1,024-byte
terminal paste limit. Pause clipboard history or sync before copying secrets.
Clearing the current clipboard cannot erase copies retained elsewhere.

1. Sign in at `https://app.monarch.com` in your normal browser. SSO is
   supported because Monarch Lens reuses the already-authenticated browser session.
2. Open the browser's Developer Tools, select **Network**, then reload Monarch.
3. Select a request to Monarch's GraphQL API and open **Request Headers**.
4. Prepare this command in Terminal **without pressing Return yet**.

   ```bash
   uv run monarch-lens auth --clipboard
   ```

5. Copy only the value of the `Cookie` request header. Return to Terminal and
   press Return. The CLI reads the clipboard and immediately tries to clear it,
   even if reading fails. If you don't see `Clipboard cleared.`, run
   `/usr/bin/pbcopy </dev/null` yourself.
6. Check that the command verified account access and saved the session only
   in macOS Keychain. There is no plaintext fallback. Confirm safe metadata.

   ```bash
   uv run monarch-lens auth-status
   ```

For short headers, `uv run monarch-lens auth` still offers a hidden prompt.
For a trusted pipe, `uv run monarch-lens auth --stdin` refuses terminal input.
Neither alternative clears the clipboard. Choose only one input mode.

The authentication command must report successful read access. It never prints
the Cookie header. If the authentication probe fails, nothing is stored.
`auth-status` checks only for a well-formed stored session. Live validity is
confirmed by the next account or transaction read.

## Load the local MCP server

From the checkout, run the command for the client you use.

| Client | Command | Workspace configuration |
| --- | --- | --- |
| Codex | `uv run monarch-lens configure-codex` | `.codex/config.toml` |
| Antigravity | `uv run monarch-lens configure-antigravity` | `.agents/mcp_config.json` |

Both configurations use the `monarch_lens` server key, the absolute checkout
directory, and the same [27-tool allowlist](../src/monarch_lens/mcp/registry.py).
Codex prompts for the two operations that change local financial data. The
Antigravity configuration uses the [workspace MCP format](https://antigravity.google/docs/cli/mcp/).
The generators refuse symlinked destinations and unmanaged files. Restart the
client after updating its configuration.

Check `monarch_get_status` for the read-only mode and `monarch_get_sync_status`
for the last successful snapshot. Ask for synchronization explicitly when
fresh data is needed. A failed latest run means older evidence may be stale.

| Question | Tools |
| --- | --- |
| Is a well-formed session stored? | `monarch_check_auth`, `monarch_get_status` |
| What is in Monarch now? | `monarch_get_accounts`, `monarch_get_transactions` |
| What data is available locally? | `monarch_get_sync_status`, `monarch_sync` |
| How are cash flow and net worth calculated? | `monarch_get_baseline`, `monarch_get_metric_details` |
| Where did money go? | `monarch_get_spending_details`, `monarch_get_subscription_review` |
| How did the last week or closed month look? | `monarch_get_weekly_review`, `monarch_get_monthly_close` |
| What holdings and potential contributions are included? | `monarch_get_investment_snapshot` |
| What budget could fit? | `monarch_prepare_budget_proposal`, `monarch_list_proposals`, `monarch_get_proposal` |

## Build the encrypted history

From the repository root, run

```bash
uv run monarch-lens sync
uv run monarch-lens sync-status
```

The initial default covers the current partial month plus the preceding 23
calendar months. It also fetches one bounded current holdings snapshot for each
active investment account. Each source page is capped, monthly transaction
windows are fetched and re-fetched, and publication is atomic only after
account, category, holding, and transaction counts reconcile.

Sync reads all monthly transaction windows twice and rejects an unstable
range. A short refresh retains earlier contiguous successful coverage up to
the 24-month query limit. Gaps and failed runs never extend coverage. The
latest run's requested dates remain distinct from the report's evidence dates.

## Reading the reports

- Weekly reviews cover seven inclusive days ending at the successful sync
  date. Monthly close covers the preceding calendar month. Incomplete coverage
  yields `unknown` with `period_not_covered`. The separate budget projection
  identifies its own evidence window.
- Consumption is gross posted expenses less posted credits in expense
  categories. A net credit can make a category negative. Pending, hidden,
  transfer, and out-of-scope entries do not affect consumption.
- Savings rate equals income less consumption, divided by income. Savings and
  budget recommendations are withheld for nonpositive income or unresolved
  flows above 5% of income plus nonnegative net consumption.
- Net worth adds signed asset balances and subtracts signed debt balances.
  Overdrafts reduce assets. A credit balance on a liability increases net worth.
- Matched equal-amount brokerage legs within one calendar day count once.
  Contribution candidates remain provisional. Wealth-building rate and
  tax-lot analysis remain unknown.
- Budget lines use exact increments. Negative observed averages remain
  visible with proposed spending floored at zero. The last line combines
  any overflow after individual rounding. Only budget proposals are visible.
  Historical schema-4 records remain in place and cannot trigger a write.

## Additional reads

Dates use inclusive `YYYY-MM-DD` pairs. Only search and inventory return a
top-level page. Other new tools return a `report`. Local reads use the last
successful snapshot, with up to 24 contiguous months available. Check
`monarch_get_sync_status` before interpreting old or incomplete evidence.

| Tool | Behavior |
| --- | --- |
| `monarch_search_transactions` | Defaults to local. Filter by `search` (merchant or statement), `account`, `category`, `tag`, `is_pending`, `is_recurring`, `needs_review` and dates. Local text matches are case-insensitive substrings. Follow `next_offset` with the same filters. Both modes return opaque references. |
| `monarch_get_transactions` | Live inventory retains its original identifiers. Both transaction tools accept `offset` from zero, `limit` from 1 to 100 (default 50) and `search`. Live search resolves label filters before requesting a page. |
| `monarch_get_cashflow` | Supply dates or `months` from 1 to 24. Local defaults to 12 months and rejects dates outside coverage. Local expenses are gross expenses less credits. Live defaults to the current month through today and preserves upstream signs and savings rate. |
| `monarch_get_budgets` | Live planned amounts, actuals, remaining amounts and previous rollovers. At most 200 detail rows and 24 monthly totals. Category, group and flex views may overlap. |
| `monarch_get_net_worth_history` | Live daily balances. Start, end, high, low, change and percentage describe the latest 366 points returned in chronological order. Change percent uses the absolute starting balance and is null at zero. |
| `monarch_get_account_history` | Supply one exact case-insensitive unique `account_label` or one `account_id`. The signed history is date-filtered locally after a live read, with the same 366-point bound. |
| `monarch_get_recurring` | Local defaults to 12 months. Native recurring posted charges use median spacing for cadence and mean charge times periods per year for annualized cost. Price change compares the last charge to the prior median. Live uses dates and returns up to 100 streams and 100 occurrences. |
| `monarch_get_tags` | Up to 100 names with local transaction counts or live tag metadata. |
| `monarch_get_diagnostics` | Local evidence for signed same-account, date, merchant and amount duplicates, charges above three times the merchant median with at least five observations, expense offsets and unclassified flows. Defaults to 12 months and 25 items per finding, bounded at 24 months and 50 items. |
| `monarch_get_spending_details` | Set `group_by` to `category` (default), `merchant` or `brief_bucket`. The last option uses Brief mappings and exclusions. |

Only search, cash flow, recurring and tags accept `source="live"`. Those four
default to `source="local"` and never fall back to a network read. Search and
diagnostics preserve signed source amounts. The opaque reference lets you
compare entries without exposing source identifiers.

## Personal policies

All three files are optional. For example, after your first sync, copy the
goals template once, then edit the private copy to match your account labels.

```sh
mkdir -p -m 700 .private/policies
cp -n config/goals.example.json .private/policies/goals.json
chmod 600 .private/policies/goals.json
```

Policy files are plain text outside the encrypted ledger. Leave the public
templates unchanged. Keep your edited copies under the
ignored `.private/policies/` directory, remove `.example` from each filename
and restrict access to your account. Version 1 uses strict JSON. Use decimal
strings for money. Files must be single-link regular files up to 64 KiB.
Symlinks, duplicate fields, extra keys and invalid amounts fail closed.
Absent policies yield `status="unconfigured"` and do not initiate a sync.

- [brief_policy.json](../config/brief_policy.example.json) drives
  `monarch_get_brief`. The optional `month` uses `YYYY-MM` and defaults to the
  last successful sync month. Posted expense credits reduce spending. Map
  category names with `monarch`, and list exclusions in `excluded` and
  `excluded_accounts`. Unmapped spending goes to `one_offs`. The plan includes
  one-offs. Core spend excludes them. Remaining equals plan less total spending.
  Safe to spend floors remaining at zero. The pace projection multiplies net
  spending by calendar days in the month divided by elapsed days. Reserve
  balances come from the latest snapshot, even for a historical month.
  Rent matches merchant text and exact category within the payment window.
  Positive reimbursement candidates use configured keywords in their own
  window. Missing or partial alerts wait for the window to close. A gap means
  `not_seen_in_monarch`. A match alone cannot establish the payment purpose.
  Renewals surface when a renewal or decision date falls within the lookahead.
- [goals.json](../config/goals.example.json) drives `monarch_get_goals`.
  Use a unique asset account label for dedicated funds. Tag names match
  exactly and merchant keywords match substrings, both case-insensitively.
  Matched expense credits reduce paid spending. Use item-level `paid_usd`
  only on goals without transaction matching to avoid double counting.
  Supply `target_usd` or complete USD quotes. Foreign quotes stay in the
  original currency. Incomplete targets remain partial or unknown. Remaining
  funding subtracts balance and paid spending, floored at zero. A future
  deadline divides remaining funding by calendar months until due, at least
  one, rounded up to cents. Overdue or absent deadlines omit that figure.
- [card_benefits.json](../config/card_benefits.example.json) drives
  `monarch_get_card_benefits`. Each rule names one card and an inclusive
  period. Posted credits and charges match separate keyword lists.
  `verified_from_transactions` reports observed matches and at most 25
  evidence rows. A charge alone cannot verify a credit. Notes remain separate
  under `manual_attestation`. Check account resolution and period coverage.

### Export a spending brief

```bash
uv run monarch-lens brief-page-data
uv run monarch-lens brief-page-data --month 2030-03 --policy .private/policies/brief_policy.json --pretty
```

This local command reads the encrypted ledger and the selected Brief policy.
It prints exactly four TypeScript declarations in order, `CFO`, `RENEWALS`,
`TXNS` and `BRIEF`. The optional pretty flag adds spacing within each line.
Items use positive spending and negative offsets. Exit 0 means category
totals and item sums agree. Exit 3 indicates a mismatch. Discard that output.
An unavailable policy, invalid month or missing snapshot exits 1. Keep all
page data out of Git and logs.

## Storage and scope

The database is `.private/money.db`, with directory mode `0700` and database
mode `0600`. SQLCipher encrypts the entire database. Its random 256-bit key uses
a separate macOS Keychain service from the Monarch session and is scoped
to a hash of the database's canonical path. Raw filesystem paths are not used as
Keychain labels. Ordinary SQLite, a wrong key, a missing key, a schema mismatch,
or a failed integrity check all fail closed. There is no plaintext fallback.
Keep the repository at the same canonical path after the first sync. Moving it
deliberately selects a different Keychain identity, so the existing database
will fail closed until the repository is restored to its original path.

The local-only `.private/scope_policy.json` file can hold explicit account-label
exclusions and brokerage merchant hints chosen during scope review. It is ignored
by Git. Account exclusions are applied before cash-flow and net-worth metrics.
Brokerage hints create potential-transfer diagnostics only. Baselines report
`scope_overrides_active` and mark each excluded account. Review the resulting
report after changing it.

`sync-status` prints only run metadata and counts. It does not expose balances,
transactions, source identifiers, database keys, or authentication material.

## Session lifecycle

Sessions eventually expire. If a read reports
`authentication_required`, repeat terminal login or repeat the browser flow with a fresh Cookie header.

Use the following command to remove the stored session.

```bash
uv run monarch-lens clear-auth
```

The command asks for confirmation and removes the shared session from Keychain.
The encrypted ledger, its key, and your policy files remain in place.

## Failure behavior

A Keychain failure stops access. No file fallback is created. An expired
session requires terminal authentication. Timeout and schema errors return
sanitized diagnostics. If a client cannot see the tools, verify its workspace
configuration and start a new session. Never copy authentication material or
financial records into a bug report. Use synthetic data.
