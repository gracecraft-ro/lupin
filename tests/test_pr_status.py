import contextlib
import io
import json
import subprocess
import unittest
from unittest import mock

from lupin import cli
from lupin import pr_status
from lupin.slots import CoordinatorUnreachable


def _pr(**overrides):
    pr = {
        "number": 226,
        "title": "Add the queue view",
        "body": "A short description.",
        "isDraft": False,
        "headRefName": "feat/issue-175-pr-status",
        "headRefOid": "head-sha",
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "reviews": [],
        "comments": [],
        "statusCheckRollup": [],
        "reviewRequests": [],
    }
    pr.update(overrides)
    return pr


def _review(login, state, when, commit="head-sha", body="Checked: tests pass."):
    return {
        "author": {"login": login},
        "state": state,
        "submittedAt": when,
        "commit_id": commit,
        "body": body,
    }


class MergeTests(unittest.TestCase):
    def test_mergeable_is_clean(self):
        self.assertEqual(pr_status.analyze(_pr(), "o/r")["merge"], "clean")

    def test_conflicting_is_conflict(self):
        self.assertEqual(
            pr_status.analyze(_pr(mergeable="CONFLICTING"), "o/r")["merge"], "conflict"
        )

    def test_other_value_is_unknown(self):
        self.assertEqual(
            pr_status.analyze(_pr(mergeable="UNKNOWN"), "o/r")["merge"], "unknown"
        )


class MergeRetryTests(unittest.TestCase):
    def _run(self, *replies):
        """Feed `gh` replies in order. Return (result, gh calls, sleeps)."""
        calls, sleeps, queue = [], [], list(replies)

        def run_gh_json(argv, timeout=60):
            calls.append(argv)
            return queue.pop(0)

        with mock.patch.object(pr_status, "_run_gh_json", side_effect=run_gh_json), \
             mock.patch.object(pr_status.time, "sleep", side_effect=sleeps.append):
            result = pr_status.fetch_open_prs("o/r")
        return result, len(calls), sleeps

    def test_unknown_is_fetched_again_until_github_answers(self):
        (prs, error), calls, sleeps = self._run(
            ([_pr(mergeable="UNKNOWN")], None), ([_pr(mergeable="CONFLICTING")], None)
        )
        self.assertIsNone(error)
        self.assertEqual(prs[0]["mergeable"], "CONFLICTING")
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [5])

    def test_unknown_gives_up_after_three_tries(self):
        pending = ([_pr(mergeable="UNKNOWN")], None)
        (prs, error), calls, sleeps = self._run(pending, pending, pending)
        self.assertEqual(prs[0]["mergeable"], "UNKNOWN")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [5, 5])

    def test_gh_error_is_not_retried(self):
        (prs, error), calls, sleeps = self._run((None, "gh failed"))
        self.assertEqual(error, "gh failed")
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, [])


class ChecksTests(unittest.TestCase):
    def _checks(self, rollup):
        return pr_status.analyze(_pr(statusCheckRollup=rollup), "o/r")["checks"]

    def test_no_checks_is_none(self):
        self.assertEqual(self._checks([]), "none")

    def test_success_is_pass(self):
        self.assertEqual(self._checks([{"conclusion": "SUCCESS"}]), "pass")

    def test_failure_is_fail(self):
        self.assertEqual(self._checks([{"conclusion": "FAILURE"}]), "fail")

    def test_any_failing_state_wins_over_pending(self):
        self.assertEqual(
            self._checks(
                [
                    {"conclusion": "SUCCESS"},
                    {"conclusion": "ACTION_REQUIRED"},
                    {"state": "IN_PROGRESS"},
                ]
            ),
            "fail",
        )

    def test_pending_is_pending(self):
        self.assertEqual(self._checks([{"conclusion": "PENDING"}]), "pending")

    def test_state_pending_is_pending(self):
        self.assertEqual(self._checks([{"state": "QUEUED"}]), "pending")

    def test_check_without_state_is_pending(self):
        self.assertEqual(self._checks([{"name": "no result yet"}]), "pending")

    def test_unknown_conclusion_still_passes(self):
        # A neutral or skipped check is not a failure and not pending.
        self.assertEqual(self._checks([{"conclusion": "NEUTRAL"}]), "pass")

    def test_newer_success_replaces_old_failure(self):
        self.assertEqual(
            self._checks(
                [
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "FAILURE",
                        "completedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "SUCCESS",
                        "completedAt": "2026-01-02T00:00:00Z",
                    },
                ]
            ),
            "pass",
        )

    def test_newer_failure_replaces_old_success(self):
        self.assertEqual(
            self._checks(
                [
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "SUCCESS",
                        "completedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "FAILURE",
                        "completedAt": "2026-01-02T00:00:00Z",
                    },
                ]
            ),
            "fail",
        )

    def test_started_at_orders_checks_before_they_complete(self):
        self.assertEqual(
            self._checks(
                [
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "FAILURE",
                        "startedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "SUCCESS",
                        "startedAt": "2026-01-02T00:00:00Z",
                    },
                ]
            ),
            "pass",
        )

    def test_zero_completed_at_rerun_replaces_old_failure(self):
        # `gh` sends the zero time for a check that has not completed; the
        # re-run's real `startedAt` must still win over the old FAILURE.
        self.assertEqual(
            self._checks(
                [
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "FAILURE",
                        "completedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "status": "IN_PROGRESS",
                        "conclusion": "",
                        "startedAt": "2026-01-02T00:00:00Z",
                        "completedAt": "0001-01-01T00:00:00Z",
                    },
                ]
            ),
            "pending",
        )

    def test_zero_completed_at_rerun_replaces_old_success(self):
        self.assertEqual(
            self._checks(
                [
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "SUCCESS",
                        "completedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "status": "IN_PROGRESS",
                        "conclusion": "",
                        "startedAt": "2026-01-02T00:00:00Z",
                        "completedAt": "0001-01-01T00:00:00Z",
                    },
                ]
            ),
            "pending",
        )

    def test_status_context_dedupes_by_context(self):
        # A StatusContext entry has `context` instead of `name`.
        self.assertEqual(
            self._checks(
                [
                    {
                        "context": "ci/verify",
                        "state": "FAILURE",
                        "startedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "context": "ci/verify",
                        "state": "SUCCESS",
                        "startedAt": "2026-01-02T00:00:00Z",
                    },
                ]
            ),
            "pass",
        )

    def test_same_name_in_different_workflows_is_not_deduped(self):
        self.assertEqual(
            self._checks(
                [
                    {
                        "workflowName": "ci",
                        "name": "tests",
                        "conclusion": "FAILURE",
                        "completedAt": "2026-01-01T00:00:00Z",
                    },
                    {
                        "workflowName": "nightly",
                        "name": "tests",
                        "conclusion": "SUCCESS",
                        "completedAt": "2026-01-02T00:00:00Z",
                    },
                ]
            ),
            "fail",
        )

    def test_stale_is_pending(self):
        self.assertEqual(self._checks([{"conclusion": "STALE"}]), "pending")


class ClaimTests(unittest.TestCase):
    def test_claim_comes_from_the_linked_issue(self):
        row = pr_status.analyze(
            _pr(body="Closes #175"),
            "o/r",
            {"o/r#175": {"session": "linked"}, "o/r#226": {"session": "own"}},
        )
        self.assertEqual(row["linked_issue"], 175)
        self.assertEqual(row["claim"], "linked")

    def test_pr_claim_is_the_fallback_when_the_linked_issue_has_none(self):
        row = pr_status.analyze(
            _pr(body="Fixes #175"),
            "o/r",
            {"o/r#226": {"session": "own"}},
        )
        self.assertEqual(row["linked_issue"], 175)
        self.assertEqual(row["claim"], "own")

    def test_pr_claim_is_used_when_there_is_no_linked_issue(self):
        row = pr_status.analyze(_pr(), "o/r", {"o/r#226": {"session": "own"}})
        self.assertIsNone(row["linked_issue"])
        self.assertEqual(row["claim"], "own")

    def test_linked_issue_match_is_case_insensitive(self):
        row = pr_status.analyze(
            _pr(body="resolves #42"), "o/r", {"o/r#42": {"session": "linked"}}
        )
        self.assertEqual(row["linked_issue"], 42)
        self.assertEqual(row["claim"], "linked")


class ApprovalTests(unittest.TestCase):
    def test_approval_on_head(self):
        row = pr_status.analyze(
            _pr(reviews=[_review("alice", "APPROVED", "2026-01-01T00:00:00Z")]),
            "o/r",
        )
        self.assertTrue(row["approval_at_head"])
        self.assertEqual(row["approval"], "head")

    def test_approval_before_head_is_stale(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    _review("alice", "APPROVED", "2026-01-01T00:00:00Z", "old-sha")
                ]
            ),
            "o/r",
        )
        self.assertFalse(row["approval_at_head"])
        self.assertEqual(row["approval"], "stale")

    def test_no_formal_review_is_none(self):
        row = pr_status.analyze(_pr(reviews=[]), "o/r")
        self.assertFalse(row["approval_at_head"])
        self.assertEqual(row["approval"], "none")

    def test_changes_requested_without_approval_is_reported(self):
        row = pr_status.analyze(
            _pr(reviews=[_review("alice", "CHANGES_REQUESTED", "2026-01-01T00:00:00Z")]),
            "o/r",
        )
        self.assertFalse(row["approval_at_head"])
        self.assertEqual(row["approval"], "changes-requested")

    def test_later_changes_requested_clears_approval(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    _review("alice", "APPROVED", "2026-01-01T00:00:00Z"),
                    _review("bob", "CHANGES_REQUESTED", "2026-01-02T00:00:00Z"),
                ]
            ),
            "o/r",
        )
        self.assertFalse(row["approval_at_head"])
        self.assertEqual(row["approval"], "changes-requested")

    def test_newer_approval_after_changes_requested_wins(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    _review("alice", "CHANGES_REQUESTED", "2026-01-01T00:00:00Z", "old-sha"),
                    _review("bob", "APPROVED", "2026-01-02T00:00:00Z"),
                ]
            ),
            "o/r",
        )
        self.assertTrue(row["approval_at_head"])
        self.assertEqual(row["approval"], "head")

    def test_newest_approval_decides(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    _review("alice", "APPROVED", "2026-01-02T00:00:00Z", "old-sha"),
                    _review("bob", "APPROVED", "2026-01-03T00:00:00Z", "head-sha"),
                ]
            ),
            "o/r",
        )
        self.assertTrue(row["approval_at_head"])

    def test_approval_with_blank_body_is_not_approval_at_head(self):
        for body in ("", "  \n\t", None):
            with self.subTest(body=body):
                row = pr_status.analyze(
                    _pr(
                        reviews=[
                            _review(
                                "alice", "APPROVED", "2026-01-01T00:00:00Z", body=body
                            )
                        ]
                    ),
                    "o/r",
                )
                self.assertFalse(row["approval_at_head"])
                self.assertEqual(row["approval"], "empty-body")

    def test_blank_body_approval_clears_earlier_approval_at_head(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    _review("alice", "APPROVED", "2026-01-01T00:00:00Z"),
                    _review("bob", "APPROVED", "2026-01-02T00:00:00Z", body=""),
                ]
            ),
            "o/r",
        )
        self.assertFalse(row["approval_at_head"])
        self.assertEqual(row["approval"], "empty-body")

    def test_nested_commit_object_is_read(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    {
                        "author": {"login": "alice"},
                        "state": "APPROVED",
                        "submittedAt": "2026-01-01T00:00:00Z",
                        "commit": {"oid": "head-sha"},
                        "body": "Checked: tests pass.",
                    }
                ]
            ),
            "o/r",
        )
        self.assertTrue(row["approval_at_head"])


class ReviewTests(unittest.TestCase):
    def test_latest_review_per_reviewer(self):
        row = pr_status.analyze(
            _pr(
                reviews=[
                    _review("alice", "CHANGES_REQUESTED", "2026-01-01T00:00:00Z"),
                    _review("alice", "APPROVED", "2026-01-02T00:00:00Z"),
                    _review("bob", "COMMENTED", "2026-01-01T12:00:00Z"),
                ]
            ),
            "o/r",
        )
        latest = {review["login"]: review for review in row["latest_reviews"]}
        self.assertEqual(latest["alice"]["state"], "APPROVED")
        self.assertEqual(latest["alice"]["submitted_at"], "2026-01-02T00:00:00Z")
        self.assertEqual(latest["bob"]["state"], "COMMENTED")

    def test_review_requests_include_users_and_teams(self):
        row = pr_status.analyze(
            _pr(
                reviewRequests=[
                    {"login": "alice"},
                    {"name": "Reviewers"},
                    {"slug": "core-team"},
                ]
            ),
            "o/r",
        )
        self.assertEqual(row["review_requests"], ["alice", "Reviewers", "core-team"])


class InformalApprovalTests(unittest.TestCase):
    def _comments(self, bodies):
        return [
            {
                "author": {"login": f"user{i}"},
                "createdAt": f"2026-01-0{i + 1}T00:00:00Z",
                "body": body,
            }
            for i, body in enumerate(bodies)
        ]

    def test_verdict_approve_matches(self):
        row = pr_status.analyze(
            _pr(comments=self._comments(["Looks good.\nReview verdict: APPROVE"])), "o/r"
        )
        self.assertEqual(len(row["informal_approvals"]), 1)
        approval = row["informal_approvals"][0]
        self.assertEqual(approval["login"], "user0")
        self.assertEqual(approval["line"], "Review verdict: APPROVE")

    def test_case_insensitive_ship_matches(self):
        row = pr_status.analyze(
            _pr(comments=self._comments(["  verdict: Ship it"])), "o/r"
        )
        self.assertEqual(row["informal_approvals"][0]["line"], "verdict: Ship it")

    def test_other_verdict_does_not_match(self):
        row = pr_status.analyze(
            _pr(comments=self._comments(["Review verdict: REJECT", "Verdict: maybe"])),
            "o/r",
        )
        self.assertEqual(row["informal_approvals"], [])


class PreviewTests(unittest.TestCase):
    LONG = "word " * 60

    def test_description_is_truncated_by_default(self):
        row = pr_status.analyze(_pr(body=self.LONG), "o/r")
        self.assertLessEqual(len(row["description"]), 160)
        self.assertTrue(row["description"].endswith("…"))

    def test_full_keeps_the_whole_description(self):
        row = pr_status.analyze(_pr(body=self.LONG), "o/r", full=True)
        self.assertEqual(row["description"], " ".join(self.LONG.split()))
        self.assertNotIn("…", row["description"])

    def test_comment_preview_is_truncated(self):
        pr = _pr(
            comments=[
                {"author": {"login": "alice"}, "createdAt": "2026-01-01T00:00:00Z", "body": self.LONG}
            ]
        )
        row = pr_status.analyze(pr, "o/r")
        self.assertLessEqual(len(row["comments"][0]["body"]), 160)
        self.assertEqual(row["comments"][0]["login"], "alice")

    def test_loop_comments_are_not_counted_or_shown(self):
        pr = _pr(
            comments=[
                {"author": {"login": "bot"}, "createdAt": "2026-01-01T00:00:00Z", "body": "Loop: Review requested."},
                {"author": {"login": "bob"}, "createdAt": "2026-01-02T00:00:00Z", "body": "Real comment."},
            ]
        )
        row = pr_status.analyze(pr, "o/r")
        self.assertEqual(row["comments_count"], 1)
        self.assertEqual([c["login"] for c in row["comments"]], ["bob"])

    def test_newest_comments_are_kept_oldest_first_and_the_rest_are_cut(self):
        pr = _pr(
            comments=[
                {"author": {"login": "u"}, "createdAt": f"2026-01-0{day}T00:00:00Z", "body": str(day)}
                for day in reversed(range(1, 8))
            ]
        )
        row = pr_status.analyze(pr, "o/r")
        self.assertEqual(row["comments_count"], 7)
        self.assertEqual(row["comments_cut"], 2)
        self.assertEqual([c["body"] for c in row["comments"]], ["3", "4", "5", "6", "7"])

    def _long_review(self):
        return {
            "author": {"login": "alice"},
            "state": "COMMENTED",
            "submittedAt": "2026-01-01T00:00:00Z",
            "body": self.LONG,
        }

    def test_review_text_is_truncated_by_default(self):
        row = pr_status.analyze(_pr(reviews=[self._long_review()]), "o/r")
        self.assertLessEqual(len(row["latest_reviews"][0]["body"]), 160)
        self.assertTrue(row["latest_reviews"][0]["body"].endswith("…"))

    def test_full_keeps_the_whole_review_text(self):
        row = pr_status.analyze(_pr(reviews=[self._long_review()]), "o/r", full=True)
        self.assertEqual(row["latest_reviews"][0]["body"], " ".join(self.LONG.split()))


class MainTests(unittest.TestCase):
    def _run(self, argv, prs, claims=None, warning=None):
        stdout = io.StringIO()
        with mock.patch.object(pr_status, "fetch_open_prs", return_value=(prs, None)), \
             mock.patch.object(pr_status, "_read_claims", return_value=(claims or {}, warning)), \
             contextlib.redirect_stdout(stdout):
            code = pr_status.main(["--repo", "o/r", *argv])
        return code, stdout.getvalue()

    def test_text_line_has_every_column(self):
        pr = _pr(
            reviews=[_review("alice", "APPROVED", "2026-01-01T00:00:00Z")],
            comments=[
                {"author": {"login": "bob"}, "createdAt": "2026-01-01T00:00:00Z", "body": "hi"}
            ],
        )
        code, text = self._run([], [pr], claims={"o/r#226": {"session": "holder-1"}})
        self.assertEqual(code, 0)
        self.assertIn(
            "#226  merge=clean  checks=none  review=APPROVED  approval=head  "
            "claim=holder-1  comments=1  Add the queue view",
            text,
        )

    def test_text_lists_the_detail_lines(self):
        pr = _pr(
            body="Body text.",
            reviews=[_review("alice", "APPROVED", "2026-01-01T00:00:00Z")],
            comments=[
                {
                    "author": {"login": "bob"},
                    "createdAt": "2026-01-02T00:00:00Z",
                    "body": "Looks good.",
                }
            ],
            reviewRequests=[{"login": "carol"}, {"name": "Core"}],
        )
        code, text = self._run([], [pr])
        self.assertEqual(code, 0)
        self.assertIn("   desc: Body text.", text)
        self.assertIn("   reviews: alice APPROVED 2026-01-01T00:00:00Z", text)
        self.assertIn("   comment: bob 2026-01-02T00:00:00Z: Looks good.", text)
        self.assertIn("   reviewers: carol, Core", text)

    def test_text_says_how_many_comments_were_cut(self):
        pr = _pr(
            comments=[
                {"author": {"login": "u"}, "createdAt": f"2026-01-0{day}T00:00:00Z", "body": f"c{day}"}
                for day in range(1, 7)
            ]
        )
        _, text = self._run([], [pr])
        self.assertIn("   comments: 1 older cut", text)
        self.assertIn("   comment: u 2026-01-02T00:00:00Z: c2", text)
        self.assertNotIn("c1", text)

    def test_text_puts_the_conflicting_pull_requests_on_the_first_line(self):
        _, text = self._run([], [_pr(number=7, mergeable="CONFLICTING"), _pr(number=8)])
        self.assertEqual(text.splitlines()[0], "conflicts: 1 (#7)")

    def test_text_says_zero_conflicts_when_none_conflict(self):
        _, text = self._run([], [_pr()])
        self.assertEqual(text.splitlines()[0], "conflicts: 0")

    def test_text_omits_detail_lines_without_data(self):
        code, text = self._run([], [_pr(body="")])
        self.assertEqual(code, 0)
        self.assertNotIn("   desc:", text)
        self.assertNotIn("   reviews:", text)
        self.assertNotIn("   comment:", text)
        self.assertNotIn("   reviewers:", text)

    def test_full_changes_the_long_detail_lines(self):
        long = PreviewTests.LONG
        pr = _pr(
            body=long,
            comments=[
                {
                    "author": {"login": "bob"},
                    "createdAt": "2026-01-02T00:00:00Z",
                    "body": long,
                }
            ],
        )
        _, short = self._run([], [pr])
        _, full = self._run(["--full"], [pr])
        self.assertNotEqual(short, full)
        self.assertIn("…", short)
        self.assertNotIn("…", full)

    def test_terminal_control_characters_from_github_are_not_printed(self):
        pr = _pr(
            title="Add\x1b]0;PWNED\x07 queue",
            body="Body\x1b[2J text",
            reviews=[
                {
                    "author": {"login": "al\x1bice"},
                    "state": "APPROVED",
                    "submittedAt": "2026-01-01T00:00:00Z",
                    "commit_id": "head-sha",
                    "body": "ok\x7f",
                }
            ],
            comments=[
                {
                    "author": {"login": "bo\x00b"},
                    "createdAt": "2026-01-02T00:00:00Z",
                    "body": "hi\x1b]0;PWNED\x07 there\x1b[2J\rx",
                },
                {
                    "author": {"login": "dan"},
                    "createdAt": "2026-01-03T00:00:00Z",
                    "body": "Verdict: APPROVE\x1b[2J",
                },
            ],
            reviewRequests=[{"login": "car\x9bol"}],
        )
        code, text = self._run([], [pr])
        self.assertEqual(code, 0)
        self.assertNotRegex(text, r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
        self.assertIn("Add ]0;PWNED queue", text)
        self.assertIn("   desc: Body [2J text", text)
        self.assertIn("   reviews: al ice APPROVED 2026-01-01T00:00:00Z: ok", text)
        self.assertIn("   comment: bo b 2026-01-02T00:00:00Z: hi ]0;PWNED there [2J x", text)
        self.assertIn("   reviewers: car ol", text)
        self.assertIn("#226: dan 2026-01-03T00:00:00Z: Verdict: APPROVE [2J", text)
        _, raw = self._run(["--json"], [pr])
        row = json.loads(raw)["prs"][0]
        self.assertEqual(row["title"], "Add ]0;PWNED queue")
        self.assertEqual(row["comments"][0]["login"], "bo b")

    def test_three_comments_then_a_loop_comment_shows_the_three(self):
        pr = _pr(
            comments=[
                {"author": {"login": "alice"}, "createdAt": "2026-01-01T00:00:00Z", "body": "one"},
                {"author": {"login": "bob"}, "createdAt": "2026-01-02T00:00:00Z", "body": "two"},
                {"author": {"login": "carol"}, "createdAt": "2026-01-03T00:00:00Z", "body": "three"},
                {"author": {"login": "bot"}, "createdAt": "2026-01-04T00:00:00Z", "body": "Loop: Review requested."},
            ]
        )
        code, text = self._run([], [pr])
        self.assertEqual(code, 0)
        self.assertIn("comments=3", text)
        self.assertNotIn("older cut", text)
        self.assertNotIn("Loop:", text)
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith("   comment: ")],
            [
                "   comment: alice 2026-01-01T00:00:00Z: one",
                "   comment: bob 2026-01-02T00:00:00Z: two",
                "   comment: carol 2026-01-03T00:00:00Z: three",
            ],
        )

    def test_json_comments_have_the_same_contents_as_the_text(self):
        pr = _pr(
            comments=[
                {"author": {"login": "alice"}, "createdAt": "2026-01-01T00:00:00Z", "body": "one"},
                {"author": {"login": "bob"}, "createdAt": "2026-01-02T00:00:00Z", "body": "two"},
                {"author": {"login": "carol"}, "createdAt": "2026-01-03T00:00:00Z", "body": "three"},
                {"author": {"login": "bot"}, "createdAt": "2026-01-04T00:00:00Z", "body": "Loop: Review requested."},
            ]
        )
        _, text = self._run([], [pr])
        _, raw = self._run(["--json"], [pr])
        row = json.loads(raw)["prs"][0]
        expected = [
            {"login": "alice", "created_at": "2026-01-01T00:00:00Z", "body": "one"},
            {"login": "bob", "created_at": "2026-01-02T00:00:00Z", "body": "two"},
            {"login": "carol", "created_at": "2026-01-03T00:00:00Z", "body": "three"},
        ]
        self.assertEqual(row["comments"], expected)
        self.assertEqual(row["comments_cut"], 0)
        self.assertEqual(row["comments_count"], 3)
        for comment in expected:
            self.assertIn(
                f"   comment: {comment['login']} {comment['created_at']}: {comment['body']}",
                text,
            )

    def test_claim_absent_is_a_dash(self):
        code, text = self._run([], [_pr()])
        self.assertEqual(code, 0)
        self.assertIn("claim=-", text)

    def test_claim_unknown_adds_a_warning(self):
        code, text = self._run([], [_pr()], warning="claim data is unavailable: boom.")
        self.assertEqual(code, 0)
        self.assertIn("claim=unknown", text)
        self.assertIn("warning: claim data is unavailable: boom.", text)

    def test_json_has_the_table_fields_and_warnings(self):
        code, text = self._run(["--json"], [_pr()], warning="redis down")
        self.assertEqual(code, 0)
        payload = json.loads(text)
        self.assertEqual(payload["repo"], "o/r")
        self.assertEqual(payload["warnings"], ["redis down"])
        row = payload["prs"][0]
        for field in (
            "number",
            "title",
            "merge",
            "checks",
            "review",
            "approval",
            "claim",
            "comments_count",
            "description",
            "comments",
            "comments_cut",
            "linked_issue",
        ):
            self.assertIn(field, row)
        self.assertEqual(payload["conflicts"], [])

    def test_connection_flags_are_passed_to_the_claim_read(self):
        with mock.patch.object(pr_status, "fetch_open_prs", return_value=([], None)), \
             mock.patch.object(pr_status, "_read_claims", return_value=({}, None)) as read, \
             contextlib.redirect_stdout(io.StringIO()):
            code = pr_status.main(
                [
                    "--repo", "o/r",
                    "--redis-host", "redis.example",
                    "--redis-port", "6380",
                    "--redis-username", "user",
                    "--redis-password", "secret",
                    "--config-path", "/tmp/fleet.json",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            read.call_args.args[1],
            {
                "redis_host": "redis.example",
                "redis_port": 6380,
                "redis_username": "user",
                "redis_password": "secret",
                "config_path": "/tmp/fleet.json",
            },
        )

    def test_read_claims_resolves_the_connection_before_the_lookup(self):
        resolved = {
            "redis_host": "redis.example",
            "redis_port": 6380,
            "redis_username": None,
            "redis_password": None,
        }
        with mock.patch.object(
            pr_status.machines, "resolve_connection", return_value=resolved
        ) as resolve, mock.patch.object(
            pr_status.claims, "claims_for", return_value={"o/r#1": {"session": "s"}}
        ) as lookup:
            claims, warning = pr_status._read_claims(
                "o/r", {"redis_host": "redis.example", "config_path": "/tmp/fleet.json"}
            )
        self.assertIsNone(warning)
        self.assertEqual(claims, {"o/r#1": {"session": "s"}})
        resolve.assert_called_once_with(
            redis_host="redis.example", config_path="/tmp/fleet.json"
        )
        lookup.assert_called_once_with(["o/r"], **resolved)

    def test_json_full_keeps_the_long_text(self):
        code, text = self._run(["--json", "--full"], [_pr(body=PreviewTests.LONG)])
        self.assertEqual(code, 0)
        row = json.loads(text)["prs"][0]
        self.assertEqual(row["description"], " ".join(PreviewTests.LONG.split()))

    def test_informal_approval_is_listed_after_the_table(self):
        pr = _pr(
            comments=[
                {
                    "author": {"login": "alice"},
                    "createdAt": "2026-01-01T00:00:00Z",
                    "body": "Review verdict: APPROVE",
                }
            ]
        )
        code, text = self._run([], [pr])
        self.assertEqual(code, 0)
        self.assertTrue(
            text.rstrip().endswith("#226: alice 2026-01-01T00:00:00Z: Review verdict: APPROVE")
        )

    def test_gh_error_exits_1_with_redacted_token(self):
        stderr = io.StringIO()
        with mock.patch.object(
            pr_status,
            "fetch_open_prs",
            return_value=(None, "fatal: token ghp_supersecret rejected"),
        ), contextlib.redirect_stderr(stderr):
            code = pr_status.main(["--repo", "o/r"])
        self.assertEqual(code, 1)
        self.assertIn("[redacted]", stderr.getvalue())
        self.assertNotIn("ghp_supersecret", stderr.getvalue())

    def test_default_repo_uses_gh_resolution(self):
        with mock.patch.object(pr_status, "_resolve_repo", return_value=("o/r", None)), \
             mock.patch.object(pr_status, "fetch_open_prs", return_value=([], None)) as fetch, \
             mock.patch.object(pr_status, "_read_claims", return_value=({}, None)), \
             contextlib.redirect_stdout(io.StringIO()):
            code = pr_status.main([])
        self.assertEqual(code, 0)
        fetch.assert_called_once_with("o/r")

    def test_unreachable_redis_keeps_the_command_alive(self):
        stdout = io.StringIO()
        with mock.patch.object(pr_status, "fetch_open_prs", return_value=([_pr()], None)), \
             mock.patch.object(pr_status.machines, "resolve_connection", return_value={}), \
             mock.patch.object(
                 pr_status.claims, "claims_for", side_effect=CoordinatorUnreachable("down")
             ), \
             contextlib.redirect_stdout(stdout):
            code = pr_status.main(["--repo", "o/r"])
        self.assertEqual(code, 0)
        self.assertIn("claim=unknown", stdout.getvalue())
        self.assertIn("warning: claim data is unavailable: down.", stdout.getvalue())


class RunGhTests(unittest.TestCase):
    def test_error_redacts_a_github_token(self):
        completed = subprocess.CompletedProcess(
            ["gh"], 1, stdout="", stderr="fatal: https://ghp_abc123@github.com failed"
        )
        with mock.patch.object(subprocess, "run", return_value=completed):
            output, error = pr_status._run_gh(["pr", "list"])
        self.assertIsNone(output)
        self.assertIn("[redacted]", error)
        self.assertNotIn("ghp_abc123", error)


class CliRegistrationTests(unittest.TestCase):
    def test_parser_accepts_pr_status_flags(self):
        args = cli._build_parser().parse_args(
            ["pr-status", "--repo", "o/r", "--json", "--full"]
        )
        self.assertEqual(args.cmd, "pr-status")
        self.assertEqual(args.repo, "o/r")
        self.assertTrue(args.json)
        self.assertTrue(args.full)

    def test_parser_accepts_the_fleet_connection_flags(self):
        args = cli._build_parser().parse_args(
            [
                "pr-status", "--repo", "o/r",
                "--redis-host", "redis.example",
                "--redis-port", "6380",
                "--redis-username", "user",
                "--redis-password", "secret",
                "--config-path", "/tmp/fleet.json",
            ]
        )
        self.assertEqual(args.redis_host, "redis.example")
        self.assertEqual(args.redis_port, 6380)
        self.assertEqual(args.redis_username, "user")
        self.assertEqual(args.redis_password, "secret")
        self.assertEqual(args.config_path, "/tmp/fleet.json")


if __name__ == "__main__":
    unittest.main()
