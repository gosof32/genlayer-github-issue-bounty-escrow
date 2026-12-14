# Changelog

All notable changes to this project will be documented in this file.

## Unreleased

## v0.1.0 — 2026-12-14

Initial build (local only — not deployed, not submitted anywhere).

- `contracts/github_issue_bounty_escrow.py`: `GithubIssueBountyEscrow` — escrow GEN
  against a public GitHub issue for a named hunter. `create_bounty` (payable, strict
  issue-URL validation, deadline 1–365 days), `check` (anyone, consensus read of the
  GitHub REST API, 1/hour, no LLM), `release` (anyone, `RESOLVED` only, exact escrow,
  once), `refund` (sponsor only; `NOT_RESOLVED`, post-deadline-open check, or
  deadline + 30d grace), views `get_bounty`, `list_bounties`, `bounties_of`,
  `get_check_history`, `validate_issue_url`, `get_stats`, `get_config`.
- Consensus: leader fetches `api.github.com/repos/{owner}/{repo}/issues/{n}`; validators
  must agree on strict equality of `(outcome, state, state_reason, closed_at, html_url)`.
  Body never hashed. `UNREADABLE` agrees regardless of reason and never pays or refunds.
- Deadline semantics: completion counts only with `created_at <= closed_at <= deadline_at`
  and `state_reason = "completed"`; in-window completion pays even when checked after
  the deadline; refund past the deadline requires a post-deadline check reading the
  issue open (anti-rug), with a 30-day grace fallback.
- `tests/direct/`: 84 direct-mode tests. Fixtures are synthetic GitHub API JSON in the
  real shape (see `docs/design.md`).
- `scripts/deploy-seed-studionet.mjs`: deploy + seed a demo bounty on Studionet
  (dry-run plan mode, throwaway-key funding, state in `deployments/studionet.json`).

Verification done in this environment (2026-12-14):

- `pytest -q` with genlayer-test 0.29.2 — **84 passed**.
- Not deployed and not submitted; no live GitHub API response was captured (fixtures
  are synthetic, labelled as such).
