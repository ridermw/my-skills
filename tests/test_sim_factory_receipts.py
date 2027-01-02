"""SF-03: receipts that are valid for one issue revision, one commit and one base."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers.sim_factory_fixture import CONFIG, NOW, issue, later
from test_sim_factory_claims import ClaimFixture

import factory_claims as claims
import factory_queue as queue
import factory_receipt as receipts
import factory_windows as windows
import sim_factory


class ReceiptFixture(ClaimFixture):
    def work(self, number=4, files=None, *, repo=None, owner="worker-a", start="origin/main"):
        """Claim an issue, commit files on top of `start` and push them with a checkpoint."""
        repo = repo or self.one
        held = self.claim(number, repo=repo, owner=owner)
        self.git(repo, "fetch", "-q", "origin")
        self.git(repo, "checkout", "-q", "--detach", start)
        commit = self.commit(repo, files or {f"src/m{number}/a.ts": "one\n"})
        return self.checkpoint(held, repo=repo, commit=commit)

    def receipt(self, held, *, repo=None, now=NOW, **options):
        return receipts.record(self.store(repo), lambda: self.snap, self.config, held["issue"],
                               owner=held["owner"], token=held["token"], now=lambda: now, **options)

    def move_base(self, files):
        self.git(self.two, "fetch", "-q", "origin")
        self.git(self.two, "checkout", "-q", "--detach", "origin/main")
        commit = self.commit(self.two, files)
        self.git(self.two, "push", "-q", "origin", "HEAD:refs/heads/main")
        return commit

    def codes(self, held, *, receipt=None, config=None, **changes):
        ledger = self.store().read()
        held = {**ledger.data["claims"][str(held["issue"])], **changes}
        receipt = receipt or receipts.load(self.store(), ledger, held["issue"], held["head"])
        return [p["code"] for p in receipts.problems(self.store(), receipt, held, config or self.config)]


class RecordTests(ReceiptFixture):
    def test_receipt_has_commands_exit_codes_commit_revision_and_time(self):
        held = self.work()
        saved = self.receipt(held)["receipt"]
        self.assertTrue(saved["passed"])
        self.assertEqual((saved["commit"], saved["issueRevision"]), (held["head"], held["revision"]))
        self.assertEqual(saved["bases"], [{"ref": "main", "commit": self.remote_tip("refs/heads/main")}])
        self.assertEqual([(c["name"], c["command"], c["exitCode"]) for c in saved["checks"]],
                         [(c["name"], c["command"], 0) for c in CONFIG["checks"]])
        self.assertGreater(saved["seconds"], 0)
        self.assertIsNone(saved["cost"])
        self.assertEqual(self.codes(held), [])

    def test_private_paths_and_log_text_stay_out_of_the_receipt(self):
        result = self.receipt(self.work())
        self.assertNotIn(str(self.root), str(result["receipt"]))
        self.assertEqual((Path(result["evidence"]) / "tests.log").read_text(), "ran test\n")

    def test_hash_and_size_of_a_log_are_correct(self):
        self.config["checks"][0]["command"] = ["{python}", "-c", "print('x' * 3_000_000)"]
        result = self.receipt(self.work())
        content = (Path(result["evidence"]) / "tests.log").read_bytes()
        check = result["receipt"]["checks"][0]
        self.assertEqual((check["logSha256"], check["logBytes"]), (hashlib.sha256(content).hexdigest(), len(content)))

    def test_known_cost_is_recorded(self):
        saved = self.receipt(self.work(), cost={"amount": 2.5, "unit": "credits"})["receipt"]
        self.assertEqual(saved["cost"], {"amount": 2.5, "unit": "credits"})

    def test_checks_run_on_the_commit_and_not_on_the_working_files(self):
        held = self.work()
        (self.one / "fail-test").write_text("uncommitted\n")
        self.assertTrue(self.receipt(held)["receipt"]["passed"])
        self.assertEqual(self.git(self.one, "worktree", "list").count("\n"), 0)

    def test_run_without_apply_shows_the_plan_and_runs_nothing(self):
        """A configured command can write to a remote, so a preview must not start it."""
        marker = self.root / "executed"
        self.config["checks"][0]["command"] = ["touch", str(marker)]
        held = self.work()
        before = self.remote_tip(self.config["claimRef"])
        plan = self.receipt(held, apply=False)["plan"]
        self.assertEqual((plan["commit"], plan["checks"][0]["command"][0]), (held["head"], "touch"))
        self.assertFalse(marker.exists())
        self.assertEqual(self.remote_tip(self.config["claimRef"]), before)

    def test_failed_standard_script_contradicts_a_clean_report(self):
        """In the manual run, a worker reported success but the standard script failed."""
        held = self.work(files={"src/m4/a.ts": "one\n", "fail-acceptance": ""})
        saved = self.receipt(held)["receipt"]
        self.assertFalse(saved["passed"])
        self.assertEqual([c["exitCode"] for c in saved["checks"]], [0, 0, 7])
        self.assertIn("check_failed", self.codes(held))

    def test_check_that_does_not_finish_has_no_exit_code_and_fails(self):
        self.config["checks"][0] = {"name": "tests", "kind": "test", "timeoutSeconds": 1,
                                    "command": ["{python}", "-c", "import time; time.sleep(60)"]}
        saved = self.receipt(self.work())["receipt"]
        self.assertEqual((saved["checks"][0]["exitCode"], saved["passed"]), (None, False))

    def test_check_that_changes_tracked_files_fails(self):
        self.config["checks"][0] = {"name": "tests", "kind": "test", "command": [
            "{python}", "-c", "open('README.md', 'a').write('x')"]}
        self.assertFalse(self.receipt(self.work())["receipt"]["passed"])

    def test_checks_do_not_receive_github_tokens(self):
        import os
        os.environ["GH_TOKEN"] = "synthetic"
        self.config["checks"][0] = {"name": "tests", "kind": "test", "command": [
            "{python}", "-c", "import os, sys; sys.exit('GH_TOKEN' in os.environ)"]}
        self.assertTrue(self.receipt(self.work())["receipt"]["passed"])

    def test_sim_lab_is_called_and_not_copied(self):
        call = ["{python}", "{sim_lab}", "--lab-dir", "{evidence}/lab"]
        self.config["checks"][2] = {"name": "acceptance", "kind": "acceptance",
                                    "command": [*call, "init", "--target", "index.html"]}
        result = self.receipt(self.work())
        self.assertTrue(result["receipt"]["passed"])
        self.assertTrue((Path(result["evidence"]) / "lab" / "config.json").is_file())
        self.config["checks"][2]["command"] = [*call, "audio", "absent.wav"]
        self.assertFalse(self.receipt(self.work(5, repo=self.two, owner="worker-b"), repo=self.two)
                         ["receipt"]["passed"])

    def test_old_sim_lab_names_still_work_and_new_names_win(self):
        works, fails = self.root / "works.py", self.root / "fails.py"
        works.write_text("")
        fails.write_text("raise SystemExit(1)")
        self.config["checks"][2] = {"name": "acceptance", "kind": "acceptance", "command": ["{python}", "{game_lab}"]}
        with mock.patch.dict(os.environ, {"SIM_FACTORY_GAME_LAB": str(works)}):
            self.assertTrue(self.receipt(self.work())["receipt"]["passed"])
            with mock.patch.dict(os.environ, {"SIM_FACTORY_SIM_LAB": str(fails)}):
                self.assertFalse(self.receipt(self.work(5, repo=self.two, owner="worker-b"), repo=self.two)
                                 ["receipt"]["passed"])

    def test_worker_that_lost_its_claim_during_the_checks_cannot_record(self):
        held = self.work()
        self.config["checks"][0] = {"name": "tests", "kind": "test", "command": [
            "git", "-C", str(self.remote), "update-ref", "-d", self.config["claimRef"]]}
        self.refused("claim_lost", self.receipt, held)

    def test_claim_that_expires_during_the_last_queue_read_cannot_record(self):
        held, clock = self.work(), [NOW]
        reads = []

        def slow_queue():
            reads.append(1)
            if len(reads) > 1:
                clock[0] = later(hours=1, seconds=10)
            return self.snap
        with self.assertRaises(claims.Refused) as caught:
            receipts.record(self.store(), slow_queue, self.config, 4, owner=held["owner"], token=held["token"],
                            now=lambda: clock[0])
        self.assertEqual(caught.exception.code, "claim_expired")

    def test_claim_that_expires_while_the_receipt_is_written_cannot_record(self):
        held, clock = self.work(), [NOW]

        class Slow(claims.ClaimStore):
            def _commit(store, ledger, data, change):
                if change.files:
                    clock[0] = later(hours=1)
                return super()._commit(ledger, data, change)
        with self.assertRaises(claims.Refused) as caught:
            receipts.record(self.store(kind=Slow), lambda: self.snap, self.config, 4, owner=held["owner"],
                            token=held["token"], now=lambda: clock[0])
        self.assertEqual(caught.exception.code, "claim_expired")

    def test_one_command_of_any_kind_is_a_complete_evaluator(self):
        self.config.update(requiredKinds=[], checks=[
            {"name": "docs", "kind": "links", "command": ["git", "rev-parse", "HEAD"]}])
        held = self.work()
        self.assertTrue(self.receipt(held)["receipt"]["passed"])
        self.assertEqual(self.codes(held), [])

    def test_config_without_checks_is_an_error(self):
        self.config.update(requiredKinds=[], checks=[])
        with self.assertRaisesRegex(queue.FactoryError, "checks"):
            self.receipt(self.work())

    def test_issue_text_is_not_executed(self):
        marker = self.root / "executed"
        text = f"$(touch {marker}) `touch {marker}`; touch {marker}"
        self.snap["issues"][0].update(title=text, body=text)
        self.receipt(self.work(), base=None)
        self.assertFalse(marker.exists())


class CommandTests(ReceiptFixture):
    """Checks start and stop in the same way on each system."""

    PRINT = "import json, sys; print(json.dumps(sys.argv[1:]))"
    # Write to a file until someone stops this process.
    CHILD = ("import sys, time\nfor _ in range(400):\n    open(sys.argv[1], 'a').write('x')\n    time.sleep(0.05)\n")
    PARENT = ("import pathlib, subprocess, sys, time\nsubprocess.Popen([sys.executable, *sys.argv[2:4]])\n"
              "beat = pathlib.Path(sys.argv[3])\nwhile not (beat.exists() and beat.stat().st_size):\n    time.sleep(0.05)\n"
              "time.sleep(float(sys.argv[1]))\n")

    def script(self, path, program):
        """Write a script that gives its arguments to a Python program, as npm does for Node.js."""
        path.parent.mkdir(parents=True, exist_ok=True)
        code = path.parent / (path.name + "-code.py")
        code.write_text(program)
        if os.name == "nt":
            # Node.js installs npm and npm.cmd together. Windows cannot start the first one.
            path.write_text("#!/bin/sh\nexit 9\n")
            path.with_name(path.name + ".cmd").write_text(f'@"{sys.executable}" "%~dp0{code.name}" %*\n')
        else:
            path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/{code.name}" "$@"\n')
            path.chmod(0o755)

    def tool(self, program):
        self.script(self.root / "tools with space" / "tool", program)
        os.environ["PATH"] = os.pathsep.join([str(self.root / "tools with space"), os.environ["PATH"]])

    def run_command(self, command, **changes):
        self.config["checks"][0] = {"name": "tests", "kind": "test", "command": command, **changes}
        result = self.receipt(self.work())
        check = result["receipt"]["checks"][0]
        self.assertEqual(check["command"], command)
        return check["exitCode"], (Path(result["evidence"]) / "tests.log").read_text()

    def test_script_on_the_path_starts_and_gets_exact_arguments(self):
        self.tool(self.PRINT)
        arguments = ["ci", "one two", "a&b", "a & b", "^1.0", "(x|y)", "<z>", "--k=v,w;x", "C:\\dir\\", "C:\\a b", "", "*"]
        code, log = self.run_command(["tool", *arguments])
        self.assertEqual(code, 0, log)
        self.assertEqual(json.loads(log), arguments)

    def test_path_folder_can_have_quotes_on_windows(self):
        folder = self.root / "tools with space"
        folder.mkdir()
        (folder / "tool.cmd").write_text("")
        self.assertEqual(windows.find_program("tool", self.one, f'"{folder}"'), str(folder / "tool.cmd"))

    def test_argument_that_windows_would_change_does_not_start(self):
        """A script that reads %1 and a script that gives %* to a program need a different last backslash."""
        self.tool(self.PRINT)
        for text in ("%PATH%", 'a" & echo injected & "', "!PATH!", "one\ntwo", "one two\\"):
            with self.subTest(text):
                with self.assertRaisesRegex(OSError, "Windows would change"):
                    windows.command_line("tool.cmd", [text])
                if os.name != "nt":
                    continue
                code = receipts._execute(["tool", text], self.one, self.root / "log", 60)
                log = (self.root / "log").read_text()
                self.assertEqual(code, 127, log)
                self.assertIn("cannot start", log)

    def test_relative_command_comes_from_the_commit(self):
        """The same file in the working folder can have changes that are not in the commit."""
        for name in ("tools/check", "./check"):
            with self.subTest(name):
                self.script(self.one / name, "import sys; print('commit', *sys.argv[1:])")
                commit = self.commit(self.one, {})
                code = self.one / (name + "-code.py")
                code.write_text("print('not in the commit')")
                with receipts.checkout(self.one, commit) as cwd:
                    code = receipts._execute([name, "a & b"], cwd, self.root / "log", 60)
                self.assertEqual((code, (self.root / "log").read_text()), (0, "commit a & b\n"))

    def test_command_that_is_not_on_the_path_does_not_start(self):
        self.script(self.one / "absent-tool", "")  # A name without a folder never selects a file in the commit.
        code, log = self.run_command(["absent-tool"])
        self.assertEqual(code, 127)
        self.assertIn("cannot start", log)

    @unittest.skipUnless(shutil.which("npm"), "npm is not installed")
    def test_npm_starts(self):
        package = {"name": "synthetic", "version": "1.0.0"}
        lock = {**package, "lockfileVersion": 3, "packages": {"": package}}
        self.commit(self.one, {"package.json": json.dumps(package), "package-lock.json": json.dumps(lock)})
        self.git(self.one, "push", "-q", "origin", "HEAD:refs/heads/main")
        code, log = self.run_command(["npm", "ci"])
        self.assertEqual(code, 0, log)

    def check_children(self, start, seconds, **changes):
        """Run a check that starts one more process. Return the exit code of the check."""
        child, beat, other_beat = self.root / "child.py", self.root / "beat", self.root / "other-beat"
        child.write_text(self.CHILD)
        other = subprocess.Popen([sys.executable, str(child), str(other_beat)])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        code, log = self.run_command([*start, str(seconds), str(child), str(beat)], **changes)
        size = beat.stat().st_size if beat.exists() else 0
        self.assertGreater(size, 0, log)
        time.sleep(0.5)
        self.assertEqual(beat.stat().st_size, size, "the child of the check still runs")
        self.assertIsNone(other.poll(), "a process that the check did not start was stopped")
        return code

    def test_children_stop_when_the_check_ends(self):
        parent = self.root / "parent.py"
        parent.write_text(self.PARENT)
        self.assertEqual(self.check_children(["{python}", str(parent)], 0), 0)

    def test_children_stop_at_the_time_limit(self):
        self.tool(self.PARENT)
        self.assertIsNone(self.check_children(["tool"], 60, timeoutSeconds=5))


class BaseConfigTests(ReceiptFixture):
    """A work branch can have an older or a changed copy of the config."""

    def test_config_comes_from_the_base_branch(self):
        held = self.work()
        source = self.write_json("queue.json", self.snap)
        weak = {**CONFIG, "requiredKinds": [], "checks": CONFIG["checks"][:1]}
        local = self.one / ".sim-factory/config.json"
        local.parent.mkdir()
        local.write_text(json.dumps(weak))
        plan = ("receipt", 4, "--owner", held["owner"], "--token", held["token"], "--queue", source)
        self.assertEqual(len(self.cli(*plan, code=0)["plan"]["checks"]), 1)
        self.move_base({".sim-factory/config.json": json.dumps(CONFIG)})
        self.assertEqual(len(self.cli(*plan)["plan"]["checks"]), 3)

    def test_each_worker_keeps_its_own_account(self):
        """The account check uses the local value, so the claim must record the same value."""
        source = self.write_json("queue.json", self.snap)
        self.move_base({".sim-factory/config.json": json.dumps(CONFIG)})
        local = self.one / ".sim-factory/config.json"
        local.parent.mkdir()
        local.write_text(json.dumps({**CONFIG, "account": "second-bot"}))
        self.assertEqual(self.cli("claim", 4, "--owner", "a", "--queue", source)["claim"]["accounts"], ["second-bot"])

    def test_receipt_with_a_config_from_an_older_base_is_refused(self):
        held = self.work()
        self.refused("base_moved", self.receipt, held, config_commit="0" * 40)
        self.receipt(held, config_commit=self.remote_tip("refs/heads/main"))

    def use_base_config(self, **changes):
        local = self.one / ".sim-factory/config.json"
        local.parent.mkdir(exist_ok=True)
        local.write_text(json.dumps(CONFIG))
        self.move_base({".sim-factory/config.json": json.dumps({**CONFIG, **changes})})
        return self.write_json("queue.json", self.snap)

    def test_claim_ref_cannot_change_after_its_first_use(self):
        """Two records at the same time would permit two claims for the same paths."""
        source, old, new = self.use_base_config(), self.config["claimRef"], "refs/team/claims"
        held = self.cli("claim", 4, "--owner", "a", "--queue", source, "--apply")["claim"]
        self.use_base_config(claimRef=new)
        for command in (("claim", 6, "--owner", "b", "--queue", source, "--apply"), ("status",),
                        ("release", 4, "--owner", "a", "--token", held["token"], "--outcome", "abandon", "--apply")):
            self.assertIn(f"Restore {old}", self.cli(*command, code=1))
        self.assertIsNone(self.remote_tip(new))
        self.use_base_config()
        self.assertEqual(self.cli("status")["claims"]["4"]["token"], held["token"])

    def test_claim_ref_can_change_before_its_first_use(self):
        """A server can refuse the default ref, so a team must be able to select another one at the start."""
        self.use_base_config()
        source = self.use_base_config(claimRef="refs/heads/coordination/claims")
        self.cli("claim", 4, "--owner", "a", "--queue", source, "--apply")
        self.assertIsNotNone(self.remote_tip("refs/heads/coordination/claims"))

    def test_running_command_does_not_start_a_record_with_an_old_config(self):
        source, test, real = self.use_base_config(), self, claims.ClaimStore._commit

        def change_config_first(store, *args):
            test.use_base_config(claimRef="refs/team/claims")
            return real(store, *args)
        output = io.StringIO()
        with mock.patch.object(claims.ClaimStore, "_commit", change_config_first), \
                contextlib.redirect_stdout(output):
            code = sim_factory.main(["--repo-dir", str(self.one), "claim", "4", "--owner", "a", "--queue", str(source),
                                     "--apply"], clock=lambda: NOW)
        self.assertEqual((code, json.loads(output.getvalue())["refused"]), (3, "base_moved"))
        self.assertIsNone(self.remote_tip(self.config["claimRef"]))

    def test_shallow_clone_cannot_prove_that_the_claim_ref_is_stable(self):
        self.move_base({".sim-factory/config.json": json.dumps(CONFIG)})
        shallow = self.root / "shallow"
        self.git(self.root, "clone", "-q", "--depth", "1", f"file://{self.remote}", str(shallow))
        self.assertIn("--unshallow", self.cli("status", cwd=shallow, code=1))

    def test_local_config_for_another_base_is_an_error(self):
        source = self.write_json("queue.json", self.snap)
        self.git(self.two, "push", "-q", "origin", "HEAD:refs/heads/other")
        self.move_base({".sim-factory/config.json": json.dumps(CONFIG)})
        self.git(self.two, "push", "-q", "origin", "HEAD:refs/heads/other")
        local = self.one / ".sim-factory/config.json"
        local.parent.mkdir()
        local.write_text(json.dumps({**CONFIG, "base": "other"}))
        self.assertIn("base", self.cli("select", "--queue", source, code=1))


class CombinedResultTests(ReceiptFixture):
    def test_branches_that_pass_alone_fail_after_they_are_combined(self):
        """In the manual run, two branches passed, but the build failed after both merged."""
        first = self.work(4, {"src/m4/a.ts": "one\n", "renamed": ""})
        second = self.work(5, {"src/m5/b.ts": "two\n", "uses-old-name": ""}, repo=self.two, owner="worker-b")
        self.assertTrue(self.receipt(first)["receipt"]["passed"])
        self.assertTrue(self.receipt(second, repo=self.two)["receipt"]["passed"])

        self.git(self.one, "push", "-q", "origin", f"{first['head']}:refs/heads/main")
        self.assertEqual(self.codes(second), ["base_moved"])
        again = self.receipt(second, repo=self.two)["receipt"]
        self.assertEqual({c["name"]: c["exitCode"] for c in again["checks"]},
                         {"tests": 0, "build": 1, "acceptance": 0})
        self.assertIn("check_failed", self.codes(second))

    def test_two_open_branches_can_be_checked_together_before_either_merges(self):
        first = self.work(4, {"src/m4/a.ts": "one\n", "renamed": ""})
        second = self.work(5, {"src/m5/b.ts": "two\n", "uses-old-name": ""}, repo=self.two, owner="worker-b")
        result = self.receipt(second, repo=self.two, combine_with=[first["branch"]])["receipt"]
        self.assertEqual((result["passed"], [b["ref"] for b in result["bases"]]), (True, ["main"]))
        self.assertEqual([(c["with"]["ref"], c["passed"]) for c in result["combinations"]], [(first["branch"], False)])

    def test_other_branch_cannot_repair_the_receipt(self):
        """The pull request delivers only its own commit, so the help of an open branch does not count."""
        self.config["checks"][0]["command"] = ["{python}", "-c", "open('src/m4/needed')"]
        first = self.work(4, {"src/m4/needed": ""})
        second = self.work(5, repo=self.two, owner="worker-b")
        result = self.receipt(second, repo=self.two, combine_with=[first["branch"]])["receipt"]
        self.assertEqual((result["passed"], result["combinations"][0]["passed"]), (False, True))
        self.assertIn("check_failed", self.codes(second))

    def test_conflict_with_the_base_is_refused_before_the_checks(self):
        held = self.work(files={"src/m4/a.ts": "one\n"})
        self.move_base({"src/m4/a.ts": "other\n"})
        self.assertIn("src/m4/a.ts", self.refused("conflict", self.receipt, held))


class ValidityTests(ReceiptFixture):
    def test_receipt_for_an_older_commit_is_not_valid_for_a_newer_one(self):
        held = self.work()
        old = self.receipt(held)["receipt"]
        new = self.checkpoint(held, commit=self.commit(self.one, {"src/m4/a.ts": "two\n"}))
        self.assertEqual(self.codes(new), ["receipt_missing"])
        self.assertEqual(self.codes(new, receipt=old), ["receipt_commit"])

    def test_receipt_is_not_valid_for_other_scope_or_another_claim(self):
        held = self.work()
        self.receipt(held)
        self.assertEqual(self.codes(held, revision="f" * 64), ["receipt_revision"])
        self.assertEqual(self.codes(held, token="9-ffffffffffff"), ["receipt_token"])

    def test_statement_without_an_exit_code_or_command_is_not_evidence(self):
        held = self.work()
        good = self.receipt(held)["receipt"]
        for change in ({"exitCode": None}, {"exitCode": True}, {"exitCode": "0"}, {"command": None}):
            bad = copy.deepcopy(good)
            bad["checks"][0].update(change)
            self.assertTrue(self.codes(held, receipt=bad), change)
        self.assertIn("check_missing", self.codes(held, receipt={**good, "checks": [], "passed": True}))

    def test_receipt_with_absent_or_wrong_fields_is_invalid(self):
        held = self.work()
        good = self.receipt(held)["receipt"]
        for field, value in (("combinedTree", None), ("combinations", [{"passed": False}]), ("combinations", "x"),
                             ("bases", [{"ref": "main"}]), ("checks", None), ("schema", 2)):
            self.assertEqual(self.codes(held, receipt={**good, field: value}), ["receipt_invalid"], field)
        self.assertEqual(self.codes(held, receipt=["not", "a", "receipt"]), ["receipt_invalid"])

    def test_receipt_for_other_commands_is_not_valid(self):
        held = self.work()
        self.receipt(held)
        config = copy.deepcopy(self.config)
        config["checks"][1]["command"] = ["make", "release"]
        self.assertEqual(self.codes(held, config=config), ["check_missing"])
        config = copy.deepcopy(self.config)
        del config["checks"][2]
        self.assertEqual(self.codes(held, config=config), ["checks_differ"])

    def test_files_outside_the_declared_paths_are_reported(self):
        held = self.work(files={"src/m4/a.ts": "one\n", "src/m5/b.ts": "two\n"})
        self.receipt(held)
        self.assertEqual(self.codes(held), ["outside_paths"])

    def test_unusual_file_name_is_not_changed_before_the_path_check(self):
        tab = {} if os.name == "nt" else {"src/m4/tab\tname": ""}  # Windows does not permit this name.
        held = self.work(files={" src/m4/a.ts": "one\n", "src/m4/\u00e9.ts": "", **tab})
        self.assertEqual(self.receipt(held)["receipt"]["outsidePaths"], [" src/m4/a.ts"])

    def test_commit_that_changes_during_the_checks_is_refused(self):
        held, test = self.work(), self

        class Racing(claims.ClaimStore):
            def push(store, *args):
                if args[2] is None and len(test.git(test.one, "log", "--format=%h", args[1]).split()) > 3:
                    store.push = super().push
                    newer = test.commit(test.one, {"src/m4/a.ts": "two\n"})
                    test.checkpoint(held, commit=newer)
                return super().push(*args)
        with self.assertRaises(claims.Refused) as caught:
            receipts.record(self.store(kind=Racing), lambda: self.snap, self.config, 4, owner=held["owner"],
                            token=held["token"], now=lambda: NOW)
        self.assertEqual(caught.exception.code, "wrong_commit")

    def test_file_moved_out_of_another_module_is_outside_the_declared_paths(self):
        self.move_base({"src/m5/long.ts": "same content\n" * 30})
        self.git(self.one, "fetch", "-q", "origin")
        self.git(self.one, "checkout", "-q", "--detach", "origin/main")
        held = self.claim(4)
        (self.one / "src/m4").mkdir(parents=True)
        self.git(self.one, "mv", "src/m5/long.ts", "src/m4/long.ts")
        self.git(self.one, "commit", "-q", "-m", "Move")
        held = self.checkpoint(held, commit="HEAD")
        self.assertEqual(self.receipt(held)["receipt"]["outsidePaths"], ["src/m5/long.ts"])


class StackTests(ReceiptFixture):
    def test_moved_base_makes_each_receipt_above_it_stale(self):
        """Issue 5 is stacked on the branch of issue 4, which is based on main."""
        lower = self.work(4)
        self.receipt(lower)
        upper = self.work(5, start="origin/" + lower["branch"], owner="worker-b")
        saved = self.receipt(upper, base=lower["branch"])["receipt"]
        self.assertEqual([b["ref"] for b in saved["bases"]], [lower["branch"], "main"])
        self.assertEqual((self.codes(lower), self.codes(upper)), ([], []))

        self.move_base({"docs.md": "new\n"})
        self.assertEqual((self.codes(lower), self.codes(upper)), (["base_moved"], ["base_moved"]))

    def test_move_of_the_lowest_base_reaches_the_third_level(self):
        self.snap["issues"].append(issue(7))
        lower = self.work(4)
        self.receipt(lower)
        middle = self.work(5, start="origin/" + lower["branch"], owner="worker-b")
        self.receipt(middle, base=lower["branch"])
        top = self.work(7, start="origin/" + middle["branch"], owner="worker-c")
        saved = self.receipt(top, base=middle["branch"])["receipt"]
        self.assertEqual([b["ref"] for b in saved["bases"]], [middle["branch"], lower["branch"], "main"])

    def test_moved_lower_branch_makes_the_upper_receipt_stale(self):
        lower = self.work(4)
        self.receipt(lower)
        upper = self.work(5, start="origin/" + lower["branch"], owner="worker-b")
        self.receipt(upper, base=lower["branch"])
        self.git(self.one, "checkout", "-q", "--detach", lower["head"])
        self.checkpoint(lower, commit=self.commit(self.one, {"src/m4/a.ts": "two\n"}))
        self.assertEqual(self.codes(upper), ["base_moved"])

    def test_upper_receipt_needs_a_valid_lower_receipt(self):
        lower = self.work(4)
        upper = self.work(5, start="origin/" + lower["branch"], owner="worker-b")
        self.refused("stack_not_ready", self.receipt, upper, base=lower["branch"])


class RecordedReviewTests(ReceiptFixture):
    def review(self, held, reviewer="reviewer-c", verdict="approve", **options):
        options.setdefault("commit", held["head"])
        return receipts.record_review(self.store(), held["issue"], reviewer=reviewer, verdict=verdict,
                                      report="Checked the parser.", now=lambda: NOW, **options)

    def verdicts(self, held):
        ledger = self.store().read()
        current = ledger.data["claims"][str(held["issue"])]
        return [p["code"] for p in receipts.review_problems(self.store(), ledger, current)]

    def test_approval_is_bound_to_one_commit(self):
        held = self.work()
        self.assertEqual(self.verdicts(held), ["review_missing"])
        self.review(held)
        self.assertEqual(self.verdicts(held), [])
        self.checkpoint(held, commit=self.commit(self.one, {"src/m4/a.ts": "two\n"}))
        self.assertEqual(self.verdicts(held), ["review_missing"])
        self.refused("wrong_commit", self.review, held)

    def test_every_worker_on_the_issue_is_refused_as_reviewer(self):
        first = self.work()
        second = self.claim(repo=self.two, owner="worker-b", take_over=first["token"], now=later(hours=2))
        third = self.claim(repo=self.two, owner="worker-c", take_over=second["token"], now=later(hours=4))
        for name in ("worker-a", "Worker-B", "worker-c"):
            self.refused("not_independent", self.review, third, reviewer=name)

    def test_reviewer_that_becomes_a_worker_is_no_longer_independent(self):
        held = self.work()
        self.review(held, "reviewer-c")
        self.claim(repo=self.two, owner="reviewer-c", take_over=held["token"], now=later(hours=2))
        self.assertEqual(self.verdicts(held), ["review_missing"])

    def test_newest_verdict_of_each_reviewer_counts(self):
        held = self.work()
        self.review(held, "reviewer-c", "changes")
        self.review(held, "reviewer-d")
        self.assertEqual(self.verdicts(held), ["changes_requested"])
        self.review(held, "reviewer-c")
        self.assertEqual(self.verdicts(held), [])


if __name__ == "__main__":
    unittest.main()
