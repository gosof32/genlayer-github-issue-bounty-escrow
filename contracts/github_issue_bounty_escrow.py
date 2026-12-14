# v0.2.16
# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""
GitHub Issue Bounty Escrow: a sponsor escrows GEN against one public GitHub issue and
names the hunter payout address up front. Anyone may call check(); validators fetch the
GitHub REST API for that issue and must agree on its state. If the issue was closed as
completed inside the bounty window, the escrow becomes payable to the hunter and anyone
may release it. If it was closed as not planned / duplicate, or the deadline passes with
the issue still open, the sponsor may take the escrow back. No admin keys, no fees, no
upgrade hooks: money moves only in (escrow), out to the hunter (release), or back to the
sponsor (refund).

How consensus is used
---------------------
* Leader (check): GET https://api.github.com/repos/{owner}/{repo}/issues/{number},
  derived from the stored issue URL, and parse the JSON deterministically. No LLM.
  Only identity/state fields are read: number, state, state_reason, closed_at, html_url
  (and the presence of a pull_request key, which means the number is a PR, not an issue).
  The body is never hashed: comments and updated_at churn would break equality.
* Validator (custom, gl.vm.run_nondet_unsafe): repeats the fetch on its own and votes yes
  only if the leader's result is well formed and its canonical tuple is strictly equal to
  its own: (outcome, state, state_reason, closed_at, html_url). UNREADABLE results agree
  regardless of reason, so two validators that both fail (one gets a 403 rate limit, the
  other a timeout) do not block each other. An outage never pays and never refunds.
* After consensus, the transition is deterministic (see deadline semantics below).

Deadline semantics (the anti-rug rules)
---------------------------------------
* create_bounty(..., deadline_days) sets deadline_at = created_at + deadline_days.
* A completion counts only inside the window: created_at <= closed_at <= deadline_at
  with state_reason "completed" -> RESOLVED, payable to the hunter even if check() runs
  after the deadline. A sponsor cannot wait out the clock and reclaim a bounty the
  hunter earned in time.
* Closed as completed before the bounty existed, or after the deadline -> NOT_RESOLVED
  (refundable). Closed as not_planned / duplicate -> NOT_RESOLVED (refundable).
* refund() is sponsor-only and allowed only when NOT_RESOLVED, or when the bounty is
  still OPEN past the deadline AND a check after the deadline read the issue as still
  open. That post-deadline check is what stops the rug: if the issue had been completed
  in the window, the check would have flipped the bounty to RESOLVED instead. If checks
  keep coming back UNREADABLE past deadline + 30 days, refund opens anyway so funds can
  never be locked forever by a dead API or a renamed repo.
* RESOLVED is final in the hunter's favour: reopening the issue afterwards does not
  claw the escrow back. NOT_RESOLVED is not final until refunded: if the issue is
  reopened and then completed inside the window, a later check flips it to RESOLVED.

Known limitations (read docs/design.md): GitHub is the source of truth — a maintainer
closing the issue as completed is the payment signal; the contract cannot judge code
quality or who did the work, which is why the payout address is fixed at creation.
Public repos only (the API is read without auth, so private issues are UNREADABLE).
"""
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from genlayer import *


# ---------------------------------------------------------------- constants

BO_OPEN = "OPEN"
BO_RESOLVED = "RESOLVED"
BO_NOT_RESOLVED = "NOT_RESOLVED"
BO_RELEASED = "RELEASED"
BO_REFUNDED = "REFUNDED"
BOUNTY_STATES = (BO_OPEN, BO_RESOLVED, BO_NOT_RESOLVED, BO_RELEASED, BO_REFUNDED)
FINAL_STATES = (BO_RELEASED, BO_REFUNDED)
CHECKABLE_STATES = (BO_OPEN, BO_NOT_RESOLVED)

RD_OPEN = "OPEN"
RD_RESOLVED = "RESOLVED"
RD_NOT_RESOLVED = "NOT_RESOLVED"
RD_UNREADABLE = "UNREADABLE"
READING_OUTCOMES = (RD_OPEN, RD_RESOLVED, RD_NOT_RESOLVED, RD_UNREADABLE)

DEADLINE_DAYS_LIMIT = (1, 365)
MIN_CHECK_INTERVAL_S = 3600  # per bounty: one check per hour
MIN_CREATE_INTERVAL_S = 60  # per sponsor: one new bounty per minute
MAX_BOUNTIES = 500
MAX_BOUNTIES_PER_SPONSOR = 10
MAX_BODY_BYTES = 262_144
HISTORY_LIMIT = 20
REFUND_GRACE_DAYS = 30  # past deadline + grace, refund opens even if checks are UNREADABLE
FUTURE_SKEW_S = 3600  # a closed_at more than 1 h in the future is not trusted

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
ZERO_ADDRESS = "0x" + "0" * 40
# Strictly https://github.com/{owner}/{repo}/issues/{number} — no PR URLs, no query, no fragment.
ISSUE_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/"
    r"([A-Za-z0-9_.-]{1,100})/issues/([1-9][0-9]*)$")
RESULT_KEYS = ("outcome", "state", "state_reason", "closed_at", "html_url", "reason", "http_status")

REASONS = (
    "ok", "fetch_failed", "http_error", "too_large", "not_utf8", "binary", "bad_json",
    "issue_mismatch", "is_pull_request", "bad_state", "bad_closed_at", "future_date",
    "closed_before_creation", "closed_after_deadline", "closed_not_completed",
)


@gl.evm.contract_interface
class _Payee:
    class View:
        pass

    class Write:
        pass


# ---------------------------------------------------------------- storage


@allow_storage
@dataclass
class Bounty:
    sponsor: Address
    hunter: Address
    issue_url: str
    api_url: str
    owner: str
    repo: str
    issue_number: u256
    escrow: u256
    status: str
    created_at: str
    deadline_at: str
    last_check_at: str
    last_outcome: str  # outcome of the last check: OPEN | RESOLVED | NOT_RESOLVED | UNREADABLE
    last_reason: str
    last_issue_state: str
    last_state_reason: str
    last_closed_at: str
    check_count: u256
    released_at: str
    ended_at: str
    ended_reason: str


# ---------------------------------------------------------------- pure helpers: time


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _from_iso(value: str) -> datetime:
    ts = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _parse_ts(value):
    """GitHub ISO timestamp ('2026-12-20T10:00:00Z') -> aware datetime, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _from_iso(value)
    except Exception:
        return None


# ---------------------------------------------------------------- input validation


def _parse_issue_url(url) -> tuple:
    """Strict issue URL -> (normalized_url, owner, repo, number, api_url) or raise [INVALID]."""
    u = str(url or "").strip()
    m = ISSUE_URL_RE.match(u)
    if m is None:
        raise gl.vm.UserError("[INVALID] issue_url must be https://github.com/{owner}/{repo}/issues/{number}")
    owner, repo, number = m.group(1), m.group(2), int(m.group(3))
    if repo in (".", "..") or repo.endswith(".git") or "--" in owner:
        raise gl.vm.UserError("[INVALID] issue_url must be https://github.com/{owner}/{repo}/issues/{number}")
    api_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}"
    return u, owner, repo, number, api_url


def _check_hunter(raw) -> Address:
    try:
        to = Address(raw)
    except Exception:
        raise gl.vm.UserError("[INVALID] hunter must be an address")
    if to.as_hex.lower() == ZERO_ADDRESS:
        raise gl.vm.UserError("[INVALID] hunter must not be the zero address")
    return to


# ---------------------------------------------------------------- non-deterministic reads


def _result(outcome: str, state: str = "", state_reason: str = "", closed_at: str = "",
            html_url: str = "", reason: str = "", http_status: int = 0) -> dict:
    return {"outcome": outcome, "state": state, "state_reason": state_reason,
            "closed_at": closed_at, "html_url": html_url, "reason": reason,
            "http_status": int(http_status)}


def _decode(body: bytes):
    """Bytes -> (text | None, reason). Strict UTF-8, one leading BOM removed, no NUL bytes."""
    if body is None:
        return None, "fetch_failed"
    if len(body) > MAX_BODY_BYTES:
        return None, "too_large"
    try:
        text = bytes(body).decode("utf-8")
    except Exception:
        return None, "not_utf8"
    if text.startswith("\ufeff"):
        text = text[1:]
    if "\x00" in text:
        return None, "binary"
    return text, ""


def _read_issue(b: Bounty, now: datetime) -> dict:
    """Fetch the GitHub REST API for the stored issue and classify it deterministically.
    Only identity/state fields are read; the outcome applies the bounty window rules."""
    try:
        resp = gl.nondet.web.get(b.api_url, headers={
            "User-Agent": "genlayer-github-issue-bounty-escrow/0.1",
            "Accept": "application/vnd.github+json",
        })
        status = int(getattr(resp, "status", None) or getattr(resp, "status_code", 0) or 0)
        body = resp.body
    except Exception:
        return _result(RD_UNREADABLE, reason="fetch_failed")
    if status == 0:
        return _result(RD_UNREADABLE, reason="fetch_failed")
    if status != 200:
        return _result(RD_UNREADABLE, reason="http_error", http_status=status)
    text, err = _decode(body)
    if text is None:
        return _result(RD_UNREADABLE, reason=err, http_status=status)
    try:
        data = json.loads(text)
    except Exception:
        return _result(RD_UNREADABLE, reason="bad_json", http_status=status)
    if not isinstance(data, dict):
        return _result(RD_UNREADABLE, reason="bad_json", http_status=status)
    if "pull_request" in data:
        return _result(RD_UNREADABLE, reason="is_pull_request", http_status=status)
    number = data.get("number")
    html_url = data.get("html_url")
    if number != int(b.issue_number) or not isinstance(html_url, str) \
            or not html_url.endswith(f"/issues/{int(b.issue_number)}"):
        return _result(RD_UNREADABLE, reason="issue_mismatch", http_status=status)
    state = data.get("state")
    if state not in ("open", "closed"):
        return _result(RD_UNREADABLE, reason="bad_state", http_status=status)
    state_reason = data.get("state_reason") or ""
    if not isinstance(state_reason, str):
        return _result(RD_UNREADABLE, reason="bad_state", http_status=status)
    if state == "open":
        return _result(RD_OPEN, state, state_reason, "", html_url, "ok", status)
    closed = _parse_ts(data.get("closed_at"))
    if closed is None:
        return _result(RD_UNREADABLE, reason="bad_closed_at", http_status=status)
    if closed > now + timedelta(seconds=FUTURE_SKEW_S):
        return _result(RD_UNREADABLE, reason="future_date", http_status=status)
    closed_iso = _iso(closed)
    if state_reason != "completed":
        return _result(RD_NOT_RESOLVED, state, state_reason, closed_iso, html_url,
                       "closed_not_completed", status)
    if closed < _from_iso(b.created_at):
        return _result(RD_NOT_RESOLVED, state, state_reason, closed_iso, html_url,
                       "closed_before_creation", status)
    if closed > _from_iso(b.deadline_at):
        return _result(RD_NOT_RESOLVED, state, state_reason, closed_iso, html_url,
                       "closed_after_deadline", status)
    return _result(RD_RESOLVED, state, state_reason, closed_iso, html_url, "ok", status)


def _well_formed(r) -> bool:
    if not isinstance(r, dict):
        return False
    for k in RESULT_KEYS:
        if k not in r:
            return False
    if r["outcome"] not in READING_OUTCOMES or r["reason"] not in REASONS:
        return False
    for k in ("state", "state_reason", "closed_at", "html_url"):
        if not isinstance(r[k], str):
            return False
    if not isinstance(r["http_status"], int) or isinstance(r["http_status"], bool):
        return False
    if r["outcome"] == RD_UNREADABLE:
        return r["state"] == "" and r["closed_at"] == "" and r["html_url"] == ""
    if r["state"] not in ("open", "closed") or not r["html_url"].startswith("https://github.com/"):
        return False
    if r["outcome"] == RD_OPEN:
        return r["state"] == "open" and r["closed_at"] == ""
    return r["state"] == "closed" and _parse_ts(r["closed_at"]) is not None


def _canonical(r: dict) -> tuple:
    return (r["outcome"], r["state"], r["state_reason"], r["closed_at"], r["html_url"])


def _agree(theirs, mine: dict) -> bool:
    """Validator rule: strict equality on the canonical tuple of a well-formed result.
    UNREADABLE agrees regardless of reason, so an outage cannot block consensus."""
    if not _well_formed(theirs):
        return False
    if theirs["outcome"] == RD_UNREADABLE or mine["outcome"] == RD_UNREADABLE:
        return theirs["outcome"] == mine["outcome"]
    return _canonical(theirs) == _canonical(mine)


# ---------------------------------------------------------------- contract


class GithubIssueBountyEscrow(gl.Contract):
    bounty_count: u256
    bounties: TreeMap[str, Bounty]
    histories: TreeMap[str, str]  # bounty id -> JSON list of check entries, newest last, bounded
    sponsor_bounties: TreeMap[str, str]  # lowercase sponsor hex -> JSON list of open bounty ids
    last_create_at: TreeMap[str, str]  # lowercase sponsor hex -> iso time of its last create
    stats: TreeMap[str, u256]

    def __init__(self):
        self.bounty_count = u256(0)

    # ----- internals

    def _bump(self, key: str, n: int = 1) -> None:
        self.stats[key] = u256(int(self.stats.get(key, u256(0))) + n)

    def _bounty(self, bounty_id: int) -> Bounty:
        b = self.bounties.get(str(bounty_id))
        if b is None:
            raise gl.vm.UserError("[NOT_FOUND] unknown bounty")
        return b

    def _ids(self, key: str) -> list:
        return json.loads(self.sponsor_bounties.get(key, "[]"))

    def _set_ids(self, key: str, ids: list) -> None:
        self.sponsor_bounties[key] = json.dumps(ids)

    def _pay(self, to: Address, amount: int) -> None:
        if amount > 0:
            _Payee(to).emit_transfer(value=u256(amount))

    def _close_out(self, bounty_id: int, b: Bounty) -> None:
        self._set_ids(b.sponsor.as_hex.lower(),
                      [i for i in self._ids(b.sponsor.as_hex.lower()) if i != int(bounty_id)])

    # ----- sponsor writes

    @gl.public.write.payable
    def create_bounty(self, hunter: str, issue_url: str, deadline_days: int) -> int:
        """Escrow GEN against a public GitHub issue for `hunter`. Returns the bounty id.
        The full escrow is released if the issue is closed as completed inside the window
        [created_at, created_at + deadline_days]."""
        sponsor = gl.message.sender_address
        to = _check_hunter(hunter)
        url, owner, repo, number, api_url = _parse_issue_url(issue_url)
        days = int(deadline_days)
        if not (DEADLINE_DAYS_LIMIT[0] <= days <= DEADLINE_DAYS_LIMIT[1]):
            raise gl.vm.UserError(f"[INVALID] deadline_days must be {DEADLINE_DAYS_LIMIT[0]}-"
                                  f"{DEADLINE_DAYS_LIMIT[1]}")
        escrow = int(gl.message.value)
        if escrow <= 0:
            raise gl.vm.UserError("[INVALID] send the escrow with create_bounty")
        if int(self.bounty_count) >= MAX_BOUNTIES:
            raise gl.vm.UserError(f"[LIMIT] the registry holds at most {MAX_BOUNTIES} bounties")
        key = sponsor.as_hex.lower()
        now = _now()
        last = self.last_create_at.get(key, "")
        if last and now < _from_iso(last) + timedelta(seconds=MIN_CREATE_INTERVAL_S):
            raise gl.vm.UserError(f"[TOO_SOON] one new bounty per {MIN_CREATE_INTERVAL_S} seconds per sponsor")
        mine = self._ids(key)
        if len(mine) >= MAX_BOUNTIES_PER_SPONSOR:
            raise gl.vm.UserError(f"[LIMIT] at most {MAX_BOUNTIES_PER_SPONSOR} open bounties per sponsor")
        bid = int(self.bounty_count) + 1
        now_iso = _iso(now)
        self.bounty_count = u256(bid)
        self.bounties[str(bid)] = Bounty(
            sponsor=sponsor, hunter=to, issue_url=url, api_url=api_url, owner=owner, repo=repo,
            issue_number=u256(number), escrow=u256(escrow), status=BO_OPEN, created_at=now_iso,
            deadline_at=_iso(now + timedelta(days=days)), last_check_at="", last_outcome="",
            last_reason="", last_issue_state="", last_state_reason="", last_closed_at="",
            check_count=u256(0), released_at="", ended_at="", ended_reason="",
        )
        self.histories[str(bid)] = "[]"
        mine.append(bid)
        self._set_ids(key, mine)
        self.last_create_at[key] = now_iso
        self._bump("bounties")
        return bid

    @gl.public.write
    def refund(self, bounty_id: int) -> dict:
        """Sponsor only: reclaim the escrow when the bounty is NOT_RESOLVED, or still OPEN
        past the deadline after a post-deadline check read the issue as open (the anti-rug
        rule), or past deadline + grace if checks stay UNREADABLE."""
        b = self._bounty(bounty_id)
        if gl.message.sender_address != b.sponsor:
            raise gl.vm.UserError("[FORBIDDEN] only the sponsor can refund")
        now = _now()
        deadline = _from_iso(b.deadline_at)
        if b.status == BO_NOT_RESOLVED:
            why = "issue closed without completion in the window"
        elif b.status == BO_OPEN and now > deadline and b.last_check_at \
                and _from_iso(b.last_check_at) > deadline and b.last_outcome == RD_OPEN:
            why = "deadline passed with the issue still open"
        elif b.status == BO_OPEN and now > deadline + timedelta(days=REFUND_GRACE_DAYS):
            why = "deadline and grace period passed without a readable resolution"
        else:
            raise gl.vm.UserError(f"[INVALID] bounty is {b.status}; refund needs NOT_RESOLVED, or a "
                                  "post-deadline check reading the issue open, or deadline + grace")
        amount = int(b.escrow)
        now_iso = _iso(now)
        b.status = BO_REFUNDED
        b.ended_at = now_iso
        b.ended_reason = "refunded to sponsor: " + why
        self._close_out(bounty_id, b)
        self._bump("refunds")
        self._pay(b.sponsor, amount)
        return {"bounty_id": int(bounty_id), "status": b.status, "refunded": amount}

    # ----- check (anyone)

    @gl.public.write
    def check(self, bounty_id: int) -> dict:
        """Anyone may call on an OPEN or NOT_RESOLVED bounty, at most once per hour.
        Validators fetch the GitHub API and must agree on the issue state; a completion
        inside the window flips the bounty to RESOLVED even after the deadline."""
        b = self._bounty(bounty_id)
        if b.status not in CHECKABLE_STATES:
            raise gl.vm.UserError(f"[FINAL] bounty is {b.status}; only OPEN or NOT_RESOLVED "
                                  "bounties can be checked")
        now = _now()
        if b.last_check_at and now < _from_iso(b.last_check_at) + timedelta(seconds=MIN_CHECK_INTERVAL_S):
            raise gl.vm.UserError(f"[TOO_SOON] one check per {MIN_CHECK_INTERVAL_S // 60} minutes per bounty")

        def leader_fn() -> dict:
            return _read_issue(b, now)

        def validator_fn(leader_res) -> bool:
            if not isinstance(leader_res, gl.vm.Return):
                return False
            return _agree(leader_res.calldata, _read_issue(b, now))

        reading = gl.vm.run_nondet_unsafe(leader_fn, validator_fn)
        return self._apply(bounty_id, b, reading, now, gl.message.sender_address.as_hex.lower())

    def _apply(self, bounty_id: int, b: Bounty, r: dict, now: datetime, caller: str) -> dict:
        now_iso = _iso(now)
        before = b.status
        b.check_count = u256(int(b.check_count) + 1)
        b.last_check_at = now_iso
        b.last_outcome = r["outcome"]
        b.last_reason = r["reason"]
        if r["outcome"] != RD_UNREADABLE:
            b.last_issue_state = r["state"]
            b.last_state_reason = r["state_reason"]
            b.last_closed_at = r["closed_at"]
            b.status = r["outcome"]  # OPEN | RESOLVED | NOT_RESOLVED mirror the reading
        self._bump("checks")
        self._bump("checks_" + r["outcome"].lower())
        if before != BO_RESOLVED and b.status == BO_RESOLVED:
            self._bump("resolved")
        entry = {
            "n": int(b.check_count), "at": now_iso, "by": caller, "outcome": r["outcome"],
            "reason": r["reason"], "issue_state": r["state"], "state_reason": r["state_reason"],
            "closed_at": r["closed_at"], "html_url": r["html_url"],
            "http_status": int(r["http_status"]), "state_before": before, "state_after": b.status,
        }
        hist = json.loads(self.histories.get(str(bounty_id), "[]"))
        hist.append(entry)
        self.histories[str(bounty_id)] = json.dumps(hist[-HISTORY_LIMIT:])
        return dict(entry, bounty_id=int(bounty_id))

    # ----- release (anyone)

    @gl.public.write
    def release(self, bounty_id: int) -> dict:
        """Anyone may call on a RESOLVED bounty: the full escrow goes to the hunter, once."""
        b = self._bounty(bounty_id)
        if b.status != BO_RESOLVED:
            raise gl.vm.UserError(f"[INVALID] only RESOLVED bounties can be released (now {b.status})")
        amount = int(b.escrow)
        now_iso = _iso(_now())
        b.status = BO_RELEASED
        b.released_at = now_iso
        b.ended_at = now_iso
        b.ended_reason = "released to hunter: issue closed as completed inside the window"
        self._close_out(bounty_id, b)
        self._bump("releases")
        self._pay(b.hunter, amount)
        return {"bounty_id": int(bounty_id), "status": b.status,
                "hunter": b.hunter.as_hex.lower(), "amount": amount}

    # ----- views

    def _view(self, bounty_id: int, b: Bounty, now: datetime) -> dict:
        return {
            "id": bounty_id,
            "sponsor": b.sponsor.as_hex.lower(),
            "hunter": b.hunter.as_hex.lower(),
            "issue_url": b.issue_url,
            "api_url": b.api_url,
            "owner": b.owner,
            "repo": b.repo,
            "issue_number": int(b.issue_number),
            "escrow": int(b.escrow),
            "status": b.status,
            "created_at": b.created_at,
            "deadline_at": b.deadline_at,
            "deadline_passed": now > _from_iso(b.deadline_at),
            "refundable": b.status == BO_NOT_RESOLVED or (
                b.status == BO_OPEN and now > _from_iso(b.deadline_at) and (
                    (b.last_check_at and _from_iso(b.last_check_at) > _from_iso(b.deadline_at)
                     and b.last_outcome == RD_OPEN)
                    or now > _from_iso(b.deadline_at) + timedelta(days=REFUND_GRACE_DAYS))),
            "last_check_at": b.last_check_at,
            "last_outcome": b.last_outcome,
            "last_reason": b.last_reason,
            "last_issue_state": b.last_issue_state,
            "last_state_reason": b.last_state_reason,
            "last_closed_at": b.last_closed_at,
            "check_count": int(b.check_count),
            "released_at": b.released_at,
            "ended_at": b.ended_at,
            "ended_reason": b.ended_reason,
        }

    @gl.public.view
    def get_bounty(self, bounty_id: int) -> dict:
        return self._view(bounty_id, self._bounty(bounty_id), _now())

    @gl.public.view
    def list_bounties(self, offset: int, limit: int) -> list:
        total = int(self.bounty_count)
        start = max(1, int(offset) + 1)
        end = min(total, int(offset) + max(0, min(int(limit), 50)))
        now = _now()
        return [self._view(i, self.bounties[str(i)], now) for i in range(start, end + 1)]

    @gl.public.view
    def bounties_of(self, sponsor: str) -> list:
        """Open (not yet released or refunded) bounties of `sponsor`."""
        key = str(sponsor or "").strip().lower()
        if ADDRESS_RE.match(key) is None:
            raise gl.vm.UserError("[INVALID] sponsor must be 0x + 40 hex characters")
        now = _now()
        out = []
        for i in self._ids(key):
            b = self.bounties[str(i)]
            if b.status not in FINAL_STATES:
                out.append(self._view(i, b, now))
        return out

    @gl.public.view
    def get_check_history(self, bounty_id: int) -> list:
        """Checks of one bounty, newest first (bounded)."""
        self._bounty(bounty_id)
        hist = json.loads(self.histories.get(str(bounty_id), "[]"))
        hist.reverse()
        return hist

    @gl.public.view
    def validate_issue_url(self, issue_url: str) -> dict:
        """Dry-run the issue URL validation before escrowing."""
        try:
            url, owner, repo, number, api_url = _parse_issue_url(issue_url)
        except Exception as e:
            return {"ok": False, "error": str(e), "issue_url": "", "owner": "", "repo": "",
                    "issue_number": 0, "api_url": ""}
        return {"ok": True, "error": "", "issue_url": url, "owner": owner, "repo": repo,
                "issue_number": number, "api_url": api_url}

    @gl.public.view
    def get_stats(self) -> dict:
        counts, locked = {}, 0
        for i in range(1, int(self.bounty_count) + 1):
            b = self.bounties[str(i)]
            counts[b.status] = counts.get(b.status, 0) + 1
            if b.status not in FINAL_STATES:
                locked += int(b.escrow)
        out = {"bounties": int(self.bounty_count), "locked_escrow": locked, "by_status": counts}
        for k in ("checks", "checks_open", "checks_resolved", "checks_not_resolved",
                  "checks_unreadable", "resolved", "releases", "refunds"):
            out[k] = int(self.stats.get(k, u256(0)))
        return out

    @gl.public.view
    def get_config(self) -> dict:
        return {"deadline_days_min": DEADLINE_DAYS_LIMIT[0],
                "deadline_days_max": DEADLINE_DAYS_LIMIT[1],
                "min_check_interval_s": MIN_CHECK_INTERVAL_S,
                "min_create_interval_s": MIN_CREATE_INTERVAL_S,
                "max_bounties": MAX_BOUNTIES,
                "max_bounties_per_sponsor": MAX_BOUNTIES_PER_SPONSOR,
                "max_body_bytes": MAX_BODY_BYTES,
                "check_history_limit": HISTORY_LIMIT,
                "refund_grace_days": REFUND_GRACE_DAYS,
                "future_skew_s": FUTURE_SKEW_S,
                "bounty_states": list(BOUNTY_STATES),
                "reading_outcomes": list(READING_OUTCOMES)}
