# Alex Trader

Claude-led swing trading system for US stocks. Paper trading first (simulator or an Interactive Brokers
paper account); real money only after the owner decides so (see `PLAN.md`, stages 4–5).

Read first:
- `docs/SYSTEM.md` — how the system works today: roles, actions, risk rules, limits, modes. Source of truth for rules.
- `PLAN.md` — decisions, stages, progress log.
- `README.md` — installation and setup for a new owner.

Principle: Claude decides WHAT to trade and why (news, filings, catalysts, thesis). Code decides
HOW MUCH and enforces the owner's limits. Never weaken a safety rule without an explicit owner decision.

## Working on the code
- Python 3.12, venv in `.venv`. Tests: `.venv/bin/python -m pytest -q -p no:cacheprovider tests`.
- CLI: `.venv/bin/trader` (`status`, `limits`, `apply`, `tick`, `mode`, `check`, `research`, `analyst`, `web`, `web-password`).
- Services (systemd --user): `trader-tick.timer`, `trader-analyst@.service`, `trader-news.service`, `trader-web.service`,
  optional `trader-tunnel.service`; install with `deploy/install.sh`.
- Everything local to one installation lives in `var/` (not in git): database `var/trader.db`, settings
  `var/settings.env`, IBKR login `var/ibkr.env`, analyst runs, playbook, audits.
- Positions and cash are derived from the journal, never stored.
- When a rule changes: update code + tests + `docs/SYSTEM.md` + a line in the `PLAN.md` progress log, in one commit.
- The repository is public: no personal data in commits (names, emails, account numbers, logins, domains,
  server paths, secrets). Personal notes for one installation go to `CLAUDE.local.md` (not in git).
