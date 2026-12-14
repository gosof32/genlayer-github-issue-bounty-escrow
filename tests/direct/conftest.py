import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

GENVM_VERSION = "v0.2.16"  # matches the contract header
ROOT = Path(__file__).resolve().parents[2]
CONTRACT = str(ROOT / "contracts" / "github_issue_bounty_escrow.py")
FIXTURES = ROOT / "tests" / "fixtures"

# Bounties are created at NOW; the default 30-day deadline lands on 2027-01-13T00:00:00Z.
# The completed fixture closed 2026-12-20, inside that window.
NOW = "2026-12-14T00:00:00Z"
GEN = 10 ** 18

ISSUE_URL = "https://github.com/gosof32/example-repo/issues/42"
API_RE = r"api\.github\.com/repos/gosof32/example-repo/issues/42"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# Synthetic fixtures in the real GitHub REST API shape (see docs/design.md).
ISSUE_OPEN = fixture("issue_open.json")
ISSUE_COMPLETED = fixture("issue_closed_completed.json")
ISSUE_NOT_PLANNED = fixture("issue_closed_not_planned.json")
ISSUE_MALFORMED = fixture("issue_malformed.json")


def variant(base_json: str, **over) -> str:
    """A fixture with fields replaced, for boundary cases."""
    d = json.loads(base_json)
    d.update(over)
    return json.dumps(d)


def hexaddr(a) -> str:
    return (a.as_hex if hasattr(a, "as_hex") else str(a)).lower()


def create_args(hunter=None, url=ISSUE_URL, days=30):
    return dict(hunter=("0x" + "22" * 20) if hunter is None else hunter,
                issue_url=url, deadline_days=days)


def serve_issue(vm, body=ISSUE_OPEN, status=200, clear=True):
    """Mock the GitHub API fetch. body=None and status=200 means: no mock (fetch fails)."""
    if clear:
        vm.clear_mocks()
    if body is not None or status != 200:
        vm.mock_web(API_RE, {"status": status, "body": body})


def at(vm, minutes=0, hours=0, days=0, seconds=0, base=NOW):
    t = datetime.fromisoformat(base.replace("Z", "+00:00")) + timedelta(
        minutes=minutes, hours=hours, days=days, seconds=seconds)
    vm.warp(t.isoformat().replace("+00:00", "Z"))
    return t


def deploy(vm, direct_deploy):
    vm.check_pickling = True
    vm.warp(NOW)
    return direct_deploy(CONTRACT, sdk_version=GENVM_VERSION)


@pytest.fixture
def escrow(direct_vm, direct_deploy):
    return deploy(direct_vm, direct_deploy)


@pytest.fixture
def module(escrow):
    return sys.modules[type(escrow).__module__]


def create(vm, escrow, who, value=100 * GEN, **over):
    args = create_args(**over)
    with vm.prank(who):
        vm.value = value
        bid = escrow.create_bounty(**args)
        vm.value = 0
    return bid


def as_(vm, who, fn, *args):
    with vm.prank(who):
        return fn(*args)


def check_with(vm, escrow, bid, who=None):
    if who is None:
        return escrow.check(bid)
    with vm.prank(who):
        return escrow.check(bid)
