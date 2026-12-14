"""
Direct-mode tests for GitHub Issue Bounty Escrow.

Run with:  pytest -q
GitHub API responses are mocked. Fixtures are synthetic but in the real REST API shape
(see docs/design.md); boundary cases are derived from them in conftest.variant().
Bounties are created 2026-12-14T00:00:00Z with a default 30-day deadline
(2027-01-13T00:00:00Z); the completed fixture closed 2026-12-20, inside the window.
"""
import pytest

from conftest import (
    GEN, ISSUE_COMPLETED, ISSUE_MALFORMED, ISSUE_NOT_PLANNED, ISSUE_OPEN, ISSUE_URL,
    as_, at, check_with, create, hexaddr, serve_issue, variant,
)

HUNTER = "0x" + "22" * 20
OTHER = "0x" + "ab" * 20


# ---------------------------------------------------------------- deployment / config


class TestDeploy:
    def test_config(self, escrow):
        cfg = escrow.get_config()
        assert cfg["deadline_days_min"] == 1 and cfg["deadline_days_max"] == 365
        assert cfg["min_check_interval_s"] == 3600 and cfg["min_create_interval_s"] == 60
        assert cfg["max_bounties"] == 500 and cfg["max_bounties_per_sponsor"] == 10
        assert cfg["refund_grace_days"] == 30
        assert cfg["bounty_states"] == ["OPEN", "RESOLVED", "NOT_RESOLVED", "RELEASED", "REFUNDED"]

    def test_empty_stats(self, escrow):
        s = escrow.get_stats()
        assert s["bounties"] == 0 and s["checks"] == 0 and s["locked_escrow"] == 0
        assert s["by_status"] == {}


# ---------------------------------------------------------------- create: validation


class TestCreateValidation:
    @pytest.mark.parametrize("bad", ["not-an-address", "0x123", "", "0x" + "zz" * 20])
    def test_bad_hunter(self, direct_vm, escrow, direct_alice, bad):
        with direct_vm.expect_revert("[INVALID]"):
            create(direct_vm, escrow, direct_alice, hunter=bad)

    def test_zero_hunter(self, direct_vm, escrow, direct_alice):
        with direct_vm.expect_revert("[INVALID]"):
            create(direct_vm, escrow, direct_alice, hunter="0x" + "0" * 40)

    @pytest.mark.parametrize("bad", [
        "http://github.com/gosof32/example-repo/issues/42",          # not https
        "https://gitlab.com/gosof32/example-repo/issues/42",         # not GitHub
        "https://github.com/gosof32/example-repo/pull/42",           # PR URL
        "https://github.com/gosof32/example-repo/issues/42?x=1",     # query junk
        "https://github.com/gosof32/example-repo/issues/42#issuecomment-1",
        "https://github.com/gosof32/example-repo/issues/0",          # issue 0
        "https://github.com/gosof32/example-repo/issues/abc",
        "https://github.com/gosof32/example-repo/issues/",           # no number
        "https://github.com/gosof32/issues/42",                      # no repo
        "https://github.com/-gosof32/example-repo/issues/42",        # owner starts with hyphen
        "https://github.com/go--sof32/example-repo/issues/42",       # owner double hyphen
        "https://github.com/gosof32/example-repo.git/issues/42",     # .git repo
        "https://www.github.com/gosof32/example-repo/issues/42",     # www host
        "",
    ])
    def test_bad_issue_url(self, direct_vm, escrow, direct_alice, bad):
        with direct_vm.expect_revert("[INVALID]"):
            create(direct_vm, escrow, direct_alice, url=bad)

    @pytest.mark.parametrize("days", [0, 366, -5])
    def test_bad_deadline_days(self, direct_vm, escrow, direct_alice, days):
        with direct_vm.expect_revert("[INVALID]"):
            create(direct_vm, escrow, direct_alice, days=days)

    def test_zero_escrow(self, direct_vm, escrow, direct_alice):
        with direct_vm.expect_revert("[INVALID]"):
            create(direct_vm, escrow, direct_alice, value=0)

    def test_create_interval(self, direct_vm, escrow, direct_alice):
        create(direct_vm, escrow, direct_alice)
        with direct_vm.expect_revert("[TOO_SOON]"):
            create(direct_vm, escrow, direct_alice)

    def test_per_sponsor_limit(self, direct_vm, escrow, direct_alice):
        for i in range(10):
            at(direct_vm, minutes=2 * i)
            create(direct_vm, escrow, direct_alice)
        at(direct_vm, minutes=20)
        with direct_vm.expect_revert("[LIMIT]"):
            create(direct_vm, escrow, direct_alice)


class TestCreate:
    def test_create_returns_id_and_fields(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice, days=30)
        assert bid == 1
        v = escrow.get_bounty(1)
        assert v["sponsor"] == hexaddr(direct_alice) and v["hunter"] == HUNTER
        assert v["issue_url"] == ISSUE_URL
        assert v["api_url"] == "https://api.github.com/repos/gosof32/example-repo/issues/42"
        assert v["owner"] == "gosof32" and v["repo"] == "example-repo" and v["issue_number"] == 42
        assert v["escrow"] == 100 * GEN and v["status"] == "OPEN"
        assert v["created_at"] == "2026-12-14T00:00:00Z"
        assert v["deadline_at"] == "2027-01-13T00:00:00Z"
        assert v["deadline_passed"] is False and v["refundable"] is False
        assert v["check_count"] == 0 and v["last_outcome"] == ""

    def test_bounties_of_lists_open(self, direct_vm, escrow, direct_alice, direct_bob):
        create(direct_vm, escrow, direct_alice)
        at(direct_vm, minutes=2)
        create(direct_vm, escrow, direct_bob)
        assert [b["id"] for b in escrow.bounties_of(hexaddr(direct_alice))] == [1]
        assert escrow.bounties_of(OTHER) == []

    def test_get_unknown_bounty(self, direct_vm, escrow):
        with direct_vm.expect_revert("[NOT_FOUND]"):
            escrow.get_bounty(99)

    def test_validate_issue_url_view(self, escrow):
        ok = escrow.validate_issue_url(ISSUE_URL)
        assert ok["ok"] is True and ok["owner"] == "gosof32" and ok["issue_number"] == 42
        assert ok["api_url"].endswith("/repos/gosof32/example-repo/issues/42")
        bad = escrow.validate_issue_url("https://github.com/gosof32/example-repo/pull/42")
        assert bad["ok"] is False and bad["error"]


# ---------------------------------------------------------------- check outcomes


class TestCheck:
    def test_open_issue_stays_open(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        serve_issue(direct_vm, ISSUE_OPEN)
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "OPEN" and r["state_before"] == "OPEN" and r["state_after"] == "OPEN"
        v = escrow.get_bounty(bid)
        assert v["status"] == "OPEN" and v["last_issue_state"] == "open" and v["check_count"] == 1

    def test_completed_inside_window_resolves(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=7)
        serve_issue(direct_vm, ISSUE_COMPLETED)
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "RESOLVED" and r["state_after"] == "RESOLVED"
        assert r["closed_at"] == "2026-12-20T10:00:00Z" and r["state_reason"] == "completed"
        assert escrow.get_bounty(bid)["status"] == "RESOLVED"

    @pytest.mark.parametrize("body,reason", [
        (ISSUE_NOT_PLANNED, "closed_not_completed"),
        (variant(ISSUE_NOT_PLANNED, state_reason="duplicate"), "closed_not_completed"),
        (variant(ISSUE_NOT_PLANNED, state_reason=None), "closed_not_completed"),
        # closed completed before the bounty existed (created 2026-12-14)
        (variant(ISSUE_COMPLETED, closed_at="2026-12-10T10:00:00Z"), "closed_before_creation"),
        # closed completed after the 30-day deadline (2027-01-13)
        (variant(ISSUE_COMPLETED, closed_at="2027-01-20T10:00:00Z"), "closed_after_deadline"),
    ])
    def test_not_resolved_cases(self, direct_vm, escrow, direct_alice, body, reason):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=40)  # after every closed_at above, so none is "future"
        serve_issue(direct_vm, body)
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "NOT_RESOLVED" and r["reason"] == reason
        assert escrow.get_bounty(bid)["status"] == "NOT_RESOLVED"
        assert escrow.get_bounty(bid)["refundable"] is True

    def test_closed_exactly_at_deadline_resolves(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice, days=30)
        at(direct_vm, days=31)
        serve_issue(direct_vm, variant(ISSUE_COMPLETED, closed_at="2027-01-13T00:00:00Z"))
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "RESOLVED"

    def test_closed_one_second_after_deadline_does_not(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice, days=30)
        at(direct_vm, days=31)
        serve_issue(direct_vm, variant(ISSUE_COMPLETED, closed_at="2027-01-13T00:00:01Z"))
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "NOT_RESOLVED" and r["reason"] == "closed_after_deadline"

    def test_check_after_deadline_still_resolves_in_window_completion(
            self, direct_vm, escrow, direct_alice):
        # The anti-rug case: nobody checked before the deadline, sponsor waits it out,
        # but the completion was inside the window, so the hunter still gets paid.
        bid = create(direct_vm, escrow, direct_alice, days=30)
        at(direct_vm, days=45)
        serve_issue(direct_vm, ISSUE_COMPLETED)  # closed 2026-12-20, inside the window
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "RESOLVED" and escrow.get_bounty(bid)["status"] == "RESOLVED"

    @pytest.mark.parametrize("body,status,reason", [
        (None, 200, "fetch_failed"),                       # no mock: fetch fails
        ("missing", 404, "http_error"),                    # private / deleted repo
        ("rate limited", 403, "http_error"),               # GitHub unauthenticated rate limit
        (ISSUE_MALFORMED, 200, "bad_json"),
        (variant(ISSUE_OPEN, number=43), 200, "issue_mismatch"),
        (variant(ISSUE_OPEN, html_url="https://github.com/gosof32/example-repo/issues/43"),
         200, "issue_mismatch"),
        (variant(ISSUE_OPEN, pull_request={"url": "https://api.github.com/x"}), 200, "is_pull_request"),
        (variant(ISSUE_OPEN, state="merged"), 200, "bad_state"),
        (variant(ISSUE_COMPLETED, closed_at=None), 200, "bad_closed_at"),
        (variant(ISSUE_COMPLETED, closed_at="2999-01-01T00:00:00Z"), 200, "future_date"),
        ("x" * 300_000, 200, "too_large"),
    ])
    def test_unreadable_cases(self, direct_vm, escrow, direct_alice, body, status, reason):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=7)
        serve_issue(direct_vm, body=body, status=status)
        r = check_with(direct_vm, escrow, bid)
        assert r["outcome"] == "UNREADABLE" and r["reason"] == reason
        assert escrow.get_bounty(bid)["status"] == "OPEN"  # outage changes nothing

    def test_unreadable_then_readable(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        serve_issue(direct_vm, body=None)
        assert check_with(direct_vm, escrow, bid)["outcome"] == "UNREADABLE"
        at(direct_vm, days=7)  # past the fixture's 2026-12-20 close
        serve_issue(direct_vm, ISSUE_COMPLETED)
        assert check_with(direct_vm, escrow, bid)["outcome"] == "RESOLVED"

    def test_reopened_then_completed_flips_not_resolved(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=5)
        serve_issue(direct_vm, ISSUE_NOT_PLANNED)
        assert check_with(direct_vm, escrow, bid)["outcome"] == "NOT_RESOLVED"
        at(direct_vm, days=7, hours=2)
        serve_issue(direct_vm, ISSUE_COMPLETED)  # reopened, then completed in window
        assert check_with(direct_vm, escrow, bid)["outcome"] == "RESOLVED"

    def test_check_interval(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        serve_issue(direct_vm, ISSUE_OPEN)
        check_with(direct_vm, escrow, bid)
        with direct_vm.expect_revert("[TOO_SOON]"):
            check_with(direct_vm, escrow, bid)
        at(direct_vm, hours=2)
        serve_issue(direct_vm, ISSUE_OPEN)
        assert check_with(direct_vm, escrow, bid)["outcome"] == "OPEN"

    def test_check_resolved_or_final_rejected(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=7)
        serve_issue(direct_vm, ISSUE_COMPLETED)
        check_with(direct_vm, escrow, bid)
        at(direct_vm, days=7, hours=2)
        with direct_vm.expect_revert("[FINAL]"):
            check_with(direct_vm, escrow, bid)

    def test_check_unknown(self, direct_vm, escrow):
        with direct_vm.expect_revert("[NOT_FOUND]"):
            escrow.check(99)


# ---------------------------------------------------------------- release / refund


class TestReleaseRefund:
    def _resolved(self, direct_vm, escrow, alice):
        bid = create(direct_vm, escrow, alice)
        at(direct_vm, days=7)
        serve_issue(direct_vm, ISSUE_COMPLETED)
        check_with(direct_vm, escrow, bid)
        return bid

    def test_release_pays_hunter_exact_escrow(self, direct_vm, escrow, direct_alice, direct_charlie):
        bid = self._resolved(direct_vm, escrow, direct_alice)
        r = as_(direct_vm, direct_charlie, escrow.release, bid)  # anyone may release
        assert r == {"bounty_id": bid, "status": "RELEASED", "hunter": HUNTER, "amount": 100 * GEN}
        assert escrow.get_bounty(bid)["status"] == "RELEASED"
        assert escrow.bounties_of(hexaddr(direct_alice)) == []

    def test_double_release_rejected(self, direct_vm, escrow, direct_alice):
        bid = self._resolved(direct_vm, escrow, direct_alice)
        escrow.release(bid)
        with direct_vm.expect_revert("[INVALID]"):
            escrow.release(bid)

    def test_release_open_rejected(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        with direct_vm.expect_revert("[INVALID]"):
            escrow.release(bid)

    def test_sponsor_cannot_refund_resolved(self, direct_vm, escrow, direct_alice):
        bid = self._resolved(direct_vm, escrow, direct_alice)
        with direct_vm.expect_revert("[INVALID]"):
            as_(direct_vm, direct_alice, escrow.refund, bid)

    def test_refund_not_resolved(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=5)
        serve_issue(direct_vm, ISSUE_NOT_PLANNED)
        check_with(direct_vm, escrow, bid)
        r = as_(direct_vm, direct_alice, escrow.refund, bid)
        assert r == {"bounty_id": bid, "status": "REFUNDED", "refunded": 100 * GEN}
        assert escrow.get_bounty(bid)["status"] == "REFUNDED"

    def test_refund_only_sponsor(self, direct_vm, escrow, direct_alice, direct_bob):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=5)
        serve_issue(direct_vm, ISSUE_NOT_PLANNED)
        check_with(direct_vm, escrow, bid)
        with direct_vm.expect_revert("[FORBIDDEN]"):
            as_(direct_vm, direct_bob, escrow.refund, bid)

    def test_refund_open_before_deadline_rejected(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        with direct_vm.expect_revert("[INVALID]"):
            as_(direct_vm, direct_alice, escrow.refund, bid)

    def test_refund_after_deadline_needs_post_deadline_check(
            self, direct_vm, escrow, direct_alice):
        # Anti-rug: past the deadline with no check at all, refund is still blocked —
        # the issue might have been completed inside the window.
        bid = create(direct_vm, escrow, direct_alice, days=30)
        at(direct_vm, days=31)
        assert escrow.get_bounty(bid)["refundable"] is False
        with direct_vm.expect_revert("[INVALID]"):
            as_(direct_vm, direct_alice, escrow.refund, bid)
        # A post-deadline check reading the issue still open unlocks the refund.
        serve_issue(direct_vm, ISSUE_OPEN)
        assert check_with(direct_vm, escrow, bid)["outcome"] == "OPEN"
        assert escrow.get_bounty(bid)["refundable"] is True
        r = as_(direct_vm, direct_alice, escrow.refund, bid)
        assert r["status"] == "REFUNDED" and r["refunded"] == 100 * GEN

    def test_pre_deadline_open_check_does_not_unlock_refund(
            self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice, days=30)
        at(direct_vm, days=29)
        serve_issue(direct_vm, ISSUE_OPEN)
        check_with(direct_vm, escrow, bid)
        at(direct_vm, days=31)
        with direct_vm.expect_revert("[INVALID]"):
            as_(direct_vm, direct_alice, escrow.refund, bid)

    def test_unreadable_past_deadline_blocks_refund_until_grace(
            self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice, days=30)
        at(direct_vm, days=31)
        serve_issue(direct_vm, body=None)
        assert check_with(direct_vm, escrow, bid)["outcome"] == "UNREADABLE"
        with direct_vm.expect_revert("[INVALID]"):
            as_(direct_vm, direct_alice, escrow.refund, bid)
        at(direct_vm, days=61)  # deadline (30d) + grace (30d) passed
        assert escrow.get_bounty(bid)["refundable"] is True
        r = as_(direct_vm, direct_alice, escrow.refund, bid)
        assert r["status"] == "REFUNDED"

    def test_double_refund_rejected(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        at(direct_vm, days=5)
        serve_issue(direct_vm, ISSUE_NOT_PLANNED)
        check_with(direct_vm, escrow, bid)
        as_(direct_vm, direct_alice, escrow.refund, bid)
        with direct_vm.expect_revert("[INVALID]"):
            as_(direct_vm, direct_alice, escrow.refund, bid)


# ---------------------------------------------------------------- consensus helpers


class TestConsensusHelpers:
    def _reading(self, module, **over):
        r = {"outcome": "RESOLVED", "state": "closed", "state_reason": "completed",
             "closed_at": "2026-12-20T10:00:00Z",
             "html_url": "https://github.com/gosof32/example-repo/issues/42",
             "reason": "ok", "http_status": 200}
        r.update(over)
        return r

    def test_agree_identical(self, module):
        r = self._reading(module)
        assert module._agree(r, dict(r)) is True

    @pytest.mark.parametrize("over", [
        {"outcome": "NOT_RESOLVED"},
        {"state_reason": "not_planned"},
        {"closed_at": "2026-12-21T10:00:00Z"},
        {"html_url": "https://github.com/gosof32/other-repo/issues/42"},
    ])
    def test_disagree_on_any_tuple_field(self, module, over):
        assert module._agree(self._reading(module, **over), self._reading(module)) is False

    def test_unreadable_agrees_regardless_of_reason(self, module):
        a = self._reading(module, outcome="UNREADABLE", state="", state_reason="",
                          closed_at="", html_url="", reason="fetch_failed", http_status=0)
        b = dict(a, reason="http_error", http_status=403)
        assert module._agree(a, b) is True
        assert module._agree(a, self._reading(module)) is False

    @pytest.mark.parametrize("over", [
        {"outcome": "MAYBE"},
        {"reason": "because_i_said_so"},
        {"closed_at": "not-a-date"},
        {"state": "open"},                                   # RESOLVED but state open
        {"html_url": "https://evil.example/issues/42"},
        {"http_status": "200"},
    ])
    def test_malformed_leader_rejected(self, module, over):
        assert module._agree(self._reading(module, **over), self._reading(module)) is False

    def test_missing_keys_rejected(self, module):
        r = self._reading(module)
        del r["closed_at"]
        assert module._agree(r, self._reading(module)) is False
        assert module._agree("not a dict", self._reading(module)) is False


# ---------------------------------------------------------------- views / stats / history


class TestViews:
    def test_list_bounties_paged(self, direct_vm, escrow, direct_alice, direct_bob):
        create(direct_vm, escrow, direct_alice)
        at(direct_vm, minutes=2)
        create(direct_vm, escrow, direct_bob)
        at(direct_vm, minutes=4)
        create(direct_vm, escrow, direct_alice)
        assert [b["id"] for b in escrow.list_bounties(0, 2)] == [1, 2]
        assert [b["id"] for b in escrow.list_bounties(2, 50)] == [3]
        assert escrow.list_bounties(10, 50) == []

    def test_check_history_newest_first_bounded(self, direct_vm, escrow, direct_alice):
        bid = create(direct_vm, escrow, direct_alice)
        serve_issue(direct_vm, ISSUE_OPEN)
        check_with(direct_vm, escrow, bid)
        at(direct_vm, hours=2)
        serve_issue(direct_vm, body=None)
        check_with(direct_vm, escrow, bid)
        hist = escrow.get_check_history(bid)
        assert [h["n"] for h in hist] == [2, 1]
        assert hist[0]["outcome"] == "UNREADABLE" and hist[1]["outcome"] == "OPEN"

    def test_stats(self, direct_vm, escrow, direct_alice, direct_bob):
        create(direct_vm, escrow, direct_alice)
        at(direct_vm, minutes=2)
        bid2 = create(direct_vm, escrow, direct_bob)
        at(direct_vm, days=7)
        serve_issue(direct_vm, ISSUE_COMPLETED)
        check_with(direct_vm, escrow, bid2)
        escrow.release(bid2)
        s = escrow.get_stats()
        assert s["bounties"] == 2 and s["by_status"] == {"OPEN": 1, "RELEASED": 1}
        assert s["locked_escrow"] == 100 * GEN
        assert s["checks"] == 1 and s["checks_resolved"] == 1
        assert s["resolved"] == 1 and s["releases"] == 1 and s["refunds"] == 0
