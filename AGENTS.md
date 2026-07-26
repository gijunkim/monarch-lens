# Repository instructions

This repository handles private financial data. Treat safety and auditability as
product requirements.

## Security boundaries

- Never request, print, log, fixture, or commit Monarch credentials or session cookies.
- Authenticate only through the terminal CLI using hidden input.
- Store sessions only in macOS Keychain. Never implement a plaintext fallback.
- Never call the community client's pickle-based session persistence.
- Keep destructive Monarch operations absent from the MCP facade.
- Treat writes to Monarch as proposal-based, explicit-approval actions.
- Use sanitized synthetic fixtures. Never derive fixtures from live user data.
- Keep `.private/` and reports with financial data out of Git.

## Engineering workflow

- Use Python 3.12 through `uv`.
- Run `uv sync --extra dev` after dependency changes.
- Run `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run mypy`, and `uv run pytest` before handing off changes.
- Preserve deterministic financial calculations in Python rather than prompts.
- Add a regression test for every bug involving authentication, permissions,
  transaction classification, or financial metrics.

