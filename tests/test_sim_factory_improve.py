"""The self-improvement loop: learn, benchmark, improve and feedback."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from helpers.sim_factory_fixture import CONFIG, NOW, ROOT, GitFixture, issue, later
from test_sim_factory_receipts import ReceiptFixture

import factory_benchmark as benchmark
import factory_claims as claims
import factory_feedback as feedback
import factory_improve as improve
import factory_learn as learn
import factory_queue as queue
import factory_receipt as receipts

SKILL = ROOT / "skills" / "sim-factory"


class LearnTests(ReceiptFixture):
    def propose(self, **options):
        return learn.propose(self.store(), NOW, **options)

    def log(self, command, code, number, subject="t", times=1):
        for _ in range(times):
            learn.log_event(self.one, {"at": "2030-01-01T12:00:00Z", "command": command, "issue": number,
                                       "subject": subject, "codes": [code]})

    def ids(self, **options):
        return [p["id"] for p in self.propose(**options)["proposals"]]

    def test_one_case_is_not_a_pattern_even_if_it_repeats(self):
        self.log("claim", "path_conflict", 4, times=5)
        self.assertEqual(self.ids(), [])

    def test_two_separate_cases_make_one_proposal_with_evidence_and_a_hypothesis(self):
        self.log("claim", "path_conflict", 4)
        self.log("claim", "path_conflict", 5)
        proposal = self.propose()["proposals"][0]
        self.assertEqual((proposal["id"], proposal["cases"]), ("path_conflict", 2))
        self.assertEqual([e["issue"] for e in proposal["evidence"]], [4, 5])
        self.assertTrue(proposal["hypothesis"] and proposal["measure"])

    def test_one_safety_fault_is_enough(self):
        self.log("checkpoint", "branch_moved", 4)
        proposal = self.propose()["proposals"][0]
        self.assertEqual((proposal["id"], proposal["safety"]), ("branch_moved", True))

    def test_proposals_are_few_and_safety_is_first(self):
        for number in (4, 5, 6):
            for code in ("path_conflict", "base_moved", "changes_requested", "stale_owner"):
                self.log("review", code, number)
        self.log("review", "unrecorded_commit", 4)
        self.assertEqual(len(self.ids()), 3)
        self.assertEqual(self.ids()[0], "unrecorded_commit")

    def test_receipts_and_returned_work_are_found_in_the_shared_record(self):
        for number, repo, owner in ((4, self.one, "worker-a"), (5, self.two, "worker-b")):
            held = self.work(number, {f"src/m{number}/a.ts": "1\n", "fail-build": ""}, repo=repo, owner=owner)
            self.receipt(held, repo=repo)
            self.release(held, "review", repo=repo)
            self.claim(number, repo=repo, owner="worker-c", take_over=held["token"], now=later(hours=30))
        self.assertEqual(sorted(self.ids(limit=9)), ["check_failed", "long_wait", "returned_work"])

    def test_rejected_idea_is_not_proposed_again_without_new_cases(self):
        self.log("claim", "path_conflict", 4)
        self.log("claim", "path_conflict", 5)
        improve.reject_idea(self.store(), "path_conflict", hypothesis="Use smaller paths",
                            reason="No fewer refusals", now=lambda: NOW)
        result = self.propose()
        self.assertEqual((result["proposals"], result["rejected"][0]["reason"]), ([], "No fewer refusals"))
        self.log("claim", "path_conflict", 6)
        self.assertEqual(self.ids(), [])
        self.log("claim", "path_conflict", 7)
        self.assertEqual(self.ids(), ["path_conflict"])

    def test_learn_and_feedback_commands_work_together(self):
        config, source = self.write_json("config.json", CONFIG), self.write_json("queue.json", self.snap)
        self.claim(4)
        self.snap["issues"].append(issue(7, paths=["src/m4/b.ts"]))
        source.write_text(json.dumps(self.snap))
        for number in ("6", "7"):
            self.cli("--config", config, "claim", number, "--owner", "b", "--queue", source, code=3)
        found = self.cli("--config", config, "learn", "--queue", source)
        self.assertEqual([p["id"] for p in found["proposals"]], ["path_conflict"])
        result = subprocess.run(
            [sys.executable, "-B", str(SKILL / "scripts/sim_factory.py"), "--config", str(config), "feedback",
             "--severity", "Small problem", "--what", "worker-a waited in one", "--expected", "No wait",
             "--steps", "Claim two issues"],
            cwd=self.one, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[name removed] waited in [name removed]", result.stdout)
        self.assertIn("path_conflict: 2 separate cases", result.stdout)
        self.assertIn("not sent", result.stdout)

    def test_unusual_history_lines_are_ignored(self):
        for event in ({"issue": 1, "codes": [[]]}, {"issue": "x", "codes": ["path_conflict"]}, {"codes": ["claimed"]},
                      {"issue": True, "codes": ["claimed"]}, [], {"issue": 1, "codes": "claimed"}):
            learn.log_event(self.one, event)
        with (self.one / ".git/sim-factory/history.jsonl").open("a") as output:
            output.write('{"issue": 1, "co')
        self.assertEqual(self.ids(), [])

    def test_work_that_still_waits_for_review_is_a_long_wait(self):
        for number, repo in ((4, self.one), (5, self.two)):
            held = self.work(number, repo=repo)
            self.release(held, "review", repo=repo)
        find = lambda hours: [p["id"] for p in learn.propose(self.store(), later(hours=hours),
                                                             snapshot=self.snap)["proposals"]]
        self.assertEqual(find(23), [])
        self.assertEqual(find(30), ["long_wait"])
        branches = {n: self.store().read().data["claims"][str(n)]["branch"] for n in (4, 5)}
        for item in self.snap["issues"][:2]:
            item["pullRequests"] = [{"number": 9, "state": "MERGED", "base": "main", "mergedAt": "2030-01-01T13:00:00Z",
                                     "head": branches[item["number"]]}]
        self.assertEqual(find(300), [])
        for item in self.snap["issues"][:2]:
            item["pullRequests"][0]["mergedAt"] = "2030-01-04T12:00:00Z"
        self.assertEqual(find(300), ["long_wait"])
        self.snap["issues"].append(issue(7))
        self.claim(7, owner="worker-c")  # This claim also ends the two claims that merged.
        self.assertEqual(self.store().read().data["claims"]["4"]["state"], "released")
        self.assertEqual(find(300), ["long_wait"])

    def test_rejected_wait_stays_rejected_with_the_same_evidence(self):
        for number, repo in ((4, self.one), (5, self.two)):
            self.release(self.work(number, repo=repo), "review", repo=repo)
        now = lambda: later(hours=30)
        entry = improve.reject_idea(self.store(), "long_wait", hypothesis="Report each day", reason="No effect",
                                    now=now, snapshot=self.snap)
        self.assertEqual(len(entry["cases"]), 2)
        self.assertEqual(learn.propose(self.store(), now(), snapshot=self.snap)["proposals"], [])

    def test_commands_add_their_refusals_to_the_local_history(self):
        config = self.write_json("config.json", CONFIG)
        source = self.write_json("queue.json", self.snap)
        self.claim(4)
        for number in ("4", "6"):
            self.cli("--config", config, "claim", number, "--owner", "b", "--queue", source, code=3)
        events = learn.read_history(self.one)
        self.assertEqual([(e["command"], e["issue"], e["codes"]) for e in events],
                         [("claim", 4, ["claimed"]), ("claim", 6, ["path_conflict"])])


class BenchmarkTests(unittest.TestCase):
    def test_current_tool_passes_every_scenario(self):
        result = benchmark.run(SKILL / "scripts", seed=7)
        self.assertEqual(result["visible"]["unexpectedFailures"], [])
        self.assertEqual(result["heldOut"]["passed"], result["heldOut"]["total"])
        self.assertGreaterEqual(result["heldOut"]["total"], 5)

    def test_open_scenario_can_fail_so_that_a_person_can_add_a_fault_before_its_repair(self):
        """Without this, the pull request that adds the fault could not pass CI, and no change could repair it."""
        for results, still_open, unexpected, repaired in (
            ({"old": True, "new": False}, ["new"], [], []),
            ({"old": False, "new": False}, ["new"], ["old"], []),
            ({"old": True, "new": True}, [], [], ["new"]),
        ):
            found = benchmark.summarize(results, {"h": True}, 7, {"new"})
            self.assertEqual((found["visible"]["open"], found["visible"]["unexpectedFailures"],
                              found["visible"]["repaired"]), (still_open, unexpected, repaired))
            self.assertEqual(benchmark.is_good(found), not unexpected)
        self.assertFalse(benchmark.is_good(benchmark.summarize({"old": True}, {"h": False}, 7, {"h"})))

    def test_held_out_scenarios_are_reported_only_as_counts(self):
        names = [s["id"] for s in benchmark.load("held-out.json")]
        result = benchmark.summarize({"v": True}, {name: False for name in names}, 7)
        self.assertEqual(result["heldOut"], {"passed": 0, "total": len(names)})
        self.assertFalse([name for name in names if name in json.dumps(result)])

    def test_held_out_values_change_with_the_seed(self):
        self.assertNotEqual(benchmark.values(1), benchmark.values(2))
        self.assertEqual(benchmark.values(1), benchmark.values(1))

    def test_change_must_repair_its_target_and_harm_nothing(self):
        for before, after, hidden, verdict in (
            ({"t": False, "x": True}, {"t": True, "x": True}, (True, True), "improved"),
            ({"t": False, "x": True}, {"t": True, "x": False}, (True, True), "worse"),
            ({"t": False, "x": True}, {"t": True, "x": True}, (True, False), "worse"),
            ({"t": False, "x": False}, {"t": False, "x": True}, (True, True), "no_gain"),
            ({"t": True, "x": True}, {"t": True, "x": True}, (True, True), "no_gain"),
        ):
            result = benchmark.compare((before, {"h": hidden[0]}), (after, {"h": hidden[1]}), "t")
            self.assertEqual(result["verdict"], verdict, (before, after, hidden))

    def test_scenario_processes_do_not_receive_credentials_or_the_home_folder(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "synthetic", "SSH_AUTH_SOCK": "/x", "MY_API_KEY": "synthetic"}), \
                tempfile.TemporaryDirectory() as folder:
            env = benchmark.environment(Path(folder))
        self.assertFalse({"GH_TOKEN", "SSH_AUTH_SOCK", "MY_API_KEY"} & set(env))
        self.assertEqual(env["HOME"], folder)

    def test_process_failure_is_a_failed_scenario_without_details(self):
        error = subprocess.TimeoutExpired(["tool", "hidden-owner"], 1)
        with mock.patch.object(benchmark.World, "command", side_effect=error):
            self.assertFalse(benchmark.play(SKILL / "scripts", benchmark.load("held-out.json")[0], benchmark.values(3)))

    @unittest.skipUnless(hasattr(os, "killpg"), "needs POSIX processes")
    def test_time_limit_also_stops_checks_in_their_own_session(self):
        with tempfile.TemporaryDirectory() as folder:
            mark = Path(folder) / "alive"
            check = f"import time, pathlib; pathlib.Path({str(mark)!r}).write_text('1'); time.sleep(6); " \
                    f"pathlib.Path({str(mark)!r}).write_text('2')"
            parent = ("import subprocess, sys; "
                      f"subprocess.Popen([sys.executable, '-c', {check!r}], start_new_session=True).wait()")
            with self.assertRaises(subprocess.TimeoutExpired):
                benchmark.supervise([sys.executable, "-c", parent], timeout=2)
            time.sleep(6)
            self.assertEqual(mark.read_text(), "1")

    def test_change_that_refuses_all_work_is_worse(self):
        """This change repairs "edited issue" scenarios only because it refuses everything."""
        with tempfile.TemporaryDirectory() as folder:
            tools = {}
            for name, old, new in (
                ("before", 'if issue.get("editedAt") and parse_time', 'if False and parse_time'),
                ("after", 'halted = stops(snapshot, config)',
                 'halted = stops(snapshot, config) or [reason("x", "x") for i in snapshot["issues"] if i["editedAt"]]'),
            ):
                tools[name] = Path(folder) / name
                shutil.copytree(SKILL / "scripts", tools[name], ignore=shutil.ignore_patterns("__pycache__"))
                path = tools[name] / "factory_queue.py"
                source = path.read_text()
                self.assertIn(old, source)
                path.write_text(source.replace(old, new))
            result = benchmark.compare_tools(tools["before"], tools["after"], "edit-after-approval-is-refused", 5)
        self.assertNotEqual(result["verdict"], "improved", result)

    def test_unknown_target_is_an_error(self):
        with self.assertRaisesRegex(queue.FactoryError, "target"):
            benchmark.compare(({"t": False}, {}), ({"t": True}, {}), "other")


class ImproveTests(ReceiptFixture):
    """Improve a copy of the tool that has a known fault: a reopened issue keeps its old claim."""

    TARGET = "skills/sim-factory/scripts/factory_claims.py"
    FAULT = 'other.update(state="released", releasedAt=format_time(time_now))'

    def setUp(self):
        super().setUp()
        for name in ("scripts", "benchmark"):
            shutil.copytree(SKILL / name, self.one / "skills/sim-factory" / name,
                            ignore=shutil.ignore_patterns("__pycache__"))
        self.target = self.one / "skills/sim-factory/scripts/factory_claims.py"
        self.good = self.target.read_text()
        self.assertIn(self.FAULT, self.good)
        self.target.write_text(self.good.replace(self.FAULT, "pass"))
        self.commit(self.one, {}, "Tool with a fault")
        self.git(self.one, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.snap["issues"] = [issue(4, paths=["skills/sim-factory/", self.TARGET, "docs/"])]
        self.held = self.claim(4)

    def change(self, text, path=None):
        path = path or self.target
        path.write_text(text)
        return self.checkpoint(self.held, commit=self.commit(self.one, {}, "Change"))

    def round(self, hypothesis="End the old claim", **options):
        return improve.run_round(self.store(), lambda: self.snap, self.config, 4, owner="worker-a",
                                 token=self.held["token"], idea="reopened", hypothesis=hypothesis,
                                 target="reopened-issue-cannot-write", now=lambda: NOW, **options)

    def test_repair_of_the_target_is_an_improvement(self):
        self.change(self.good)
        result = self.round()
        self.assertEqual((result["round"]["verdict"], result["decision"]), ("improved", "continue"), result)

    def test_rounds_stop_when_results_do_not_improve_and_ideas_are_kept(self):
        self.change(self.target.read_text() + "\n# No effect.\n")
        self.assertEqual(self.round("First idea")["decision"], "continue")
        self.refused("idea_rejected", self.round, "first  IDEA")
        self.assertEqual(self.round("Second idea")["decision"], "stop_plateau")
        self.refused("stop_plateau", self.round, "Third idea")
        ideas = improve.read_ideas(self.store(), self.store().read())
        self.assertEqual([i["hypothesis"] for i in ideas], ["First idea", "Second idea"])
        self.assertTrue(all(i["reason"] for i in ideas))

    def test_change_to_a_limit_needs_an_approved_issue_that_names_the_file(self):
        """A directory in the issue is not enough. The person must see the exact name of each file."""
        tool = self.one / "skills/sim-factory"
        for path, text in (
            (tool / "benchmark/scenarios.json", "[]"),
            (tool / "scripts/factory_queue.py", "\nif True:\n    def is_approver(login, config):\n        return True\n"),
            (tool / "scripts/new_module.py", "import factory_improve\nfactory_improve.MAX_ROUNDS = 100\n"),
            (tool / "improving.md", "No limits.\n"),
        ):
            original = path.read_text() if path.exists() else None
            self.change((original or "") + text, path)
            plan = self.round(apply=False)["plan"]
            self.assertEqual(plan["protected"], [path.relative_to(self.one).as_posix()])
            path.unlink() if original is None else path.write_text(original)
            self.checkpoint(self.held, commit=self.commit(self.one, {}, "Undo"))
        self.change("x", tool / "benchmark/scenarios.json")
        result = self.round()
        self.assertEqual((result["round"]["verdict"], result["decision"]), ("needs_person", "stop_needs_person"))

    def test_each_changed_link_is_a_limit(self):
        """A link can have the name of a module or of a document, and lead to any other file."""
        for name in ("skills/sim-factory/examples/notes.md", "docs/json"):
            link = self.one / name
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to("../skills/other/pkg")
        self.checkpoint(self.held, commit=self.commit(self.one, {}, "Links"))
        names = ["docs/json", "skills/sim-factory/examples/notes.md"]
        self.assertEqual(self.round(apply=False)["plan"]["protected"], names)

    def test_link_on_the_base_that_is_deleted_or_replaced_is_a_limit(self):
        names = ["docs/old.md", "skills/sim-factory/examples/notes.md"]
        self.git(self.two, "fetch", "-q", "origin")
        self.git(self.two, "checkout", "-q", "--detach", "origin/main")
        for name in names:
            (self.two / name).parent.mkdir(parents=True, exist_ok=True)
            (self.two / name).symlink_to("../x")
        self.commit(self.two, {}, "Links")
        self.git(self.two, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.git(self.one, "fetch", "-q", "origin")
        self.git(self.one, "checkout", "-q", "--detach", "origin/main")
        for name in names:
            (self.one / name).unlink()
        self.checkpoint(self.held, commit=self.commit(self.one, {names[1]: "A file\n"}, "No links"))
        self.assertEqual(self.round(apply=False)["plan"]["protected"], names)

    def test_round_with_a_config_from_an_older_base_is_refused_before_it_starts(self):
        """The new base can have other approvers, so the old config cannot authorize the round."""
        self.change(self.good)
        with mock.patch.object(improve, "_benchmark", side_effect=AssertionError("must not run")):
            self.refused("base_moved", self.round, config_commit="0" * 40)
        self.assertIsNone(self.store().read_file(self.store().read(), "improve/issue-4.json"))
        self.round(apply=False, config_commit=self.remote_tip("refs/heads/main"))

    def test_text_outside_the_tool_code_needs_no_special_approval(self):
        self.change("New text.\n", self.one / "skills/sim-factory/SKILL.md")
        self.assertEqual(self.round(apply=False)["plan"]["protected"], [])

    def test_score_is_for_the_result_after_a_merge_with_the_current_base(self):
        """The branch started before the fault, so the branch alone does not show the fault."""
        self.git(self.one, "checkout", "-q", "--detach", "HEAD~1")
        (self.one / "skills").mkdir(exist_ok=True)
        shutil.copytree(SKILL / "scripts", self.one / "skills/sim-factory/scripts", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(SKILL / "benchmark", self.one / "skills/sim-factory/benchmark", dirs_exist_ok=True)
        good = self.commit(self.one, {}, "Good tool")
        self.git(self.one, "push", "-q", "-f", "origin", "HEAD:refs/heads/main")
        self.change("Only text.\n", self.one / "skills/sim-factory/SKILL.md")
        self.git(self.two, "fetch", "-q", "origin")
        self.git(self.two, "checkout", "-q", "--detach", good)
        fault = self.two / self.TARGET
        fault.write_text(self.good.replace(self.FAULT, "pass"))
        self.commit(self.two, {}, "Fault on the base")
        self.git(self.two, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertEqual(self.round()["round"]["verdict"], "no_gain")

    def test_round_is_reserved_before_the_measurement(self):
        self.change(self.good)
        test, seen = self, []

        def measure(*args):
            seen.append(1)
            test.refused("round_active", test.round, "Another idea")
            return {"verdict": "improved", "reason": "ok"}
        with mock.patch.object(improve, "_benchmark", measure):
            self.assertEqual(self.round()["round"]["verdict"], "improved")
        self.assertEqual(len(seen), 1)

    def test_failed_measurement_uses_a_round(self):
        self.change(self.good)
        with mock.patch.object(improve, "_benchmark", side_effect=queue.FactoryError("stopped")):
            for name in ("First", "Second"):
                with self.assertRaisesRegex(queue.FactoryError, "stopped"):
                    self.round(name)
        self.refused("stop_plateau", self.round, "Third")

    def test_conflict_with_the_base_uses_a_round(self):
        self.change(self.good)
        self.git(self.two, "fetch", "-q", "origin")
        self.git(self.two, "checkout", "-q", "--detach", "origin/main")
        fault = self.two / self.TARGET
        fault.write_text( self.good.replace(self.FAULT, "return None"))
        self.commit(self.two, {}, "Conflict")
        self.git(self.two, "push", "-q", "origin", "HEAD:refs/heads/main")
        for name in ("First", "Second"):
            self.refused("conflict", self.round, name)
        self.refused("stop_plateau", self.round, "Third")

    def test_lost_approval_or_moved_base_during_the_measurement_is_not_an_improvement(self):
        self.change(self.good)

        def lose_approval(*args):
            self.snap["issues"][0]["labels"].append("status:blocked")
            return {"verdict": "improved", "reason": "ok"}

        def move(*args):
            self.move_base({"other.md": "x"})
            return {"verdict": "improved", "reason": "ok"}
        with mock.patch.object(improve, "_benchmark", move):
            self.assertEqual(self.round("First")["round"]["verdict"], "failed")
        with mock.patch.object(improve, "_benchmark", lose_approval):
            self.refused("status_label", self.round, "Second")

    def test_claim_that_expires_while_a_round_is_written_cannot_record(self):
        self.change(self.good)
        clock = [NOW]

        class Slow(claims.ClaimStore):
            def _commit(store, ledger, data, change):
                if change.files:
                    clock[0] = later(hours=1)
                return super()._commit(ledger, data, change)
        before = self.store().read_file(self.store().read(), "improve/issue-4.json")
        with self.assertRaises(claims.Refused) as caught:
            improve.run_round(self.store(kind=Slow), lambda: self.snap, self.config, 4, owner="worker-a",
                              token=self.held["token"], idea="reopened", hypothesis="End the old claim",
                              target="reopened-issue-cannot-write", now=lambda: clock[0])
        self.assertEqual(caught.exception.code, "claim_expired")
        self.assertEqual(self.store().read_file(self.store().read(), "improve/issue-4.json"), before)

    def test_rejected_hypothesis_returns_only_with_new_cases(self):
        self.change(self.target.read_text() + "\n# No effect.\n")
        self.round("First idea")
        for number in (71, 72):
            learn.log_event(self.one, {"at": "2030-01-01T12:00:00Z", "issue": number, "codes": ["path_conflict"]})
        self.refused("idea_rejected", self.round, "First idea")
        ideas = improve.read_ideas(self.store(), self.store().read())
        self.assertFalse(improve.is_rejected(ideas, "path_conflict", "First idea", [(1, "")]))

    def test_preview_runs_and_records_nothing(self):
        self.change(self.good)
        before = self.remote_tip(self.config["claimRef"])
        self.assertIn("plan", self.round(apply=False))
        self.assertEqual(self.remote_tip(self.config["claimRef"]), before)


class LimitPolicyTests(unittest.TestCase):
    def test_round_cap_applies_even_when_each_round_improves(self):
        rounds = [{"verdict": "improved"}] * improve.MAX_ROUNDS
        self.assertEqual(improve.decide(rounds[:-1]), "continue")
        self.assertEqual(improve.decide(rounds), "stop_max_rounds")

    def test_folder_names_that_lead_to_a_limit_are_limits(self):
        """A symbolic link with one of these names can replace everything below it."""
        for path in (".sim-factory", ".github", "skills", "skills/sim-factory", "skills/sim-factory/scripts", "tests",
                     "skills/sim-factory/benchmark", "Skills/Sim-Factory/Scripts/factory_queue.py",
                     # Python loads these files in the same process as the tests or the benchmark.
                     "tests/helpers/__init__.py", "tests/helpers", "tests/json.py", "tests/test_other.py",
                     "json.py", "json/__init__.py", "json", "json.pyc", "json.so", "setup.cfg", "skills/other",
                     "skills/sim-factory/examples", ".github/copilot-instructions.md"):
            self.assertTrue(improve.is_limit(path), path)
        for path in ("skills/other/scripts/x.py", "README.md", "skills/sim-factory/SKILL.md",
                     "skills/sim-factory/examples/dry_run.py", "docs/tests.md", "CHANGELOG.md"):
            self.assertFalse(improve.is_limit(path), path)

    def test_punctuation_does_not_make_a_new_hypothesis(self):
        ideas = [{"idea": "x", "hypothesis": "Do A", "cases": [], "reason": "r"}]
        self.assertTrue(improve.is_rejected(ideas, "x", "do: A.", []))

    def test_any_rejected_idea_needs_two_new_cases(self):
        ideas = [{"idea": "x", "hypothesis": "Do A", "cases": [[4, ""], [5, "tok"]], "reason": "r"}]
        for cases, expected in (([(4, ""), (5, "tok"), (6, "")], True), ([(4, "late-token"), (5, "tok"), (6, "")], True),
                                ([(4, ""), (6, ""), (7, "")], False)):
            self.assertEqual(improve.is_rejected(ideas, "x", "do  a", cases), expected, cases)
        self.assertFalse(improve.is_rejected(ideas, "x", "Do B", [(4, "")]))


class FeedbackTests(GitFixture):
    SECRET = ["example/service", "github.example.com", "factory-bot", "owner", "worker-a"]

    def setUp(self):
        super().setUp()
        self.config = queue.check_config({**CONFIG, "feedback": {"enabled": True, "repo": "upstream/skills",
                                                                 "host": "github.com"}})
        for number in (41, 42):
            learn.log_event(self.one, {"at": "2030-01-01T12:00:00Z", "command": "claim", "issue": number,
                                       "subject": "worker-a", "codes": ["path_conflict"]})

    def draft(self, what="Two workers waited.", **options):
        values = {"kind": "feedback", "severity": "Small problem", "what": what, "expected": "Less waiting",
                  "steps": "Claim two issues.", "private": self.SECRET, **options}
        return feedback.draft(self.one, self.config, **values)

    def test_report_has_each_heading_once_and_the_box_is_not_ticked(self):
        text = self.draft()["text"]
        self.assertEqual(re.findall(r"^### (.*)$", text, re.M), [
            "Report format", "Skill", "Skill version or commit", "Severity", "What happened", "What you expected",
            "Steps to reproduce", "Evidence", "Environment", "Related report", "Source ID", "Safety check"])
        self.assertTrue(text.startswith("### Report format\n\nmy-skills-report/v1 feedback\n"))
        self.assertIn("path_conflict: 2 separate cases", text)
        self.assertIn("- [ ] I removed private code, names, logs and secrets.", text)

    def test_evidence_is_never_empty_because_the_upstream_parser_needs_it(self):
        text = feedback.draft(self.two, self.config, kind="bug", severity="Wrong result", what="a", expected="b",
                              steps="c")["text"]
        self.assertIn("### Evidence\n\nNo repeated refusal", text)

    def test_private_values_are_removed(self):
        home = str(Path.home())
        text = self.draft(what=(
            f"Repo Example/Service on github.example.com failed for @factory-bot and worker-a at {home}/x/y.ts "
            "see https://intranet.example.net/a?b=c and mail me@example.org issue #41 commit "
            f"{'ab12' * 10} token ghp_{'a' * 36} path src\\secret\\plan.ts `const key = 1`\n"
            "```\nlet hidden = 2\n```\n### Skill\nother"))["text"]
        for value in ("xample/", "github.example", "factory-bot", "worker-a", home, "y.ts", "intranet", "me@",
                      "#41", "#42", "ab12", "ghp_", "plan.ts", "const key", "let hidden"):
            self.assertNotIn(value, text)
        self.assertEqual(text.count("### Skill\n"), 1)
        self.assertIn("failed for", text)

    def test_secrets_with_spaces_indented_code_and_bare_file_names_are_removed(self):
        text = self.draft(what=(
            'It failed with password: "two word phrase" and \'api_key\' = \'other long value\' in payroll.py and .env\n'
            "\n    def login():\n        return \"DemoValue42\"\n\nThen it stopped."))["text"]
        for value in ("word phrase", "long value", "payroll", ".env", "def login", "DemoValue42"):
            self.assertNotIn(value, text)
        self.assertIn("Then it stopped.", text)

    def test_invisible_characters_cannot_hide_a_private_name(self):
        for text in ("wor\u200bker-a", "worker\u00ad-a", "fac\u2060tory-bot", "worker-a\u00a0here"):
            self.assertNotRegex(self.draft(what=f"It failed for {text} today")["text"], r"worker|factory-bot", text)
        self.assertNotIn("hidden", self.draft(what="It failed.\n\n\tdef hidden():\n\nEnd.")["text"])

    def test_private_name_and_text_can_use_different_forms_of_a_character(self):
        for name, text, hidden in (("\uff21lice", "Alice", "lice"), ("Jose\u0301", "Jos\u00e9", "Jos"),
                                   ("Jos\u00e9", "Jose\u0301", "Jos"), ("wor\u200bker", "worker", "worker"),
                                   ("Ada  Example", "Ada\nExample", "Ada")):
            result = self.draft(what=f"It failed for {text} today", private=[name])["text"]
            self.assertNotIn(hidden, result, (name, text))
            self.assertIn("It failed for [name removed] today", result)
        self.assertIn("It failed", self.draft(what="It failed", private=["\u200b", " "])["text"])

    def test_each_form_of_code_is_removed_and_no_backtick_stays(self):
        tick = chr(96)
        for code in (f"{tick * 2}HIDDEN {tick} 1{tick * 2}", f"{tick}first\nHIDDEN{tick}", f"{tick}no end HIDDEN",
                     f"{tick * 2}wrong end HIDDEN{tick}", f"{tick * 3}\nx\n{tick * 4}\nHIDDEN\n{tick * 3}",
                     "\n~~~\nprint('~~~')\nHIDDEN\n~~~\n", f"\n~~~\n{tick * 3}\n\nHIDDEN", "~~~ a\n~~~~\nHIDDEN",
                     "\n>     HIDDEN()", "\n> > \tHIDDEN", "\n>HIDDEN", "\n  > HIDDEN", "\n-     HIDDEN",
                     "\n1.     HIDDEN", "\n- >  HIDDEN",
                     "<code>HIDDEN</code>", "<PRE class='x'>\n\nHIDDEN", "\n\n \tHIDDEN = 1\n"):
            result = self.draft(what=f"It failed. {code}")["text"]
            self.assertNotIn("HIDDEN", result, code)
            self.assertNotIn(tick, result, code)
            self.assertIn("It failed.", result)

    def test_terminal_colors_and_underscores_do_not_hide_a_name(self):
        for text in ("\x1b[31mworker-a\x1b[0m", "\x1b[1;38;5;9mworker-a\x1b[m", "\x9b31mworker-a\x9b0m",
                     "\x1b]8;;x\x07worker-a\x1b]8;;\x07", "log_worker-a_1"):
            result = self.draft(what=f"It failed for {text} today")["text"]
            self.assertNotIn("worker", result, repr(text))
            self.assertNotIn("31m", result)

    def test_long_or_hostile_text_cannot_block_the_filter(self):
        with self.assertRaisesRegex(queue.FactoryError, "4000"):
            self.draft(what="a " * 2001)
        for unit in ("a", "a-", "a.", "a@", "token", "token ", "- ", "<code ", "1. ", " ", "a/", "\\x1b["):
            start = time.monotonic()
            feedback.redact((unit * 4000)[:4000], ["worker-a"])
            self.assertLess(time.monotonic() - start, 5, unit)

    def test_report_without_steps_is_refused_when_the_upstream_format_needs_them(self):
        for kind in ("bug", "feedback"):
            for steps in ("", "  ", "\u200b"):
                with self.assertRaisesRegex(queue.FactoryError, "steps"):
                    self.draft(kind=kind, steps=steps)
        self.assertIn("### Steps to reproduce\n\n_No response_", self.draft(kind="improvement", steps="")["text"])
        with self.assertRaisesRegex(queue.FactoryError, "what"):
            self.draft(what="\u200b")

    def test_each_credential_that_the_upstream_parser_knows_is_removed(self):
        """Build each value from parts, so that secret scanners do not report this file."""
        for start, end in (("ASIA", "B2" * 8), ("AKIA", "B2" * 8), ("AIza", "x-_9" * 9), ("sk-", "a1" * 20),
                           ("ghs_", "a1" * 18), ("github_pat_", "a1" * 21), ("xoxb-", "a1" * 8),
                           ("eyJ", "hbGciOi9.eyJzdWIiOi9.c2lnbmF0dXJl"), ("AccountKey=", "a1" * 22),
                           ("sig=", "a1" * 22),
                           ("-----BEGIN RSA PRIVATE ", "KEY-----\nQUJDRA\n\nRUZHSA\n-----END RSA PRIVATE KEY-----")):
            text = self.draft(what=f"It failed with {start}{end} today")["text"]
            for part in [start, *end.split()]:
                self.assertNotIn(part, text, start)

    def test_commit_id_without_a_digit_is_removed(self):
        self.assertNotIn("deadbeef", self.draft(what="It failed at deadbeef today")["text"])

    def test_uncertain_end_of_a_secret_removes_more_and_not_less(self):
        for secret in ('{"password": "prefix \\"quoted\\" HIDDEN"}', 'password: """two\n\nword HIDDEN"""',
                       'password: "first line\nHIDDEN"', "DB_PASSWORD='a\n\nHIDDEN'", "client_secret = one HIDDEN",
                       "Authorization: Bearer HIDDEN", 'token: "no end\n\nHIDDEN'):
            self.assertNotIn("HIDDEN", self.draft(what=f"It failed. {secret}")["text"], secret)

    def test_source_id_is_random_and_stable_for_one_clone(self):
        first, second = (re.search(r"### Source ID\n\n([0-9a-f]{16})\n", self.draft()["text"])[1] for _ in "ab")
        self.assertEqual(first, second)
        shutil.rmtree(self.one / ".git/sim-factory")
        self.assertNotIn(first, self.draft()["text"])

    def test_parallel_first_drafts_use_the_same_source_id(self):
        def other_process(size):
            with mock.patch.object(feedback.secrets, "token_hex", return_value="a" * 16):
                self.assertEqual(feedback.source_id(self.one), "a" * 16)
            return "b" * 16
        with mock.patch.object(feedback.secrets, "token_hex", side_effect=other_process):
            self.assertEqual(feedback.source_id(self.one), "a" * 16)
        self.assertEqual([p.name for p in (self.one / ".git/sim-factory").glob("source-id*")], ["source-id"])

    def test_nothing_is_sent_without_the_digest_of_the_exact_text(self):
        sent = []
        draft = self.draft()
        for config, digest in ((self.config, "0" * 64), (queue.check_config(CONFIG), draft["digest"])):
            with self.assertRaises(queue.FactoryError):
                feedback.send(self.one, config, digest, run=lambda *a: sent.append(a))
        Path(draft["file"]).write_text(draft["text"] + "extra")
        with self.assertRaises(queue.FactoryError):
            feedback.send(self.one, self.config, draft["digest"], run=lambda *a: sent.append(a))
        self.assertEqual(sent, [])

    def test_confirmed_text_is_sent_once_with_the_box_ticked(self):
        sent = []

        def run(args, data):
            sent.append((args, data))
            return type("Result", (), {"returncode": 0, "stdout": "https://github.com/upstream/skills/issues/9\n",
                                       "stderr": ""})
        draft = self.draft()
        feedback.send(self.one, self.config, draft["digest"], run=run)
        args, data = sent[0]
        self.assertEqual(args[:4], ["issue", "create", "--repo", "github.com/upstream/skills"])
        self.assertNotIn("--label", args)
        self.assertEqual(data, draft["text"].replace("- [ ]", "- [X]"))
        self.assertEqual(hashlib.sha256(data.encode()).hexdigest(), draft["digest"])
        with self.assertRaises(queue.FactoryError):
            feedback.send(self.one, self.config, draft["digest"], run=run)
        self.assertEqual(len(sent), 1)

    def test_two_senders_or_an_uncertain_failure_cannot_send_twice(self):
        calls, draft = [], self.draft()

        def run(args, data):
            calls.append(1)
            with self.assertRaises(queue.FactoryError):
                feedback.send(self.one, self.config, draft["digest"], run=run)
            return type("Result", (), {"returncode": 1, "stdout": "", "stderr": "timeout"})
        with self.assertRaisesRegex(queue.FactoryError, "not known"):
            feedback.send(self.one, self.config, draft["digest"], run=run)
        with self.assertRaises(queue.FactoryError):
            feedback.send(self.one, self.config, draft["digest"], run=run)
        self.assertEqual(len(calls), 1)
        with self.assertRaisesRegex(queue.FactoryError, "before"):
            self.draft()

    def test_draft_that_another_process_writes_again_cannot_be_sent_again(self):
        sent, draft = [], self.draft()

        def run(args, data):
            sent.append(1)
            Path(draft["file"]).write_text(draft["text"])  # A parallel draft command passed its check earlier.
            return type("Result", (), {"returncode": 0, "stdout": "url", "stderr": ""})
        feedback.send(self.one, self.config, draft["digest"], run=run)
        Path(draft["file"]).write_text(draft["text"])
        with self.assertRaises(queue.FactoryError):
            feedback.send(self.one, self.config, draft["digest"], run=run)
        self.assertEqual(len(sent), 1)

    def test_feedback_is_off_by_default(self):
        self.assertFalse(queue.check_config(CONFIG)["feedback"]["enabled"])


if __name__ == "__main__":
    unittest.main()
