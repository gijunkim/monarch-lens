---
name: monarch-lens
description: Use Monarch Lens for read-only Monarch Money questions about spending, recurring charges, cash flow, budgets, goals, and investments. Use the local encrypted sync only on request.
---

# Monarch Lens

Use the `monarch_lens` MCP server. Never request credentials, session cookies,
or raw API responses. If authentication has expired, direct the user to
`uv run monarch-lens auth --login` in their terminal or the documented browser
sign-in flow. Never run an interactive sign-in on their behalf.

1. Check `monarch_get_status` and `monarch_get_sync_status` before interpreting
   reports. Disclose stale data, gaps, and a failed latest sync.
2. Prefer local evidence. Use `monarch_get_cashflow` for totals,
   `monarch_get_spending_details` for breakdowns, and
   `monarch_search_transactions` for specific entries. Follow pagination and
   return only the detail needed. Use `monarch_get_diagnostics` for anomalies.
3. Distinguish live balances and budgets from the last successful snapshot.
   Use live reads when the user needs current data. Report missing policies
   as unconfigured. Never infer personal targets from the example files.
4. Run `monarch_sync` only on an explicit refresh request. Use
   `monarch_prepare_budget_proposal` only when asked to save a local draft.
   Neither operation can change Monarch. Never claim a draft was applied.

Follow the [reporting rules](references/report-contracts.md) when explaining results.
