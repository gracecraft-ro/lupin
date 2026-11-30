#!/usr/bin/env python3
"""List asks that no later `Loop:` comment cites.

An ask is a comment, review, or inline comment that is not empty and does not
start with `Loop:`. It is an ask when either:
- the owner login (`--owner`) wrote it, and it is not machine-written, or
- anyone wrote it after the PR's first approval that counts.

A loop verdict is never an ask: a review whose first line is the full verdict
header for this PR and its head commit (see `is_verdict`).

Bot comments (GitHub user type `Bot`, for example linear-linkback) are skipped
and counted. An approval counts when it has a non-blank body and its state is
APPROVED or DISMISSED (GitHub's state after a dismissal).
Nothing later clears the baseline: a changes request, a blank-body approval, or
a newer approval does not close an ask. The head commit time is not used: a
sync merge must not hide an ask. An ask is answered when a later `Loop:`
comment contains its id.

Usage:
  owner-asks.py --repo OWNER/REPO --owner LOGIN [--token-file FILE]

Exit 0 when every ask is answered. Exit 1 when an ask is unanswered. Exit 2 on a
usage error. The script never prints the token.
"""

import argparse
import json
import os
import re
import subprocess
import sys


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo",
        default=None,
        help="OWNER/REPO. Default: the repo of the current checkout.",
    )
    parser.add_argument("--owner", required=True, help="The owner's GitHub login.")
    parser.add_argument(
        "--token-file",
        default=os.environ.get("GH_TOKEN_FILE"),
        help="File that holds the token. Default: $GH_TOKEN_FILE.",
    )
    return parser.parse_args(argv)


def gh_env(args):
    env = dict(os.environ)
    if args.token_file is not None:
        try:
            with open(args.token_file, encoding="utf-8") as handle:
                token = handle.read().strip()
        except UnicodeDecodeError:
            print(f"owner-asks.py: --token-file is not UTF-8 text: {args.token_file}", file=sys.stderr)
            sys.exit(2)
        except OSError as error:
            print(f"owner-asks.py: cannot read --token-file: {error.strerror}", file=sys.stderr)
            sys.exit(2)
        if not token:
            print(f"owner-asks.py: --token-file is empty: {args.token_file}", file=sys.stderr)
            sys.exit(2)
        env["GH_TOKEN"] = token
    return env


def make_gh(env):
    """Run gh. A failed read is fatal: a clean board must never hide a failed read."""

    def gh(*a):
        result = subprocess.run(["gh", *a], capture_output=True, text=True, env=env)
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            print(f"owner-asks.py: gh {' '.join(a)} failed: {detail}", file=sys.stderr)
            raise SystemExit(2)
        return result.stdout

    return gh


def paged(gh, path):
    out = gh("api", "--paginate", path)
    # --paginate on arrays concatenates JSON arrays: ][ -> ,
    out = re.sub(r"\]\s*\[", ",", out.strip() or "[]")
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        print(f"owner-asks.py: cannot read {path}", file=sys.stderr)
        raise SystemExit(2)


def own_text(body):
    """Owner text outside quoted lines: a reply that quotes a Loop: comment is still an ask."""
    return "\n".join(line for line in body.splitlines() if not line.lstrip().startswith(">")).strip()


def is_machine(body):
    """True when the text is machine-written.

    A worker can post under the owner login. Machine text starts with `Loop:`,
    or it is long, headed, and names a commit, a verdict, or a command. Until
    loop work has its own GitHub login, this heuristic is the only way to tell
    the two apart.
    """
    raw = body
    body = own_text(body)
    if not body:
        return True
    if raw.startswith("Loop:") or body.startswith("@/"):
        return True
    machine = (
        len(body) > 700
        or "##" in body
        or re.search(r"\b[0-9a-f]{9,40}\b", body)
        or re.search(r"(?i)\b(verdict|command:|head `|head:|gate run|fix for|new head)", body)
        or re.search(r"\bR\d+-F\d+\b|^Re: |Not checked:", body)
    )
    return bool(machine)


VERDICT = re.compile(r"Round \d+\. LEVEL: size-[a-z]+\. Target: (\S+) PR #(\d+) at ([0-9a-f]{40})\.")


def is_verdict(body, commit_id, repo, number):
    """True for a loop verdict: the first line is the full header, for this repo, PR and head commit.

    The loop and the owner share one login, so the author cannot tell them
    apart. Any author who copies the header with this head SHA is exempt. A
    review that only starts `Round N.` is an ask.
    """
    match = VERDICT.match(body.split("\n", 1)[0])
    return (
        match is not None
        and match.group(1).lower() == repo.lower()
        and int(match.group(2)) == number
        and match.group(3) == commit_id
    )


def first_approval(reviews):
    """Submit time of the earliest APPROVED or DISMISSED review with a non-blank body, or None.

    A dismissed approval keeps its body and submit time, so it still sets the
    baseline. Only this time sets it. Nothing later clears it, so an ask newer
    than the first approval stays open until a `Loop:` comment cites it.
    """
    times = [
        r["submitted_at"]
        for r in reviews
        if r["state"] in ("APPROVED", "DISMISSED") and (r["body"] or "").strip() and r["submitted_at"]
    ]
    return min(times) if times else None


def ask_reason(login, when, body, owner, approved_at, verdict):
    """Why a comment needs a reply, or None. `Loop:` text and loop verdicts never do."""
    if body.startswith("Loop:") or verdict:
        return None
    if login == owner and not is_machine(body):
        return "owner"
    if approved_at and when > approved_at:
        return "after approval"
    return None


def main(argv):
    args = parse_args(argv)
    env = gh_env(args)
    gh = make_gh(env)

    repo = args.repo
    if not repo:
        repo = gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
        if not repo:
            print("owner-asks.py: --repo is required when the checkout has no repository", file=sys.stderr)
            return 2

    owner = args.owner
    listed = gh("pr", "list", "--repo", repo, "--state", "open", "--limit", "200", "--json", "number,isDraft")
    try:
        prs = json.loads(listed or "[]")
    except json.JSONDecodeError:
        print("owner-asks.py: cannot list the open pull requests", file=sys.stderr)
        return 2

    bad = 0
    bots = 0
    for pr in prs:
        n = pr["number"]
        reviews = paged(gh, f"repos/{repo}/pulls/{n}/reviews")
        items = [
            ("review", r["id"], r["submitted_at"] or "", r["body"] or "", r["user"]["login"], r["user"]["type"] == "Bot")
            for r in reviews
        ]
        for c in paged(gh, f"repos/{repo}/issues/{n}/comments"):
            items.append(("comment", c["id"], c["created_at"], c["body"] or "", c["user"]["login"], c["user"]["type"] == "Bot"))
        for c in paged(gh, f"repos/{repo}/pulls/{n}/comments"):
            items.append(("inline", c["id"], c["created_at"], c["body"] or "", c["user"]["login"], c["user"]["type"] == "Bot"))
        approved_at = first_approval(reviews)
        heads = {r["id"]: r.get("commit_id") for r in reviews}
        loops = [(t, b) for (_, _, t, b, _, _) in items if b.startswith("Loop:")]
        for kind, i, t, b, u, bot in sorted(items, key=lambda item: item[2]):
            if bot:
                bots += 1
                continue
            verdict = kind == "review" and is_verdict(b, heads.get(i), repo, n)
            reason = ask_reason(u, t, b, owner, approved_at, verdict) if b.strip() else None
            if reason is None:
                continue
            # "see my latest comment" style reviews are still asks, so list them.
            cited = any(loop_time > t and re.search(rf"(?<!\d){i}(?!\d)", loop_body) for loop_time, loop_body in loops)
            if not cited:
                bad += 1
                print(f"UNANSWERED #{n} {kind} {i} {t[:16]}Z by={u} ({reason}) :: {b.strip()[:110]!r}")
    print(f"unanswered asks in {repo}: {bad} (bot comments skipped: {bots})")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
