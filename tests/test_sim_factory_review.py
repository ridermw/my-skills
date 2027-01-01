"""SF-04: the supervised review report. The tool never merges."""

from __future__ import annotations

import copy
import json
import unittest

from helpers.sim_factory_fixture import NOW, issue
from test_sim_factory_receipts import ReceiptFixture

import factory_claims as claims
import factory_receipt as receipts
import factory_review as reviews


class ReviewFixture(ReceiptFixture):
    def ready(self, number=4, *, repo=None, owner="worker-a", files=None):
        """Take one issue through claim, checkpoint, receipt, release, review and a clean pull request."""
        held = self.work(number, files, repo=repo, owner=owner)
        self.receipt(held, repo=repo)
        self.approve(held)
        self.release(held, "review", repo=repo)
        return held, self.pull(held)

    def approve(self, held):
        receipts.record_review(self.store(), held["issue"], commit=held["head"], reviewer="reviewer-c",
                               verdict="approve", report="Read the diff and ran the service.", now=lambda: NOW)

    def pull(self, held, **changes):
        value = {"number": 100 + held["issue"], "state": "OPEN", "isDraft": False, "author": "factory-bot",
                 "headCommit": held["head"], "headBranch": held["branch"], "crossRepo": False,
                 "baseBranch": "main", "mergeable": "MERGEABLE", "unresolvedThreads": 0, "reviews": [],
                 "checks": None, "closes": [held["issue"]]}
        return {**value, **changes}

    def report(self, held, pull, **options):
        return reviews.review(self.store(), lambda: self.snap, lambda: pull, self.config, held["issue"],
                              now=lambda: NOW, **options)

    def blockers(self, held, pull, **options):
        return [b["code"] for b in self.report(held, pull, **options)["blockers"]]


class ReadyTests(ReviewFixture):
    def test_good_pull_request_is_ready_and_a_person_merges(self):
        held, pull = self.ready()
        before = self.remote_tip("refs/heads/main"), self.remote_tip(self.config["claimRef"])
        result = self.report(held, pull)
        self.assertEqual((result["ready"], result["blockers"]), (True, []))
        self.assertEqual(result["validFor"]["commit"], held["head"])
        self.assertIn("person", result["nextStep"])
        self.assertIn("no_remote_checks", [n["code"] for n in result["notes"]])
        self.assertEqual((self.remote_tip("refs/heads/main"), self.remote_tip(self.config["claimRef"])), before)

    def test_second_ready_pull_request_is_stale_after_the_first_merge(self):
        """In the manual run, the build failed after two good branches were combined."""
        first, first_pull = self.ready(4, files={"src/m4/a.ts": "one\n", "renamed": ""})
        second, second_pull = self.ready(5, repo=self.two, owner="worker-b",
                                         files={"src/m5/b.ts": "two\n", "uses-old-name": ""})
        self.assertIn("merge_one_at_a_time", [n["code"] for n in self.report(second, second_pull)["notes"]])
        self.git(self.one, "push", "-q", "origin", f"{first['head']}:refs/heads/main")
        self.assertIn("base_moved", self.blockers(second, second_pull))


class BlockerTests(ReviewFixture):
    def setUp(self):
        super().setUp()
        self.held, self.good = self.ready()

    def test_each_pull_request_fault_is_a_blocker(self):
        for change, code in (
            ({"state": "MERGED"}, "pull_not_open"),
            ({"isDraft": True}, "draft"),
            ({"unresolvedThreads": 2}, "unresolved_threads"),
            ({"unresolvedThreads": None}, "threads_unknown"),
            ({"mergeable": "CONFLICTING"}, "conflict"),
            ({"mergeable": "UNKNOWN"}, "conflict_unknown"),
            ({"baseBranch": "feature/x"}, "wrong_base"),
            ({"headBranch": "other"}, "wrong_branch"),
            ({"crossRepo": True}, "wrong_branch"),
            ({"headCommit": "f" * 40}, "unrecorded_commit"),
            ({"closes": []}, "issue_not_linked"),
            ({"checks": "FAILURE"}, "remote_checks"),
            ({"checks": "PENDING"}, "remote_checks"),
            ({"reviews": [{"author": "peer", "state": "CHANGES_REQUESTED", "commit": "0"}]}, "changes_requested"),
        ):
            self.assertEqual(self.blockers(self.held, {**self.good, **change}), [code], change)

    def test_changed_scope_and_lost_approval_are_blockers(self):
        self.snap["issues"][0]["body"] += "\nMore scope."
        self.assertIn("revision_changed", self.blockers(self.held, self.good))
        self.snap["issues"][0] = issue(4, approved=False)
        self.assertEqual(self.blockers(self.held, self.good), ["not_approved"])

    def test_prerequisite_that_is_added_or_reopened_after_the_claim_is_a_blocker(self):
        self.snap["issues"][0]["blockedBy"] = [5]
        self.assertEqual(self.blockers(self.held, self.good), ["dependency_open"])
        other = self.snap["issues"][1]
        done = {"state": "CLOSED", "pullRequests": [{"number": 9, "state": "MERGED", "base": "main"}]}
        reopened = {**other, "state": "OPEN"}
        other.update(done)
        self.assertEqual(self.blockers(self.held, self.good), [])
        reads = iter([copy.deepcopy(self.snap), {**self.snap, "issues": [self.snap["issues"][0], reopened]}])
        result = reviews.review(self.store(), lambda: next(reads), lambda: self.good, self.config, 4, now=lambda: NOW)
        self.assertEqual([b["code"] for b in result["blockers"]], ["changed_during_review"])

    def test_config_from_an_older_base_is_a_blocker(self):
        tip = self.remote_tip("refs/heads/main")
        self.assertEqual(self.blockers(self.held, self.good, config_commit=tip), [])
        self.assertEqual(self.blockers(self.held, self.good, config_commit="0" * 40), ["changed_during_review"])

    def test_direct_push_to_the_work_branch_is_a_blocker(self):
        rogue = self.commit(self.one, {"src/m4/a.ts": "rogue\n"})
        self.git(self.one, "push", "-q", "origin", f"{rogue}:refs/heads/{self.held['branch']}")
        self.assertEqual(self.blockers(self.held, {**self.good, "headCommit": rogue}), ["unrecorded_commit"])
        self.assertEqual(self.blockers(self.held, self.good), ["unrecorded_commit"])  # The API can answer late.

    def test_change_during_the_review_is_a_blocker(self):
        """The last reads are the queue, the pull request and then all Git refs."""
        def after_first(action, read=2):
            calls = []

            def read_pull():
                calls.append(1)
                return (action() or self.good) if len(calls) == read else self.good
            self.snap["issues"][0] = issue(4)
            return [b["code"] for b in reviews.review(self.store(), lambda: copy.deepcopy(self.snap), read_pull, self.config, 4,
                                                      now=lambda: NOW)["blockers"]]
        for change in ({"headCommit": "f" * 40}, {"checks": "FAILURE"}, {"unresolvedThreads": 1}, {"closes": []},
                       {"reviews": [{"author": "peer", "state": "CHANGES_REQUESTED", "commit": "0"}]}):
            self.assertEqual(after_first(lambda: {**self.good, **change}), ["changed_during_review"], change)
        self.assertEqual(after_first(lambda: self.snap.update(complete=False), read=1), ["changed_during_review"])
        self.snap["complete"] = True
        self.assertEqual(after_first(lambda: self.snap["issues"][0]["labels"].append("status:blocked"), read=1),
                         ["changed_during_review"])
        self.assertEqual(after_first(lambda: self.claim(5, repo=self.two, owner="worker-b") and None),
                         ["changed_during_review"])
        self.assertEqual(after_first(lambda: self.move_base({"docs.md": "new\n"}) and None),
                         ["changed_during_review"])

    def test_change_during_the_slow_last_queue_read_is_a_blocker(self):
        queue_reads = []

        def read_queue():
            queue_reads.append(1)
            return copy.deepcopy(self.snap)

        def read_pull():
            return {**self.good, "checks": "FAILURE"} if len(queue_reads) > 1 else self.good
        result = reviews.review(self.store(), read_queue, read_pull, self.config, 4, now=lambda: NOW)
        self.assertEqual([b["code"] for b in result["blockers"]], ["changed_during_review"])

    def test_push_during_the_review_is_a_blocker_when_github_answers_late(self):
        def read_pull(calls=[]):
            calls.append(1)
            if len(calls) == 2:
                rogue = self.commit(self.one, {"src/m4/a.ts": "rogue\n"})
                self.git(self.one, "push", "-q", "origin", f"{rogue}:refs/heads/{self.held['branch']}")
            return self.good
        result = reviews.review(self.store(), lambda: self.snap, read_pull, self.config, 4, now=lambda: NOW)
        self.assertEqual([b["code"] for b in result["blockers"]], ["changed_during_review"])

    def test_incomplete_queue_is_a_blocker(self):
        self.snap["complete"] = False
        self.assertEqual(self.blockers(self.held, self.good), ["snapshot_incomplete"])

    def test_review_runs_no_configured_command_without_rerun(self):
        marker = self.root / "executed"
        self.config["checks"][0]["command"] = ["touch", str(marker)]
        self.blockers(self.held, self.good)
        self.assertFalse(marker.exists())
        self.blockers(self.held, self.good, rerun=True)
        self.assertTrue(marker.exists())

    def test_receipt_for_another_combined_result_is_a_blocker(self):
        saved = self.store().read_file(self.store().read(), receipts.receipt_path(4, self.held["head"]))
        saved["combinedTree"] = "0" * 40
        self.store().update(lambda ledger, data: claims.Change(
            None, "False", {receipts.receipt_path(4, self.held["head"]): json.dumps(saved)}))
        self.assertEqual(self.blockers(self.held, self.good), ["receipt_tree"])

    def test_stacked_receipt_is_not_valid_after_the_base_is_changed_by_hand(self):
        """The pull request would also deliver the lower work, which nobody merged."""
        upper = self.work(5, start="origin/" + self.held["branch"], owner="worker-b")
        self.receipt(upper, base=self.held["branch"])
        self.approve(upper)
        self.release(upper, "review")
        self.assertEqual(self.blockers(upper, self.pull(upper)), ["receipt_base"])

    def test_rerun_finds_a_receipt_that_does_not_match_the_facts(self):
        """A worker with repository access can write a false receipt. Only a second run can find it."""
        held = self.work(5, {"src/m5/a.ts": "1\n", "fail-test": ""}, repo=self.two, owner="worker-b")
        false = self.receipt(held, repo=self.two)["receipt"]
        false["checks"][0]["exitCode"] = 0
        path = receipts.receipt_path(5, held["head"])
        self.store().update(lambda ledger, data: claims.Change(None, "False", {path: json.dumps(false)}))
        self.approve(held)
        self.release(held, "review", repo=self.two)
        pull = self.pull(held)
        self.assertNotIn("check_failed", self.blockers(held, pull))
        self.assertIn("rerun_failed", self.blockers(held, pull, rerun=True))
        self.assertEqual(self.blockers(self.held, self.good, rerun=True), [])


class EarlyStateTests(ReviewFixture):
    def test_unfinished_work_lists_everything_that_is_absent(self):
        held = self.work()
        self.assertEqual(self.blockers(held, self.pull(held)), ["not_submitted", "receipt_missing", "review_missing"])

    def test_issue_without_a_claim_is_blocked(self):
        pull = self.pull({"issue": 4, "head": "a" * 40, "branch": "manual"})
        self.assertEqual(self.blockers({"issue": 4}, pull), ["claim_missing"])

    def test_change_to_the_config_file_needs_a_person(self):
        self.snap["issues"][0]["body"] = "Whole repo."
        held, pull = self.ready(files={".sim-factory/config.json": "{}"})
        self.assertEqual(self.blockers(held, pull, config_path=".sim-factory/config.json"), ["config_changed"])


class GitHubReviewSourceTests(ReviewFixture):
    def test_approval_must_be_from_another_account_on_the_current_commit(self):
        self.config["reviewSource"] = "github"
        held = self.work()
        self.receipt(held)
        self.release(held, "review")
        for author, state, commit, expected in (
            ("peer", "APPROVED", held["head"], []),
            ("peer", "APPROVED", "0" * 40, ["review_missing"]),
            ("factory-bot", "APPROVED", held["head"], ["review_missing"]),
            ("peer", "COMMENTED", held["head"], ["review_missing"]),
            (None, "APPROVED", held["head"], ["review_missing"]),
        ):
            pull = self.pull(held, reviews=[{"author": author, "state": state, "commit": commit}])
            self.assertEqual(self.blockers(held, pull), expected, (author, state))

    def test_worker_account_cannot_approve_a_pull_request_that_another_account_opened(self):
        self.config["reviewSource"] = "github"
        held = self.work()
        self.release(held, "review")
        self.config["account"] = "second-bot"
        held = self.claim(4, repo=self.two, owner="worker-b", take_over=held["token"])
        self.receipt(held, repo=self.two)
        self.release(held, "review", repo=self.two)
        for author, expected in (("factory-bot", ["review_missing"]), ("Second-Bot", ["review_missing"]), ("peer", [])):
            opinion = [{"author": author, "state": "APPROVED", "commit": held["head"]}]
            self.assertEqual(self.blockers(held, self.pull(held, author="maintainer", reviews=opinion)), expected, author)

    def test_change_request_of_a_deleted_account_stays_a_blocker(self):
        self.config["reviewSource"] = "github"
        held = self.work()
        self.receipt(held)
        self.release(held, "review")
        opinions = [{"author": None, "state": "CHANGES_REQUESTED", "commit": held["head"]},
                    {"author": "peer", "state": "APPROVED", "commit": held["head"]}]
        self.assertEqual(self.blockers(held, self.pull(held, reviews=opinions)), ["changes_requested"])
        opinions[0]["state"] = "DISMISSED"
        self.assertEqual(self.blockers(held, self.pull(held, reviews=opinions)), [])

    def test_newest_opinion_of_each_reviewer_counts(self):
        self.config["reviewSource"] = "github"
        held = self.work()
        self.receipt(held)
        self.release(held, "review")
        opinions = [{"author": "peer", "state": state, "commit": held["head"]}
                    for state in ("CHANGES_REQUESTED", "APPROVED", "COMMENTED")]
        self.assertEqual(self.blockers(held, self.pull(held, reviews=opinions)), [])
        opinions.append({"author": "peer", "state": "DISMISSED", "commit": held["head"]})
        self.assertEqual(self.blockers(held, self.pull(held, reviews=opinions)), ["review_missing"])


if __name__ == "__main__":
    unittest.main()
