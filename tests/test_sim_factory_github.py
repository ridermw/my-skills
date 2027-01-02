"""The read-only GitHub reader, the up-front host and account check, init and doctor."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import unittest
from unittest import mock

from helpers.sim_factory_fixture import CONFIG, NOW, SCRIPTS, GitFixture, later

import factory_git
import factory_github as github
import factory_queue as queue
import factory_receipt as receipts
import sim_factory

HTTPS = "https://github.example.com/example/service.git"


def nodes(*values, more=False):
    return {"nodes": list(values), "pageInfo": {"hasNextPage": more, "hasPreviousPage": more}}


def raw_issue(number=4, **changes):
    value = {
        "number": number, "title": f"Issue {number}", "body": "Do it.", "state": "OPEN", "stateReason": None,
        "lastEditedAt": None, "labels": nodes({"name": "status:approved"}), "assignees": nodes(),
        "blockedBy": nodes(), "closedByPullRequestsReferences": nodes(), "renamed": nodes(),
        "labeled": nodes({"createdAt": "2029-12-31T12:00:00Z", "actor": {"login": "owner"},
                          "label": {"name": "status:approved"}}),
        "comments": nodes(),
    }
    value.update(changes)
    return value


class FakeGh:
    """Answer `gh api` calls with the shapes that the GitHub API returns."""

    def __init__(self, *pages, login="factory-bot", permission="WRITE", date=NOW, pull=None):
        self.pages, self.login, self.permission, self.date, self.pull = list(pages), login, permission, date, pull
        self.calls, self.pulls = [], []

    def __call__(self, args, data):
        self.calls.append((args, data))
        if args[-1] == "user":
            stamp = f"Date: {self.date.strftime('%a, %d %b %Y %H:%M:%S GMT')}\r\n" if self.date else ""
            return self.reply(f"HTTP/2.0 200 OK\r\n{stamp}\r\n" + json.dumps({"login": self.login}))
        query = json.loads(data)["query"]
        if "pullRequests(first" in query:
            return self.reply(json.dumps({"data": {"repository": {"pullRequests": nodes(*self.pulls)}}}))
        if "pullRequest(" in query:
            start = int(json.loads(data)["variables"].get("after") or 0)
            every = self.pull["reviews"]["nodes"]
            page = {"nodes": every[start:start + 100],
                    "pageInfo": {"hasNextPage": start + 100 < len(every), "endCursor": str(start + 100)}}
            return self.reply(json.dumps({"data": {"repository": {"pullRequest": {**self.pull, "reviews": page}}}}))
        index = int(json.loads(data)["variables"]["after"] or 0)
        info = {"hasNextPage": index + 1 < len(self.pages), "endCursor": str(index + 1)}
        return self.reply(json.dumps({"data": {"repository": {
            "viewerPermission": self.permission, "issues": {"nodes": self.pages[index], "pageInfo": info}}}}))

    @staticmethod
    def reply(text, code=0, error=""):
        return subprocess.CompletedProcess([], code, text, error)


class ReaderTests(unittest.TestCase):
    def read(self, *pages, config=None, **options):
        self.fake = FakeGh(*pages, **options)
        config = queue.check_config({**CONFIG, **(config or {})})
        return github.GitHub(config, self.fake).read_queue()

    def chosen(self, *pages, config=None, **options):
        snap = self.read(*pages, config=config, **options)
        found = queue.decide(snap, queue.check_config({**CONFIG, **(config or {})}), {}, (), NOW)["selected"]
        return found and found["issue"]

    def test_all_pages_are_read(self):
        snap = self.read([raw_issue(1)], [raw_issue(2)], [raw_issue(3)])
        self.assertEqual([i["number"] for i in snap["issues"]], [1, 2, 3])
        self.assertTrue(snap["complete"])

    def test_approved_issue_from_the_api_is_selected(self):
        self.assertEqual(self.chosen([raw_issue(4)]), 4)

    def test_newest_label_event_decides_who_approved(self):
        event = raw_issue()["labeled"]["nodes"][0]
        other = {**event, "actor": {"login": "triage-user"}, "createdAt": "2029-12-31T13:00:00Z"}
        self.assertIsNone(self.chosen([raw_issue(labeled=nodes(event, other))]))
        deleted_user = {**event, "actor": None}
        self.assertIsNone(self.chosen([raw_issue(labeled=nodes(event, deleted_user))]))

    def test_body_edit_or_rename_after_the_label_is_a_scope_change(self):
        self.assertIsNone(self.chosen([raw_issue(lastEditedAt="2029-12-31T13:00:00Z")]))
        self.assertIsNone(self.chosen([raw_issue(renamed=nodes({"createdAt": "2029-12-31T13:00:00Z"}))]))

    def test_comment_rule_reads_unedited_comments_of_the_approver(self):
        config = {"approvalRule": "comment"}
        text = "sim-factory approve " + queue.revision(raw_issue())
        for comment, expected in (
            ({"author": {"login": "owner"}, "body": f"{text}\r\n", "lastEditedAt": None}, 4),
            ({"author": {"login": "owner"}, "body": f"Do not use: {text}", "lastEditedAt": None}, None),
            ({"author": {"login": "owner"}, "body": f"Example:\n{text}", "lastEditedAt": None}, None),
            ({"author": {"login": "owner"}, "body": text, "lastEditedAt": "2029-12-31T13:00:00Z"}, None),
            ({"author": {"login": "other"}, "body": text, "lastEditedAt": None}, None),
            ({"author": {"login": "owner"}, "body": f"> {text}", "lastEditedAt": None}, None),
        ):
            self.assertEqual(self.chosen([raw_issue(comments=nodes({**comment, "createdAt": "2029-12-31T12:00:00Z"}))], config=config), expected, comment)

    def test_permission_is_unknown_unless_the_api_reports_it(self):
        for value, expected in (("ADMIN", True), ("WRITE", True), ("TRIAGE", False), ("READ", False), (None, None)):
            self.assertIs(self.read([raw_issue()], permission=value)["permissions"]["write"], expected)

    def test_truncated_nested_list_makes_the_snapshot_incomplete(self):
        for field in ("labels", "blockedBy", "closedByPullRequestsReferences"):
            self.assertFalse(self.read([raw_issue(**{field: nodes(more=True)})])["complete"], field)

    def test_pull_request_of_another_repo_does_not_satisfy_a_prerequisite(self):
        pull = {"number": 9, "state": "MERGED", "baseRefName": "main", "headRefName": "x",
                "repository": {"nameWithOwner": "example/other"}}
        closed = raw_issue(2, state="CLOSED", closedByPullRequestsReferences=nodes(pull))
        blocker = {"number": 2, "repository": {"nameWithOwner": "example/service"}}
        self.assertIsNone(self.chosen([closed, raw_issue(4, blockedBy=nodes(blocker))]))
        pull["repository"]["nameWithOwner"] = "Example/Service"
        self.assertEqual(self.chosen([closed, raw_issue(4, blockedBy=nodes(blocker))]), 4)

    def test_blocker_in_another_repo_is_not_confused_with_a_local_number(self):
        merged = raw_issue(2, state="CLOSED", closedByPullRequestsReferences=nodes(
            {"number": 9, "state": "MERGED", "baseRefName": "main", "headRefName": "x",
             "repository": {"nameWithOwner": "example/service"}}))
        blocker = {"number": 2, "repository": {"nameWithOwner": "example/other"}}
        self.assertIsNone(self.chosen([merged, raw_issue(4, blockedBy=nodes(blocker))]))

    def test_server_without_issue_dependencies_is_supported(self):
        class Old(FakeGh):
            def __call__(self, args, data):
                if data and "blockedBy" in json.loads(data)["query"]:
                    return self.reply(json.dumps({"errors": [{"message": "Field 'blockedBy' doesn't exist"}]}), 1)
                return super().__call__(args, data)
        item = raw_issue()
        del item["blockedBy"]
        snap = github.GitHub(queue.check_config(CONFIG), Old([item])).read_queue()
        self.assertEqual(snap["issues"][0]["blockedBy"], [])

    def test_other_error_that_contains_the_field_name_does_not_remove_prerequisites(self):
        calls = []

        def run(args, data):
            calls.append(data)
            return FakeGh.reply("", 1, "HTTP 502 for owner/blockedBy")
        with self.assertRaisesRegex(queue.FactoryError, "502"):
            github.GitHub(queue.check_config(CONFIG), run).read_queue()
        self.assertEqual(len(calls), 1)

    def test_api_error_is_not_an_empty_queue(self):
        reader = github.GitHub(queue.check_config(CONFIG), lambda *a: FakeGh.reply("", 1, "HTTP 502"))
        with self.assertRaisesRegex(queue.FactoryError, "502"):
            reader.read_queue()

    def test_link_keyword_connects_a_pull_request_that_does_not_close_the_issue(self):
        config = queue.check_config({**CONFIG, "linkKeyword": "Report"})
        fake = FakeGh([raw_issue(4), raw_issue(5)])
        fake.pulls = [{"number": 9, "state": "MERGED", "baseRefName": "main", "headRefName": "x",
                       "mergedAt": "2029-12-31T13:00:00Z", "body": "Fix.\r\nReport: #4\r\nSee Report: #5"}]
        snap = github.GitHub(config, fake).read_queue()
        self.assertEqual([[p["number"] for p in i["pullRequests"]] for i in snap["issues"]], [[9], []])
        result = queue.decide(snap, config, {}, (), NOW)
        self.assertEqual(result["selected"]["issue"], 5)

    def test_pull_request_facts(self):
        raw = {"number": 50, "state": "OPEN", "isDraft": False, "author": {"login": "factory-bot"},
               "headRefOid": "a" * 40, "headRefName": "sim-factory/issue-4-1", "isCrossRepository": False,
               "baseRefName": "main", "mergeable": "MERGEABLE", "statusCheckRollup": None,
               "reviewThreads": nodes({"isResolved": True}, {"isResolved": False}),
               "reviews": nodes({"author": {"login": "peer"}, "state": "APPROVED", "commit": {"oid": "a" * 40}}),
               "body": "Report: #6", "closingIssuesReferences": nodes({"number": 4, "repository": {"nameWithOwner": "example/service"}})}
        reader = github.GitHub(queue.check_config(CONFIG), FakeGh(pull=raw))
        pull = reader.read_pull(50)
        self.assertEqual((pull["unresolvedThreads"], pull["closes"], pull["checks"]), (1, [4], None))
        reader.config["linkKeyword"] = "Report"
        self.assertEqual(reader.read_pull(50)["closes"], [4, 6])
        raw["reviews"] = nodes(*[{"author": {"login": f"u{n}"}, "state": "APPROVED", "commit": None}
                                 for n in range(150)])
        self.assertEqual(len(reader.read_pull(50)["reviews"]), 150)
        states = iter([None, {"state": "FAILURE"}])

        class Changing(FakeGh):
            def __call__(self, args, data):
                self.pull = {**self.pull, "statusCheckRollup": next(states)}
                return super().__call__(args, data)
        changed = github.GitHub(reader.config, Changing(pull=raw)).read_pull(50)
        self.assertEqual(changed["checks"], "FAILURE", "a fact on a later page is newer")
        raw["reviewThreads"] = nodes(more=True)
        self.assertIsNone(reader.read_pull(50)["unresolvedThreads"])


class ReadOnlyTests(unittest.TestCase):
    def test_every_api_call_is_a_get_or_a_graphql_query(self):
        fake = FakeGh([raw_issue()])
        reader = github.GitHub(queue.check_config(CONFIG), fake)
        reader.check_account(NOW)
        reader.read_queue()
        for args, data in fake.calls:
            self.assertEqual(args[:3], ["api", "--hostname", "github.example.com"])
            if "graphql" in args:
                self.assertRegex(json.loads(data)["query"], r"^\s*query\b")
            else:
                self.assertEqual(args[args.index("--method") + 1], "GET")

    def test_no_command_merges_deploys_or_changes_settings(self):
        commands = next(a for a in sim_factory.build_parser()._actions if a.dest == "cmd").choices
        self.assertEqual(sorted(commands), [
            "benchmark", "checkpoint", "claim", "doctor", "feedback", "improve", "init", "learn", "receipt",
            "record-review", "reject-idea", "release", "review", "select", "status"])
        source = "\n".join(p.read_text() for p in SCRIPTS.glob("*.py"))
        self.assertNotRegex(source, r"mutation\s*[({]|\"(POST|PUT|PATCH|DELETE)\"|\"pr\", \"merge\"")
        self.assertEqual(re.findall(r"\[\"push\"", source), ['["push"'])


class RemoteUrlTests(unittest.TestCase):
    def test_common_remote_forms(self):
        for url in (HTTPS, HTTPS[:-4], "git@github.example.com:example/service.git",
                    "ssh://git@github.example.com:22/example/service.git",
                    "https://user@github.example.com/example/service"):
            self.assertEqual(github.parse_remote(url), ("github.example.com", "example/service"), url)
        self.assertIsNone(github.parse_remote("/tmp/remote.git"))

    def test_web_port_is_part_of_the_host_and_ssh_port_is_not(self):
        for url, host in (("https://git.example.com:8443/a/b.git", "git.example.com:8443"),
                          ("https://git.example.com:443/a/b", "git.example.com"),
                          ("http://git.example.com:80/a/b", "git.example.com"),
                          ("ssh://git@git.example.com:8443/a/b", "git.example.com")):
            self.assertEqual(github.parse_remote(url), (host, "a/b"), url)


class PreflightTests(GitFixture):
    def check(self, fake=None, url=HTTPS, now=NOW):
        self.git(self.one, "remote", "set-url", "origin", url)
        config = queue.check_config(CONFIG)
        github.check_remote(self.one, config)
        return github.GitHub(config, fake or FakeGh()).check_account(now)

    def test_matching_host_repo_and_account_pass(self):
        self.assertEqual(self.check()["login"], "factory-bot")

    def test_remote_on_another_web_port_is_another_service(self):
        for host, port, valid in (("github.example.com:8443", ":8443", True), ("github.example.com:8443", ":9443", False),
                                  ("github.example.com:8443", "", False), ("github.example.com", ":8443", False),
                                  ("github.example.com:443", "", True)):
            self.git(self.one, "remote", "set-url", "origin", f"https://github.example.com{port}/example/service.git")
            config = queue.check_config({**CONFIG, "host": host})
            if valid:
                github.check_remote(self.one, config)
            else:
                with self.assertRaisesRegex(queue.FactoryError, "host", msg=(host, port)):
                    github.check_remote(self.one, config)
        self.git(self.one, "remote", "set-url", "origin", "git@github.example.com:example/service.git")
        github.check_remote(self.one, queue.check_config({**CONFIG, "host": "github.example.com:8443"}))

    def test_wrong_host_repo_account_or_clock_has_a_clear_error(self):
        for options, words in (
            ({"url": "https://github.com/example/service.git"}, ["github.com", "github.example.com"]),
            ({"url": "https://github.example.com/example/other.git"}, ["example/other", "example/service"]),
            ({"url": str(self.remote)}, ["local path"]),
            ({"fake": FakeGh(login="wrong-user")}, ["wrong-user", "factory-bot", "gh auth switch"]),
            ({"now": later(minutes=10)}, ["clock"]),
            ({"fake": FakeGh(date=None)}, ["time"]),
            ({"fake": lambda *a: FakeGh.reply("", 4, "please run gh auth login")},
             ["gh auth login --hostname github.example.com"]),
        ):
            with self.assertRaises(queue.FactoryError) as caught:
                self.check(**options)
            for word in words:
                self.assertIn(word, str(caught.exception))

    def test_token_variable_that_replaces_the_login_is_named(self):
        os.environ["GH_TOKEN"] = "synthetic-value"
        with self.assertRaisesRegex(queue.FactoryError, "GH_TOKEN") as caught:
            self.check(FakeGh(login="wrong-user"))
        self.assertNotIn("synthetic-value", str(caught.exception))


class BaseRulesTests(GitFixture):
    """The checks before the work must use the rules on the base branch and not an old local copy."""

    def run_network(self, *args):
        """Use the local remote as if it were on a network. GitHub answers are synthetic."""
        real, output, errors = github.GitHub, io.StringIO(), io.StringIO()
        with mock.patch.object(github, "check_remote", return_value=None), \
                mock.patch.object(factory_git, "is_local_remote", return_value=False), \
                mock.patch.object(github, "GitHub", lambda config: real(config, FakeGh([raw_issue()]))), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = sim_factory.main(["--repo-dir", str(self.one), *args], clock=lambda: NOW)
        return code, output.getvalue(), errors.getvalue()

    def test_network_write_needs_the_config_on_the_base_branch(self):
        """Another config can name another claim ref, and no later command could know that ref."""
        folder = self.one / ".sim-factory"
        folder.mkdir()
        (folder / "config.json").write_text(json.dumps(CONFIG))
        other = self.write_json("other.json", {**CONFIG, "claimRef": "refs/team/claims"})
        claim = ("claim", "4", "--owner", "a")
        self.assertEqual(self.run_network("select")[0], 0)
        self.assertEqual(self.run_network(*claim)[0], 0)
        code, _, errors = self.run_network(*claim, "--apply")
        self.assertEqual(code, 1)
        self.assertIn("main", errors)
        self.git(self.one, "add", "-A")
        self.git(self.one, "commit", "-q", "-m", "Config")
        self.git(self.one, "push", "-q", "origin", "HEAD:refs/heads/main")
        code, _, errors = self.run_network("--config", str(other), *claim, "--apply")
        self.assertEqual(code, 1)
        self.assertIn("--config", errors)
        self.assertIsNone(self.remote_tip("refs/team/claims"))
        self.assertIsNone(self.remote_tip("refs/sim-factory/claims"))
        code, output, _ = self.run_network(*claim, "--apply")
        self.assertEqual((code, json.loads(output)["applied"]), (0, True))

    def run_main(self, command, local, base, fake):
        folder = self.one / ".sim-factory"
        folder.mkdir(exist_ok=True)
        (folder / "config.json").write_text(json.dumps({**CONFIG, **base}))
        self.git(self.one, "add", "-A")
        self.git(self.one, "commit", "-q", "--allow-empty", "-m", "Config")
        self.git(self.one, "push", "-q", "origin", "HEAD:refs/heads/main")
        (folder / "config.json").write_text(json.dumps({**CONFIG, **local}))
        real, output, errors = github.GitHub, io.StringIO(), io.StringIO()
        with mock.patch.object(github, "check_remote", return_value=None), \
                mock.patch.object(github, "GitHub", lambda config: real(config, fake)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = sim_factory.main(["--repo-dir", str(self.one), command], clock=lambda: NOW)
        return code, output.getvalue(), errors.getvalue()

    def test_doctor_tests_the_rules_on_the_base_branch(self):
        code, output, _ = self.run_main("doctor", {}, {"checks": [], "requiredKinds": [],
                                                       "claimRef": "refs/team/claims"}, FakeGh([raw_issue()]))
        states = {c["name"]: c for c in json.loads(output)["checks"]}
        self.assertEqual((code, states["checks"]["ok"]), (3, False))
        self.assertIn("refs/team/claims", states["claims"]["detail"])

    def test_doctor_compares_the_time_limits_of_all_checks_with_the_lease(self):
        """A receipt is refused if its claim ends during the checks."""
        def check(name, **limit):
            return {"name": name, "kind": "test", "command": ["true"], **limit}
        for minutes, checks, good in (
                (1, [check("a", timeoutSeconds=3000), check("b", timeoutSeconds=390)], False),
                (57, [check("a", timeoutSeconds=3000), check("b", timeoutSeconds=390)], True),
                (60, [check("a"), check("b")], False), (61, [check("a"), check("b")], True),
                (60, [], True)):
            code, output, _ = self.run_main("doctor", {"leaseMinutes": 1440},
                                            {"requiredKinds": [], "leaseMinutes": minutes, "checks": checks},
                                            FakeGh([raw_issue()]))
            result = json.loads(output)
            states = {c["name"]: c for c in result["checks"]}
            self.assertTrue(states["config"]["ok"], states["config"])  # Otherwise the local config is tested.
            self.assertEqual((states["lease"]["ok"], states["checks"]["ok"]), (good, bool(checks)), states)
            self.assertIn(f"{minutes * 60} s", states["lease"]["detail"])
            self.assertEqual((code, result["ok"]), (0, True) if good and checks else (3, False), result)
            if minutes == 1:
                self.assertIn("3390 s", states["lease"]["detail"])
                self.assertIn("57", states["lease"]["detail"])

    def test_clock_limit_comes_from_the_base_branch(self):
        late = FakeGh([raw_issue()], date=later(minutes=10))
        code, _, errors = self.run_main("select", {"clockSkewSeconds": 3600}, {"clockSkewSeconds": 120}, late)
        self.assertEqual(code, 1)
        self.assertIn("clock", errors)
        code, output, _ = self.run_main("doctor", {"clockSkewSeconds": 3600}, {"clockSkewSeconds": 120}, late)
        self.assertFalse({c["name"]: c["ok"] for c in json.loads(output)["checks"]}["clock"])


class SetupCommandTests(GitFixture):
    def test_init_writes_a_config_that_other_commands_accept(self):
        self.git(self.one, "remote", "set-url", "origin", HTTPS)
        result = self.cli("init", "--approver", "owner", "--account", "factory-bot", "--base", "trunk",
                          "--check", "tests=npm test -- --run", "--check", "lint=ruff check .")
        config = queue.check_config(json.loads(Path(result["config"]).read_text()))
        self.assertEqual((config["host"], config["repo"], config["base"]),
                         ("github.example.com", "example/service", "trunk"))
        self.assertEqual(config["checks"][0]["command"], ["npm", "test", "--", "--run"])
        self.assertIn("already exists", self.cli("init", "--approver", "owner", "--account", "x",
                                                 "--base", "trunk", code=1))

    def test_init_gives_a_lease_that_is_long_enough_for_the_checks(self):
        for count, minutes in ((1, 60), (2, 90), (3, 120)):
            path = self.root / f"config-{count}.json"
            self.cli("--config", path, "init", "--approver", "owner", "--account", "a", "--host", "github.com",
                     "--repo", "example/service", *[v for n in range(count) for v in ("--check", f"c{n}=true")])
            config = queue.check_config(json.loads(path.read_text()))
            self.assertEqual(config["leaseMinutes"], minutes)
            receipts.check_lease(config)

    def test_init_reads_the_base_branch_from_the_remote(self):
        result = self.cli("init", "--approver", "owner", "--account", "a", "--host", "github.com",
                          "--repo", "example/service")
        self.assertEqual(json.loads(Path(result["config"]).read_text())["base"], "main")

    def test_init_does_not_guess_the_approver(self):
        self.assertIn("--approver", self.cli("init", "--account", "a", "--host", "github.com",
                                             "--repo", "example/service", code=1))

    def test_doctor_reports_each_check_without_a_write(self):
        fake = self.root / "bin" / "gh"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\necho 'please run gh auth login' >&2\nexit 4\n")
        fake.chmod(0o755)
        os.environ["PATH"] = f"{fake.parent}{os.pathsep}{os.environ['PATH']}"
        self.git(self.one, "remote", "set-url", "origin", HTTPS)
        path = self.write_json("config.json", CONFIG)
        result = self.cli("--config", path, "doctor", code=3)
        states = {c["name"]: c["ok"] for c in result["checks"]}
        self.assertEqual((states["remote"], states["account"]), (True, False))


if __name__ == "__main__":
    unittest.main()
