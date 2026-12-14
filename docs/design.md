# Design — GitHub Issue Bounty Escrow

## Why this primitive

Bounty platforms settle on a maintainer's word plus a custodian. This contract removes
the custodian: the escrow, the resolution rule, and the payout are all on-chain, and
the only off-chain fact — *did the issue close as completed, and when* — is read from
the GitHub REST API by validator consensus. It is a standalone primitive other
contracts and frontends can compose with (anyone can `check` and `release`), not a
one-off demo.

## Why no LLM

The GitHub API already returns structured state. Parsing it deterministically means
every validator derives the identical outcome from the identical fields, and the
consensus tuple can be strictly equal. An LLM would only add variance. The fields read
are `number`, `state`, `state_reason`, `closed_at`, `html_url`, plus the presence of a
`pull_request` key (the issues endpoint also serves PRs; a PR number must never pay).
The response body is never hashed: `comments` and `updated_at` churn on every comment,
which would make honest validators disagree.

## Deadline semantics, decided

Three boundary questions had to be answered:

1. **Completion inside the window, checked after the deadline** → pays the hunter.
   The window judges `closed_at`, not check time. Otherwise a sponsor could simply
   wait out the deadline and reclaim an earned bounty.
2. **Completion after the deadline** → does not pay, even by one second
   (`closed_at <= deadline_at` is inclusive; `deadline_at + 1s` is `NOT_RESOLVED`).
   The hunter accepted a deadline; late work is the sponsor's call to re-bounty.
3. **Completion before the bounty existed** → does not pay. A bounty is for future
   work; escrowing against an already-closed issue must not instantly pay out.

Refund is the rug surface, so it is gated: sponsor-only, and only from `NOT_RESOLVED`,
or from `OPEN` past the deadline after a **post-deadline check read the issue open**.
That check is the proof no in-window completion exists — had there been one, the check
would have resolved the bounty. `UNREADABLE` checks never unlock refund early; only
deadline + 30 days does, so a dead API, a deleted repo, or a rename that breaks reads
cannot lock funds forever. The 30-day grace is the deliberate trade-off: after it, the
sponsor recovers even if GitHub never answered.

`RESOLVED` is final (reopening does not claw back — the maintainer's completed close
was the signal). `NOT_RESOLVED` is reversible until refunded (reopen → complete in
window → `RESOLVED`), because maintainers do close-and-reopen during triage.

## Fixtures

`tests/fixtures/*.json` are **synthetic** — hand-built in the real GitHub REST API
issue shape (same field names/types as `GET /repos/{owner}/{repo}/issues/{n}`), for a
fictional `gosof32/example-repo#42`. Boundary variants (duplicate, late close, early
close, PR key, mismatch, future `closed_at`) are derived from them in the tests.
No live GitHub response was captured for this build; the shape follows the public API
documentation. Before a mainnet-value deployment, re-verify against a live response.

## Limitations

See README "Limits, stated honestly". The short version: GitHub closure is the signal
(no code-quality judgement), public repos only, unauthenticated rate limits can delay
checks, payout address fixed at creation, renames rely on GitHub redirects plus the
grace refund.
