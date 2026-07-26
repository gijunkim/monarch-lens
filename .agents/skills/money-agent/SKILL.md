---
name: money-agent
description: Operate a local, safety-gated personal CFO through the repository's Monarch Money MCP facade. Use when Codex needs to sync or analyze Monarch accounts and transactions, diagnose spending or subscriptions, calculate savings, wealth-building, cash-flow, or net-worth metrics, prepare weekly financial reviews or monthly closes, create budgets, sinking funds, or 90-day savings targets, monitor investments, or preview and apply approved low-risk category, tag, rule, or budget proposals.
---

# Money Agent

Operate only through the repository's bounded money-agent MCP facade. Treat
financial safety, reproducibility, and auditability as part of every answer.

## Run the workflow

1. Treat a direct user request in a Codex task as interactive. Treat an
   automation-triggered run as scheduled. If the context does not establish the
   mode, remain read-only.
2. Inspect `money_get_status` and the available tool surface before selecting a
   workflow.
3. For the first comprehensive request, select the initial baseline. Use a
   weekly review only for an established weekly cadence and a monthly close only
   for a completed calendar month.
4. Before making a time-sensitive analytical claim, call `money_sync`, then inspect
   `money_get_sync_status`. If sync fails, report the last successful sync and do
   not present stale results as current.
5. Use the purpose-built deterministic tool: baseline, weekly review, monthly
   close, metric details, spending details, subscription review, investment
   snapshot, or proposal inspection. Do not calculate authoritative metrics from
   prose or raw transaction dumps.
6. Present the tool's date range, formula and version, freshness, account scope,
   and data-quality warnings. Label observations, projections, and
   recommendations distinctly.
7. If data is incomplete, stale, internally unreconciled, or incompatible because
   Monarch's private API drifted, disclose it and narrow or withhold the claim.

Read [report-contracts.md](references/report-contracts.md) before producing a
baseline, weekly review, monthly close, budget recommendation, savings analysis,
or investment-monitoring report.

## Use the Phase 1 read-only inventory

When the facade exposes only `money_check_auth`, `money_get_status`,
`money_get_accounts`, and `money_get_transactions`, the analytical engine is not
implemented yet. Acknowledge that limitation instead of treating the full
workflow as broken.

1. Use `money_get_status` as the primary mode and stored-session check. Use
   `money_check_auth` only when status is unavailable, returns an error, or the
   user explicitly asks for an authentication check. These metadata checks do
   not prove that an unexpired session still works; a successful account or
   transaction read verifies live validity for that read. If a session is
   absent or a read returns `authentication_required`, direct the user to
   `uv run money-agent auth`; never accept the Cookie header yourself.
2. Retrieve the bounded account inventory. For transactions, use both endpoints
   of an explicit inclusive `YYYY-MM-DD` range and request no more than 100
   records.
3. Label the result `Phase 1 read-only inventory`, state that source freshness is
   unknown, and report truncation or incomplete coverage.
4. Present direct source fields only. You may point out explicit data-quality
   flags such as a missing category or `needs_review=true`.
5. Do not aggregate balances, infer a credit-balance sign convention, calculate
   cash flow or any personal-finance metric, detect a subscription, project a
   budget, or recommend a savings or investment action from this raw slice.

If the user requested a full financial review, explain that deterministic sync
and analytics arrive in later phases, then offer the safe inventory as the
currently available result.

## Use the Phase 2 encrypted sync foundation

When the facade additionally exposes `money_sync` and
`money_get_sync_status`, but no deterministic baseline or report tools, the
encrypted analytical store exists but financial metrics do not.

1. For a time-sensitive request, call `money_sync`, then inspect
   `money_get_sync_status`.
2. Report only the inclusive calendar scope, successful or failed state, source
   counts, inserted/updated/unchanged/missing counts, reconciliation flags,
   freshness timestamp, and bounded data-quality issue codes.
3. Treat a failed latest run as stale. State the last successful run when one
   exists.
4. Do not calculate savings, cash flow, net worth, subscriptions, category
   totals, budgets, or investment recommendations from the encrypted source
   tables or sync counts. Those require the Phase 3 deterministic report tools.
5. Do not bypass the facade with SQL, direct database access, raw community
   client calls, or prompt-side transaction aggregation.

## Use the Phase 3 deterministic baseline and diagnostics

When the facade exposes `money_get_baseline`, `money_get_metric_details`,
`money_get_spending_details`, and `money_get_subscription_review`, use them for
financial analysis rather than the Phase 1 or Phase 2 inventory workflows.

1. For a current report, call `money_sync`, inspect `money_get_sync_status`,
   then call the narrowest report tool that answers the request. Sync and every
   report remain read-only with respect to Monarch.
2. For a first review, call `money_get_baseline` for up to 24 months. It returns
   the proposed account scope, cash-flow savings rate, net worth, monthly cash
   flow, and bounded diagnostic counts. Stop for scope and category review
   before proposing any budget or write.
3. Use `money_get_spending_details` for category totals and
   `money_get_subscription_review` for native-recurring, cadence-qualified
   candidates. Treat every result as provisional while account scope review is
   required.
4. Preserve a metric's reported `unknown` status. In particular, do not invent
   wealth-building, investment-contribution, debt-principal, refund, or
   reimbursement values when the deterministic engine has not classified them.
5. State the evidence header from the report: as-of timestamp, inclusive period,
   formula version, proposed scope, and data-quality warnings. The current
   cash-flow contract treats ordinary Monarch income as positive and expenses as
   negative; opposite-sign entries are excluded as review candidates, and the
   savings rate is withheld if unresolved flow is material. Investment accounts
   remain in default net worth but are excluded from default cash flow until
   investment flows can be classified deterministically. A private local scope
   policy may exclude accounts the user says are not part of their finances;
   confirm that the report shows the override before relying on the totals.
6. Treat recurring transfers to a brokerage as investment-contribution candidates
   only when the deterministic report identifies them. If the source does not
   expose a reliable destination or transfer pair, keep wealth-building `unknown`
   and record the classification gap for investment monitoring.
7. Do not query the encrypted database, use the upstream client, or perform
   prompt-side aggregation to supplement these reports.

## Use the Phase 4 adaptive-budget proposal tools

When the facade exposes `money_prepare_budget_proposal`,
`money_list_proposals`, and `money_get_proposal`:

1. Sync and inspect `money_get_sync_status` before preparing a time-sensitive
   budget. The proposal engine uses only the latest successful encrypted sync.
2. Call `money_prepare_budget_proposal` to create a deterministic local draft.
   It may change only the encrypted proposal ledger; it never changes Monarch.
3. Present the proposal evidence period, account scope, fixed/sinking/flexible
   lines, proposed expense budget, savings allocation, 90-day target, projected
   effect, confidence, expiry, and data-quality warnings.
4. Use `money_list_proposals` or `money_get_proposal` to inspect an existing
   immutable proposal by its opaque ID. A newer draft for the same evidence
   period supersedes an older draft locally.
5. Treat every proposal as a recommendation requiring explicit user review. No
   budget application tool is currently enabled; future apply tools must require
   approval of the named proposal ID and re-read all preconditions.

Use `money_get_weekly_review` for a bounded seven-day review and
`money_get_monthly_close` for the most recently completed calendar month. These
reports are read-only local summaries and cap suggested actions at three. Use
`money_get_investment_snapshot` to report included investment balances and
potential contribution candidates; holdings, allocation, and tax-lot analysis
must remain explicitly unknown when those entities are not synchronized.

## Preserve the boundary

- Never request, accept, display, or repeat credentials, session cookies, Keychain
  secrets, account numbers, or raw authentication payloads. It is safe to report
  the credential-free boolean, mode, and session-version fields returned by the
  status tool. Direct authentication to the terminal CLI with hidden input.
- Analyze the user's finances only. Do not infer the fiancée's income, accounts,
  assets, liabilities, or spending.
- Apply payer-bears-the-cost: a shared purchase paid by the user is the user's
  spending unless a real reimbursement is reliably paired. Use `shared_benefit`
  only as context; never invent a receivable.
- Be direct, quantitative, and non-moralizing. Describe tradeoffs rather than
  judging purchases.
- Minimize transaction-level disclosure and never expose unnecessary identifiers.

## Separate scheduled reads from interactive writes

For a scheduled run, use only sync, status, read, and report tools. Never call,
retry, or seek approval for any `money_apply_*` tool. A scheduled report may link
to an existing proposal for later interactive review. Limit a weekly review to at
most three recommended actions.

For an interactive low-risk write:

1. Retrieve the proposal and show its immutable ID, exact target, current value,
   proposed value, evidence, expected effect, warnings, and expiry.
2. Ask for explicit approval of the named proposal ID. Never infer approval from
   silence, prior approval, or approval of a report.
3. Only after approval, call the matching category, tag, rule, or budget apply
   tool.
4. Require the tool to re-read the precondition, apply one change, verify the
   resulting state, and append an audit record. Report partial completion and
   stop on the first failure.

Never execute or help the facade execute a trade, transfer, delete, account
change, arbitrary transaction mutation, or other destructive operation. A
future proposal-gated category or tag correction may touch only the exact
transaction IDs and fields shown in its immutable diff; it never authorizes an
amount, date, account, merchant, ownership, or balance change. If a broader tool
appears because of misconfiguration or API drift, do not call it.

## Handle unavailable tools

If a required facade tool is unavailable, stop that operation and state what
could not be verified. Do not bypass the facade with an upstream Monarch tool,
browser session, raw API call, prompt-side calculation, or plaintext export.
Do not present an "informal," approximate, or advisory version of a derived
personal-finance metric when its deterministic tool is unavailable.
