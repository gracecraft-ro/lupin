"""Tests for skills/delegation-loop/scripts/owner-asks.py.

The script runs as a subprocess. A fake `gh` on PATH returns canned JSON.
"""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "delegation-loop" / "scripts" / "owner-asks.py"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
data = json.load(open(os.environ["FAKE_GH_DATA"]))
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{"number": 7, "isDraft": False}]))
elif args[:2] == ["api", "--paginate"]:
    path = args[2]
    kind = path.rsplit("/", 1)[1]
    key = "reviews" if kind == "reviews" else ("inline" if "/pulls/" in path else "comments")
    print(json.dumps(data[key]))
else:
    sys.exit("fake gh: unexpected " + repr(args))
"""


def run(tmp_path, data):
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "data.json").write_text(json.dumps(data))
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", FAKE_GH_DATA=str(tmp_path / "data.json"))
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", "o/r", "--owner", "boss"],
        capture_output=True,
        text=True,
        env=env,
    )


def review(i, user="boss", submitted_at="2026-01-02T03:04:05Z", body="please rename this"):
    item = {"id": i, "body": body, "user": {"login": user}}
    if submitted_at is not None:
        item["submitted_at"] = submitted_at
    return item


def test_pending_review_does_not_crash_and_is_not_an_ask(tmp_path):
    data = {"reviews": [review(1, submitted_at=None)], "comments": [], "inline": []}
    result = run(tmp_path, data)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert "unanswered owner asks in o/r: 0" in result.stdout


def test_pending_review_does_not_hide_a_later_ask(tmp_path):
    data = {
        "reviews": [review(1, submitted_at=None), review(2)],
        "comments": [],
        "inline": [],
    }
    result = run(tmp_path, data)
    assert result.returncode == 1, result.stderr
    assert "UNANSWERED #7 review 2" in result.stdout
    assert "review 1 " not in result.stdout
    assert "unanswered owner asks in o/r: 1" in result.stdout


def test_deleted_user_and_null_body_do_not_crash(tmp_path):
    data = {
        "reviews": [{"id": 3, "submitted_at": "2026-01-02T03:04:05Z", "body": None, "user": None}],
        "comments": [{"id": 4, "created_at": "2026-01-02T03:04:05Z", "body": None, "user": None}],
        "inline": [],
    }
    result = run(tmp_path, data)
    assert result.returncode == 0, result.stderr
    assert "unanswered owner asks in o/r: 0" in result.stdout


def test_loop_comment_still_answers_a_submitted_review(tmp_path):
    data = {
        "reviews": [review(2)],
        "comments": [
            {"id": 9, "created_at": "2026-01-03T00:00:00Z", "body": "Loop: fixed review 2", "user": {"login": "bot"}}
        ],
        "inline": [],
    }
    result = run(tmp_path, data)
    assert result.returncode == 0, result.stderr
    assert "unanswered owner asks in o/r: 0" in result.stdout
