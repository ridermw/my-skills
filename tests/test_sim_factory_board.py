"""The read-only dashboard: its facts, its two formats and its command."""

from __future__ import annotations

import contextlib
from html.parser import HTMLParser
import io
import json
import re
import unittest
from unittest import mock

from helpers.sim_factory_fixture import CONFIG, NOW, GitFixture, claim, issue, later, merged, snapshot, stamp
from test_sim_factory_claims import ClaimFixture
from test_sim_factory_github import FakeGh, nodes, raw_issue
from test_sim_factory_review import ReviewFixture

import factory_board as board
import factory_github as github
import factory_page as page
import factory_queue as queue
import sim_factory


def pull(number, **changes):
    value = {"number": number, "title": f"Change {number}", "state": "OPEN", "isDraft": False, "author": "peer",
             "headCommit": "a" * 40, "headBranch": f"branch-{number}", "crossRepo": False, "baseBranch": "main",
             "mergeable": "MERGEABLE", "unresolvedThreads": 0, "changesRequested": False, "reviewDecision": None,
             "mergeState": "CLEAN", "checks": "SUCCESS", "closes": []}
    return {**value, **changes}


def facts(snap, *, claims=(), now=NOW, connected=True, capabilities=(), results=None, unreadable=None, **config):
    config = queue.check_config({**CONFIG, **config})
    if not connected:
        config["approvers"] = []
    records = None if unreadable else {str(c["issue"]): {"branch": f"work-{c['issue']}", "head": None, **c}
                                       for c in claims}
    return board.build(snap, config, records, results or {}, capabilities=capabilities, now=now,
                       connected=connected, unreadable=unreadable)


def column(result, number):
    return next((c["id"] for c in result["columns"] for card in c["cards"] if card["number"] == number), None)


def card(result, number):
    return next(card for c in result["columns"] for card in c["cards"] if card["number"] == number)


def texts(rows):
    return {row["link"].number: board.plain(row["text"]) for row in rows}


class FlowTests(unittest.TestCase):
    def test_each_status_has_its_column(self):
        result = facts(snapshot(
            issue(1, approved=False, labels=["status:proposed"]), issue(2),
            issue(3, approved=False, labels=["status:in-progress"]), issue(4, labels=["status:verifying"]),
            issue(5, approved=False, labels=["status:blocked"]), issue(6, approved=False),
            issue(7, approved=False, labels=["tracking-only"]), merged(8), issue(9), issue(10)),
            claims=[claim(9), claim(10, state="in_review")])
        self.assertEqual([column(result, n) for n in range(1, 11)], [
            "proposed", "approved", "progress", "verifying", "blocked", "none", None, None, "progress", "progress"])
        self.assertEqual([t["link"].number for t in result["tracking"]], [7])

    def test_columns_follow_the_labels_in_the_config(self):
        labels = {"approved": "ready", "stop": ["idea", "on hold", "check"], "inProgress": "doing"}
        status = {"proposed": ["idea"], "verifying": ["check"]}
        result = facts(snapshot(*[issue(n, approved=False, labels=[name]) for n, name in enumerate(
            ["idea", "ready", "doing", "check", "on hold"], 1)]), labels=labels, board=status)
        self.assertEqual([column(result, n) for n in range(1, 6)],
                         ["proposed", "approved", "progress", "verifying", "blocked"])

    def test_in_progress_label_decides_the_column_when_stop_also_has_it(self):
        labels = {"stop": ["status:proposed", "on hold", "status:in-progress"]}
        snap = snapshot(issue(1, labels=["status:in-progress"]), issue(2, approved=False, labels=["status:in-progress"]),
                        issue(3, labels=["on hold"]), issue(4, labels=["on hold", "status:in-progress"]))
        result = facts(snap, labels=labels, board={"verifying": []})
        self.assertEqual([column(result, n) for n in (1, 2, 3, 4)], ["progress", "progress", "blocked", "blocked"])
        self.assertIsNone(result["next"])

    def test_approval_comment_needs_no_label(self):
        item = issue(4, approved=False)
        item["approvedRevisions"] = [{"actor": "owner", "revision": queue.revision(item), "at": stamp(NOW)}]
        self.assertEqual(column(facts(snapshot(item), approvalRule="comment"), 4), "approved")

    def test_open_pull_request_shows_work_without_a_label(self):
        result = facts(snapshot(issue(4, approved=False), pulls=[pull(8, closes=[4], isDraft=True)]))
        self.assertEqual(column(result, 4), "progress")
        self.assertEqual([(p["link"].number, board.plain(p["text"])) for p in card(result, 4)["pulls"]], [(8, "draft")])

    def test_blocked_label_wins_over_a_claim_and_the_worker_stays_visible(self):
        result = facts(snapshot(issue(4, labels=["status:blocked"])), claims=[claim(4)])
        self.assertEqual((column(result, 4), board.plain(card(result, 4)["worker"])),
                         ("blocked", "worker-a, claim ends in 1 h"))

    def test_card_shows_priority_and_time_to_expiry(self):
        for expires, text in ((later(minutes=42), "ends in 42 min"), (later(minutes=-5), "ended 5 min ago"),
                              (later(days=-3), "ended 3 d ago"), (later(minutes=90), "ends in 1 h 30 min")):
            result = card(facts(snapshot(issue(4)), claims=[claim(4, expires=expires)]), 4)
            self.assertEqual(board.plain(result["worker"]), f"worker-a, claim {text}")
        self.assertEqual((result["priority"], result["rank"]), ("P1", 1))

    def test_pull_request_of_a_fork_with_the_same_branch_name_is_not_the_work_of_the_claim(self):
        result = facts(snapshot(issue(4), pulls=[pull(8, headBranch="work-4", crossRepo=True)]), claims=[claim(4)])
        self.assertEqual(card(result, 4)["pulls"], [])

    def test_open_pull_requests_without_an_issue_are_listed(self):
        result = facts(snapshot(issue(4), pulls=[pull(8, isDraft=True), pull(9, closes=[4])]))
        self.assertEqual([p["link"].number for p in result["otherPulls"]], [8])


class NeedsYouTests(unittest.TestCase):
    def needs(self, *args, **options):
        return {kind: texts(rows) for kind, rows in facts(*args, **options)["needs"].items() if rows}

    def test_proposed_issue_and_changed_scope_wait_for_an_approval(self):
        found = self.needs(snapshot(
            issue(1, approved=False, labels=["status:proposed"]), issue(2, editedAt="2030-01-01T00:00:00Z"),
            issue(3, approval={"actor": "stranger", "at": "2029-12-31T12:00:00Z"}), issue(4),
            issue(5, approved=False), issue(6, approved=False, labels=["status:proposed", "tracking-only"])))
        self.assertEqual(found, {"approve": {
            1: "", 2: "The text changed after the approval. Approve it again",
            3: "The approval is not from a listed approver"}})

    def test_human_gate_waits_until_the_prerequisites_are_complete(self):
        gate = "requires:human"
        found = self.needs(snapshot(
            issue(1, labels=[gate]), issue(2, approved=False, labels=["status:blocked", gate], depends=[1]),
            issue(3, approved=False, labels=["status:blocked", gate]),
            issue(4, approved=False, labels=["status:proposed", gate])))
        self.assertEqual(sorted(found["gate"]), [1, 3])
        self.assertEqual(found["approve"][4], "It also needs a person: requires:human")

    def test_approval_row_says_what_the_issue_still_waits_for(self):
        """The owner can then see which approval starts work now."""
        found = self.needs(snapshot(issue(1), issue(2), issue(3, approved=False, labels=["status:proposed"],
                                                               depends=[1, 2])))
        self.assertEqual(found["approve"], {3: "It still waits for #1, #2"})

    def test_pull_request_is_ready_only_if_no_fact_is_against_it(self):
        self.assertEqual(self.needs(snapshot(pulls=[pull(8)])), {
            "merge": {8: "GitHub shows no blocker. Nobody approved it on GitHub. It has no receipt"}})
        for change in ({"isDraft": True}, {"mergeable": "UNKNOWN"}, {"mergeable": "CONFLICTING"}, {"checks": "PENDING"},
                       {"checks": "FAILURE"}, {"checks": "NEW_STATE"}, {"unresolvedThreads": 1},
                       {"unresolvedThreads": None}, {"changesRequested": True}, {"changesRequested": None},
                       {"baseBranch": "other"}, {"mergeState": "BLOCKED"}, {"mergeState": "BEHIND"},
                       {"mergeState": "UNKNOWN"}, {"mergeState": None}, {"mergeState": "DIRTY"},
                       {"mergeState": "DRAFT"}):
            self.assertEqual(self.needs(snapshot(pulls=[pull(8, **change)])), {}, change)
        for state in ("HAS_HOOKS", "UNSTABLE"):
            self.assertIn("merge", self.needs(snapshot(pulls=[pull(8, mergeState=state)])), state)

    def test_file_without_a_fact_is_not_ready_and_not_an_error(self):
        for name in ("changesRequested", "mergeState", "reviewDecision", "state", "title"):
            value = pull(8)
            del value[name]
            found = self.needs(snapshot(pulls=[value]))
            self.assertEqual("merge" in found, name in ("reviewDecision", "title"), name)
        self.assertEqual(self.needs(snapshot(pulls=[pull(8, isDraft=None)])), {})

    def test_pull_request_that_lacks_only_a_review_needs_a_person(self):
        found = self.needs(snapshot(pulls=[pull(8, reviewDecision="REVIEW_REQUIRED", mergeState="BLOCKED"),
                                           pull(9, reviewDecision="REVIEW_REQUIRED", isDraft=True)]))
        self.assertEqual(found, {"gate": {8: "Needs a review on GitHub"}})

    def test_unreadable_claims_make_no_pull_request_ready(self):
        """The pull request can be the work of a claim that has a stale receipt."""
        result = facts(snapshot(issue(4), pulls=[pull(8)]), unreadable="the record is damaged")
        self.assertEqual(result["needs"]["merge"], [])
        self.assertIn("claims are not known", board.plain(result["otherPulls"][0]["text"]))

    def test_claimed_issue_that_changed_needs_a_new_approval(self):
        """The worker cannot continue, so this is the decision of the owner."""
        edited = issue(4, editedAt="2030-01-01T00:00:00Z")
        self.assertEqual(self.needs(snapshot(edited), claims=[claim(4)]),
                         {"approve": {4: "The text changed after the approval. Approve it again"}})
        verifying = issue(4, editedAt="2030-01-01T00:00:00Z", labels=["status:verifying"])
        self.assertEqual(list(self.needs(snapshot(verifying), claims=[claim(4)])), ["approve"])
        self.assertEqual(self.needs(snapshot(verifying)), {})
        outside = issue(4, editedAt="2030-01-01T00:00:00Z", labels=["status:in-progress"])
        self.assertEqual(self.needs(snapshot(outside)), {})

    def test_each_pull_request_from_a_claim_branch_belongs_to_the_claim(self):
        """One branch can have a pull request for each base. None of them is ready without the claim rules."""
        both = [pull(8, headBranch="work-4", baseBranch="release"), pull(9, headBranch="work-4")]
        for pulls in (both, both[::-1]):
            snap = snapshot(issue(4), pulls=pulls)
            self.assertEqual(self.needs(snap, claims=[claim(4)]), {})
            result = facts(snap, claims=[claim(4, state="in_review")], results={4: {"ready": True, "problems": []}})
            self.assertEqual(texts(result["needs"]["merge"]), {9: "All sim-factory checks passed"})
            self.assertEqual({p["link"].number: p["tone"] for p in card(result, 4)["pulls"]}, {8: "bad", 9: "good"})
            self.assertEqual(result["otherPulls"], [])

    def test_pull_request_of_a_claim_that_ended_is_not_ready(self):
        """`review` refuses this work, because its issue is closed or no worker holds it."""
        open_issue, closed = issue(4), issue(4, state="CLOSED", stateReason="NOT_PLANNED")
        for item, held, branch in ((closed, claim(4), "work-4"), (closed, claim(4, state="in_review"), "work-4"),
                                   (open_issue, claim(4, state="released"), "work-4"),
                                   (open_issue, claim(4), "sim-factory/issue-4-1"),  # The branch of an older claim.
                                   (open_issue, claim(4, previous={"branch": "old/issue-4-1"}), "old/issue-4-1")):
            for review in (None, "REVIEW_REQUIRED"):
                result = facts(snapshot(item, pulls=[pull(8, headBranch=branch, reviewDecision=review)]), claims=[held])
                self.assertEqual((result["needs"]["merge"], result["needs"]["gate"]), ([], []))
                self.assertIn("its claim on #4 ended", board.plain(result["otherPulls"][0]["text"]))
        self.assertIn("merge", self.needs(snapshot(closed, pulls=[pull(8, headBranch="work-4", crossRepo=True)]),
                                          claims=[claim(4)]))

    def test_pull_request_that_is_not_open_is_only_history(self):
        for state, chosen in (("CLOSED", 4), ("MERGED", None)):
            result = facts(snapshot(issue(4), pulls=[pull(8, state=state, closes=[4])]))
            self.assertEqual((result["needs"]["merge"], result["otherPulls"]), ([], []))
            self.assertEqual(result["next"] and result["next"]["link"].number, chosen)

    def test_merged_fork_with_the_branch_name_of_a_claim_does_not_end_the_claim(self):
        result = facts(snapshot(issue(4), issue(5, paths=["src/m4/"]), pulls=[
            pull(8, state="MERGED", closes=[4], headBranch="work-4", crossRepo=True)]), claims=[claim(4)])
        self.assertEqual((column(result, 4), result["next"]), ("progress", None))

    def test_gate_of_an_issue_without_a_status_is_not_a_request(self):
        snap = snapshot(issue(4, approved=False, labels=["requires:human"]))
        self.assertEqual((column(facts(snap), 4), self.needs(snap)), ("none", {}))

    def test_work_of_a_claim_is_ready_only_if_the_review_command_says_so(self):
        snap = snapshot(issue(4), pulls=[pull(8, headBranch="work-4")])
        held = claim(4, state="in_review")
        self.assertEqual(self.needs(snap, claims=[claim(4)]), {})
        self.assertEqual(self.needs(snap, claims=[held]), {})
        ready = {4: {"ready": True, "problems": []}}
        self.assertEqual(self.needs(snap, claims=[held], results=ready), {"merge": {8: "All sim-factory checks passed"}})
        self.assertEqual(self.needs(snap, claims=[claim(4)], results=ready), {})


class NextTests(unittest.TestCase):
    def test_next_issue_is_the_answer_of_select_and_each_other_issue_has_a_reason(self):
        result = facts(snapshot(
            issue(1), issue(2), issue(3, depends=[1]), issue(4, labels=["requires:gpu"]),
            issue(5, approved=False, labels=["status:proposed"]), issue(6, approved=False, labels=["status:blocked"]),
            issue(7, paths=["src/m8/a.ts"]), issue(8), issue(9, approved=False, labels=["status:in-progress"]),
            issue(10, assignees=["ada"])), claims=[claim(8)])
        self.assertEqual(result["next"]["link"].number, 1)
        self.assertEqual(texts(result["waiting"]), {
            2: "after #1", 3: "waits for #1", 4: "needs a worker with gpu", 5: "needs approval",
            6: "label status:blocked", 7: "paths overlap with #8", 10: "assigned to ada"})

    def test_issue_with_an_open_pull_request_is_never_next(self):
        """The queue and the open pull requests are two reads, so only one of them can know the pull request."""
        result = facts(snapshot(issue(4), issue(5), pulls=[pull(8, closes=[4])]))
        self.assertEqual((column(result, 4), result["next"]["link"].number), ("progress", 5))
        for base in ("main", "example/other:main"):
            earlier = issue(4, pullRequests=[{"number": 8, "state": "CLOSED", "base": base}])
            result = facts(snapshot(earlier, issue(5), pulls=[pull(8, closes=[4])]))
            self.assertEqual(result["next"]["link"].number, 5, "the pull request was opened again")

    def test_capability_is_an_option(self):
        snap = snapshot(issue(4, labels=["requires:gpu"]))
        self.assertIsNone(facts(snap)["next"])
        self.assertEqual(facts(snap, capabilities=["gpu"])["next"]["link"].number, 4)

    def test_pause_and_unreadable_claims_give_no_next_issue(self):
        paused = facts(snapshot(issue(4)), paused=True)
        self.assertIsNone(paused["next"])
        self.assertIn("paused", " ".join(board.plain(n) for n in paused["notices"]))
        broken = facts(snapshot(issue(4)), unreadable="the record is damaged")
        self.assertIsNone(broken["next"])
        self.assertIn("the record is damaged", board.plain(broken["notices"][0]))


class ProblemTests(unittest.TestCase):
    def test_expired_claim_failed_checks_and_open_threads_are_problems(self):
        result = facts(snapshot(issue(4), issue(5), pulls=[
            pull(8, checks="FAILURE", unresolvedThreads=2), pull(9), pull(10, isDraft=True, mergeable="CONFLICTING")]),
            claims=[claim(4, expires=later(hours=-3)), claim(5)])
        self.assertEqual(texts(result["problems"]), {
            4: "the claim of worker-a ended 3 h ago", 8: "checks failed; 2 open review threads", 10: "merge conflict"})

    def test_problems_of_a_claim_come_from_its_review_and_appear_one_time(self):
        snap = snapshot(issue(4), pulls=[pull(8, headBranch="work-4", checks="FAILURE")])
        results = {4: {"ready": False, "problems": ["main changed after the checks", "the checks on GitHub are FAILURE"]}}
        result = facts(snap, claims=[claim(4, state="in_review")], results=results)
        self.assertEqual(texts(result["problems"]),
                         {8: "main changed after the checks; the checks on GitHub are FAILURE"})

    def test_card_of_submitted_work_with_a_problem_says_not_ready(self):
        """GitHub can show no fault while the receipt is stale."""
        snap = snapshot(issue(4), pulls=[pull(8, headBranch="work-4")])
        result = facts(snap, claims=[claim(4, state="in_review")],
                       results={4: {"ready": False, "problems": ["main changed after the checks"]}})
        found = card(result, 4)["pulls"][0]
        self.assertEqual((board.plain(found["text"]), found["tone"]), ("not ready", "bad"))

    def test_claim_without_an_approval_is_a_problem(self):
        result = facts(snapshot(issue(4, approved=False)), claims=[claim(4)])
        self.assertEqual(texts(result["problems"]), {4: "worker-a holds it, but its approval is absent"})

    def test_open_threads_are_a_problem_when_not_all_threads_were_read(self):
        result = facts(snapshot(pulls=[pull(8, unresolvedThreads=None, knownThreads=100)]))
        self.assertEqual(texts(result["problems"]), {8: "at least 100 open review threads"})
        self.assertEqual(result["needs"]["merge"], [])
        resolved = facts(snapshot(pulls=[pull(8, unresolvedThreads=0, knownThreads=1)]))
        self.assertEqual((resolved["problems"], len(resolved["needs"]["merge"])), ([], 1))

    def test_many_problems_of_one_item_are_shortened(self):
        found = {4: {"ready": False, "problems": [f"check {n} {'x' * 150}" for n in range(500)]}}
        result = facts(snapshot(issue(4)), claims=[claim(4)], results=found)
        self.assertTrue(texts(result["problems"])[4].endswith("; 495 more"))
        self.assertLess(len(page.render_markdown(result)), 5_000)

    def test_state_of_a_pull_request_has_no_repeated_word(self):
        for change, text in (({"isDraft": True, "mergeState": "DRAFT"}, "draft"),
                             ({"mergeable": "CONFLICTING", "mergeState": "DIRTY"}, "merge conflict"),
                             ({"isDraft": True, "mergeState": "BLOCKED"}, "draft")):
            result = facts(snapshot(pulls=[pull(8, **change)]))
            self.assertEqual(board.plain(result["otherPulls"][0]["text"]), text)

    def test_finished_claim_is_not_a_problem(self):
        done = issue(4, state="CLOSED")
        self.assertEqual(facts(snapshot(done), claims=[claim(4, expires=later(hours=-9))])["problems"], [])

    def test_incomplete_read_is_a_notice(self):
        self.assertIn("completely", board.plain(facts(snapshot(issue(4), complete=False))["notices"][0]))


class MilestoneTests(unittest.TestCase):
    def test_open_milestones_are_first_by_date_and_then_by_number(self):
        rows = [{"number": n, "title": f"M{n}", "state": state, "open": opened, "closed": closed, "dueOn": due}
                for n, state, opened, closed, due in (
                    (1, "CLOSED", 0, 20, None), (2, "OPEN", 6, 0, None), (3, "OPEN", 1, 2, "2030-02-01T00:00:00Z"),
                    (4, "OPEN", 0, 0, "2029-12-01T00:00:00Z"))]
        result = facts(snapshot(milestones=rows))["milestones"]
        self.assertEqual([(m["link"].number, m["percent"], m["late"]) for m in result],
                         [(4, 0, True), (3, 67, False), (2, 0, False), (1, 100, False)])

    def test_closed_milestone_with_open_issues_is_not_complete(self):
        rows = [{"number": n, "title": "M", "state": "CLOSED", "open": n, "closed": 1, "dueOn": None} for n in (0, 3)]
        result = facts(snapshot(milestones=rows))
        for text in (page.render_html(result).casefold(), page.render_markdown(result).casefold()):
            self.assertIn("closed with open issues", text)
            self.assertEqual(text.count("[complete]") + text.count("complete: 1"), 1)

    def test_progress_is_100_only_if_all_issues_are_closed(self):
        rows = [{"number": 1, "title": "M", "state": "OPEN", "open": 1, "closed": 999, "dueOn": None}]
        self.assertEqual(facts(snapshot(milestones=rows))["milestones"][0]["percent"], 99)


class UnconnectedTests(unittest.TestCase):
    def test_board_without_a_config_shows_labels_and_says_what_is_absent(self):
        result = facts(snapshot(
            issue(1, approved=False, labels=["status:proposed"]), issue(2, labels=["status:approved"]),
            issue(3, approved=False, labels=["status:in-progress"]), pulls=[pull(8)]), connected=False)
        self.assertEqual([column(result, n) for n in (1, 2, 3)], ["proposed", "approved", "progress"])
        self.assertEqual({k: sorted(texts(v)) for k, v in result["needs"].items()},
                         {"merge": [8], "gate": [], "approve": [1]})
        self.assertIsNone(result["next"])
        self.assertIn("not connected", board.plain(result["notices"][0]))
        self.assertEqual(texts(result["waiting"])[2], "no approver is configured")


class Inspector(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags, self.targets, self.words = [], [], []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.targets += [v for k, v in attrs if k in ("href", "src", "srcset", "action", "data", "poster")]
        self.bad = [k for k, _ in attrs if k.startswith("on")] + getattr(self, "bad", [])

    def handle_data(self, data):
        self.words.append(data)


HOSTILE = ("</title><script>alert(1)</script><img src=https://evil.example/x onerror=alert(1)> @team #1 "
           "[x](https://evil.example) ![y](https://evil.example/y) `a` <!-- \u202eabc\u200b\x1b[31m\ud800 \n# Head | x")


class PageTests(unittest.TestCase):
    def setUp(self):
        label = "requires:<b>gpu</b>"
        rows = [{"number": 1, "title": HOSTILE, "state": "OPEN", "open": 1, "closed": 1, "dueOn": None}]
        self.hostile = facts(
            snapshot(issue(1, title=HOSTILE), issue(2, title=HOSTILE, approved=False, labels=["status:proposed", label]),
                     issue(3, title=HOSTILE, assignees=["<i>a</i>"], body="```sim-factory\npaths: <u>\n```"),
                     issue(4, title=HOSTILE, labels=[label]), issue(5, approved=False, labels=["tracking-only"]),
                     pulls=[pull(8, title=HOSTILE), pull(9, title=HOSTILE, checks="FAILURE"),
                            pull(10, title=HOSTILE, isDraft=True)], milestones=rows),
            claims=[claim(4, owner="<script>x</script>", expires=later(hours=-1))])

    def test_html_escapes_all_repository_text_and_loads_nothing(self):
        text = page.render_html(self.hostile)
        found = Inspector(text)
        self.assertFalse({"script", "img", "iframe", "link", "object", "i", "u", "form", "base"} & set(found.tags))
        self.assertEqual(found.bad, [])
        self.assertIn("&lt;b&gt;gpu", text)
        allowed = "https://github.example.com/example/service"
        self.assertEqual([t for t in found.targets if not t.startswith(("#", allowed))], [])
        self.assertIn("default-src 'none'", text)
        self.assertNotRegex(text, r"@import|url\(")
        self.assertIn("<script>alert(1)</script>", "".join(found.words))
        text.encode("utf-8")

    def test_invisible_and_direction_characters_are_removed_in_both_formats(self):
        for text in (page.render_html(self.hostile), page.render_markdown(self.hostile)):
            self.assertNotRegex(text, "[\u202e\u200b\x1b\ud800]")

    def test_markdown_repository_text_is_only_in_code(self):
        """Code does not mention people, load images or make links."""
        text = page.render_markdown(self.hostile)
        rest = re.sub(r"`[^`\n]*`", "", text)
        self.assertEqual(text.count("`") % 2, 0)
        for value in ("evil", "@", "<", "alert", "Head"):
            self.assertNotIn(value, rest.replace("<!-- sim-factory board -->", ""), value)
        links = re.findall(r"\]\(([^)]*)\)", rest)
        self.assertTrue(links)
        self.assertTrue(all(t.startswith("https://github.example.com/example/service/") for t in links), links)

    def test_both_formats_have_the_same_items_and_the_time_of_the_data(self):
        html, markdown = page.render_html(self.hostile), page.render_markdown(self.hostile)
        for text in (html, markdown):
            found = set(re.findall(r"example/service/(issues|pull|milestone)/(\d+)", text))
            self.assertEqual(found, {("issues", str(n)) for n in range(1, 6)} | {("pull", "8"), ("pull", "9"),
                                                                                  ("pull", "10"), ("milestone", "1")})
            self.assertIn("2030-01-01 12:00 UTC", text)
            self.assertLess(text.index("Needs you"), text.index("Milestones"))

    def test_markdown_leaves_out_empty_columns(self):
        text = page.render_markdown(facts(snapshot(issue(1))))
        self.assertIn("**Approved** (1)", text)
        self.assertNotIn("(0)", text)

    def test_next_issue_is_visible_at_the_top(self):
        result = facts(snapshot(issue(1, title="First"), issue(2, approved=False, labels=["status:proposed"])))
        html, markdown = page.render_html(result), page.render_markdown(result)
        self.assertIn("First", html[:html.index('id="you"')])
        self.assertIn("First", markdown[:markdown.index("## Needs you")])

    def test_page_has_a_light_and_a_dark_theme(self):
        self.assertIn("prefers-color-scheme: dark", page.render_html(facts(snapshot())))

    def test_empty_repository_is_a_valid_page(self):
        for text in (page.render_html(facts(snapshot())), page.render_markdown(facts(snapshot()))):
            self.assertIn("Nothing waits for you", text)

    def test_markdown_fits_in_an_issue_for_any_repository(self):
        labels = [f"requires:{'x' * 38}{n:02}" for n in range(60)]
        big = [issue(n, title="t" * 200, approved=False, labels=["status:proposed", *labels],
                     depends=range(1, 60)) for n in range(1, 60)]
        pulls = [pull(n, title="p" * 200, closes=[1], checks="FAILURE", baseBranch="b" * 200) for n in range(100, 200)]
        text = page.render_markdown(facts(snapshot(*big, pulls=pulls)))
        self.assertLess(len(text), 65_000)
        self.assertIn("## Problems", text)
        self.assertIn("more", text)

    def test_long_lists_say_how_many_items_are_hidden(self):
        many = facts(snapshot(*[issue(n, approved=False, labels=["status:proposed"]) for n in range(1, 400)]))
        markdown = page.render_markdown(many)
        self.assertLess(len(markdown), 65_000, "GitHub does not accept a longer issue")
        self.assertIn("more", markdown)
        self.assertIn("299 more", page.render_html(many))

    def test_long_lines_say_how_many_items_are_hidden(self):
        html = page.render_html(facts(snapshot(
            *[issue(n, labels=["tracking-only"]) for n in range(1, 104)], pulls=[pull(n) for n in range(200, 305)])))
        self.assertRegex(html, r"Other open pull requests:.*; 5 more</p>")
        self.assertRegex(html, r"Tracking only:.*; 3 more</p>")


class ReaderTests(unittest.TestCase):
    def reader(self, *milestones, pulls=(), **options):
        fake = FakeGh([raw_issue()], **options)
        fake.milestones, fake.pulls = list(milestones), list(pulls)
        return github.GitHub(queue.check_config(CONFIG), fake), fake

    def raw_pull(self, number=8, **changes):
        value = {"number": number, "title": "T", "state": "OPEN", "isDraft": False, "author": None, "body": "",
                 "headRefOid": "a" * 40, "headRefName": "x", "isCrossRepository": False, "baseRefName": "main",
                 "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": None,
                 "statusCheckRollup": {"state": "SUCCESS"},
                 "reviewThreads": nodes({"isResolved": False}), "latestOpinionatedReviews": nodes(),
                 "closingIssuesReferences": nodes({"number": 4, "repository": {"nameWithOwner": "Example/Service"}},
                                                  {"number": 5, "repository": {"nameWithOwner": "other/repo"}})}
        return {**value, **changes}

    def test_open_pull_requests_have_the_facts_that_the_board_needs(self):
        opinion = {"state": "CHANGES_REQUESTED"}
        reader, _ = self.reader(pulls=[self.raw_pull(), self.raw_pull(9, statusCheckRollup=None,
                                                                      latestOpinionatedReviews=nodes(opinion)),
                                       self.raw_pull(10, latestOpinionatedReviews=nodes(more=True),
                                                     reviewThreads=nodes(more=True))])
        found = reader.read_open_pulls()
        self.assertEqual([(p["mergeState"], p["knownThreads"]) for p in found], [("CLEAN", 1), ("CLEAN", 1), ("CLEAN", 0)])
        self.assertEqual([(p["closes"], p["unresolvedThreads"], p["changesRequested"], p["checks"]) for p in found],
                         [([4], 1, False, "SUCCESS"), ([4], 1, True, None), ([4], None, None, "SUCCESS")])

    def test_conflict_state_that_github_did_not_calculate_is_read_again_one_time(self):
        reader, fake = self.reader(pulls=[self.raw_pull(mergeable="UNKNOWN")])
        waits = []
        self.assertEqual(reader.read_open_pulls(wait=waits.append)[0]["mergeable"], "UNKNOWN")
        self.assertEqual((len(waits), len(fake.calls)), (1, 2))

    def test_second_read_of_one_pull_request_has_the_same_facts_as_the_list(self):
        """The board replaces the facts of the list with the newer facts."""
        raw = self.raw_pull(mergeStateStatus="BLOCKED", reviews=nodes())
        reader, fake = self.reader(pulls=[raw])
        fake.pull = raw
        listed, single = reader.read_open_pulls()[0], reader.read_pull(8)
        self.assertEqual(single["mergeState"], "BLOCKED")
        self.assertEqual({k: v for k, v in single.items() if k != "reviews"},
                         {k: v for k, v in listed.items() if k in single})
        self.assertIn("mergeStateStatus", github.PULL_QUERY)

    def test_milestones_have_issue_counts(self):
        reader, _ = self.reader({"number": 2, "title": "M", "state": "OPEN", "dueOn": None,
                                 "open": {"totalCount": 3}, "closed": {"totalCount": 1}})
        self.assertEqual(reader.read_milestones(), [
            {"number": 2, "title": "M", "state": "OPEN", "dueOn": None, "open": 3, "closed": 1}])


class CommandTests(ClaimFixture):
    def run_board(self, *args, fake=None, url="https://github.example.com/example/service.git", repo=None):
        self.git(self.one, "remote", "set-url", "origin", url)
        fake = fake or FakeGh([raw_issue(4)])
        real, output, errors = github.GitHub, io.StringIO(), io.StringIO()
        with mock.patch.object(github, "GitHub", lambda config: real(config, fake)), \
                mock.patch.object(github, "read_login", lambda host: "factory-bot"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = sim_factory.main(["--repo-dir", str(self.one), "board", *map(str, args)], clock=lambda: NOW)
        return code, json.loads(output.getvalue() or "{}"), errors.getvalue()

    def test_repository_without_a_config_gives_a_board_and_changes_nothing(self):
        before = self.git(self.one, "for-each-ref"), self.git(self.one, "status", "--porcelain")
        out = self.root / "out" / "board.html"
        code, result, errors = self.run_board("--output", out)
        self.assertEqual((code, result["connected"], result["board"]), (0, False, str(out)), errors)
        self.assertIn("not connected", out.read_text())
        self.assertEqual((self.git(self.one, "for-each-ref"), self.git(self.one, "status", "--porcelain")), before)

    def test_default_output_is_not_in_the_working_tree(self):
        """The page can contain private titles, so a commit of all files must not include it."""
        _, result, _ = self.run_board()
        self.assertTrue(result["board"].startswith(str(self.one / ".git")))
        self.assertEqual(self.git(self.one, "status", "--porcelain"), "")

    def test_file_that_is_not_a_board_is_not_replaced(self):
        for option, text in (("--output", "<p>mine</p>"), ("--markdown", "# Mine\n"),
                             ("--output", f"# {page.HTML_START}\n"), ("--markdown", f"Mine\n{page.MARKDOWN_START}\n")):
            path = self.root / "mine.txt"
            path.write_text(text)
            code, _, errors = self.run_board(option, path)
            self.assertEqual((code, path.read_text()), (1, text))
            self.assertIn("not a board", errors)
            path.unlink()
            self.assertEqual([self.run_board(option, path)[0] for _ in range(2)], [0, 0])

    def test_link_is_not_followed(self):
        target, link = self.root / "target.html", self.root / "link.html"
        self.run_board("--output", target)
        before = target.read_text()
        link.symlink_to(target)
        code, _, errors = self.run_board("--output", link)
        self.assertEqual((code, target.read_text()), (1, before), errors)

    def test_each_valid_branch_name_can_be_the_default_branch(self):
        fake = FakeGh([raw_issue(4)])
        fake.branch = "release/1.0+hotfix"
        code, _, errors = self.run_board(fake=fake)
        self.assertEqual(code, 0, errors)
        fake.branch = None  # An empty repository has no branch.
        self.assertEqual(self.run_board(fake=fake)[0], 0)

    def test_config_on_the_default_branch_is_used_when_the_clone_has_no_copy(self):
        text = json.dumps({**CONFIG, "account": "other-bot", "labels": {"inProgress": "doing"}})
        fake = FakeGh([raw_issue(4, labels=nodes({"name": "doing"}))], config=text)
        with mock.patch.object(sim_factory.Context, "use_base_config", return_value=""), \
                mock.patch.object(sim_factory.claims.ClaimStore, "read",
                                  return_value=sim_factory.claims.Ledger(None, {"claims": {}})):
            code, result, errors = self.run_board("--output", self.root / "b.html", fake=fake)
        self.assertEqual((code, result["connected"], result["counts"]["progress"]), (0, True, 1), errors)

    def test_remote_name_in_the_config_of_another_worker_is_not_used(self):
        fake = FakeGh([raw_issue(4)], config=json.dumps({**CONFIG, "remote": "upstream"}))
        with mock.patch.object(sim_factory.Context, "use_base_config", return_value=""), \
                mock.patch.object(sim_factory.claims.ClaimStore, "read",
                                  return_value=sim_factory.claims.Ledger(None, {"claims": {}})):
            code, result, errors = self.run_board(fake=fake)
        self.assertEqual((code, result.get("connected")), (0, True), errors)

    def test_board_sends_only_read_requests(self):
        fake = FakeGh([raw_issue(4)])
        self.run_board(fake=fake)
        for args, data in fake.calls:
            if "graphql" in args:
                self.assertRegex(json.loads(data)["query"], r"^\s*query\b")
            else:
                self.assertEqual(args[args.index("--method") + 1], "GET")

    def test_queue_file_without_a_necessary_fact_is_a_clear_error(self):
        config = self.write_json("config.json", CONFIG)
        for name in ("headBranch", "crossRepo", "closes", "checks"):
            value = pull(8)
            del value[name]
            path = self.write_json("queue.json", snapshot(issue(4), pulls=[value]))
            self.assertIn(f"#8 has no {name}", self.cli("--config", config, "board", "--queue", path, code=1))
        closed = {**pull(8, state="CLOSED"), "checks": None}
        del closed["checks"], closed["mergeable"]
        path = self.write_json("queue.json", snapshot(issue(4), pulls=[closed]))
        self.cli("--config", config, "board", "--queue", path)

    def test_local_remote_without_a_config_is_a_clear_error(self):
        code, _, errors = self.run_board(url=str(self.remote))
        self.assertEqual(code, 1)
        self.assertIn("init", errors)


class ClaimedWorkTests(ReviewFixture):
    """Real claims, receipts and reviews from a local Git server."""

    def board(self, *pulls, now=NOW):
        value = {**self.snap, "pulls": [{"title": "T", "mergeState": "CLEAN", "changesRequested": False, "reviewDecision": None, **p}
                                        for p in pulls]}
        return board.collect(self.store(), self.config, value, now=now, read_pull=None)

    def test_ready_work_waits_for_the_owner_and_a_moved_base_makes_it_a_problem(self):
        held, good = self.ready()
        result = self.board(good)
        self.assertEqual(texts(result["needs"]["merge"]), {good["number"]: "All sim-factory checks passed"})
        self.move_base({"docs.md": "new\n"})
        result = self.board(good)
        self.assertEqual(result["needs"]["merge"], [])
        self.assertIn("main changed after the checks", texts(result["problems"])[good["number"]])

    def test_change_on_github_during_the_board_makes_the_work_not_ready(self):
        held, good = self.ready()
        listed = {**self.snap, "pulls": [pull(good["number"], headBranch=held["branch"], headCommit=held["head"])]}
        for change in ({"checks": "FAILURE"}, {"unresolvedThreads": 1}, {}):
            reads = iter([good, {**good, **change}])
            result = board.collect(self.store(), self.config, listed, now=NOW, read_queue=lambda: self.snap,
                                   read_pull=lambda number: next(reads))
            self.assertEqual(len(result["needs"]["merge"]), 0 if change else 1, change)
        blocked = {**good, "mergeState": "BLOCKED"}
        result = board.collect(self.store(), self.config, listed, now=NOW, read_queue=lambda: self.snap,
                               read_pull=lambda number: blocked)
        self.assertEqual(result["needs"]["merge"], [])
        edited = {**self.snap, "issues": [{**i, "labels": [*i["labels"], "status:blocked"]} for i in self.snap["issues"]]}
        result = board.collect(self.store(), self.config, listed, now=NOW, read_queue=lambda: edited,
                               read_pull=lambda number: good)
        self.assertEqual(result["needs"]["merge"], [])

    def test_failed_receipt_of_active_work_is_a_problem_and_absent_receipt_is_not(self):
        self.work(5, repo=self.two, owner="worker-b")
        held = self.work(4, {"src/m4/a.ts": "1\n", "fail-build": ""})
        self.receipt(held)
        self.assertEqual(texts(self.board()["problems"]), {
            4: "build had exit code 7; files outside the declared paths: fail-build"})

    def test_submitted_work_without_a_pull_request_is_a_problem(self):
        held = self.work()
        self.release(held, "review")
        self.assertIn("no open pull request", texts(self.board()["problems"])[4])

    def test_submitted_work_is_reviewed_on_its_pull_request_to_the_base(self):
        held, good = self.ready()
        other = pull(good["number"] + 1, headBranch=held["branch"], headCommit=held["head"], baseBranch="release")
        result = self.board(other, good)
        self.assertEqual(texts(result["needs"]["merge"]), {good["number"]: "All sim-factory checks passed"})
        result = self.board({**other, "baseBranch": "main", "state": "CLOSED"}, good)
        self.assertEqual(texts(result["needs"]["merge"]), {good["number"]: "All sim-factory checks passed"})

    def test_problems_stay_with_the_pull_request_that_was_reviewed(self):
        """The base of a pull request can change between the list and the review."""
        held, good = self.ready()
        other = pull(good["number"] - 1, headBranch=held["branch"], headCommit=held["head"], baseBranch="staging")
        listed = {**self.snap, "pulls": [other, pull(good["number"], headBranch=held["branch"])]}
        moved = {**good, "baseBranch": "release", "checks": "FAILURE"}
        result = board.collect(self.store(), self.config, listed, now=NOW, read_queue=lambda: self.snap,
                               read_pull=lambda number: moved)
        self.assertEqual(list(texts(result["problems"])), [good["number"]])
        with mock.patch.object(board.reviews, "review", side_effect=queue.FactoryError("no answer")):
            result = board.collect(self.store(), self.config, listed, now=NOW, read_queue=lambda: self.snap,
                                   read_pull=lambda number: {**moved, "checks": "SUCCESS"})
        self.assertEqual(texts(result["problems"]), {good["number"]: "it could not be checked: no answer"})

    def test_file_without_the_reviews_does_not_stop_the_board(self):
        held, good = self.ready()
        del good["reviews"]
        self.assertIn("has no reviews", texts(self.board(good)["problems"])[good["number"]])

    def test_damaged_claim_record_does_not_hide_the_rest(self):
        self.work()
        self.write_record(4, {"issue": 4})
        result = self.board()
        self.assertIn("is damaged", board.plain(result["notices"][0]))
        self.assertIsNone(result["next"])
        self.assertTrue(result["columns"][1]["cards"])


if __name__ == "__main__":
    unittest.main()
