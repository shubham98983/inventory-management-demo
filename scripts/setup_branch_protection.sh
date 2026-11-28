#!/usr/bin/env bash
set -euo pipefail

apply=false
approvals=1
while (($#)); do
  case "$1" in
    --apply) apply=true; shift ;;
    --approvals)
      if (($# < 2)) || [[ ! "$2" =~ ^[0-9]+$ ]]; then
        echo '--approvals requires a nonnegative integer' >&2
        exit 1
      fi
      approvals="$2"
      shift 2
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

payload="$(python3 - "$approvals" <<'PY'
import json
import sys

print(json.dumps({
    "required_status_checks": {
        "strict": True,
        "contexts": ["Lint and test", "Security scans", "Docker build and health check", "Team approval gate"],
    },
    "required_pull_request_reviews": {
        "required_approving_review_count": int(sys.argv[1]),
        "require_code_owner_reviews": True,
        "dismiss_stale_reviews": True,
        "require_last_push_approval": True,
    },
    "enforce_admins": True,
    "restrictions": None,
    "allow_force_pushes": False,
    "allow_deletions": False,
    "required_conversation_resolution": True,
}, indent=2))
PY
)"

echo "Proposed main protection: four required checks, $approvals approvals, code-owner review," >&2
echo 'stale-review dismissal, last-push approval, resolved conversations, and admin enforcement;' >&2
echo 'force pushes and deletions disabled. PUT replaces the branch protection settings.' >&2
printf '%s\n' "$payload"

if [[ "$apply" == true ]]; then
  repository="${GITHUB_REPOSITORY:-${GH_REPO:-}}"
  if [[ -z "$repository" ]]; then
    repository="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
  fi
  if [[ ! "$repository" =~ ^[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+$ ]]; then
    echo 'Expected repository OWNER/NAME' >&2
    exit 1
  fi
  echo "Applying the displayed protection settings to $repository main" >&2
  printf '%s\n' "$payload" | gh api -X PUT "repos/$repository/branches/main/protection" --input -
else
  echo 'DRY RUN: no settings changed. Use --apply only after human review.' >&2
fi
