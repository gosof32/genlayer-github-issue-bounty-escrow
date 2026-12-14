# GitHub Issue Bounty Escrow — a GenLayer Intelligent Contract

A sponsor escrows GEN against one public GitHub issue and names the hunter payout
address up front. Anyone may call `check()`; validators fetch the GitHub REST API for
that issue and must agree on its state. If the issue was **closed as completed inside
the bounty window**, the escrow becomes payable to the hunter and anyone may release
it. If it was closed as not planned / duplicate, or the deadline passes with the issue
still open, the sponsor takes the escrow back.

No admin keys, no fees, no upgrade hooks. The only money moves are: escrow in (on
`create_bounty`), release to the hunter, refund to the sponsor.

## How consensus is used

* **Leader** (`check`): GET `https://api.github.com/repos/{owner}/{repo}/issues/{number}`,
  derived from the stored issue URL, parsed deterministically. **No LLM.** Only
  identity/state fields are read (`number`, `state`, `state_reason`, `closed_at`,
  `html_url`, and the presence of a `pull_request` key). The body is never hashed —
  comments and `updated_at` churn would break equality between validators.
* **Validator**: repeats the fetch on its own and votes yes only if the leader's result
  is well formed and its canonical tuple is **strictly equal** to its own:
  `(outcome, state, state_reason, closed_at, html_url)`. `UNREADABLE` results agree
  regardless of reason, so two validators that both fail (one gets a 403 rate limit,
  the other a timeout) do not block each other. **An outage never pays and never refunds.**

## Deadline semantics (the anti-rug rules)

* `create_bounty(..., deadline_days)` sets `deadline_at = created_at + deadline_days`.
* A completion counts only inside the window: `created_at <= closed_at <= deadline_at`
  with `state_reason = "completed"` → `RESOLVED`, payable to the hunter **even if
  `check()` runs after the deadline**. A sponsor cannot wait out the clock and reclaim
  a bounty the hunter earned in time.
* Closed as completed before the bounty existed, or after the deadline → `NOT_RESOLVED`.
  Closed as `not_planned` / `duplicate` (or with no reason) → `NOT_RESOLVED`.
* `refund()` is sponsor-only and allowed only when `NOT_RESOLVED`, or when the bounty
  is still `OPEN` past the deadline **and** a check after the deadline read the issue as
  still open. That post-deadline check is what stops the rug: had the issue been
  completed in the window, the check would have flipped the bounty to `RESOLVED`. If
  checks stay `UNREADABLE` past deadline + 30 days, refund opens anyway so funds can
  never be locked forever by a dead API or a renamed repo.
* `RESOLVED` is final in the hunter's favour — reopening the issue does not claw the
  escrow back. `NOT_RESOLVED` is not final until refunded: reopened and then completed
  inside the window flips it to `RESOLVED` on a later check.

## Contract API

| Method | Who | Notes |
| --- | --- | --- |
| `create_bounty(hunter, issue_url, deadline_days)` payable | anyone | Validates hunter (address, not zero), `issue_url` strictly `https://github.com/{owner}/{repo}/issues/{number}` (PR URLs, query strings, non-GitHub hosts rejected), `deadline_days` 1–365, escrow > 0. Returns the bounty id. Max 10 open per sponsor, 1 create/minute/sponsor, 500 total. |
| `check(bounty_id)` | anyone, `OPEN`/`NOT_RESOLVED` | At most once per hour per bounty. Runs the consensus read; returns outcome, reason, issue state, `closed_at`, state before/after. |
| `release(bounty_id)` | anyone, `RESOLVED` only | Sends the full escrow to the hunter, exactly once. |
| `refund(bounty_id)` | sponsor only | `NOT_RESOLVED`, or post-deadline-open check, or deadline + 30d grace. Full escrow back to the sponsor. |
| `get_bounty(bounty_id)` | view | Full record, incl. computed `deadline_passed` / `refundable`. |
| `list_bounties(offset, limit)` | view | All bounties, paged (limit capped at 50). |
| `bounties_of(sponsor)` | view | Open (not released/refunded) bounties of a sponsor. |
| `get_check_history(bounty_id)` | view | Check entries, newest first (bounded to 20). |
| `validate_issue_url(issue_url)` | view | Dry-run URL validation; returns parsed owner/repo/number and the derived API URL. |
| `get_stats()` | view | Bounty count, per-status counts, check counts, locked escrow. |
| `get_config()` | view | All limits and accepted values. |

## Repo layout

```
contracts/github_issue_bounty_escrow.py   # the contract (no-arg constructor)
tests/direct/                             # direct-mode tests (genlayer-test + pytest)
tests/fixtures/                           # synthetic GitHub API JSON in the real shape
scripts/deploy-seed-studionet.mjs         # deploy + seed a demo bounty on Studionet
docs/design.md                            # design decisions, deadline rules, limitations
deployments/                              # studionet.json is written here by the deploy script
```

## Tests

```sh
pip install -r requirements-dev.txt   # genlayer-test==0.29.2, pytest>=8
pytest -q
```

84 direct-mode tests, all passing (run 14 Dec 2026): create validation matrix (bad
hunter, 14 bad issue URLs incl. PR/query/non-GitHub, deadline bounds, zero escrow,
rate limit, per-sponsor limit), check outcomes (`OPEN` / `RESOLVED` / `NOT_RESOLVED` /
`UNREADABLE` with mocked GitHub API JSON, incl. rate-limit 403, malformed JSON, PR
numbers, issue mismatch, future `closed_at`), deadline boundary (closed exactly at
deadline resolves, one second after does not; check after deadline still pays an
in-window completion; refund blocked until a post-deadline open check; grace-period
refund), release exact amount + double-release rejected, sponsor cannot refund a
resolved bounty, consensus helper unit tests (well-formed / strict equality /
UNREADABLE agreement), and views/stats/history.

## Deploy (Studionet)

```sh
npm install
DRY_RUN=1 node scripts/deploy-seed-studionet.mjs   # print the plan, touch nothing
node scripts/deploy-seed-studionet.mjs             # deploy + seed a demo bounty
CHECK=1 node scripts/deploy-seed-studionet.mjs     # also run check() once
```

The demo bounty escrows dust (`ESCROW_GEN=0.000001`) against `ISSUE_URL` (default: a
public issue you pick via env) with `HUNTER` defaulting to the deployer and
`DEADLINE_DAYS=30`, on a throwaway key funded by the Studionet faucet. For a real
escrow, run with `PRIVATE_KEY` set to an account holding test GEN. State is saved to
`deployments/studionet.json`; re-running reuses the saved contract and bounty.

You can also deploy from GenLayer Studio: upload
`contracts/github_issue_bounty_escrow.py` (the constructor takes no arguments), then
call `create_bounty` from the contract page.

## Limits, stated honestly

- **GitHub is the source of truth.** A maintainer closing the issue as completed is the
  payment signal; the contract cannot judge code quality or who did the work. That is
  why the payout address is fixed at creation — the sponsor names the hunter they trust,
  or accepts that closure pays that address regardless.
- **Public repos only.** The API is read without auth (60 requests/hour/IP), so private
  issues read as `UNREADABLE`, and heavy check traffic can hit rate limits — which only
  ever delays a check, never mis-pays.
- **The hunter address is fixed at creation.** If the hunter loses their key, the escrow
  can only go to that address (or back to the sponsor via a legitimate `refund`).
- **Renames/transfers:** the API URL is derived from the URL at creation. GitHub
  redirects renamed repos, and the issue identity (`number` + `html_url` suffix) is
  verified on every read; if reads stay `UNREADABLE`, the deadline + 30-day grace refund
  keeps funds from locking forever.
- **One check per hour per bounty**, and a completion is judged by `closed_at`, so a
  maintainer backdating is not possible — but a maintainer closing early/late is
  exactly the signal the sponsor opted into.
