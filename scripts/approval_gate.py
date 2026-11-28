#!/usr/bin/env python3
"""Publish the Team approval gate status using trusted base-branch policy."""

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
import re
import sys
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    """Never forward the GitHub token to a redirect destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# This boundary is replaced with a fake HTTP transport in unit tests.
urlopen = build_opener(NoRedirect()).open


@dataclass
class Decision:
    state: str
    description: str
    missing: list = field(default_factory=list)
    stale: list = field(default_factory=list)
    blocking: list = field(default_factory=list)

    def __post_init__(self):
        if len(self.description) > 140:
            self.description = self.description[:137] + "..."


def is_ai_pr(labels, head_ref, commit_messages):
    reasons = []
    if any((label["name"] if isinstance(label, dict) else label).lower() == "ai-generated"
           for label in labels):
        reasons.append("label")
    if head_ref.startswith(("ai/", "ai-fix/")):
        reasons.append("branch")
    if any(re.search(r"^AI-Assisted:\s*\S+", message, re.IGNORECASE | re.MULTILINE)
           for message in commit_messages):
        reasons.append("commit trailer")
    return bool(reasons), reasons


def parse_approvers(text):
    members = []
    for line in text.splitlines():
        member = line.split("#", 1)[0].strip().removeprefix("@").lower()
        if member and member not in members:
            members.append(member)
    return members


def _review_time(review):
    return datetime.fromisoformat(review["submitted_at"].replace("Z", "+00:00"))


def latest_reviews(reviews):
    decisive = [review for review in reviews if review["state"] not in ("COMMENTED", "PENDING")]
    latest = {}
    for review in sorted(decisive, key=_review_time):
        login = review["user"]["login"].lower()
        if review["state"] == "DISMISSED":
            latest.pop(login, None)
        else:
            latest[login] = review
    return latest


def touches_protected_paths(filenames):
    return any(filename.startswith(".github/") or filename in (
        "scripts/approval_gate.py", "scripts/setup_branch_protection.sh"
    ) for filename in filenames)


def evaluate(pr_author, is_ai, reasons, approvers, reviews, head_sha, changed_files):
    protected = touches_protected_paths(changed_files)
    if not is_ai and not protected:
        return Decision("success", "Not an AI-generated PR: normal review rules apply")
    if is_ai and protected:
        return Decision("failure", "AI PRs may not change governance files; open a human-written PR")
    required = list(dict.fromkeys(member.lower() for member in approvers
                                  if member.lower() != pr_author.lower()))
    if not required:
        return Decision("failure", "No other approvers configured")
    latest = latest_reviews(reviews)
    blocking = sorted(login for login, review in latest.items() if review["state"] == "CHANGES_REQUESTED")
    if blocking:
        return Decision("failure", "Changes requested by: " + ", ".join(blocking), blocking=blocking)
    missing, stale = [], []
    for member in required:
        review = latest.get(member)
        if review and review["state"] == "APPROVED":
            if review["commit_id"] == head_sha:
                continue
            stale.append(member)
        missing.append(member)
    if not missing:
        return Decision("success", f"All {len(required)} required approvers approved the current commit")
    description = "Waiting for: " + ", ".join(missing)
    if stale:
        description += " (stale: " + ", ".join(stale) + ")"
    return Decision("pending", description, missing=missing, stale=stale)


class GateError(Exception):
    """An internal error must never produce a success status."""


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise GateError(f"Unexpected {name}")
    return value


def _object(value, name):
    if not isinstance(value, dict):
        raise GateError(f"Unexpected {name}")
    return value


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", value):
        raise GateError("Unexpected head SHA")
    return value


class GitHub:
    def __init__(self, repo, token):
        self.root = f"https://api.github.com/repos/{repo}/"
        self.token = token

    def request(self, path, *, raw=False, data=None):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "team-approval-gate",
        }
        encoded = None
        if data is not None:
            encoded = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.root + path, headers=headers, data=encoded,
                          method="POST" if data is not None else "GET")
        with urlopen(request, timeout=30) as response:
            result = response.read().decode("utf-8")
        return result if raw else json.loads(result)

    def pages(self, path, limit=None):
        items, page = [], 1
        while True:
            batch = self.request(path + "?" + urlencode({"per_page": 100, "page": page}))
            if not isinstance(batch, list) or len(batch) > 100:
                raise GateError("Unexpected paginated API data")
            remaining = len(batch) if limit is None else limit - len(items)
            items.extend(batch[:remaining])
            if len(batch) < 100 or (limit is not None and len(items) >= limit):
                return items
            page += 1


def _validate_pr(value, repo):
    pr = _object(value, "pull request")
    labels = pr["labels"]
    if not isinstance(labels, list):
        raise GateError("Unexpected labels")
    for label in labels:
        _text(_object(label, "label")["name"], "label name")
    head = _object(pr["head"], "head")
    _text(head["ref"], "head ref")
    _sha(head["sha"])
    _text(_object(pr["base"], "base")["ref"], "base ref")
    _text(_object(pr["user"], "author")["login"], "author login")
    head_repo = _object(head["repo"], "head repository")
    if _text(head_repo["full_name"], "head repository name").lower() != repo.lower():
        raise GateError("Fork pull requests are not supported")
    if type(pr["changed_files"]) is not int or pr["changed_files"] < 0:
        raise GateError("Unexpected changed file count")
    return pr


def _validate_reviews(reviews):
    for review in reviews:
        _object(review, "review")
        _text(_object(review["user"], "reviewer")["login"], "reviewer login")
        if review["state"] not in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "PENDING", "DISMISSED"):
            raise GateError("Unexpected review state")
        if review["state"] != "PENDING":
            if _review_time(review).tzinfo is None:
                raise GateError("Unexpected review timestamp")
        if review["state"] == "APPROVED":
            _sha(review["commit_id"])


def _decision(api, repo, number):
    path = f"pulls/{number}"
    pr = _validate_pr(api.request(path), repo)
    reviews = api.pages(path + "/reviews")
    _validate_reviews(reviews)
    commits = api.pages(path + "/commits", limit=250)
    messages = [_text(_object(_object(commit, "commit")["commit"], "commit details")["message"],
                      "commit message") for commit in commits]
    files = api.pages(path + "/files")
    filenames = []
    for changed in files:
        _object(changed, "changed file")
        filenames.append(_text(changed["filename"], "filename"))
        # A rename away from a protected path also changes that protected file.
        if "previous_filename" in changed:
            filenames.append(_text(changed["previous_filename"], "previous filename"))
    if len(files) != pr["changed_files"]:
        raise GateError("Incomplete changed file list")
    is_ai, reasons = is_ai_pr(pr["labels"], pr["head"]["ref"], messages)
    try:
        approver_text = api.request("contents/.github/APPROVERS?" + urlencode({"ref": pr["base"]["ref"]}), raw=True)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        if is_ai or touches_protected_paths(filenames):
            return pr["head"]["sha"], Decision("failure", "APPROVERS file missing on the base branch")
        approver_text = ""
    decision = evaluate(pr["user"]["login"], is_ai, reasons, parse_approvers(approver_text),
                        reviews, pr["head"]["sha"], filenames)
    return pr["head"]["sha"], decision


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", args.repo) or args.repo.split("/")[1] in (".", ".."):
            raise GateError("Expected --repo OWNER/NAME")
        if not args.pr.isascii() or not args.pr.isdigit() or int(args.pr) < 1:
            raise GateError("Expected a positive PR number")
        if not token:
            raise GateError("GITHUB_TOKEN is required")
        api = GitHub(args.repo, token)
        head_sha, decision = _decision(api, args.repo, int(args.pr))
        if args.dry_run:
            print(json.dumps(asdict(decision)).replace(token, "[redacted]"))
            return 0
        fresh = _validate_pr(api.request(f"pulls/{int(args.pr)}"), args.repo)
        if fresh["head"]["sha"] != head_sha:
            print("PR head changed; skipping status publication")
            return 0
        payload = {"context": "Team approval gate", "state": decision.state, "description": decision.description}
        server, repository, run_id = (os.environ.get(name) for name in (
            "GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
        if server and repository and run_id:
            payload["target_url"] = f"{server.rstrip('/')}/{repository}/actions/runs/{run_id}"
        _object(api.request(f"statuses/{head_sha}", data=payload), "status response")
        print(json.dumps(asdict(decision)).replace(token, "[redacted]"))
        return 0
    except Exception as exc:
        # Do not print response bodies or unsanitized network exception details.
        message = str(exc)
        if token:
            message = message.replace(token, "[redacted]")
        print(f"Approval gate error: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
