"""SF-01: selection decisions for the sim-factory queue."""

from __future__ import annotations

import unittest

from helpers.sim_factory_fixture import CONFIG, NOW, body, claim, issue, later, merged, snapshot

import factory_queue as queue


def decide(snap, *, claims=(), capabilities=(), now=NOW, **config):
    return queue.decide(snap, queue.check_config({**CONFIG, **config}),
                        {str(c["issue"]): c for c in claims}, capabilities, now)


def chosen(result):
    return result["selected"]["issue"] if result["selected"] else None


def codes(result, number):
    row = next(r for r in result["issues"] if r["issue"] == number)
    return [reason["code"] for reason in row["reasons"]]


class DecisionTableTests(unittest.TestCase):
    """One test for each row of the decision table."""

    def test_queue_without_an_approved_issue_selects_nothing(self):
        result = decide(snapshot(
            issue(3, approved=False, labels=["tracking-only"]),
            issue(4, approved=False, labels=["status:proposed"]),
            issue(5, approved=False, labels=["status:blocked"]),
        ))
        self.assertIsNone(chosen(result))
        self.assertEqual(codes(result, 3), ["tracking_only"])
        self.assertEqual(codes(result, 4), ["not_approved", "status_label"])
        self.assertEqual(codes(result, 5), ["not_approved", "status_label"])

    def test_only_the_approved_issue_is_recommended(self):
        result = decide(snapshot(
            issue(3, approved=False, labels=["tracking-only"]), issue(4, labels=["requires:human"]),
            issue(5, approved=False, labels=["status:blocked"], depends=[4]),
            issue(6, approved=False, labels=["status:blocked", "requires:gpu"], depends=[4, 5]),
        ))
        self.assertEqual(chosen(result), 4)
        self.assertEqual(result["selected"]["humanGates"], ["requires:human"])
        self.assertEqual([r["issue"] for r in result["issues"] if r["decision"] == "recommend"], [4])
        self.assertIn("dependency_open", codes(result, 5))
        self.assertIn("capability_missing", codes(result, 6))

    def test_duplicate_input_is_one_recommendation(self):
        result = decide(snapshot(issue(4), issue(4)))
        self.assertEqual([r["issue"] for r in result["issues"]], [4])
        self.assertEqual(chosen(result), 4)

    def test_duplicate_input_that_disagrees_is_refused(self):
        self.assertIsNone(chosen(decide(snapshot(issue(4), issue(4, title="Other scope")))))

    def test_pause_selects_nothing(self):
        result = decide(snapshot(issue(4)), paused=True)
        self.assertIsNone(chosen(result))
        self.assertEqual([r["code"] for r in result["stops"]], ["paused"])

    def test_pause_label_on_any_open_issue_selects_nothing(self):
        tracker = issue(3, approved=False, labels=["tracking-only", "sim-factory:pause"])
        self.assertIsNone(chosen(decide(snapshot(tracker, issue(4)))))

    def test_scope_edited_after_approval_is_refused(self):
        for edited in ("2029-12-31T12:00:01Z", "2029-12-31T12:00:00Z"):
            result = decide(snapshot(issue(4, editedAt=edited)))
            self.assertIsNone(chosen(result))
            self.assertEqual(codes(result, 4), ["scope_changed"])

    def test_scope_edited_before_approval_is_accepted(self):
        self.assertEqual(chosen(decide(snapshot(issue(4, editedAt="2029-12-31T11:59:59Z")))), 4)

    def test_stale_owner_is_refused_until_a_person_or_worker_reconciles_it(self):
        result = decide(snapshot(issue(4)), claims=[claim(4, expires=later(hours=-1))])
        self.assertIsNone(chosen(result))
        self.assertEqual(codes(result, 4), ["stale_owner"])

    def test_claim_of_another_worker_is_refused(self):
        result = decide(snapshot(issue(4)), claims=[claim(4)])
        self.assertIsNone(chosen(result))
        self.assertEqual(codes(result, 4), ["claimed"])

    def test_prerequisite_closed_without_merge_is_refused(self):
        closed = issue(2, state="CLOSED", stateReason="COMPLETED",
                       pullRequests=[{"number": 9, "state": "CLOSED", "base": "main"}])
        result = decide(snapshot(closed, issue(4, depends=[2])))
        self.assertIsNone(chosen(result))
        self.assertEqual(codes(result, 4), ["dependency_not_merged"])

    def test_missing_gpu_is_refused_and_present_gpu_is_accepted(self):
        snap = snapshot(issue(6, labels=["requires:gpu"]))
        self.assertEqual(codes(decide(snap), 6), ["capability_missing"])
        self.assertEqual(chosen(decide(snap, capabilities=["gpu"])), 6)

    def test_planning_issue_does_not_need_a_gpu(self):
        self.assertEqual(chosen(decide(snapshot(issue(4), issue(6, labels=["requires:gpu"])))), 4)

    def test_unknown_or_missing_permission_selects_nothing(self):
        for write, code in ((None, "permission_unknown"), (False, "permission_denied")):
            result = decide(snapshot(issue(4), write=write))
            self.assertIsNone(chosen(result))
            self.assertEqual([r["code"] for r in result["stops"]], [code])

    def test_unrelated_closed_prerequisite_does_not_matter(self):
        self.assertEqual(chosen(decide(snapshot(issue(2, state="CLOSED"), issue(4)))), 4)


class DependencyTests(unittest.TestCase):
    def test_prerequisite_merged_to_the_base_is_accepted(self):
        self.assertEqual(chosen(decide(snapshot(merged(2), issue(4, depends=[2])))), 4)

    def test_prerequisite_merged_only_to_a_stacked_branch_is_refused(self):
        result = decide(snapshot(merged(2, base="feature/other"), issue(4, depends=[2])))
        self.assertEqual(codes(result, 4), ["dependency_not_merged"])

    def test_completed_rule_accepts_a_prerequisite_without_a_pull_request(self):
        for reason, expected in (("COMPLETED", 4), ("NOT_PLANNED", None)):
            snap = snapshot(issue(2, state="CLOSED", stateReason=reason), issue(4, depends=[2]))
            self.assertEqual(chosen(decide(snap, dependencyRule="completed")), expected)

    def test_prerequisite_in_another_repo_is_unknown(self):
        self.assertEqual(codes(decide(snapshot(issue(4, blockedBy=["other/repo#2"]))), 4), ["dependency_unknown"])

    def test_native_blocked_by_relation_is_a_prerequisite(self):
        result = decide(snapshot(issue(2, approved=False), issue(4, blockedBy=[2])))
        self.assertEqual(codes(result, 4), ["dependency_open"])

    def test_prerequisite_with_two_versions_is_refused_in_either_order(self):
        for versions in ((merged(2), issue(2)), (issue(2), merged(2))):
            result = decide(snapshot(*versions, issue(4, depends=[2], priority="P0")))
            self.assertEqual(codes(result, 4), ["dependency_unknown"])

    def test_pull_request_of_another_repo_does_not_end_a_local_claim(self):
        """Another repository can use the same branch name."""
        foreign = issue(1, pullRequests=[{"number": 8, "state": "MERGED", "base": "other/repo:main", "head": "work",
                                          "mergedAt": "2029-12-31T11:00:00Z"}])
        held = claim(1, branch="work")
        result = decide(snapshot(foreign, issue(4, paths=["src/m1/a.ts"])), claims=[held])
        self.assertEqual((codes(result, 1), codes(result, 4)), (["claimed"], ["path_conflict"]))

    def test_merge_in_another_repo_does_not_complete_a_local_issue(self):
        for base, expected in (("other/repo:main", 4), ("main", None)):
            item = issue(4, pullRequests=[{"number": 8, "state": "MERGED", "base": base, "head": "x",
                                           "mergedAt": "2029-12-31T13:00:00Z"}])
            self.assertEqual(chosen(decide(snapshot(item))), expected, base)

    def test_issue_with_two_versions_does_not_free_its_paths(self):
        snap = snapshot(merged(1), issue(1), issue(4, paths=["src/m1/a.ts"]))
        self.assertEqual(codes(decide(snap, claims=[claim(1)]), 4), ["path_conflict"])

    def test_prerequisite_outside_the_snapshot_is_refused(self):
        self.assertEqual(codes(decide(snapshot(issue(4, depends=[77]))), 4), ["dependency_unknown"])

    def test_incomplete_snapshot_selects_nothing(self):
        self.assertIsNone(chosen(decide(snapshot(issue(4), complete=False))))


class ApprovalTests(unittest.TestCase):
    def test_label_from_an_unlisted_account_is_not_approval(self):
        result = decide(snapshot(issue(4, approval={"actor": "stranger", "at": "2029-12-31T12:00:00Z"})))
        self.assertEqual(codes(result, 4), ["approver_unknown"])

    def test_label_without_an_event_record_is_not_approval(self):
        self.assertEqual(codes(decide(snapshot(issue(4, approval=None))), 4), ["approver_unknown"])

    def test_approved_and_blocked_together_is_refused(self):
        self.assertEqual(codes(decide(snapshot(issue(4, labels=["status:blocked"]))), 4), ["status_label"])

    def test_login_comparison_ignores_case(self):
        self.assertEqual(chosen(decide(snapshot(issue(4)), approvers=["Owner"])), 4)

    def test_comment_rule_needs_the_exact_revision_from_an_approver(self):
        labelled = issue(4)
        good = queue.revision(labelled)
        for approvals, expected in (
            ([], ["not_approved"]),
            ([("stranger", good)], ["not_approved"]),
            ([("owner", "f" * 64)], ["scope_changed"]),
            ([("owner", "f" * 64), ("owner", good)], ["next"]),
        ):
            labelled["approvedRevisions"] = [{"actor": a, "revision": r} for a, r in approvals]
            result = decide(snapshot(labelled), approvalRule="comment")
            self.assertEqual(codes(result, 4), expected, approvals)

    def test_comment_rule_does_not_need_the_label(self):
        item = issue(4, approved=False)
        item["approvedRevisions"] = [{"actor": "owner", "revision": queue.revision(item)}]
        self.assertEqual(chosen(decide(snapshot(item), approvalRule="comment")), 4)
        self.assertIsNone(chosen(decide(snapshot(item))))


class OrderAndOwnershipTests(unittest.TestCase):
    def test_priority_is_first_and_issue_number_breaks_a_tie(self):
        result = decide(snapshot(issue(4, priority="P2"), issue(9), issue(7)))
        self.assertEqual(chosen(result), 7)
        self.assertEqual(codes(result, 9), ["lower_order"])
        self.assertEqual(codes(result, 4), ["lower_order"])

    def test_overlap_with_a_live_claim_moves_to_the_next_issue(self):
        result = decide(snapshot(issue(1), issue(4, paths=["src/m1/ai.ts"]), issue(5)), claims=[claim(1)])
        self.assertEqual(codes(result, 4), ["path_conflict"])
        self.assertEqual(chosen(result), 5)

    def test_work_in_review_keeps_its_paths_after_the_lease(self):
        held = claim(1, state="in_review", expires=later(hours=-9))
        result = decide(snapshot(issue(1), issue(4, paths=["src/m1/ai.ts"])), claims=[held])
        self.assertEqual(codes(result, 1), ["in_review"])
        self.assertEqual(codes(result, 4), ["path_conflict"])

    def test_closed_issue_and_released_claim_free_their_paths(self):
        snap = snapshot(merged(1), issue(2), issue(4, paths=["src/m1/ai.ts", "src/m2/"], priority="P0"))
        held = [claim(1), claim(2, state="released")]
        self.assertEqual(chosen(decide(snap, claims=held)), 4)

    def test_issue_without_declared_paths_owns_the_whole_repo(self):
        plain = issue(4, body="No declaration.")
        self.assertEqual(chosen(decide(snapshot(plain))), 4)
        result = decide(snapshot(plain, issue(1)), claims=[claim(1)])
        self.assertEqual(codes(result, 4), ["path_conflict"])

    def test_config_can_require_declared_paths(self):
        plain = snapshot(issue(4, body="No declaration."))
        self.assertEqual(codes(decide(plain, undeclaredPaths="refuse"), 4), ["paths_missing"])

    def test_manual_work_is_not_duplicated(self):
        manual = issue(4, pullRequests=[{"number": 8, "state": "OPEN", "base": "main"}])
        self.assertEqual(codes(decide(snapshot(manual)), 4), ["existing_work"])
        self.assertEqual(codes(decide(snapshot(issue(4, assignees=["someone"]))), 4), ["assigned"])

    def test_open_issue_with_merged_work_needs_a_newer_approval(self):
        """Some teams keep an issue open after the merge until they verify the result."""
        def item(merged_at):
            return issue(4, pullRequests=[{"number": 8, "state": "MERGED", "base": "main", "head": "work",
                                           "mergedAt": merged_at}])
        done = claim(4, state="in_review", branch="work")
        for merged_at, expected in (("2029-12-31T12:00:00Z", "already_merged"), (None, "already_merged"),
                                    ("2029-12-31T11:59:59Z", "next")):
            self.assertEqual(codes(decide(snapshot(item(merged_at)), claims=[done]), 4), [expected], merged_at)
        other = issue(5, paths=["src/m4/"])
        self.assertEqual(chosen(decide(snapshot(item("2029-12-31T13:00:00Z"), other), claims=[done])), 5)

    def test_work_outside_the_tool_is_not_available(self):
        """A person or another tool can mark its work with a label and have no claim."""
        older = {"stop": ["on hold", "status:in-progress"]}  # A config from before `inProgress` existed.
        for name, labels in (("status:in-progress", {}), ("doing", {"inProgress": "doing"}),
                             ("status:in-progress", older)):
            result = decide(snapshot(issue(4, labels=[name]), issue(5)), labels=labels)
            self.assertEqual((codes(result, 4), chosen(result)), (["in_progress"], 5))
        self.assertEqual(chosen(decide(snapshot(issue(4, labels=["status:in-progress"])),
                                       labels={"inProgress": "doing"})), 4)

    def test_undecidable_or_unsafe_path_is_refused(self):
        for path in ("src/*.ts", "../other/", "/etc/", "src\\ai", ".git/hooks/", ""):
            result = decide(snapshot(issue(4, body=f"```sim-factory\npaths: {path}\n```")))
            self.assertEqual(codes(result, 4), ["invalid_declaration"], path)

    def test_misspelled_declaration_key_is_refused(self):
        text = "```sim-factory\ndepend-on: #2\n```"
        self.assertEqual(codes(decide(snapshot(issue(4, body=text))), 4), ["invalid_declaration"])


class PathTests(unittest.TestCase):
    def overlap(self, left, right):
        return bool(queue.overlap(queue.parse_paths(left), queue.parse_paths(right)))

    def test_directory_contains_files_below_it_only(self):
        self.assertTrue(self.overlap("src/sim/", "src/sim/tick.ts"))
        self.assertTrue(self.overlap("src/**", "src/sim/"))
        self.assertTrue(self.overlap("**", "README.md"))
        self.assertFalse(self.overlap("src/sim/", "src/simulator.ts"))
        self.assertFalse(self.overlap("src/a.ts", "src/b.ts"))

    def test_comparison_ignores_case_and_a_missing_final_slash(self):
        self.assertTrue(self.overlap("Src/Sim/", "src/sim/tick.ts"))
        self.assertTrue(self.overlap("src/sim", "src/sim/tick.ts"))


class RevisionTests(unittest.TestCase):
    def test_revision_format_is_a_contract_with_other_tools(self):
        self.assertEqual(queue.revision({"number": 7, "title": "Caf\u00e9", "body": "A\r\nB"}),
                         "4e4da1eaa6d927cf59cc106c1c076f562c94ede4a47aee6d8293d6d72403cc2f")

    def test_revision_follows_scope_and_not_queue_labels(self):
        first = queue.revision(issue(4))
        self.assertEqual(first, queue.revision(issue(4, priority="P0", assignees=["x"])))
        self.assertEqual(first, queue.revision(issue(4, body=body(["src/m4/"]).replace("\n", "\r\n"))))
        self.assertNotEqual(first, queue.revision(issue(4, title="Other")))
        self.assertNotEqual(first, queue.revision(issue(4, body="Other")))


class ConfigTests(unittest.TestCase):
    def test_config_errors_name_the_field(self):
        for change in ({"approvers": []}, {"base": "team/.hidden"}, {"base": "team.lock/x"}, {"host": "https://x/"}, {"repo": "x"}, {"schema": 2},
                       {"base": "-x"}, {"unknownKey": 1}, {"approvalRule": "anyone"},
                       {"dependencyRule": "maybe"}, {"branchPrefix": "../"}, {"requiredKinds": ["test"], "checks": []},
                       {"linkKeyword": "a b"}):
            with self.assertRaisesRegex(queue.FactoryError, next(iter(change))):
                queue.check_config({**CONFIG, **change})

    def test_claim_ref_cannot_be_the_base_a_tag_or_a_work_branch(self):
        for ref in ("refs/heads/main", "refs/tags/x", "refs/pull/1/head", "refs/remotes/o/x", "main",
                    "refs/heads/sim-factory/issue-1-1", "refs/heads/sim-factory", "refs/heads/team.lock/claims",
                    "refs/heads/.hidden/claims", "refs/heads/a./claims"):
            with self.assertRaisesRegex(queue.FactoryError, "claimRef"):
                queue.check_config({**CONFIG, "claimRef": ref})
        for change in ({"branchPrefix": "main/"}, {"claimRef": "refs/heads/main/claims"},
                       {"base": "team/main", "claimRef": "refs/heads/team"}):
            with self.assertRaises(queue.FactoryError, msg=change):
                queue.check_config({**CONFIG, **change})
        for ref in ("refs/heads/coordination/claims", "refs/team/claims"):
            queue.check_config({**CONFIG, "claimRef": ref})

    def test_labels_and_order_come_from_the_config(self):
        labels = {"approved": "ready", "stop": ["on hold"], "tracking": "epic", "pause": "freeze",
                  "priority": ["urgent", "later"], "requirementPrefix": "needs/", "humanGates": ["needs/legal"]}
        def item(number, *names):
            return issue(number, approval={"actor": "owner", "at": "2029-12-31T12:00:00Z"}, approved=False,
                         priority="P0") | {"labels": list(names)}
        result = decide(snapshot(
            item(1, "ready", "later"), item(2, "ready", "urgent", "on hold"), item(3, "ready", "urgent", "needs/mac"),
            item(4, "ready", "urgent", "needs/legal"), item(5, "epic"), item(6, "status:approved")), labels=labels)
        self.assertEqual((chosen(result), result["selected"]["humanGates"]), (4, ["needs/legal"]))
        self.assertEqual([codes(result, n)[0] for n in (1, 2, 3, 5, 6)],
                         ["lower_order", "status_label", "capability_missing", "tracking_only", "not_approved"])


if __name__ == "__main__":
    unittest.main()
