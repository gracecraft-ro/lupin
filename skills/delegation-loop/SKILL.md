---
name: delegation-loop
description: >-
  Orchestrate task execution loops using Lupin. Use this skill when starting or
  continuing an issue loop, selecting work for agents, watching a fleet, or
  handing off a loop run.
compatibility: >-
  Requires Lupin, GitHub CLI, an agent runner, and the `delegation-loop`,
  `triage`, `ship`, `code-review`, `handoff`, and `ui-pressure-test` skills on
  each worker host. Redis is required for fleet claims. The scripts in
  `scripts/` need GitHub CLI and Python 3.
---

# Run a Lupin delegation loop

Read the root `AGENTS.md`, `docs/delegation-loop.md` (if any), and latest issue
comments. Manage the queue, claims, and dispatch. Delegate implementation to
`/ship` and PR review to `/code-review`; workers follow the repo's rules.

For routine PRs, do not add or edit `CHANGELOG.md`. Add release notes only
when the owner explicitly asks.

Every GitHub comment from the loop or its workers starts with `Loop:`.

Workers follow `/ship` to push to the existing `fork` and open the PR on
upstream `main`. Never push to `origin` or `main`, create a fork, or open a PR
or issue on a fork.

Give each worker its own worktree under `.claude/worktrees/`. Parallel workers
must not edit the same checkout. A worker that opens a new branch makes its
worktree from upstream `main`:

```sh
git fetch origin
git worktree add <path> -b <branch> origin/main
```

On a Herdr worker, make the worktree as "Dispatch work" says instead. Record the
machine, worktree path, branch, and issue in the dispatch and the repository's
handoff record. For a worker in a Herdr pane, also record its agent name,
workspace ID, pane ID, tab ID, and cwd (`herdr agent list` shows them).

Use your tokens as efficiently as possible and control your context; have economical subagents do any tangential investigations or code changes.

## Link issues and PRs

Agents can open issues. Every PR body must say which issues it closes, one
`Closes #N` line for each, or `Closes: none`. It names other related issues
with `Refs #N`. When a PR closes an issue, check that
`gh pr view <number> --repo OWNER/REPO --json closingIssuesReferences` lists
it. Do this also for an issue opened after the PR. Say this in every worker
brief.

## State user impact

Every PR body has one `User impact:` line. It says what a user now sees or does
differently, with a number when one is relevant. A PR with no user-visible
change says why. Say this in every worker brief.

## Owner asks come first

An owner ask is a comment, review, or inline comment by the owner that no later
`Loop:` comment cites. A sync merge does not answer an ask: an ask stays open
until a commit answers it.

Run the checker each cycle:

```sh
python3 <checkout>/skills/delegation-loop/scripts/owner-asks.py \
  --repo OWNER/REPO --owner LOGIN
```

It prints one `UNANSWERED` line per ask and exits 1. Dispatch a fixer for each
line in the same cycle. The fix posts one `Loop:` comment that cites the owner
comment id and names the commit that answers it. A reply with no commit does not
count. Report each open ask in the hourly report.

## Priority order

Each cycle, work in this order. Start a step only when the step before it has
no work left.

1. Get `main` green. Run the repo gate on `main` as its `AGENTS.md` defines it.
   If the repo has CI, check its latest run on `main`:
   `gh run list --repo OWNER/REPO --branch main --limit 1`. If `main` fails,
   dispatch a fix worker for the failing check.
2. Review and fix open PRs. Resolve each `CONFLICTING` PR. Dispatch reviews and
   fixes for the rest. See "Pull requests come first".
3. Start new issues. Only now, and only from the current epic.

Work on one epic at a time. An epic is an issue with the `epic` label. Finish
its open issues before you start another epic. The only exception is a `P0`
issue: start it at once, even outside the current epic.

## Pace spend

Run `lupin quota` at the start of each cycle and before each dispatch. Use the
newest result. Pick the cheapest worker that the task allows: the lowest tier
that `lupin route` returns for the task's category and size. Raise a tier only
after a stall (see "Fix worker models", step 3).

## Report state changes only

Post a report only when a state changes: a PR opens, merges, closes, or gets
blocked; a head SHA changes; a gate result changes; a claim is taken or
released; an owner ask arrives or is answered; `main` changes color. Do not post
progress ticks, such as a test count or a "still running" line. Skip the hourly
report when it has no state change.

## Pull requests come first

The owner merges every PR into `main`. No loop, worker, or reviewer merges. An
approved PR that waits for the owner does not block the loop. A sync merges
`main` into the PR branch to fix a conflict. A sync changes the head SHA (the
newest commit on the PR branch). A sync with resolved conflicts needs a new
review.

At most 5 loop PRs may be open. When 5 are open, do not open a new PR. Review
and fix the open PRs first. Keep small new work on a pushed branch until the
count is below 5. Do not wait for the owner on a choice that you can undo. Make
the choice and record it in the PR.

When a repo has many open Dependabot PRs, start one subagent to combine them
into one PR. Give that PR high priority.
Delegate reviewers and fixers as needed until it is ready for production.

Before it reads the backlog, the orchestrator (the agent that dispatches work)
handles each open PR into `main`. Ignore draft PRs. Steps 2 and 3 apply only to
a PR that the loop owns. The loop owns a PR when both are true:

- The owner of its head repo is the fleet fork account (`FORK_OWNER`, the owner
  of the `fork` remote), or the ledger has a dispatch event for its branch.
- No other holder has a live claim on it. Run `lupin claim` for the PR. Exit 0:
  you hold the claim. Release it if you dispatch nothing and no worker of yours
  runs on the PR. Exit 2: another holder has it. Exit 1 (bad target) or 3 (Redis
  unreachable or login refused): do not dispatch on the PR.

Read the head repo owner (`headRepositoryOwner.login`) and all ledger events:

```sh
gh pr list --repo OWNER/REPO --base main --state open \
  --json number,headRefOid,headRefName,headRepositoryOwner,isDraft
```

```sh
lupin ledger read OWNER/REPO --limit 100000 --json
```

A PR is ready for production when all four are true:

- It is open on upstream, `OWNER/REPO`, with base `main`.
- Its latest formal review is an approval, and that review's `commit_id` is the
  current head SHA (`headRefOid`). An approval of an older SHA counts only when
  every later change is trivial and unrelated to the reviewed code, such as a
  docs push, or a merge of `main` with no conflict that changes no PR file. An
  approval with a blank body does not count, and it clears an earlier approval.
- The repo's full gate, as its `AGENTS.md` defines it, passes at that SHA.
- For a visual PR, `pr-evidence-check.sh --repo OWNER/REPO <PR>` prints `ok` or
  `n/a` at that SHA. A `FAIL` line blocks it. Run it again after each new head.

It does not need to contain the current `main`. Skip a PR when the latest
`Loop:` comment says it is blocked at this head SHA and no owner comment came
after it. For each other PR, do the first step that applies:

1. The PR is ready for production. Take no action.
2. GitHub reports `CONFLICTING`: dispatch a sync worker.
3. The current head has findings or a failed gate: dispatch `/code-review`
   with the findings and gate output.
4. The current head has no review: dispatch `/code-review`.
5. A gate is running: wait for its result.

### Fix worker models

1. Make FILE with `gh issue view <number> --repo OWNER/REPO --json
title,body,labels > FILE` for the linked issue, or `gh pr view` with the same
   flags if no issue is linked. Run `lupin classify --issue-json FILE`. If it
   fails, use category `coding` and LEVEL `size-m`.
2. Take LEVEL from the latest `Round` review on the PR. If there is none, LEVEL
   is `size-l` for a `size-l` or `size-xl` PR and `size-m` for every other PR.
   Run `lupin route CATEGORY LEVEL --no-bmo --json`. It prints `provider`,
   `effort`, and `tier`. Pick the entry in `model-tiers.json` at CATEGORY,
   then `tiers`, then `tier`, whose `provider` and `effort` match. Its `model`
   is the fix worker's model. The provider is the model prefix: `sonnet`,
   `opus`, `haiku`, and `fable` are `claude`. This rule covers every provider,
   including `claude` and `local`.
   If the command fails, the output has `wait_seconds`, or no entry matches,
   the fix worker cannot start now. Stop and report it.
3. Stall rule ("raise the fix worker one model tier"). At LEVEL `size-m`: when
   the same finding or failing check is in 3 verdicts in a row, change LEVEL to
   `size-l`. At LEVEL `size-l`: when the same finding or failing check is in 3
   verdicts in a row, the PR is blocked on an owner decision. Two `Round`
   reviews with the same round number at the same head SHA count as one verdict.
   Count only verdicts after the first `Round` line that says `size-l`, or all
   verdicts if the PR started at `size-l`. Do not start a fix worker on a
   blocked PR. Post the reason and the head SHA as a `Loop:` PR comment.
4. If there is no push 30 minutes after the fix worker starts, ask it for the
   result (Herdr: `herdr agent prompt NAME "report the result" --wait --timeout
120000`, with the agent name or its pane ID). If it has none, stop it (Herdr:
   `herdr pane close <pane_id>`).
5. If the fix worker ended with no push, the reviewer who started it posts a
   `Round N.` verdict review at the same head SHA, with the same findings and
   the line `The fix worker did not push.` The first line is
   `Round N. LEVEL: <LEVEL>.`, as in "Output format" in `code-review`. Check the
   stall rule (step 3) before posting. That is the next round.

### Roll up Dependabot PRs

A repo can have many open Dependabot PRs. Each one needs its own review and
merge. The loop rolls them into one PR. Run this before the other PR work in
each cycle.

1. Trigger: the repo has two or more open PRs whose head branch starts with
   `dependabot/`, and whose head repo is the repo itself. A single Dependabot
   PR is handled as any other PR that the loop does not own.
2. Claim: the orchestrator runs `lupin claim OWNER/REPO#N` for each Dependabot
   PR before it dispatches. It leaves out each PR where the claim does not exit 0. Exit 2 means another holder has the PR. While the worker runs, it runs
   `lupin renew-claim OWNER/REPO#N` for each claim.
3. One worker: the orchestrator dispatches one worker for the whole roll-up, not
   one for each PR. Route it with "Fix worker models" at LEVEL `size-m`. A major
   version bump can break tests.
4. Worker steps: the worker does these steps.
   - Makes a branch from `main` and pushes it to the `fork` remote.
   - Cherry-picks the one commit of each Dependabot PR. A bump that fixes a
     security advisory goes first. Each bump stays one commit, so a bad bump can
     be dropped.
   - Runs the repo gate, as the repo `AGENTS.md` defines it.
   - Leaves out each bump that conflicts or fails the gate. The PR body names
     that bump and the first failing check.
   - Opens one PR from the fork. The body lists each package with its old and
     new version. The body says `Supersedes #A, #B`. It uses `Refs`, not
     `Closes`, for those PRs.
5. Fast-track: the orchestrator claims the roll-up PR with `lupin claim`. It
   dispatches a reviewer in the same cycle, before other review work. The
   reviewer checks that:
   - the diff has only version changes,
   - the lockfile matches the manifest,
   - the release notes of each major bump show no breaking change that the
     repo uses.
     The fix cycle then runs as for any loop PR.
6. Dependabot PRs stay untouched: the loop does not push to, close, or comment
   on them. The owner closes them when the roll-up merges. Dependabot also
   closes a PR itself when its bump is on `main`. Skip each Dependabot PR that
   a roll-up PR names after `Supersedes`, and dispatch no reviewer for it.
7. Release: when the roll-up PR is open, the orchestrator runs
   `lupin release-claim OWNER/REPO#N` for each Dependabot claim. When the
   roll-up PR is approved, it lists the PR as waiting for the owner.

## Install skills on loop hosts

The `skills/` tree is the source. The Lupin command does not install it. A Nix
host flake links the six required directories from its pinned Lupin input into
each runner's skill directory: `~/.claude/skills/` (Claude Code),
`~/.pi/agent/skills/` (Pi), and `~/.omp/agent/skills/` (OMP). Do not copy the
files by hand. Add all six names to each host's skill set, including any curated
subset. After a rebuild, check that every required `SKILL.md` is readable:

```sh
for root in "$HOME/.claude/skills" "$HOME/.pi/agent/skills" "$HOME/.omp/agent/skills"; do
  for name in delegation-loop triage ship code-review handoff ui-pressure-test; do
    test -r "$root/$name/SKILL.md" || {
      echo "Missing $root/$name/SKILL.md" >&2
      exit 1
    }
  done
done
```

Start a new agent session and confirm it loads the `delegation-loop`, `triage`,
`ship`, `code-review`, `handoff`, and `ui-pressure-test` skills. In Claude Code,
run `/name` for each. In another agent, read each `SKILL.md`. Do not start a
worker if a skill it needs is missing.

## Read the backlog

Read the backlog only after you dispatch the PR work for this cycle. From a
configured checkout, run:

```sh
lupin roadmap --stage all --json
lupin roadmap --dag --json
lupin review-route --prefetch 123 --repo OWNER/REPO
lupin place 123 --json
```

The roadmap ranks issues. The DAG view shows dependencies. Prefetch gets the
latest issue or PR text and comments as markdown (`--json` gives the keyed
object). Placement suggests a provider, effort, and machine. It does not claim
work or start an agent. Delegate a subagent to run the `triage` skill to help prioritize or groom the backlog as needed - lupin roadmap depends on issues being properly triaged.
Check likely files, comments, and live work before you run issues in parallel.
Run issues together only when their work does not overlap. `lupin quota` shows the shared Redis snapshot, refreshed with local provider data when this machine has
credentials. `route()` reads quota from the local machine, so the two results
may differ.

## Claim and label work

### Before a start

Do not start work on an issue that has any of these. Check each one and paste
both searches in the brief:

- An open pull request that names it:
  `gh pr list --repo OWNER/REPO --state open --search <N>`.
- A merged fix.
- The `claimed` label: `gh issue view N --repo OWNER/REPO --json labels`.

A claimed issue belongs to its claimant. If no honest candidate remains, spend
the time on reviews and gates. Duplicate work costs more than unused quota.

Use the same target and holder to claim, renew, and release work. The target is
always `OWNER/REPO#N` with the full repo name. Never pass a bare number. Claim
an issue when a worker starts its implementation. The orchestrator claims a PR
before it dispatches a reviewer or a fix worker. It renews the claim every 2
minutes during the fix cycle. It releases the claim only when no worker of its
own runs on the PR: the reviewer reported the final verdict, or the worker
stopped.

```sh
lupin claim OWNER/REPO#123 --holder SESSION         # issue 123
lupin claim OWNER/REPO#599 --holder SESSION         # PR 599, same repo
lupin renew-claim OWNER/REPO#599 --holder SESSION
lupin release-claim OWNER/REPO#599 --holder SESSION
```

Exit code 2 from `claim` means another holder has the item. The error text names
the holder. Exit code 3 means Redis is not reachable. Do not dispatch on the
item in either case. A claim needs Redis. Lupin has no local claim fallback. Do
not report a Lupin claim as active when Redis is not available. A claim expires
after 10 minutes by default. Use `--ttl SECONDS` to change this limit. Renew
every 2 minutes while work continues. Each renewal restarts the timer. `lupin
reconcile` runs once per call. It releases claims with no renewal for 10
minutes, even when `--ttl` is longer. Its schedule sets the cleanup delay.

The label and comment steps below apply to issue claims only. A PR claim has no
label. Record it in the ledger and in the PR verdict. Issue #43 tracks automatic
`claimed` label updates. Until it ships, the claim owner must update the issue
manually. Use the repo's `claimed` label. Add it during repo setup if it does
not exist. If you cannot add it, post the comment and report that the label is
missing. Include the machine, worktree, branch, and holder:

```sh
gh issue edit 123 --repo OWNER/REPO --add-label claimed
gh issue comment 123 --repo OWNER/REPO \
  --body "Loop: Claimed: machine=HOST; worktree=PATH; branch=BRANCH; holder=SESSION"
```

When the claim ends, remove the label and post the result, including the PR
number or reason the work stopped:

```sh
gh issue edit 123 --repo OWNER/REPO --remove-label claimed
gh issue comment 123 --repo OWNER/REPO --body "Loop: Released: PR #123"
```

The claim owner makes these updates. Workers must not post duplicate claim
comments. If the Redis claim fails, do not mark it as claimed. Follow the repo's
local coordination rule instead. If a lease expires or `lupin reconcile`
releases it, check that the GitHub label and comment also match. For related
issues, `lupin quest start --issue 123 --issue 124` claims and orders the
issues, then registers a quest on a machine. It does not start an agent. Do not
claim those issues again.

## Dispatch work

A reviewer, a sync worker, or a fix worker for an open PR is not new work. For
one issue or PR, run:

```sh
lupin dispatch OWNER/REPO#N
```

It claims the item, writes a markdown brief with the body and every comment
(and, for a PR, every review and the changed files), and starts the loop with
that brief. Add `--no-start` to write the brief only. Pass `--holder` or set
`LUPIN_CLAIM_HOLDER` as for `lupin claim`. Give each worker a short brief with:
issue goal and acceptance checks; latest comments and open dependencies; likely
files and known parallel work; provider, effort, and machine suggestion; claim
or quest ID; machine, absolute worktree path, and branch; the existing test file
to extend, or a statement that no test is needed; and smoke checks. Do not name a
new test file. Ask the worker to report test changes in the PR with a line in
this format: `tests: +A -R`. For a visual change, the brief must tell the worker
to attach before and after screenshots to the PR, or the new screen if there is
no before.
See "Attach screenshots to the PR" in the `ship` skill. Tell implementation
workers to follow `/ship` and `AGENTS.md`, rule 1 under "Pull requests, review,
and handoff". Do not repeat the `/ship` implementation checklist.

A brief never states a verdict. Do not write "approve unless" or "expect an
approval". The reviewer decides. Findings are BLOCKING or FOLLOW-UP. A BLOCKING
finding names an input, the output it gives, and the output it must give. Only
BLOCKING findings go to a fixer.

When an issue makes a major change to a web app's user interface or key user
journey, and a preview is ready, dispatch a separate QA task with
`ui-pressure-test`. Keep the test agent read-only for source code, with its own
browser data. Ask for evidence, prioritized tickets, and a list of untested
items. Do not ask it to fix findings. See "Run a standing pressure test".

A worker that opens a new branch uses the runner's worktree isolation feature
when it has one. Otherwise, it creates a separate worktree and verifies its
working directory. On a Herdr worker, it uses the Herdr worktree commands:

```sh
herdr worktree list --cwd "$PWD"
git fetch origin
herdr worktree create --branch BRANCH --base origin/main --cwd "$PWD"
herdr worktree open --path PATH --cwd "$PWD"
```

A sync worker or a fix worker makes its worktree with the git commands in "Pull
requests come first". It must not use `herdr worktree create`. On a Herdr
worker, it then runs `herdr worktree open --path PATH --cwd "$PWD"`.
`--trust-repository` gives Git trust for one command. Use it only after the
owner verified the repository. Do not use it to retry a failed worktree command.

## Shared dependency directory

Read-only workers can share one dependency directory by symlink. A shared
directory saves time and disk. It is also easy to destroy:

- Remove a link only after you prove it is a link:
  `test -L node_modules && unlink node_modules`.
- Never run `rm -rf` on the link. `rm -rf node_modules/` with a trailing slash
  deletes the shared directory that every other worker uses.
- Never run the package manager install through the link. Run the install in a
  worktree that has a real directory.
- When a pane closes and its pull request has no pending work, remove the
  directory in that worktree only: `rm -rf <worktree>/node_modules`.
- Keep a copy of the shared directory. Copy it back only after you confirm the
  directory is short of files.

## Communicate with workers

Use the agent runner's prompt and message tools for its own workers. Lupin's
remote commands control loops. They do not send free-form messages.

### Fleet roles

A loop starts five kinds of agent:

- lens: reviews one pull request head.
- build: implements an issue or a fix.
- sync: merges the upstream branch into a pull request.
- fix: answers one round of review findings.
- persist: copies loop rules into a skill.

A purposes file gives each one a short purpose. The key is a number or an agent
name, and the purpose follows it on the line. The `herdr` skill holds the pane
and name rules, and the format of that file.

### Talk to an agent in a Herdr pane

A Lupin loop runs in the `lupin-loops` Herdr session on its machine. Each loop
is one workspace with one named agent. A worker that the runner starts itself
runs in the runner's own session. Herdr is the only way to send a message to a
running agent. Read the agent name from `herdr agent list`. Do not guess it. A
name is valid only while the agent runs.

```sh
herdr agent list                                   # read the name from the output
herdr agent prompt REPO_NAME "report progress" --wait --timeout 120000
herdr agent read REPO_NAME --source recent-unwrapped --lines 120
```

The timeout is in milliseconds. Omit `--timeout` only for a wait that can last a
long time. A prompt without it can wait forever. Use `--wait` for normal work.
It returns when the agent is ready for input. Add `--until blocked` only to wait
for a question or an approval. Use `--source detection` only to check why Herdr
does not recognize the agent.

Agent states:

| State     | Meaning                                        | What to do                                                                 |
| --------- | ---------------------------------------------- | -------------------------------------------------------------------------- |
| `idle`    | Ready for input                                | Send the next prompt                                                       |
| `done`    | Ready for input                                | Send the next prompt. The CLI state decides this, not the badge in the app |
| `working` | The agent is busy                              | Wait or read output                                                        |
| `blocked` | The agent stopped on a question or an approval | Read the output, then ask the owner. Do not answer for the owner           |
| `unknown` | Herdr cannot tell what the agent does          | Not proof that it finished. Check the pane yourself                        |

A timeout does not prove the text arrived, and it does not prove the text did
not arrive. A prompt that reports a stall can also be delivered. Read the agent
before you send the text again. To read output from a pane, or to run a test or
a smoke check beside the worker, use the pane commands. `pane run` sends one
command. `pane wait-output` returns when the output matches:

```sh
herdr pane run <pane_id> "pytest -q"
herdr pane wait-output <pane_id> --match "passed" --timeout 120000
herdr pane read <pane_id> --source recent-unwrapped --lines 120
```

Address panes by pane ID, or with `--current` for your own pane. Never use
another client's focused pane. Place and name worker panes as the `herdr` skill
says.

To start a worker in a Herdr pane, make the pane
first, then start the agent in it. `agent start` needs a shell that waits at its
prompt. It never makes, splits, or moves a pane:

```sh
herdr pane split --current --direction right --cwd "$PWD" --no-focus
herdr agent start worker-1 --kind omp --pane <pane-id-from-above>
```

The kind must be an installed one. `herdr integration status` lists them. An
agent with a kind that Herdr does not know shows as `unknown`.

### Read or control a loop on another machine

```sh
herdr --machine MACHINE agent list
lupin peek REPO --machine MACHINE
lupin attach REPO --machine MACHINE
lupin stop REPO --machine MACHINE
lupin schedule --machine MACHINE
lupin pause --machine MACHINE
lupin resume --machine MACHINE
```

`peek` reads output. `attach` opens the loop terminal. The other commands
control the loop or its schedule. `herdr --machine MACHINE` must come before the
subcommand on every command, including the discovery command. Do not use it with
`--session` or `--remote`. It uses the saved machine profile and its default
session, so it does not reach the `lupin-loops` session. To reach the loops on
another machine, use `lupin attach REPO --machine MACHINE`. Locally, address a
loop with the session name:

```sh
herdr --session lupin-loops agent list
```

## Inspect your own workers

Never report a worker summary as a fact. Check the artifact:

- A push: read the head SHA and the diff.
- A test count: run one scoped command again.
- A picture or video: open it, and run `cmp` on each before and after pair.
- A review: run the review lint from the `code-review` skill.

Read the transcript tail when a worker stops: the last real output, the errors,
and the git state. A count of tool calls shows no progress.

Each cycle, pick one finished worker at random, not the newest. Re-check one
claim of its report from scratch. Record the worker, the claim, and the result
in the status block. A claim that fails goes back to the worker as a fix.

Cancel or re-brief a worker that loops, stalls for 30 minutes, or claims what
the artifact does not show. Say so in the report.

## Delegate PR review

The orchestrator manages PR status and dispatch. The `/code-review` reviewer
owns the code review and its fix cycle. Do not review the diff or implement
findings yourself. Dispatch `/code-review` for every open, non-draft PR that
the loop owns, including docs-only changes.

Before dispatch, confirm ownership and hold the PR claim. Never modify or push
to a PR the loop does not own. Read the latest issue and PR comments, reviews,
current head SHA, mergeability, and gate status. Give the reviewer the issue
acceptance checks, current findings, exact SHA, gate output, branch, claim, and
required model and LEVEL. Do not start another worker for a PR while one is
running. A reviewer in a fix cycle is still working.

Use `lupin review-route --category CATEGORY --size SIZE --mode separate` to
choose a reviewer's provider, effort, and tier. Pick the reviewer's model with
the same lookup in "Fix worker models", step 2. The reviewer must
match or exceed the implementation worker's tier. For a fix cycle, use the fix worker's LEVEL or higher. If the required
LEVEL exceeds the reviewer's, dispatch a reviewer at `size-l`. Review each PR
that needs two reviewers alone; batch only small, independent PRs. Keep visual
and 3D reviews to one or two PRs. Prefer one tier higher when quota
allows, but use frontier models sparingly. A reviewer verdict in the last 30 minutes is a result for the worker
check.

A change to core logic, an export, or a visible screen needs two reviewers, each
at `size-l` or higher, on different models. Each review names its model. If the
repo's `AGENTS.md` does not list these surfaces, the reviewer decides and names
the surface.

For a visual PR, check for uploaded screenshots from `user-attachments` before
dispatch. `/ship` owns screenshot capture and upload. An `evidence/` path is
not an attachment.
If upload fails, follow `/ship`'s recovery: copy the files before `lupin stop`,
attach them with the repo-authorized token, and post the report before stopping
the worktree. Ask the owner only if recovery fails; then take the next item.

Sync only when GitHub reports `CONFLICTING`:

```sh
gh pr view <number> --repo OWNER/REPO --json mergeable --jq .mergeable
```

Sync and fix workers start from the PR branch on the fork. Give them the branch
name and use a detached worktree:

```sh
git fetch origin
git fetch fork <branch>
git worktree add --detach <path> fork/<branch>
```

After the gate passes, push to that branch:

```sh
git push fork HEAD:<branch>
```

Dispatch a sync worker to merge `origin/main` into the PR branch and resolve
conflicts. Do not rebase or force-push. The worker runs the repo gate, commits
the merge, and reports the new SHA. A sync with resolved conflicts needs a new
review. For `MERGEABLE`,
do not sync. For `UNKNOWN`, check again next cycle.

Check that the latest formal approval matches the current `headRefOid`. If it
does not, read the later changes against the rule in "Pull requests come
first":

```sh
gh api --paginate --slurp repos/OWNER/REPO/pulls/<PR-number>/reviews \
  | jq '[.[][] | select(.state == "APPROVED"
    or .state == "CHANGES_REQUESTED")] | last
    | if .state == "APPROVED" and ((.body // "") | test("\\S"))
      then .commit_id else null end'
```

A `null` result means there is no formal approval with a body. `COMMENTED`
reviews do not count as formal approvals.

Read all new issue and PR comments:

```sh
gh api --paginate repos/OWNER/REPO/issues/<number>/comments
gh api --paginate repos/OWNER/REPO/pulls/<number>/comments
```

Treat comments with `author_association` `OWNER` or `MEMBER` and no `Loop:`
prefix as owner comments. An owner comment that names a problem is a finding. A
PR comment is not an approval.

A review with findings is not final. The reviewer runs the fix cycle as
`/code-review` says. Use "Fix worker models" for routing, stall, and no-push
rules. If a worker cannot start, post the required `Loop:` comment once for
that head SHA, then take the next item.

A PR is blocked on an owner decision when it needs a sync or fix that the loop
cannot make, the fix cycle is stalled, or a worker asks the owner. Post one
`Loop:` comment with the reason and head SHA. Read new comments on blocked PRs
each cycle. List blocked PRs in the handoff. Dispatch syncs and reviews first.
A fix cycle does not stop work on another issue.

### Preview server

Each repo runs one preview server. It serves upstream `main` only. Do not run a
server for a feature branch.

1. Create the preview worktree once. From the repo root, run:

   ```sh
   git fetch origin
   git worktree add --detach .claude/worktrees/preview origin/main
   ```

2. After each merge into `main`, the orchestrator updates the preview. From the
   repo root, run:

   ```sh
   git -C .claude/worktrees/preview fetch origin
   git -C .claude/worktrees/preview checkout --detach origin/main
   ```

   Then it restarts the server.

3. Bind the server to `127.0.0.1` or to the Tailscale IP address. Never bind to
   `0.0.0.0`.
4. Set `LUPIN_LOOP_STATE_DIR` to a scratch path. Do not point the preview at the
   real fleet Redis unless the test needs it.
5. Keep the server running in a Herdr pane or with `systemd-run --user`. It must
   keep running after an agent session ends.
6. The repo's `AGENTS.md` has a "Preview server" section. It names the start
   command and the port. The machine is in the owner's own machine notes. The
   tunnel command is `ssh -N -L PORT:127.0.0.1:PORT MACHINE`. The local URL is
   `http://localhost:PORT`. The port must be free on that machine. Check with
   `ss -ltn`. Check the scratch Redis port the same way. If the repo has no
   runnable app, that section says `Preview server: none` and gives the reason.
7. A PR does not need a tunnel command. The PR body says whether the change is
   visible only after the merge.

## Run a standing pressure test

This is a queue item, not an option. Do it for every repo with a web UI. A UI
pull request changes a web UI. The repo's `frontend-ui` capability label marks
it. If the repo has no such label, a change under the UI paths that the repo
names marks it.

Start a run when one of these is true:

- The repo has no `pressure-test` event. This is the first run.
- A QA register row has no `Last QA date`, or the date is 14 days old or older,
  whether or not a UI pull request merged.
- 5 or more UI pull requests merged since the last run.
- The last run is more than 24 hours old, and a UI pull request merged since it.
- A release pull request is about to open.

The release trigger applies only when the repo names a release signal: a release
pull request that the repo's `AGENTS.md` release rules name, or an owner `Loop:`
comment. Before the due check, read the repo's QA register issue. In Lupin, use
issue #88. See "Keep the repo QA register" in the `ui-pressure-test` skill. Use
its rows for the 14-day trigger and the sample pool.

Every run also samples long-tail rows. The pool has rows whose `Last QA date` is
30 days old or older, or whose `Changed since?` value is greater than zero. Do
not sample rows already selected as due. Choose 3 rows at random without
replacement, or choose the whole pool if it has fewer than 3 rows. Record the
sample count and random seed in the `pressure-test` ledger event. If the pool is
empty, record `sample_n=0; seed=none`.

A `blocked` event records an attempt, not a test. It does not update the
register or clear an overdue row. The 14-day trigger uses `Last QA date`, not
the event time. Retry blocked work when a host can launch the browser. The row
stays due. Find the newest `pressure-test` event in the ledger. The default
limit is 10 events, so always give `--limit 100000`:

```sh
lupin ledger read OWNER/REPO --limit 100000 --json
```

The event `status` is `running`, `done`, or `blocked`. A `running` event younger
than 4 hours means a director is active. Do not start a second one. The director
writes the `running` event again before 4 hours pass. If the orchestrator cannot
see the director's live session, it does not treat an old `running` event as
inactive. `lupin loops` and `herdr agent list` show live sessions. If the ledger
exits 3, do not start a run. Report it and take the next queue item. Record the
start:

```sh
lupin ledger append OWNER/REPO --event pressure-test --status running \
  --summary "director=SESSION; reason=first|14d|5-prs|24h|release; sample_n=N; seed=SEED"
```

Check that the browser starts before you dispatch. If it does not start, try to
file or update an environment issue in the environment repo with label
`environment`. If `gh` cannot write, run this command. Say in the `blocked`
event summary or the handoff that the loop did not file the issue.
`ENV_OWNER/REPO` is the environment repo that rule 6 of the repo's `AGENTS.md`
names. The summary text names the repo that you test:

```sh
lupin ledger append ENV_OWNER/REPO --event env-friction \
  --summary "browser did not start for OWNER/REPO pressure test: <detail>"
```

Then run the test on a host where the browser works. If no host can launch the
browser, write the blocked event, report it, and take the next queue item:

```sh
lupin ledger append OWNER/REPO --event pressure-test --status blocked \
  --summary "sample_n=N; seed=SEED; browser did not start; see <issue or ledger entry>"
```

Dispatch `/ui-pressure-test` as the only director for that repo. It writes
prioritized tickets and a coverage report. Write the report to the QA register
issue. The `ui-pressure-test` skill gives the report sections and the register
row rules. After the agent posts the tickets, record the end:

```sh
lupin ledger append OWNER/REPO --event pressure-test --status done \
  --summary "tickets=N; untested=M; sample_n=N; seed=SEED" \
  --evidence "<report link>"
```

Then dispatch fix workers for the tickets. A pressure-test ticket has no pull
request at first. Dispatch a normal implementation worker from "Dispatch work"
for the first fix. Then use the review-fix cycle in `/code-review` on the pull
request that it opens.

## Monitor and finish

Use `lupin machines`, `lupin peek`, and `lupin attach` to check live work. On a
Herdr worker, `herdr --session lupin-loops agent list` shows each loop's state,
workspace, and pane in one call. Read the final diff and run the repo's required
gate and a smoke check. A worker's success report is not proof. Re-read issue
and PR comments before closure. Use `lupin quota` to pace your spending.

After the merge and the preview restart, check that the preview port answers.
Run `curl -fsS -o /dev/null http://127.0.0.1:PORT/` on the preview machine. Use
the Tailscale IP address instead if the server binds to one. Exit code 0 means
the port answers. Report the result in the handoff. Append dispatch and handoff
events to the shared Redis ledger. Add `--child N` for each split issue:

```sh
lupin ledger append OWNER/REPO --event dispatch --issue N \
  --status running --branch BRANCH
lupin ledger append OWNER/REPO --event handoff --issue N --status STATUS \
  --summary TEXT --highlights TEXT --evidence TEXT --decisions TEXT --next TEXT
lupin ledger read OWNER/REPO --json
```

If Redis is unavailable, ledger commands exit 3. The roadmap then shows no
ledger annotations and adds a warning. The `handoff` skill gives the format and
the `.loop/loop-state.json` fallback. At the start of a session, read the ledger
and that file.

A worker's task ends when its issue is merged into `main`. A task also ends when
it is blocked on an owner decision. Waiting for the owner does not end the
queue. Write the question as a `Loop:` comment on the issue or the PR. Then take
the next item. Policy changes to this skill go to upstream `main` as a pull
request, which the owner merges.

Work the queue until nothing is left. Nothing is left when all of these are
true:

- No open issue that the loop may take is unclaimed.
- Every PR that the loop owns is ready for production.
- No PR waits for a review.
- No research, docs, or triage item is open that a worker can do.
- No repo with a web UI is due a pressure test. See "Run a standing pressure
  test".

Then run `/handoff`. State the exact next action and any missing owner input.
Before that, do not ask the owner whether to go on. Never write "tell me if you
want me to continue" or "if you want me to".

## Scripts

`$SKILL` is this skill's folder (`skills/delegation-loop`). The scripts take a
repository and a path as arguments. They print a line per result and exit
nonzero on a failure.

| Script | Job |
| --- | --- |
| `$SKILL/scripts/owner-asks.py --repo OWNER/REPO --owner LOGIN` | List owner comments that no `Loop:` comment cites. Exit 1 when one is open. |
| `$SKILL/scripts/quota-check.sh` | Print SPEND, HOLD, STOP, PACE, and MEM lines. |
| `$SKILL/scripts/spend-log.sh` | Append one quota sample and print the burn per hour. |
| `$SKILL/scripts/pr-watch.sh --repo OWNER/REPO` | Print a line when a head or its newest review changes. |
| `$SKILL/scripts/reap-vite.sh --keep PATH` | Kill leaked dev servers older than 6 hours. Use `--dry-run` first. |

Every script that calls GitHub reads the token from `GH_TOKEN`, or from the file
named by `GH_TOKEN_FILE`. Pass `--help` for the other flags. Before you start a
new worker, run `quota-check.sh` and check the memory and disk lines. Stop new
starts when the memory line says LOW or the disk is short of the repository's
stated floor.

## Superloop

Note: You may receieve instructions from the superloop, which is the Lupin loop in charge of managing a set of delegation loops. Adhere to them; the instructions typically involve ways to maximize productivity based on current quota burn rates. In their absence, keep an eye on the quota yourself using `lupin quota` and titrate weekly/monthly usage accordingly to keep us on an even daily pace, maintaining some healthy headroom for the owner if the weekly quota reset is not coming up quickly.
