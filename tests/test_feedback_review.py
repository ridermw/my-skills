"""Check the weekly review: ranking, stale items, outcome checks and the one tracking issue."""

import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/helpers")]

from feedback_fixture import BOT, OWNER, FakeGitHub  # noqa: E402
from scripts.feedback_loop import loop, report, review  # noqa: E402
from scripts.feedback_loop.github_api import Api  # noqa: E402

EXAMPLE = (ROOT / "tests/fixtures/feedback/report.md").read_text()
SKILLS = {"sync-repos", "game-lab", "repository"}
TESTS = {"tests/test_sync.py"}
OTHER = (EXAMPLE.replace("sync-repos", "game-lab")
         .replace("The summary reports a repository as advanced, but its branch did not move.",
                  "Capture stops with a timeout when the browser window opens slowly.")
         .replace("The summary reports the repository as skipped.", "Capture waits for the window."))


class ReviewCase(unittest.TestCase):
    def setUp(self):
        self.hub = FakeGitHub()
        self.config = loop.check_config(json.loads((ROOT / ".github/feedback.json").read_text()), OWNER)
        self.now = datetime(2026, 12, 20, tzinfo=timezone.utc)

    def review(self):
        self.hub.writes.clear()
        self.hub.remaining = min(self.hub.remaining, 1000)
        with contextlib.redirect_stdout(io.StringIO()):
            failures = review.weekly(Api("octo/skills", self.hub.send), self.config, SKILLS, TESTS, self.now)
        return failures

    def tracking(self):
        found = [i for i in self.hub.issues.values() if i["user"]["login"] == BOT]
        self.assertEqual(len(found), 1)
        return found[0]

    def section(self, name):
        return self.tracking()["body"].split(f"## {name}\n")[1].split("\n## ")[0]

    def rows(self, name):
        lines = [line for line in self.section(name).splitlines() if line.startswith("| ")]
        return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]

    def approve(self, number, created="2026-12-02T10:00:00Z"):
        issue = self.hub.issues[number]
        text = f"sim-factory approve {report.revision(number, issue['title'], issue['body'])}"
        self.hub.comment(number, text, OWNER, created)


class RankingTests(ReviewCase):
    def test_more_separate_reporters_rank_above_higher_severity(self):
        severe = self.hub.issue(OTHER.replace("Wrong result", "Blocks the work"), "one", "Capture stops")
        first = self.hub.issue(EXAMPLE, "two")
        second = self.hub.issue(EXAMPLE, "three")
        self.review()
        self.assertEqual([row[:5] for row in self.rows("Top candidates")], [
            ["1", f"#{first}, #{second}", "sync-repos", "2", "Wrong result"],
            ["2", f"#{severe}", "game-lab", "1", "Blocks the work"],
        ])

    def test_severity_breaks_a_tie(self):
        self.hub.issue(EXAMPLE, "one")
        severe = self.hub.issue(OTHER.replace("Wrong result", "Blocks the work"), "two", "Capture stops")
        self.review()
        self.assertEqual(self.rows("Top candidates")[0][1], f"#{severe}")

    def test_one_visitor_counts_once_but_an_owner_can_report_for_separate_repositories(self):
        for author, expected in (("visitor", "1"), (OWNER, "3")):
            with self.subTest(author=author):
                self.hub = FakeGitHub()
                for source in ("a" * 16, "b" * 16, "c" * 16, "c" * 16):
                    self.hub.issue(EXAMPLE.replace("4f1c9a02be77d310", source), author)
                self.review()
                self.assertEqual(self.rows("Top candidates")[0][3], expected)

    def test_a_duplicate_that_the_owner_closed_still_counts(self):
        number = self.hub.issue(EXAMPLE, "one")
        self.hub.issue(EXAMPLE, "two", state="closed", state_reason="duplicate")
        self.hub.issue(EXAMPLE, "three", state="closed", state_reason="not_planned")
        self.review()
        self.assertEqual([row[1:4] for row in self.rows("Top candidates")], [[f"#{number}, #2", "sync-repos", "2"]])

    def test_an_explicit_link_groups_reports_with_different_words(self):
        first = self.hub.issue(EXAMPLE, "one")
        body = OTHER.replace("game-lab", "sync-repos").replace("_No response_", f"#{first}")
        self.hub.issue(body, "two", "Other words")
        self.review()
        self.assertEqual(self.rows("Top candidates")[0][3], "2")

    def test_approved_items_are_not_proposed_again(self):
        number = self.hub.issue(EXAMPLE)
        self.approve(number)
        self.review()
        self.assertEqual(self.rows("Top candidates"), [])


    def test_a_visitor_cannot_hide_a_report_with_a_link_to_an_approved_item(self):
        approved = self.hub.issue(OTHER.replace("game-lab", "sync-repos"), "one", "Capture stops")
        self.approve(approved)
        hidden = self.hub.issue(EXAMPLE, "two")
        self.hub.issue(EXAMPLE.replace("_No response_", f"#{approved}"), "attacker")
        self.review()
        self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{hidden}"])


    def test_a_reporter_cannot_hide_a_report_by_editing_a_blocked_or_fixed_issue(self):
        for status in ("status:blocked", "status:verifying"):
            with self.subTest(status=status):
                self.hub = FakeGitHub()
                victim = self.hub.issue(EXAMPLE, "victim")
                own = self.hub.issue(OTHER.replace("game-lab", "sync-repos"), "attacker", "Capture stops", labels=[status])
                self.approve(own)
                self.hub.pull(f"Report: #{own}")
                self.hub.issues[own]["body"] = self.hub.issues[own]["body"].replace("_No response_", f"#{victim}")
                self.review()
                self.assertIn(f"#{victim}", self.rows("Top candidates")[0][1])

    def test_older_duplicates_of_an_approved_and_fixed_report_are_not_new_work(self):
        fixed = self.hub.issue(EXAMPLE, "one")
        older = self.hub.issue(EXAMPLE, "two", created="2026-12-03T00:00:00Z")
        self.approve(fixed)
        self.hub.pull(f"Report: #{fixed}\nRegression-test: tests/test_sync.py", "2026-12-05T00:00:00Z")
        self.review()
        self.assertEqual(self.rows("Top candidates"), [])
        self.assertIn(f"#{older}", self.rows("Outcome of merged fixes")[0][3])
        newer = self.hub.issue(EXAMPLE, "three", created="2026-12-06T00:00:00Z")
        self.review()
        self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{newer}"])

    def closed_fix(self, approved="2026-12-02T10:00:00Z", **changes):
        """Close an approved and fixed report while an older duplicate is open. Return the duplicate."""
        self.hub = FakeGitHub()
        fixed = self.hub.issue(EXAMPLE, "one")
        older = self.hub.issue(EXAMPLE, "two", created="2026-12-03T00:00:00Z")
        self.approve(fixed, approved)
        self.hub.pull(f"Report: #{fixed}\nRegression-test: tests/test_sync.py", "2026-12-05T00:00:00Z")
        self.hub.issues[fixed].update(state="closed", state_reason="completed", **changes)
        return older

    def test_older_duplicates_are_not_new_work_after_the_fixed_report_closes(self):
        older = self.closed_fix()
        self.review()
        self.assertEqual(self.rows("Top candidates"), [])
        self.assertIn(f"#{older}", self.rows("Outcome of merged fixes")[0][3])
        newer = self.hub.issue(EXAMPLE, "three", created="2026-12-06T00:00:00Z")
        self.review()
        self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{newer}"])

    def test_a_closed_report_hides_others_only_with_the_text_that_was_approved_and_fixed(self):
        for case in ({"body": EXAMPLE + "changed"}, {"approved": "2026-12-06T00:00:00Z"},
                     {"labels": [{"name": "status:blocked"}]}):
            with self.subTest(case=list(case)):
                older = self.closed_fix(**case)
                self.review()
                self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{older}"])

    def test_a_closed_report_that_changes_during_its_check_hides_nothing(self):
        for step in ("/comments?per_page=100&page=1", "/graphql"):
            with self.subTest(step=step):
                older = self.closed_fix()

                def edit(method, path):
                    if path.endswith(step) and "/issues/2/" not in path:
                        self.hub.issues[1]["body"] = EXAMPLE + "changed"

                self.hub.before = edit
                self.assertEqual(self.review(), 1)
                self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{older}"])

    def test_a_closed_report_that_cannot_be_checked_is_listed_and_hides_nothing(self):
        older = self.closed_fix()
        self.hub.failing.add(1)
        self.assertEqual(self.review(), 1)
        self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{older}"])
        self.assertIn("#1", self.section("Limits"))


class TrackingIssueTests(ReviewCase):
    def test_a_flood_cannot_hide_a_changed_approval(self):
        number = self.hub.issue(EXAMPLE, "one", created="2026-10-01T00:00:00Z", labels=["status:approved"])
        for index in range(510):
            self.hub.issue("noise", f"user{index}")
        self.review()
        self.assertNotIn("status:approved", self.hub.names(number))

    def test_many_approved_items_do_not_stop_the_triage_of_new_reports(self):
        for index in range(110):
            self.approve(self.hub.issue(OTHER + str(index), OWNER, labels=["status:approved"]))
        number = self.hub.issue(EXAMPLE)
        self.review()
        self.assertIn("status:proposed", self.hub.names(number))

    def test_repeated_reviews_reach_each_approved_item(self):
        for index in range(130):
            number = self.hub.issue(OTHER + str(index), OWNER, labels=["status:approved", "skill:game-lab", "skill-feedback"])
            self.approve(number)
        self.hub.issues[1]["body"] += "changed"
        for _ in range(40):
            self.hub.remaining = 1000
            self.review()
        self.assertNotIn("status:approved", self.hub.names(1))

    def test_an_approval_that_failed_its_check_does_not_hide_reports(self):
        bad = self.hub.issue(EXAMPLE, "one", labels=["status:approved"])
        self.hub.failing.add(bad)
        number = self.hub.issue(EXAMPLE, "two")
        self.review()
        self.assertEqual([row[1] for row in self.rows("Top candidates")], [f"#{number}"])

    def test_a_fixed_report_that_failed_its_check_stays_in_the_outcome_table(self):
        number = self.hub.issue(EXAMPLE, labels=["status:verifying"])
        self.hub.pull(f"Report: #{number}\nRegression-test: tests/test_sync.py", "2026-12-02T00:00:00Z")
        self.hub.failing.add(number)
        self.review()
        self.assertEqual(self.rows("Top candidates"), [])
        row = self.rows("Outcome of merged fixes")[0]
        self.assertEqual(row[0], f"#{number}")
        self.assertIn("could not check", row[3])

    def test_text_that_changes_during_the_check_is_not_ready_to_close(self):
        for approved in ("2026-12-01T00:00:00Z", "2026-12-03T00:00:00Z"):
            with self.subTest(approved=approved):
                self.hub = FakeGitHub()
                number = self.hub.issue(EXAMPLE, labels=["status:verifying"])
                self.hub.pull(f"Report: #{number}\nRegression-test: tests/test_sync.py", "2026-12-02T00:00:00Z")
                self.approve(number, approved)

                def edit(method, path):
                    if path.endswith(f"/{number}/comments?per_page=100&page=1"):
                        self.hub.issues[number]["body"] = EXAMPLE + "changed"

                self.hub.before = edit
                self.assertEqual(self.review(), 1)
                self.assertIn("could not check", self.rows("Outcome of merged fixes")[0][3])

    def test_an_owner_report_that_lost_its_format_loses_its_approval(self):
        number = self.hub.issue(EXAMPLE, OWNER)
        self.approve(number)
        self.review()
        self.assertIn("status:approved", self.hub.names(number))
        self.hub.issues[number]["body"] = "Plain text"
        self.review()
        self.assertNotIn("status:approved", self.hub.names(number))

    def test_a_blocked_report_that_failed_its_check_is_not_a_candidate(self):
        self.hub.failing.add(self.hub.issue(EXAMPLE, labels=["status:blocked"]))
        self.review()
        self.assertEqual(self.rows("Top candidates"), [])

    def test_an_issue_that_changed_now_is_left_to_its_triage_run(self):
        number = self.hub.issue(EXAMPLE, created="2026-12-19T23:55:00Z")
        self.review()
        self.assertEqual(self.hub.bot_comments(number), [])
        self.assertEqual(self.rows("Top candidates")[0][1], f"#{number}")

    def test_low_request_quota_limits_the_number_of_checked_issues(self):
        self.hub.remaining = 400
        for index in range(35):
            number = self.hub.issue(EXAMPLE, f"user{index}")
            self.hub.comments[number] = [{"id": 1, "body": "noise", "user": {"login": "x"}}] * 901
        self.review()
        self.assertGreater(self.hub.remaining, 50)
        self.assertIn("were not checked", self.section("Limits"))

    def test_one_tracking_issue_is_created_and_then_updated(self):
        self.hub.issue(EXAMPLE)
        self.review()
        first = self.tracking()
        self.assertEqual(self.hub.names(first["number"]), {"tracking-only"})
        self.hub.issue(OTHER, "two", "Capture stops")
        self.review()
        self.assertEqual(self.tracking()["number"], first["number"])
        self.assertEqual(len(self.rows("Top candidates")), 2)

    def test_a_visitor_cannot_supply_the_tracking_issue(self):
        fake = self.hub.issue(review.REVIEW_MARK, "attacker", labels=["tracking-only"])
        self.review()
        self.assertEqual(self.hub.issues[fake]["body"], review.REVIEW_MARK)
        self.assertNotEqual(self.tracking()["number"], fake)

    def test_a_closed_tracking_issue_is_updated_and_not_opened(self):
        self.review()
        self.tracking().update(state="closed", updated_at="2026-12-20T00:00:00Z")
        self.review()
        self.assertEqual(self.tracking()["state"], "closed")

    def test_issue_text_never_reaches_the_tracking_issue(self):
        text = "@octo-owner ${{ github.token }} $(id) CANARY"
        self.hub.issue(EXAMPLE.replace("macOS 15", text).replace("11230bd", text), "attacker-CANARY", title=text)
        self.hub.pull(f"Report: #1\nRegression-test: tests/CANARY.py\n{text}")
        self.review()
        for part in ("CANARY", "@", "${{", "$("):
            self.assertNotIn(part, self.hub.written_text())

    def test_a_flood_of_reports_keeps_the_page_small(self):
        for index in range(300):
            self.hub.issue(EXAMPLE.replace("branch", f"w{index}a w{index}b"), f"user{index}")
        self.review()
        self.assertLess(len(self.tracking()["body"]), 60_000)
        self.assertLess(len(self.hub.writes), 450)

    def test_the_review_repairs_missed_triage_and_never_approves(self):
        number = self.hub.issue(EXAMPLE, labels=["status:approved"])
        self.review()
        self.assertEqual(self.hub.names(number) & {"status:approved", "status:proposed"}, {"status:proposed"})
        self.assertEqual(len(self.hub.bot_comments(number)), 1)

    def test_one_unreadable_issue_does_not_stop_the_review(self):
        bad = self.hub.issue(EXAMPLE, "one")
        good = self.hub.issue(OTHER, "two", "Capture stops")
        self.hub.failing.add(bad)
        self.assertEqual(self.review(), 1)
        self.assertTrue(self.hub.bot_comments(good))
        self.assertIn(f"#{bad}", self.section("Limits"))

    def test_plain_owner_issues_are_not_changed_or_listed(self):
        number = self.hub.issue("A plan", OWNER, labels=["enhancement"], created="2026-01-01T00:00:00Z")
        self.review()
        self.assertEqual(self.hub.names(number), {"enhancement"})
        self.assertEqual(self.hub.bot_comments(number), [])
        self.assertNotIn(f"#{number}", self.tracking()["body"])


class StaleTests(ReviewCase):
    def test_only_items_without_recent_changes_are_listed(self):
        old = self.hub.issue(EXAMPLE, "one", created="2026-10-01T00:00:00Z")
        self.hub.issue(OTHER, "two", "Capture stops", created="2026-12-15T00:00:00Z")
        waiting = self.hub.issue(EXAMPLE, "three", created="2026-10-02T00:00:00Z")
        self.approve(waiting, "2026-10-03T00:00:00Z")
        self.review()
        self.assertEqual([row[0] for row in self.rows("Stale items")], [f"#{old}", f"#{waiting}"])
        self.assertIn("approved", self.rows("Stale items")[1][1].casefold())


class OutcomeTests(ReviewCase):
    def fixed(self, merged="2026-12-01T00:00:00Z", test="tests/test_sync.py", **issue):
        number = self.hub.issue(EXAMPLE, "one", created="2026-11-01T00:00:00Z", **issue)
        self.approve(number, "2026-11-02T00:00:00Z")
        self.hub.pull(f"Report: #{number}\nRegression-test: {test}\n", merged)
        return number

    def test_no_repeat_after_the_waiting_time_is_ready_to_close(self):
        number = self.fixed()
        self.review()
        row = self.rows("Outcome of merged fixes")[0]
        self.assertEqual(row[:3], [f"#{number}", "#90", "`tests/test_sync.py`"])
        self.assertIn("close", row[3].casefold())
        self.assertIn("status:verifying", self.hub.names(number))
        self.assertEqual(self.hub.issues[number]["state"], "open")

    def test_a_recent_fix_waits(self):
        self.fixed(merged="2026-12-15T00:00:00Z")
        self.review()
        self.assertIn("5 of 14 days", self.rows("Outcome of merged fixes")[0][3])

    def test_a_new_similar_report_shows_that_the_problem_returned(self):
        for state in ("open", "closed"):
            with self.subTest(state=state):
                self.hub = FakeGitHub()
                self.fixed(state=state, state_reason="completed" if state == "closed" else None)
                self.hub.issue(EXAMPLE, "two", created="2026-11-20T00:00:00Z")
                again = self.hub.issue(EXAMPLE, "three", created="2026-12-05T00:00:00Z")
                self.review()
                result = self.rows("Outcome of merged fixes")[0][3]
                self.assertIn(f"#{again}", result)
                self.assertNotIn("#2,", result)
                self.assertIn(f"#{again}", self.rows("Top candidates")[0][1])

    def test_a_fix_without_a_known_test_is_not_ready_to_close(self):
        for test in ("", "../../etc/passwd", "tests/missing.py", "/tests/test_sync.py"):
            with self.subTest(test=test):
                self.hub = FakeGitHub()
                self.fixed(test=test)
                self.review()
                row = self.rows("Outcome of merged fixes")[0]
                self.assertEqual(row[2], "missing")
                self.assertNotIn("close", row[3].casefold())

    def test_a_fix_that_is_too_old_to_read_is_shown_as_unknown(self):
        number = self.fixed(labels=["status:verifying"])
        for index in range(301):
            self.hub.pull("other", "2026-12-11T00:00:00Z", number=100 + index)
        self.review()
        self.assertEqual([row[:2] for row in self.rows("Outcome of merged fixes")], [[f"#{number}", "not found"]])

    def test_incomplete_history_does_not_give_a_result(self):
        self.fixed()
        for index in range(301):
            self.hub.issue("noise", "user", state="closed", created="2026-12-10T00:00:00Z")
        self.review()
        result = self.rows("Outcome of merged fixes")[0][3]
        self.assertNotIn("close it", result)
        self.assertIn("Limits", result)

    def test_much_history_before_the_fix_does_not_hide_the_result(self):
        self.fixed()
        for index in range(301):
            self.hub.issue("noise", "user", state="closed", created="2026-09-10T00:00:00Z")
        self.review()
        self.assertIn("close it", self.rows("Outcome of merged fixes")[0][3])

    def test_the_latest_fix_controls_the_outcome(self):
        number = self.fixed(merged="2026-11-10T00:00:00Z")
        self.hub.issue(EXAMPLE, "two", created="2026-11-15T00:00:00Z", state="closed", state_reason="duplicate")
        self.hub.pull(f"Report: #{number}\nRegression-test: tests/test_sync.py", "2026-12-01T00:00:00Z", number=91)
        self.review()
        rows = self.rows("Outcome of merged fixes")
        self.assertEqual([row[1] for row in rows], ["#91"])
        self.assertIn("close", rows[0][3].casefold())


if __name__ == "__main__":
    unittest.main()
