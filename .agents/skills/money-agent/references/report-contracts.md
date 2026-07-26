# Report and Financial Contracts

Use these contracts for all personal-CFO outputs. Preserve deterministic values
from the money-agent tools; do not silently recompute or "correct" them.

## Evidence header

Start every analytical output with:

- `As of`: last successful sync timestamp and timezone
- `Period`: exact inclusive date range
- `Scope`: included and excluded account scope
- `Method`: metric formula version and relevant treatment rules
- `Data quality`: warnings, stale accounts, unsupported calculations, or `No
  material warnings reported`

Show `unknown` instead of a percentage or projection when classification or
coverage is materially incomplete. If the current sync failed, identify the
failure and last known-good date before discussing historical results.

Mark statements as:

- **Observation** — measured from deterministic output
- **Projection** — estimated by the deterministic engine, including assumptions
- **Recommendation** — a proposed user decision with its quantified tradeoff

## Metric policy

Treat the tool's versioned definitions as authoritative. Display the relevant
formula:

```text
cash-flow savings rate =
  (net income - non-transfer consumption expenses) / net income

wealth-building rate =
  (net liquid saving + net investment contributions + debt principal paid)
  / net income
```

Exclude internal transfers and market gains or losses from both. Treat refunds
separately from income. Offset reimbursements against a reliably matched expense;
otherwise flag the classification. Report pending transactions separately until
posted. Do not estimate debt principal when the data does not support it.

Count a shared purchase paid by the user as the user's spending unless a real
reimbursement is paired. The `shared_benefit` label adds context but does not
change ownership or create money owed.

For net worth, use included account balances at a consistent observation time,
separate contributions, debt paydown, and valuation effects where supported, and
flag stale or missing balance history.

## Initial baseline

Use up to 24 months, with the latest 12 months weighted more heavily by the
deterministic recommendation engine. Include:

1. account coverage and data-quality inventory;
2. income, spending, savings-rate, wealth-building, and net-worth trends;
3. fixed versus variable spending and category drift;
4. subscriptions, recurring charges, anomalies, and possible duplicates;
5. irregular-expense candidates for sinking funds;
6. cash-buffer, debt, and investment-allocation observations; and
7. no more than three first actions.

Stop for review before proposing any write.

## Weekly review

Use the weekly report tool for a bounded seven-day observation window. The
current compact contract includes recognized income and consumption, the
versioned cash-flow savings rate, the current draft's 90-day target, data-quality
warnings, account scope, and at most three recommended review actions. Keep
wealth-building `unknown` when the source cannot classify investment
contributions or debt principal; do not invent an end-of-month projection.

Prioritize actions by likely financial effect and urgency. For each action, give
the monthly or annual effect when available and the impact on the savings target.

## Monthly close

Use the monthly-close tool for the most recently completed calendar month. The
current compact contract includes recognized closed-period income and
consumption, the versioned cash-flow savings rate, the current draft's 90-day
target, data-quality warnings, account scope, and at most three recommended
review actions. Detailed variance, net-worth-driver, subscription, and
investment observations remain separate purpose-built reports until their
inputs are available.

Do not increase the savings target unless the deterministic history shows it was
sustained without raiding sinking funds or creating new debt. Any target change
requires user approval.

## Adaptive budget and 90-day target

Structure the budget as:

1. fixed obligations;
2. sinking funds for irregular but expected costs;
3. approved savings allocation; and
4. one flexible discretionary pool.

Derive the initial 90-day target from the verified baseline instead of imposing a
generic percentage. Keep it modest and show current amount, proposed amount,
evidence period, projected savings-rate effect, confidence, tradeoff, effective
period, and expiry. Default budget writes to the current month; do not apply to
future months until at least one monthly close is complete.

Use this capital-allocation order as a decision framework, adapting it to verified
facts: maintain a minimum cash buffer, capture valuable employer matching where
available, prioritize expensive debt, fund near-term sinking needs, then direct
remaining capacity toward long-term investing.

## Investment monitoring

Monitor holdings and account allocation, contribution trends, concentration,
diversification, available fee data, and progress against the capital-allocation
framework. Clearly distinguish contributions from market performance.

Do not depend on unverified tax lots, cost basis, risk tolerance, tax status, or
employer-plan terms. State missing inputs. Before policy-level allocation or
rebalancing recommendations, collect goals, time horizons, liquidity needs, risk
tolerance, tax constraints, and plan details. Never execute or submit a trade.
