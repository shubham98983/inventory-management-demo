# Team review policy

Every AI-generated PR needs approval from every person in `.github/APPROVERS`
except its author. Usernames are case insensitive. An approval counts only for
the current head commit. A new push makes older approvals stale. Comments do
not replace decisions; dismissing a review clears it. Anyone's latest request
for changes blocks approval, even if they are outside the required team.

A PR is recognised as AI-generated if it has the `ai-generated` label (ignoring
case), its branch starts with `ai/` or `ai-fix/`, or any of its first 250 commit
messages contains a line starting `AI-Assisted:` followed by a tool name
(ignoring case). Removing the label alone does not bypass the other signals.
Include an honest AI disclosure in every PR.

AI PRs cannot change `.github/`, `scripts/approval_gate.py`, or
`scripts/setup_branch_protection.sh`. A human must write those changes and
review the governance files line by line. Human PRs changing protected paths
also need approval from every other configured approver. Normal human PRs use
the repository's normal review rules. Renaming a protected file is protected too.

To add or remove a member, open a human-authored PR editing both
`.github/APPROVERS` and `.github/CODEOWNERS`. Keep every member on each
CODEOWNERS rule. The gate reads APPROVERS from the PR's base branch, so a PR
cannot change its own required reviewers. Missing or empty policy fails closed
for AI and protected-path PRs.

Review the complete diff, run the tests, inspect governance and dependency
changes, and submit an approving review on the current commit. All other team
members must do this before the `Team approval gate` status succeeds. A failure
status can accompany a successful `Approval gate runner` job: the job reports
successful publication, while the commit status reports the policy decision.

After humans install and review the workflow on the default branch, an admin
can preview protection with `bash scripts/setup_branch_protection.sh` or choose
the normal minimum review count with `--approvals N` (default 1). The preview
prints JSON and makes no write requests. Applying requires an explicit
`--apply`; it replaces main's protection settings and includes admin enforcement,
the four required CI/status contexts, and code-owner review. This task does not
apply protection. The initial AI-authored installation PR needs human bootstrap
review; once active, the gate rejects AI-authored governance changes.

An emergency bypass must be logged: an admin records a written reason in the
PR and creates a follow-up issue before merging through the available bypass
process. Where admin enforcement prevents bypass, an authorised admin must
record any temporary protection change and restore it afterwards.

Known limits: people can rubber-stamp approvals. Review-event runs use the
workflow from the merge commit, while PR-event runs use the base branch; both
download the gate script from the base branch. Fork PRs are not supported.
Admins can override unless `enforce_admins` is on. The gate is only as
trustworthy as the people who review its governance files. Workflow execution
cannot be verified until it is on the default branch. Detection examines only
the first 250 commits. The protection helper configures settings; it does not
prove that the named checks or trusted workflows have run.
