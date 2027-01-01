"""SF-02: exclusive claims, fencing and resume, against real local Git remotes."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

from helpers.sim_factory_fixture import CLI, CONFIG, NOW, GitFixture, issue, later, snapshot

import factory_claims as claims
import factory_queue as queue


class ClaimFixture(GitFixture):
    def setUp(self):
        super().setUp()
        self.config = queue.check_config(CONFIG)
        self.snap = snapshot(issue(4), issue(5), issue(6, paths=["src/m4/ai.ts"]))

    def store(self, repo=None, kind=claims.ClaimStore):
        return kind(repo or self.one, "origin", self.config["claimRef"])

    def claim(self, number=4, *, repo=None, store=None, owner="worker-a", now=NOW, **options):
        item = next(i for i in self.snap["issues"] if i["number"] == number)
        options.setdefault("revision", queue.revision(item))
        return claims.claim(store or self.store(repo), lambda: self.snap, self.config, number,
                            owner=owner, now=lambda: now, **options)

    def checkpoint(self, held, *, repo=None, store=None, now=NOW, **options):
        return claims.checkpoint(store or self.store(repo), lambda: self.snap, self.config, held["issue"],
                                 owner=held["owner"], token=held["token"], now=lambda: now, **options)

    def release(self, held, outcome, *, now=NOW, repo=None):
        return claims.release(self.store(repo), held["issue"], owner=held["owner"], token=held["token"],
                              outcome=outcome, now=lambda: now)

    def refused(self, code, call, *args, **options):
        with self.assertRaises(claims.Refused) as caught:
            call(*args, **options)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return str(caught.exception)

    def write_record(self, number, record):
        """Put a claim on the server without the rules of the tool."""
        store = self.store()
        ledger = store.read()
        data = {**ledger.data, "claims": {**ledger.data["claims"], str(number): record}}
        new = store._commit(ledger, data, claims.Change(record, "Direct write"))
        self.git(self.one, "push", "-q", "--force", "origin", f"{new}:{self.config['claimRef']}")
        return ledger.oid


class ClaimTests(ClaimFixture):
    def test_claim_records_owner_expiry_revision_paths_and_token(self):
        held = self.claim()
        saved = self.store(self.two).read().data["claims"]["4"]
        self.assertEqual(saved, held)
        self.assertEqual(held["owner"], "worker-a")
        self.assertEqual(held["expiresAt"], "2030-01-01T13:00:00Z")
        self.assertEqual(held["revision"], queue.revision(issue(4)))
        self.assertEqual(held["paths"], ["src/m4/"])
        self.assertTrue(held["token"].startswith("1-"))

    def test_claim_changes_no_branch_index_or_file_in_the_clone(self):
        before = self.git(self.one, "for-each-ref"), self.git(self.one, "status", "--porcelain")
        self.claim()
        self.assertEqual((self.git(self.one, "for-each-ref"), self.git(self.one, "status", "--porcelain")), before)

    def test_incomplete_claim_is_a_damaged_record(self):
        held = self.claim()
        bad = [{"issue": 4}, {**held, "state": "unknown"}, {**held, "expiresAt": "soon"},
               {**held, "expiresAt": "2030-01-01T00:00:00"}, {**held, "paths": "src/"}, {**held, "head": 7},
               {**held, "previous": "sim-factory/issue-4-1"}]
        bad += [{key: value for key, value in held.items() if key != name}
                for name in ("state", "owner", "token", "revision", "branch", "head", "paths", "workers", "accounts",
                             "checkpoint", "expiresAt", "previous")]
        for record in bad:
            with self.subTest(record=record):
                good = self.write_record(4, record)
                with self.assertRaisesRegex(queue.FactoryError, "claim of #4"):
                    self.store().read()
                self.git(self.one, "push", "-q", "--force", "origin", f"{good}:{self.config['claimRef']}")

    def test_second_worker_is_refused(self):
        self.claim()
        self.refused("claimed", self.claim, repo=self.two, owner="worker-b")

    def test_same_owner_name_does_not_share_a_claim(self):
        self.claim()
        self.refused("claimed", self.claim, repo=self.two, owner="worker-a")

    def test_revision_that_is_not_current_is_refused(self):
        self.refused("revision_changed", self.claim, revision="f" * 64)

    def test_claim_applies_every_selection_rule(self):
        self.snap["issues"][0]["labels"].append("status:blocked")
        self.refused("status_label", self.claim)
        self.snap["permissions"]["write"] = None
        self.refused("permission_unknown", self.claim, 5)
        self.assertIsNone(self.remote_tip(self.config["claimRef"]))

    def test_overlapping_paths_are_refused_and_separate_paths_are_accepted(self):
        self.claim(4)
        self.refused("path_conflict", self.claim, 6, repo=self.two, owner="worker-b")
        self.assertEqual(self.claim(5, repo=self.two, owner="worker-b")["token"][:2], "2-")


class RaceTests(ClaimFixture):
    def racing_store(self, intruder):
        """Let another worker finish between the read and the push of this worker."""
        class Racing(claims.ClaimStore):
            pending = True

            def push(store, *args):
                if store.pending:
                    store.pending = False
                    intruder()
                return super().push(*args)
        return self.store(kind=Racing)

    def test_loser_of_a_race_for_one_issue_is_refused(self):
        won = []
        store = self.racing_store(lambda: won.append(self.claim(repo=self.two, owner="worker-b")))
        self.refused("claimed", self.claim, store=store)
        self.assertEqual(self.store().read().data["claims"]["4"], won[0])

    def test_loser_of_a_race_for_shared_paths_is_refused(self):
        store = self.racing_store(lambda: self.claim(6, repo=self.two, owner="worker-b"))
        self.refused("path_conflict", self.claim, 4, store=store)

    def test_race_for_separate_issues_keeps_both_claims(self):
        store = self.racing_store(lambda: self.claim(5, repo=self.two, owner="worker-b"))
        held = self.claim(4, store=store)
        self.assertEqual(held["token"][:2], "2-")
        self.assertEqual(sorted(self.store().read().data["claims"]), ["4", "5"])

    def test_lost_push_response_does_not_make_a_second_claim(self):
        class Lost(claims.ClaimStore):
            def push(store, *args):
                super().push(*args)
                return False, "connection closed"
        held = self.claim(store=self.store(kind=Lost))
        data = self.store().read().data
        self.assertEqual((data["claims"]["4"], data["nextToken"]), (held, 2))

    def test_scope_change_during_a_race_is_seen_on_the_retry(self):
        def intruder():
            self.claim(5, repo=self.two, owner="worker-b")
            self.snap["issues"][0]["body"] += "\nMore scope."
        self.refused("revision_changed", self.claim, store=self.racing_store(intruder))

    def test_record_that_is_deleted_during_a_command_is_not_created_again(self):
        self.claim(5)
        store = self.racing_store(lambda: self.git(self.remote, "update-ref", "-d", self.config["claimRef"]))
        with self.assertRaisesRegex(queue.FactoryError, "deleted"):
            self.claim(4, store=store)
        self.assertIsNone(self.remote_tip(self.config["claimRef"]))

    def test_rejected_push_that_is_not_a_race_is_an_error(self):
        hook = self.remote / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho policy says no\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(queue.FactoryError, "policy says no") as caught:
            self.claim()
        self.assertNotIsInstance(caught.exception, claims.Refused)

    def test_eight_processes_make_exactly_one_claim(self):
        config = self.write_json("config.json", CONFIG)
        source = self.write_json("queue.json", self.snap)
        repos = [self.clone(f"p{n}") for n in range(8)]
        workers = [subprocess.Popen(
            [sys.executable, "-B", str(CLI), "--config", str(config), "claim", "4", "--queue", str(source),
             "--owner", f"p{n}", "--apply"], cwd=repo, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for n, repo in enumerate(repos)]
        results = [(w.communicate(timeout=120), w.returncode) for w in workers]
        self.assertEqual(sorted(code for _, code in results), [0] + [3] * 7, results)
        winner = next(json.loads(out[0])["claim"] for out, code in results if code == 0)
        data = self.store().read().data
        self.assertEqual((data["claims"]["4"], data["nextToken"]), (winner, 2))


class FenceTests(ClaimFixture):
    def test_checkpoint_pushes_the_commit_and_extends_the_lease(self):
        held = self.claim()
        commit = self.commit(self.one, {"src/m4/a.ts": "one\n"})
        saved = self.checkpoint(held, commit=commit, note="Parser done", next_step="Add tests", now=later(minutes=30))
        self.assertEqual(self.remote_tip("refs/heads/" + held["branch"]), commit)
        self.assertEqual(saved["head"], commit)
        self.assertEqual(saved["expiresAt"], "2030-01-01T13:30:00Z")
        self.assertEqual(saved["checkpoint"]["next"], "Add tests")

    def test_expired_worker_cannot_write_even_without_a_successor(self):
        held = self.claim()
        commit = self.commit(self.one, {"src/m4/a.ts": "one\n"})
        self.refused("claim_expired", self.checkpoint, held, commit=commit, now=later(hours=1))
        self.assertIsNone(self.remote_tip("refs/heads/" + held["branch"]))

    def test_claim_that_expires_during_the_queue_read_cannot_write(self):
        held, clock = self.claim(), [later(minutes=59)]

        def slow_queue():
            clock[0] = later(minutes=61)
            return self.snap
        self.refused("claim_expired", claims.checkpoint, self.store(), slow_queue, self.config, 4,
                     owner=held["owner"], token=held["token"], now=lambda: clock[0], note="late")

    def test_lease_is_checked_immediately_before_each_push(self):
        """Any step between the first check and the push can be slow, so all writes use the same last check."""
        held, clock, test = self.claim(), [NOW], self

        class Slow(claims.ClaimStore):
            def _commit(store, *args):
                clock[0] = later(hours=1)
                return super()._commit(*args)
        commit = self.commit(self.one, {"src/m4/a.ts": "one\n"})
        before = self.remote_tip(self.config["claimRef"])
        common = {"owner": held["owner"], "token": held["token"], "now": lambda: clock[0]}
        for call in (
            lambda store: claims.checkpoint(store, lambda: test.snap, test.config, 4, commit=commit, **common),
            lambda store: claims.release(store, 4, outcome="abandon", **common),
        ):
            clock[0] = NOW
            self.refused("claim_expired", call, self.store(kind=Slow))
        self.assertEqual(self.remote_tip(self.config["claimRef"]), before)
        self.assertIsNone(self.remote_tip("refs/heads/" + held["branch"]))

    def test_replaced_worker_cannot_write_or_release(self):
        old = self.claim()
        self.claim(repo=self.two, owner="worker-b", take_over=old["token"], now=later(hours=2))
        self.refused("claim_lost", self.checkpoint, old, note="late")
        self.refused("claim_lost", self.release, old, "abandon")

    def test_worker_replaced_during_its_push_cannot_move_the_branch(self):
        """Both refs are in one atomic push, so a stale claim record also rejects the branch."""
        old = self.claim()
        first = self.commit(self.one, {"src/m4/a.ts": "one\n"})
        self.checkpoint(old, commit=first)
        test = self

        class Paused(claims.ClaimStore):
            pending = True

            def push(store, *args):
                if store.pending:
                    store.pending = False
                    test.claim(repo=test.two, owner="worker-b", take_over=old["token"], now=later(hours=2))
                return super().push(*args)
        second = self.commit(self.one, {"src/m4/a.ts": "two\n"})
        self.refused("claim_lost", self.checkpoint, old, commit=second, store=self.store(kind=Paused))
        self.assertEqual(self.remote_tip("refs/heads/" + old["branch"]), first)

    def test_token_from_a_deleted_ledger_is_not_valid_in_a_new_one(self):
        old = self.claim()
        self.git(self.remote, "update-ref", "-d", self.config["claimRef"])
        new = self.claim()
        self.assertEqual(old["token"][:2], new["token"][:2])
        self.refused("claim_lost", self.checkpoint, old, note="late")

    def test_direct_push_that_bypasses_the_tool_is_detected(self):
        held = self.claim()
        self.checkpoint(held, commit=self.commit(self.one, {"src/m4/a.ts": "one\n"}))
        rogue = self.commit(self.two, {"src/m4/a.ts": "rogue\n"})
        self.git(self.two, "push", "-q", "-f", "origin", f"{rogue}:refs/heads/{held['branch']}")
        commit = self.commit(self.one, {"src/m4/a.ts": "two\n"})
        self.refused("branch_moved", self.checkpoint, held, commit=commit)
        self.assertEqual(self.remote_tip("refs/heads/" + held["branch"]), rogue)

    def test_checkpoint_that_drops_recorded_work_is_refused(self):
        held = self.claim()
        self.checkpoint(held, commit=self.commit(self.one, {"src/m4/a.ts": "one\n"}))
        other = self.commit(self.two, {"src/m4/a.ts": "other\n"})
        self.refused("not_a_descendant", self.checkpoint, held, commit=other, repo=self.two)

    def test_changed_or_unapproved_scope_stops_writes(self):
        held = self.claim()
        self.snap["complete"] = False
        self.refused("snapshot_incomplete", self.checkpoint, held, note="x")
        self.snap["complete"] = True
        self.snap["issues"][0]["body"] += "\nMore scope."
        self.refused("revision_changed", self.checkpoint, held, note="x")
        self.snap["issues"][0] = issue(4, approved=False)
        self.refused("not_approved", self.checkpoint, held, note="x")


class ResumeTests(ClaimFixture):
    def test_take_over_needs_expiry_the_clock_margin_and_the_old_token(self):
        old = self.claim()
        swap = {"repo": self.two, "owner": "worker-b"}
        # One clock can be two minutes slow and the other two minutes fast.
        self.refused("claimed", self.claim, take_over=old["token"], now=later(minutes=63, seconds=59), **swap)
        self.refused("stale_owner", self.claim, now=later(hours=2), **swap)
        self.refused("claim_lost", self.claim, take_over="1-000000000000", now=later(hours=2), **swap)
        self.assertEqual(self.claim(take_over=old["token"], now=later(minutes=64), **swap)["token"][:2], "2-")

    def test_new_worker_continues_from_the_checkpoint_on_another_clone(self):
        old = self.claim()
        first = self.commit(self.one, {"src/m4/a.ts": "one\n"})
        self.checkpoint(old, commit=first, note="Half", next_step="Finish")
        self.snap["issues"][0]["pullRequests"] = [
            {"number": 50, "state": "OPEN", "base": "main", "head": old["branch"]}]
        new = self.claim(repo=self.two, owner="worker-b", take_over=old["token"], now=later(hours=2))
        self.assertEqual((new["checkpoint"]["commit"], new["checkpoint"]["next"]), (first, "Finish"))
        self.assertEqual((new["branch"], new["head"]), (old["branch"], first))
        self.git(self.two, "fetch", "-q", "origin", new["branch"])
        self.git(self.two, "checkout", "-q", "--detach", first)
        second = self.commit(self.two, {"src/m4/a.ts": "two\n"})
        self.checkpoint(new, commit=second, repo=self.two, now=later(hours=2))
        self.assertEqual(self.remote_tip("refs/heads/" + new["branch"]), second)

    def test_in_progress_label_stops_a_new_claim_and_not_the_work_of_a_claim(self):
        """A team can also put the label on an issue that a worker of this tool holds."""
        self.snap["issues"][1]["labels"].append("status:in-progress")
        self.refused("in_progress", self.claim, 5)
        old = self.claim(4)
        self.snap["issues"][0]["labels"].append("status:in-progress")
        self.checkpoint(old, commit=self.commit(self.one, {"src/m4/a.ts": "one\n"}))
        new = self.claim(4, repo=self.two, owner="worker-b", take_over=old["token"], now=later(hours=2))
        self.assertEqual(new["branch"], old["branch"])

    def test_checkpoint_for_an_older_scope_is_not_offered_as_current(self):
        old = self.claim()
        self.checkpoint(old, commit=self.commit(self.one, {"src/m4/a.ts": "one\n"}), note="Half")
        self.snap["issues"][0]["body"] += "\nMore scope."
        new = self.claim(repo=self.two, owner="worker-b", take_over=old["token"], now=later(hours=2))
        self.assertIsNone(new["checkpoint"])
        self.assertEqual(new["previous"]["checkpoint"]["note"], "Half")

    def test_abandoned_issue_can_be_claimed_again_on_a_new_branch(self):
        old = self.claim()
        self.assertEqual(self.release(old, "abandon")["state"], "released")
        new = self.claim(repo=self.two, owner="worker-b")
        self.assertNotEqual(new["branch"], old["branch"])
        self.assertEqual(new["workers"], ["worker-a", "worker-b"])

    def test_work_in_review_can_be_returned_to_a_worker_without_waiting(self):
        old = self.claim()
        self.checkpoint(old, commit=self.commit(self.one, {"src/m4/a.ts": "one\n"}))
        self.release(old, "review")
        self.refused("in_review", self.claim, repo=self.two, owner="worker-b")
        self.refused("path_conflict", self.claim, 6, repo=self.two, owner="worker-b")
        self.refused("claim_lost", self.checkpoint, old, note="late")
        fix = self.claim(repo=self.two, owner="worker-b", take_over=old["token"])
        self.assertEqual(fix["branch"], old["branch"])

    def test_merged_work_is_never_resumed_and_new_approval_starts_a_new_branch(self):
        old = self.claim()
        self.checkpoint(old, commit=self.commit(self.one, {"src/m4/a.ts": "one\n"}))
        self.release(old, "review")
        self.snap["issues"][0]["pullRequests"] = [{"number": 50, "state": "MERGED", "base": "main",
                                                   "head": old["branch"], "mergedAt": "2029-12-31T11:00:00Z"}]
        self.refused("already_merged", self.claim, take_over=old["token"])
        self.assertNotEqual(self.claim()["branch"], old["branch"])

    def test_worker_whose_paths_were_given_away_cannot_write_after_a_reopen(self):
        """A closed issue frees its paths. Its old claim must end when another worker takes them."""
        old = self.claim(4)
        self.snap["issues"][0]["state"] = "CLOSED"
        self.claim(6, repo=self.two, owner="worker-b")
        self.snap["issues"][0]["state"] = "OPEN"
        self.refused("claim_lost", self.checkpoint, old, note="late")
        self.refused("path_conflict", self.claim, 4)

    def test_merged_branch_accepts_no_more_work(self):
        held = self.claim(4)
        self.snap["issues"][0]["pullRequests"] = [{"number": 50, "state": "MERGED", "base": "main",
                                                   "head": held["branch"], "mergedAt": "2029-12-31T11:00:00Z"}]
        self.refused("already_merged", self.checkpoint, held, note="late")

    def test_review_without_a_pushed_commit_is_refused(self):
        self.refused("no_commit", self.release, self.claim(), "review")


class Sha256ClaimTests(ClaimFixture):
    """The first private host uses SHA-256 repositories, which have 64-character commit IDs."""

    object_format = "sha256"

    def test_claim_checkpoint_and_take_over(self):
        old = self.claim()
        commit = self.commit(self.one, {"src/m4/a.ts": "one\n"})
        self.assertEqual(len(commit), 64)
        self.checkpoint(old, commit=commit)
        new = self.claim(repo=self.two, owner="worker-b", take_over=old["token"], now=later(hours=2))
        self.assertEqual(new["head"], commit)


class ClaimCommandTests(ClaimFixture):
    def setUp(self):
        super().setUp()
        self.path = self.write_json("config.json", CONFIG)
        self.source = self.write_json("queue.json", self.snap)

    def run_cli(self, *args, **options):
        return self.cli("--config", self.path, *args, "--queue", self.source, **options)

    def test_commands_write_nothing_without_apply(self):
        self.assertEqual(self.run_cli("select")["selected"]["issue"], 4)
        self.assertFalse(self.run_cli("claim", "4", "--owner", "a")["applied"])
        self.assertIsNone(self.remote_tip(self.config["claimRef"]))

    def test_select_reads_claims_from_the_remote(self):
        self.run_cli("claim", "4", "--owner", "a", "--apply")
        self.assertEqual(self.run_cli("select", cwd=self.two)["selected"]["issue"], 5)

    def test_select_exits_3_when_nothing_is_eligible(self):
        self.source.write_text(json.dumps(snapshot(issue(4, approved=False))))
        self.assertIsNone(self.run_cli("select", code=3)["selected"])

    def test_queue_file_cannot_write_to_a_network_remote(self):
        """A fixture can contain false approvals, so it must not control a real repository."""
        self.git(self.one, "remote", "set-url", "origin", "https://github.example.com/example/service.git")
        self.assertIn("local", self.run_cli("claim", "4", "--owner", "a", "--apply", code=1))

    def test_ssh_address_is_not_local_when_a_folder_has_the_same_name(self):
        address = "git@github.example.com:example/service.git"
        (self.one / address).mkdir(parents=True)
        self.git(self.one, "remote", "set-url", "origin", address)
        self.assertIn("local", self.run_cli("claim", "4", "--owner", "a", "--apply", code=1))

    def test_local_path_can_contain_a_colon_after_a_slash(self):
        path = self.root / "a:b.git"
        self.git(self.root, "clone", "-q", "--bare", str(self.remote), str(path))
        self.git(self.one, "remote", "set-url", "origin", str(path))
        self.assertTrue(self.run_cli("claim", "4", "--owner", "a", "--apply")["applied"])

    def test_second_push_address_cannot_receive_a_claim(self):
        """Git pushes to each address, but shows only the first one by default."""
        self.git(self.one, "remote", "set-url", "--push", "origin", str(self.remote))
        self.git(self.one, "remote", "set-url", "--add", "--push", "origin",
                 "https://github.example.com/example/service.git")
        self.assertIn("one push address", self.run_cli("claim", "4", "--owner", "a", "--apply", code=1))

    def test_malformed_queue_is_a_clear_error(self):
        self.source.write_text(json.dumps({"schema": 1, "issues": [{"number": 4}]}))
        self.assertIn("queue", self.run_cli("select", code=1))


if __name__ == "__main__":
    unittest.main()
