"""Approval policy tests use only local data and a fake GitHub HTTP boundary."""

import io
import json
import os
import re
import subprocess
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, Request, build_opener
from urllib.response import addinfourl

import pytest

from scripts import approval_gate


ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
OLD_HEAD = "b" * 40
TOKEN = "test-secret-do-not-print"


def review(login="alice", state="APPROVED", commit_id=HEAD, submitted_at="2026-01-01T10:00:00Z"):
    return {
        "user": {"login": login},
        "state": state,
        "commit_id": commit_id,
        "submitted_at": submitted_at,
    }


def decide(**overrides):
    arguments = {
        "pr_author": "author",
        "is_ai": True,
        "reasons": ["label"],
        "approvers": ["author", "alice", "bob"],
        "reviews": [],
        "head_sha": HEAD,
        "changed_files": ["app/service.py"],
    }
    arguments.update(overrides)
    return approval_gate.evaluate(**arguments)


@pytest.mark.parametrize(
    ("labels", "branch", "messages", "expected", "reasons"),
    [
        (["ai-generated"], "feature/x", [], True, ["label"]),
        (["AI-GENERATED"], "feature/x", [], True, ["label"]),
        (["not-ai-generated"], "feature/x", [], False, []),
        ([], "ai/change", [], True, ["branch"]),
        ([], "ai-fix/change", [], True, ["branch"]),
        ([], "mai/x", [], False, []),
        ([], "feature/ai/x", [], False, []),
        ([], "feature/x", ["Subject\n\nAI-Assisted: codex"], True, ["commit trailer"]),
        ([], "feature/x", ["ai-assisted:\tCodex\n"], True, ["commit trailer"]),
        ([], "feature/x", ["AI-Assisted:tool"], True, ["commit trailer"]),
        ([], "feature/x", ["AI-Assisted:   \n"], False, []),
        ([], "feature/x", ["We discussed AI-Assisted: codex in prose"], False, []),
        ([], "feature/x", [" AI-Assisted: codex"], False, []),
        (
            ["AI-generated"],
            "ai/change",
            ["AI-Assisted: codex", "AI-Assisted: another-tool"],
            True,
            ["label", "branch", "commit trailer"],
        ),
    ],
)
def test_is_ai_pr_signals(labels, branch, messages, expected, reasons):
    assert approval_gate.is_ai_pr(labels, branch, messages) == (expected, reasons)


def test_parse_approvers_comments_case_duplicates_and_crlf():
    text = "# team\r\n\r\n @Alice \r\nBOB\r\nalice\r\n  # comment\r\n@bob\r\nCarol\r\n"
    assert approval_gate.parse_approvers(text) == ["alice", "bob", "carol"]
    assert approval_gate.parse_approvers("\n# no members\n") == []


def test_latest_reviews_ignores_comments_and_pending_and_sorts_input():
    approval = review(login="ALICE")
    comments = [
        review(state="COMMENTED", submitted_at="2026-01-03T10:00:00Z"),
        review(state="PENDING", submitted_at="2026-01-04T10:00:00Z"),
    ]
    assert approval_gate.latest_reviews([*reversed(comments), approval]) == {"alice": approval}


def test_latest_reviews_changes_requested_supersedes_approval():
    requested = review(state="CHANGES_REQUESTED", submitted_at="2026-01-02T10:00:00Z")
    assert approval_gate.latest_reviews([requested, review()]) == {"alice": requested}


def test_latest_reviews_dismissal_clears_until_new_review():
    dismissal = review(state="DISMISSED", submitted_at="2026-01-02T10:00:00Z")
    assert approval_gate.latest_reviews([review(), dismissal]) == {}
    newer = review(submitted_at="2026-01-03T10:00:00Z")
    assert approval_gate.latest_reviews([newer, review(), dismissal]) == {"alice": newer}


@pytest.mark.parametrize(
    ("filenames", "expected"),
    [
        ([".github/APPROVERS"], True),
        ([".github/workflows/nested/gate.yml"], True),
        (["scripts/approval_gate.py"], True),
        (["scripts/setup_branch_protection.sh"], True),
        (["scripts/approval_gate.py.bak", "docs/.github/file", "app/service.py"], False),
        ([], False),
    ],
)
def test_touches_protected_paths(filenames, expected):
    assert approval_gate.touches_protected_paths(filenames) is expected


def test_non_ai_unprotected_uses_normal_review_rules():
    decision = decide(is_ai=False, reasons=[], approvers=[])
    assert decision.state == "success"
    assert decision.description == "Not an AI-generated PR: normal review rules apply"
    assert decision.missing == decision.stale == decision.blocking == []


@pytest.mark.parametrize("filename", [".github/APPROVERS", "scripts/approval_gate.py", "scripts/setup_branch_protection.sh"])
def test_ai_pr_cannot_modify_governance(filename):
    decision = decide(changed_files=[filename], reviews=[review(), review("bob")])
    assert decision.state == "failure"
    assert decision.description == "AI PRs may not change governance files; open a human-written PR"


def test_non_ai_governance_change_requires_other_team_approvals():
    waiting = decide(is_ai=False, reasons=[], changed_files=[".github/CODEOWNERS"])
    assert waiting.state == "pending"
    assert waiting.missing == ["alice", "bob"]
    approved = decide(
        is_ai=False,
        reasons=[],
        changed_files=[".github/CODEOWNERS"],
        reviews=[review(), review("bob")],
    )
    assert approved.state == "success"


def test_all_required_current_approvals_exclude_author_and_normalize_usernames():
    decision = decide(
        pr_author="AUTHOR",
        approvers=["Author", "ALICE", "Bob"],
        reviews=[review("ALIce"), review("BOB")],
    )
    assert decision.state == "success"
    assert decision.description == "All 2 required approvers approved the current commit"
    assert decision.missing == decision.stale == decision.blocking == []


@pytest.mark.parametrize("approvers", [[], ["author"], ["AUTHOR"]])
def test_no_other_approvers_fails_closed(approvers):
    decision = decide(approvers=approvers)
    assert decision.state == "failure"
    assert decision.description == "No other approvers configured"


def test_stale_approvals_and_missing_reviewers_are_reported():
    decision = decide(reviews=[review(commit_id=OLD_HEAD)])
    assert decision.state == "pending"
    assert decision.missing == ["alice", "bob"]
    assert decision.stale == ["alice"]
    assert decision.description == "Waiting for: alice, bob (stale: alice)"


def test_new_current_approval_replaces_stale_approval():
    decision = decide(
        reviews=[review(commit_id=OLD_HEAD), review(submitted_at="2026-01-02T10:00:00Z"), review("bob")]
    )
    assert decision.state == "success"
    assert decision.stale == []


def test_reviewer_outside_required_list_does_not_satisfy_policy():
    decision = decide(reviews=[review("outsider"), review("author"), review("alice")])
    assert decision.state == "pending"
    assert decision.missing == ["bob"]


def test_stale_outsider_approval_is_not_reported_as_required():
    decision = decide(reviews=[review("outsider", commit_id=OLD_HEAD), review(), review("bob")])
    assert decision.state == "success"
    assert decision.missing == decision.stale == []


def test_pending_review_with_null_timestamp_does_not_replace_approval():
    approval = review()
    pending = review(state="PENDING", submitted_at=None)
    assert approval_gate.latest_reviews([pending, approval]) == {"alice": approval}


@pytest.mark.parametrize("reviewer", ["alice", "outsider"])
def test_changes_requested_by_anyone_blocks(reviewer):
    decision = decide(reviews=[review(), review("bob"), review(reviewer, state="CHANGES_REQUESTED", submitted_at="2026-01-02T10:00:00Z")])
    assert decision.state == "failure"
    assert decision.blocking == [reviewer]
    assert reviewer in decision.description


def test_dismissed_approval_no_longer_counts():
    decision = decide(reviews=[review(), review(state="DISMISSED", submitted_at="2026-01-02T10:00:00Z"), review("bob")])
    assert decision.state == "pending"
    assert decision.missing == ["alice"]


def test_description_is_bounded_without_losing_machine_readable_details():
    members = [f"team-member-{number:03}" for number in range(40)]
    decision = decide(approvers=members, reviews=[review(members[0], commit_id=OLD_HEAD)])
    assert decision.state == "pending"
    assert len(decision.description) <= 140
    assert decision.missing == members
    assert decision.stale == members[:1]
    blocked = decide(reviews=[review(member, state="CHANGES_REQUESTED") for member in members])
    assert len(blocked.description) <= 140
    assert blocked.blocking == members


class FakeResponse:
    def __init__(self, value):
        self.value = value

    def read(self):
        if isinstance(self.value, bytes):
            return self.value
        return json.dumps(self.value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeGithub:
    """Behaves like urlopen and rejects requests outside the intended API."""

    def __init__(self):
        self.requests = []
        self.pr_reads = 0
        self.next_head = HEAD
        self.approvers = b"author\nalice\nbob\n"
        self.pr = {
            "labels": [{"name": "ai-generated"}],
            "head": {"ref": "feature/change", "sha": HEAD, "repo": {"full_name": "owner/demo"}},
            "base": {"ref": "main"},
            "user": {"login": "author"},
            "changed_files": 1,
        }
        self.pages = {
            "reviews": [[review(), review("bob")]],
            "commits": [[{"commit": {"message": "Change implementation"}}]],
            "files": [[{"filename": "app/service.py"}]],
        }
        self.error_endpoint = None
        self.error = None

    def __call__(self, request, **_kwargs):
        self.requests.append(request)
        parsed = urlsplit(request.full_url)
        assert parsed.scheme == "https"
        assert parsed.netloc == "api.github.com"
        assert request.get_header("Authorization") in (f"Bearer {TOKEN}", f"token {TOKEN}")
        path = parsed.path
        if self.error_endpoint and path.endswith(self.error_endpoint):
            raise self.error
        if request.get_method() == "POST":
            assert path == f"/repos/owner/demo/statuses/{HEAD}"
            return FakeResponse({"id": 1})
        assert request.get_method() == "GET"
        if path == "/repos/owner/demo/pulls/7":
            self.pr_reads += 1
            value = {**self.pr, "head": dict(self.pr["head"])}
            if self.pr_reads > 1:
                value["head"]["sha"] = self.next_head
            return FakeResponse(value)
        if path == "/repos/owner/demo/contents/.github/APPROVERS":
            assert parse_qs(parsed.query).get("ref") == ["main"]
            assert request.get_header("Accept") == "application/vnd.github.raw+json"
            if self.approvers is None:
                raise HTTPError(request.full_url, 404, "Not found", {}, io.BytesIO())
            return FakeResponse(self.approvers)
        endpoint = path.rsplit("/", 1)[-1]
        assert endpoint in self.pages
        assert path == f"/repos/owner/demo/pulls/7/{endpoint}"
        query = parse_qs(parsed.query)
        assert query.get("per_page") == ["100"]
        page_number = int(query.get("page", ["1"])[0])
        pages = self.pages[endpoint]
        return FakeResponse(pages[page_number - 1] if page_number <= len(pages) else [])

    @property
    def posts(self):
        return [request for request in self.requests if request.get_method() == "POST"]


@pytest.fixture
def github(monkeypatch):
    fake = FakeGithub()
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    for name in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(approval_gate, "urlopen", fake)
    return fake


def run_gate(*extra):
    return approval_gate.main(["--repo", "owner/demo", "--pr", "7", *extra])


def assert_token_absent(captured):
    assert TOKEN not in captured.out + captured.err


def test_http_success_posts_exactly_one_status_with_workflow_target(github, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/demo")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    assert run_gate() == 0
    assert github.pr_reads == 2
    assert len(github.posts) == 1
    payload = json.loads(github.posts[0].data)
    assert payload == {
        "context": "Team approval gate",
        "state": "success",
        "description": "All 2 required approvers approved the current commit",
        "target_url": "https://github.com/owner/demo/actions/runs/123",
    }
    assert github.requests[-2].full_url.endswith("/pulls/7")
    assert github.requests[-1].get_method() == "POST"
    assert_token_absent(capsys.readouterr())


def test_dry_run_prints_decision_and_does_not_post(github, capsys):
    github.pages["reviews"] = [[]]
    assert run_gate("--dry-run") == 0
    decision = json.loads(capsys.readouterr().out)
    assert decision["state"] == "pending"
    assert decision["missing"] == ["alice", "bob"]
    assert github.posts == []


def test_failure_status_is_published_with_zero_exit(github, capsys):
    github.pages["files"] = [[{"filename": ".github/workflows/change.yml"}]]
    assert run_gate() == 0
    assert len(github.posts) == 1
    assert json.loads(github.posts[0].data)["state"] == "failure"
    assert_token_absent(capsys.readouterr())


def test_http_detects_branch_and_commit_signals_without_label(github):
    github.pr["labels"] = []
    github.pages["commits"] = [[{"commit": {"message": "Subject\nAI-Assisted: codex"}}]]
    github.pages["reviews"] = [[]]
    assert run_gate() == 0
    assert json.loads(github.posts[0].data)["state"] == "pending"


def test_pagination_reads_later_reviews_commits_and_files(github):
    github.pr["labels"] = []
    github.pages["reviews"] = [[review("outsider") for _ in range(100)], [review(), review("bob")]]
    github.pages["commits"] = [
        [{"commit": {"message": "Human change"}} for _ in range(100)],
        [{"commit": {"message": "AI-Assisted: codex"}}],
    ]
    github.pages["files"] = [
        [{"filename": "app/service.py"} for _ in range(100)],
        [{"filename": ".github/APPROVERS"}],
    ]
    github.pr["changed_files"] = 101
    assert run_gate() == 0
    assert json.loads(github.posts[0].data)["state"] == "failure"
    for endpoint in ("reviews", "commits", "files"):
        pages = [request for request in github.requests if urlsplit(request.full_url).path.endswith(f"/{endpoint}")]
        assert len(pages) == 2


def test_commits_are_limited_to_first_250(github):
    github.pr["labels"] = []
    ordinary = {"commit": {"message": "Human change"}}
    github.pages["commits"] = [
        [ordinary] * 100,
        [ordinary] * 100,
        [ordinary] * 50 + [{"commit": {"message": "AI-Assisted: codex"}}] + [ordinary] * 49,
        [{"commit": {"message": "AI-Assisted: codex"}}],
    ]
    assert run_gate() == 0
    assert json.loads(github.posts[0].data)["description"] == "Not an AI-generated PR: normal review rules apply"
    commit_requests = [request for request in github.requests if urlsplit(request.full_url).path.endswith("/commits")]
    assert len(commit_requests) == 3


@pytest.mark.parametrize("protected", [False, True])
def test_missing_base_approvers_fails_closed_for_ai_or_governance(github, protected):
    github.approvers = None
    if protected:
        github.pr["labels"] = []
        github.pages["files"] = [[{"filename": ".github/CODEOWNERS"}]]
    assert run_gate() == 0
    payload = json.loads(github.posts[0].data)
    assert payload["state"] == "failure"
    assert payload["description"] == "APPROVERS file missing on the base branch"


def test_missing_approvers_does_not_block_non_ai_unprotected_pr(github):
    github.approvers = None
    github.pr["labels"] = []
    assert run_gate() == 0
    assert json.loads(github.posts[0].data)["state"] == "success"


@pytest.mark.parametrize("error_kind", ["http", "network"])
def test_api_error_exits_one_without_posting_success_and_hides_token(github, capsys, error_kind):
    github.error_endpoint = "/reviews"
    if error_kind == "http":
        github.error = HTTPError("https://api.github.com/test", 403, f"Forbidden {TOKEN}", {}, io.BytesIO())
    else:
        github.error = URLError(f"Network problem {TOKEN}")
    assert run_gate() == 1
    assert github.posts == []
    captured = capsys.readouterr()
    assert captured.out or captured.err
    assert_token_absent(captured)


@pytest.mark.parametrize(
    ("endpoint", "invalid"),
    [
        ("reviews", {"message": "unexpected object"}),
        ("reviews", [{"state": "APPROVED"}]),
        ("commits", [{"commit": {}}]),
        ("files", [{"filename": 42}]),
    ],
)
def test_unexpected_api_data_exits_one_without_posting(github, capsys, endpoint, invalid):
    github.pages[endpoint] = [invalid]
    assert run_gate() == 1
    assert github.posts == []
    assert_token_absent(capsys.readouterr())


def test_head_change_between_evaluation_and_posting_skips_status(github, capsys):
    github.next_head = OLD_HEAD
    assert run_gate() == 0
    assert github.pr_reads == 2
    assert github.posts == []
    assert "head" in (capsys.readouterr().out).lower()


def test_missing_token_exits_one_without_network(github, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN")
    assert run_gate() == 1
    assert github.requests == []
    assert "GITHUB_TOKEN" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("labels",), "ai-generated"),
        (("labels",), [{"name": None}]),
        (("head", "sha"), "bad-sha"),
        (("head", "ref"), ""),
        (("base", "ref"), None),
        (("user", "login"), ["author"]),
    ],
)
def test_malformed_pr_metadata_fails_closed(github, capsys, path, value):
    destination = github.pr
    for key in path[:-1]:
        destination = destination[key]
    destination[path[-1]] = value
    assert run_gate() == 1
    assert github.posts == []
    assert_token_absent(capsys.readouterr())


@pytest.mark.parametrize("missing_field", ["repo", "changed_files"])
def test_missing_fork_or_file_count_metadata_fails_closed(github, capsys, missing_field):
    if missing_field == "repo":
        del github.pr["head"]["repo"]
    else:
        del github.pr["changed_files"]
    assert run_gate() == 1
    assert github.posts == []
    assert_token_absent(capsys.readouterr())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "UNEXPECTED"),
        ("submitted_at", "yesterday"),
        ("submitted_at", "2026-01-01T10:00:00"),
        ("submitted_at", None),
        ("commit_id", "bad-sha"),
    ],
)
def test_malformed_review_fields_fail_closed(github, capsys, field, value):
    invalid = review()
    invalid[field] = value
    github.pages["reviews"] = [[invalid]]
    assert run_gate() == 1
    assert github.posts == []
    assert_token_absent(capsys.readouterr())


def test_pending_review_with_null_timestamp_is_accepted_by_http_layer(github):
    github.pages["reviews"][0].append(review(state="PENDING", submitted_at=None))
    assert run_gate() == 0
    assert json.loads(github.posts[0].data)["state"] == "success"


def test_fork_pr_is_rejected_before_posting(github, capsys):
    github.pr["head"]["repo"] = {"full_name": "outsider/demo"}
    assert run_gate() == 1
    assert github.posts == []
    captured = capsys.readouterr()
    assert "fork" in captured.err.lower()
    assert_token_absent(captured)


def test_incomplete_changed_file_list_fails_closed(github, capsys):
    github.pr["changed_files"] = 2
    assert run_gate() == 1
    assert github.posts == []
    assert "file" in capsys.readouterr().err.lower()


def test_rename_away_from_governance_is_still_protected(github):
    github.pages["files"] = [[{
        "filename": "docs/old-approvers.txt",
        "previous_filename": ".github/APPROVERS",
        "status": "renamed",
    }]]
    assert run_gate() == 0
    payload = json.loads(github.posts[0].data)
    assert payload["state"] == "failure"
    assert payload["description"] == "AI PRs may not change governance files; open a human-written PR"


def test_no_redirect_handler_never_forwards_token_to_another_host():
    requests = []

    class LocalHTTPS(HTTPSHandler):
        def https_open(self, request):
            requests.append(request)
            headers = Message()
            headers["Location"] = "https://attacker.invalid/collect-token"
            response = addinfourl(io.BytesIO(b""), headers, request.full_url, code=302)
            response.msg = "Found"
            return response

    opener = build_opener(LocalHTTPS(), approval_gate.NoRedirect())
    request = Request("https://api.github.com/repos/owner/demo", headers={"Authorization": f"Bearer {TOKEN}"})
    with pytest.raises(HTTPError) as error:
        opener.open(request)
    assert error.value.code == 302
    assert len(requests) == 1
    assert requests[0].full_url == "https://api.github.com/repos/owner/demo"


@pytest.mark.parametrize("repo", ["https://attacker.invalid/repo", "owner/repo/extra", "owner/../repo"])
def test_invalid_repository_does_not_send_token(github, capsys, repo):
    assert approval_gate.main(["--repo", repo, "--pr", "7"]) == 1
    assert github.requests == []
    assert_token_absent(capsys.readouterr())


def test_workflow_uses_only_trusted_base_script_and_required_permissions():
    text = (ROOT / ".github/workflows/approval-gate.yml").read_text()
    assert re.search(r"^name:\s*['\"]?Approval gate['\"]?\s*$", text, re.MULTILINE)
    assert "pull_request_target:" in text
    assert "pull_request_review:" in text
    for event in ("opened", "reopened", "synchronize", "labeled", "unlabeled", "ready_for_review", "edited", "submitted", "dismissed"):
        assert event in text
    assert not re.search(r"^\s*(?:-\s*)?uses\s*:", text, re.MULTILINE)
    assert "actions/checkout" not in text
    assert re.search(r"permissions:\s*\n(?:[ \t]+.*\n)*?[ \t]+statuses:\s*write", text)
    assert "contents: read" in text
    assert "pull-requests: read" in text
    assert "cancel-in-progress: true" in text
    assert "ubuntu-latest" in text
    assert "Approval gate runner" in text
    assert "gh api" in text
    assert "application/vnd.github.raw+json" in text
    assert "contents/scripts/approval_gate.py" in text
    assert "python3" in text
    assert "${{ github.event.pull_request.base.ref }}" in text
    assert "${{ github.event.pull_request.number }}" in text
    assert "${{ github.repository }}" in text
    for forbidden in ("title", "head.ref", "body", "labels"):
        assert "${{ github.event.pull_request." + forbidden not in text
    run_lines = []
    in_run = False
    run_indent = 0
    for line in text.splitlines():
        if re.match(r"\s*(?:-\s*)?run:", line):
            in_run = True
            run_indent = len(line) - len(line.lstrip())
            run_lines.append(line)
        elif in_run and line.strip():
            indent = len(line) - len(line.lstrip())
            if indent <= run_indent:
                in_run = False
            else:
                run_lines.append(line)
    assert not any("${{" in line for line in run_lines)


@pytest.mark.parametrize("approval_count", [1, 2])
def test_branch_protection_dry_run_is_json_and_never_writes(tmp_path, approval_count):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "gh-calls"
    gh = fake_bin / "gh"
    gh.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$*" >> "$GH_CALLS"\n'
        'if [ "$1" = "repo" ] && [ "$2" = "view" ]; then\n'
        '  printf "owner/demo\\n"\n'
        '  exit 0\n'
        'fi\n'
        'echo "Unexpected gh call" >&2\n'
        'exit 91\n'
    )
    gh.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
        "GITHUB_REPOSITORY": "owner/demo",
        "GH_REPO": "owner/demo",
        "GH_CALLS": str(calls),
    }
    arguments = ["bash", str(ROOT / "scripts/setup_branch_protection.sh")]
    if approval_count != 1:
        arguments += ["--approvals", str(approval_count)]
    result = subprocess.run(arguments, capture_output=True, text=True, env=environment, check=False)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["required_status_checks"]["contexts"] == [
        "Lint and test", "Security scans", "Docker build and health check", "Team approval gate"
    ]
    assert payload["required_pull_request_reviews"] == {
        "required_approving_review_count": approval_count,
        "require_code_owner_reviews": True,
        "dismiss_stale_reviews": True,
        "require_last_push_approval": True,
    }
    assert payload["enforce_admins"] is True
    assert payload["restrictions"] is None
    assert payload["allow_force_pushes"] is False
    assert payload["allow_deletions"] is False
    assert payload["required_conversation_resolution"] is True
    for call in calls.read_text().splitlines() if calls.exists() else []:
        assert not call.startswith("api "), "Dry run must not call a write API"
