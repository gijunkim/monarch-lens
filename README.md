<p align="center">
  <img src="docs/assets/monarch-lens.svg" width="96" height="96" alt="Monarch Lens logo">
</p>

<h1 align="center">Monarch Lens</h1>

<p align="center"><strong>Ask where your money went. See how the numbers add up.</strong></p>

<p align="center">
  A read-only MCP server for Monarch Money on macOS.<br>
  Explore spending, savings, and investments from your preferred MCP client.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-Keychain-173238?style=flat-square&amp;logo=apple&amp;logoColor=white" alt="macOS Keychain">
  <img src="https://img.shields.io/badge/Python-3.12-173238?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/SQLCipher-encrypted-173238?style=flat-square" alt="SQLCipher encryption">
  <img src="https://img.shields.io/badge/version-0.3.0-83EFD0?style=flat-square&amp;labelColor=173238" alt="Version 0.3.0">
</p>

<p align="center">
  <a href="#quick-start">Try the demo</a> ·
  <a href="#connect-monarch">Connect Monarch</a> ·
  <a href="#questions-to-try">Example questions</a> ·
  <a href="#privacy">Privacy</a> ·
  <a href="docs/operations.md">User guide</a>
</p>

![Illustration of the fictional April demo with $4,000 income, $3,000 net spending, and $1,000 savings at a provisional 25% rate](docs/assets/cash-flow.svg)

Monarch Lens calculates reports in Python and gives your assistant the results, dates, and data-quality warnings. You can trace a total back to individual transactions, see which accounts counted, and check when the data last synced. **Monarch Lens cannot edit Monarch, move money, or place trades.**

## Quick start

Use [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git on macOS. Choose a permanent folder before syncing. The database key is tied to the checkout path.

```sh
git clone https://github.com/gijunkim/monarch-lens.git
cd monarch-lens
uv sync --locked
uv run examples/cashflow.py
```

The [demo](examples/cashflow.py) prints JSON using six fictional transactions. It runs offline after installation, without a login, Keychain access, or a database.

**Try changing the numbers.** A $50 refund brings $3,050 in purchases down to $3,000. A $500 transfer between accounts leaves spending unchanged. The remaining $1,000 is 25% of income, shown as `0.2500`. The rate is marked provisional as a reminder to review which accounts were included.

## Connect Monarch

**1. Sign in from Terminal.** You need a Monarch Money account. For email and password, use the hidden prompts below. For Google sign-in, follow the [browser session instructions](docs/operations.md#authenticate) instead. Never paste a password, MFA code, or cookie into chat.

```sh
uv run monarch-lens auth --login
uv run monarch-lens auth-status
```

**2. Build your local history.** Start with three calendar months, including the current month. Omit `--months 3` for the full 24 months. Check the last successful sync before using a report.

```sh
uv run monarch-lens sync --months 3
uv run monarch-lens sync-status
```

**3. Connect a trusted MCP client.** Run the matching command from the repository root, then restart your client and open this folder.

| Client | Command | Generated file |
| --- | --- | --- |
| Codex | `uv run monarch-lens configure-codex` | `.codex/config.toml` |
| Antigravity | `uv run monarch-lens configure-antigravity` | `.agents/mcp_config.json` |

For other clients that support local MCP over stdio, use the absolute path to `.venv/bin/monarch-lens-mcp` as the command and the repository root as the working directory. Run `pwd` in this folder to get that path. No credential arguments are needed.

## Questions to try

| Ask your assistant | What it uses |
| --- | --- |
| “How much did I save last month? Show the refunds and excluded accounts.” | Local monthly close, cash flow, and account scope |
| “Which recurring charges changed price?” | Local recurring charges and transaction search |
| “Did I pay twice for anything this month?” | Possible duplicates for review |
| “How concentrated are my investments?” | Holdings and allocation from the latest sync |
| “What’s left in my Monarch budget right now?” | Live budget data |

The [27 tools](src/monarch_lens/mcp/registry.py) include live reads and reports from the last successful sync. Only sync and budget drafts write financial data locally. Drafts stay on your Mac.

For a monthly spending plan, savings goals, or card benefits, copy the [fictional templates](config/) into the private directory using the [policy guide](docs/operations.md#personal-policies). These features are optional.

## Privacy

- **On your Mac** — macOS Keychain holds the session and a separate database key. SQLCipher encrypts the ledger in `.private/money.db`. Policy files and exported reports are plain text. Keep them private.
- **In your client** — tool results can include account names, merchants, amounts, and identifiers. Your MCP client may send them to its model provider. Review its data settings and tool permissions before connecting. The generated Codex configuration allows reads without prompting.
- **When sharing** — use synthetic examples in issues and pull requests. Never attach logs, configuration files, real reports, or database files.
- **To disconnect** — run `uv run monarch-lens clear-auth` to remove the shared session. This leaves the encrypted ledger intact. Remove the MCP configuration to stop client access to local reports. See [storage and scope](docs/operations.md#storage-and-scope) before moving the checkout.

Monarch Lens is an independent project. It uses the [community Python client](https://pypi.org/project/monarchmoneycommunity/) and is unaffiliated with Monarch Money.

## Development

Tests use synthetic data and substitute Keychain backends. No Monarch account is needed.

```sh
uv sync --locked --extra dev
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```
