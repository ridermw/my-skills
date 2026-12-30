"""Run skills-sync's audit script against an isolated home directory."""

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/skills-sync/scripts/skill_audit.py"


class SkillAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="skill-audit-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".copilot"
        self.agents = self.root / ".agents/skills"
        self.scout = self.root / "scout"
        self.inventory = []

    def skill(self, name, body="", root=None, listed_as=None, source="personal-copilot"):
        directory = (root or self.home / "skills") / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Test.\n---\n{body}\n")
        self.inventory.append({
            "name": listed_as or name, "source": source, "enabled": True,
            "path": str(directory / "SKILL.md"), "description": "Test."})
        return directory

    def log(self, base, session, events, repository="owner/project"):
        directory = base / session
        directory.mkdir(parents=True)
        (directory / "workspace.yaml").write_text(f"repository: {repository}\n")
        (directory / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))

    def use(self, name, days_ago, trigger="agent-invoked"):
        day = dt.date.today() - dt.timedelta(days=days_ago)
        return {"type": "skill.invoked", "timestamp": f"{day}T12:00:00Z",
                "data": {"name": name, "trigger": trigger, "contentLength": 100}}

    def describe(self, *names, days=14, days_ago=1, loads=True):
        """Log one session a day that described these skills to the agent, which loaded another skill or none."""
        prompt = "".join(f"<skill>\n  <name>{name}</name>\n  <description>Test.</description>\n</skill>\n"
                         for name in names)
        for number in range(days):
            self.log(self.home / "session-state", f"shown-{'-'.join(names)}-{number}", [
                self.prompt(prompt, days_ago + number),
                *([self.use("some-other-skill", days_ago)] if loads else [])])

    def prompt(self, content, days_ago):
        day = dt.date.today() - dt.timedelta(days=days_ago)
        return {"type": "system.message", "timestamp": f"{day}T12:00:00Z", "data": {"content": content}}

    def run_script(self, *args, patch=None):
        """Run the script; `patch` is code run first, on the script as module `tool`, to inject a fault."""
        entry = [str(SCRIPT)] if patch is None else [
            "-c", f"import os, sys\nsys.path.insert(0, {str(SCRIPT.parent)!r})\nimport skill_audit as tool\n"
                  f"{patch}\nsys.exit(tool.main())"]
        return subprocess.run(
            [sys.executable, "-B", *entry, "--home", str(self.home),
             "--agents-skills", str(self.agents), *args],
            text=True, capture_output=True, timeout=30)

    def audit(self, *args):
        saved, output = self.root / "inventory.json", self.root / "audit.json"
        saved.write_text(json.dumps(self.inventory))
        result = self.run_script("audit", "--inventory", str(saved), "--json", str(output),
                                 "--scout-sessions", str(self.scout), *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.report = result.stdout
        return {row["name"]: row for row in json.loads(output.read_text())}

    def test_verdicts_follow_recency_and_installation_age(self):
        for name in ("recent", "old", "never"):
            self.skill(name)
        self.log(self.home / "session-state", "one", [self.use("recent", 5), self.use("old", 90)])
        self.log(self.home / "session-state", "two", [self.use("old", 90)], repository="other/project")
        self.describe("recent", "old", "never")
        rows = self.audit("--grace", "0")
        self.assertEqual({name: row["verdict"] for name, row in rows.items()},
                         {"recent": "active", "old": "stale", "never": "unused"})
        self.assertCountEqual(rows["old"]["repos"], ["owner/project", "other/project"])
        self.assertEqual(self.audit()["never"]["verdict"], "new")

    def test_an_updated_folder_does_not_make_a_long_described_skill_look_new(self):
        self.skill("updated")  # its folder dates from today
        self.describe("updated", days_ago=20)
        self.assertEqual(self.audit()["updated"]["verdict"], "unused")

    def test_idle_skill_is_not_offered_until_agents_have_had_the_chance_to_choose_it(self):
        self.skill("hidden")
        self.skill("lapsed")
        self.log(self.home / "session-state", "one", [self.use("lapsed", 90)])
        self.describe("hidden", days=13)
        for number in range(20):  # a burst of sessions on one day is one chance, not twenty
            self.log(self.home / "session-state", f"burst-{number}", [self.prompt(
                "<skill><name>hidden</name><description>Test.</description></skill>", 1)])
        self.describe("lapsed", days_ago=100)  # described often, but only before its last use
        rows = self.audit("--grace", "0")
        self.assertEqual({row["verdict"] for row in rows.values()}, {"unproven"})
        self.assertEqual((rows["hidden"]["described"], rows["lapsed"]["described"]), ({"Copilot CLI": 13}, {}))
        self.assertNotIn("ARCHIVE", self.report)
        self.assertNotIn("REVIEW", self.report)

    def test_skills_reached_from_one_worth_keeping_are_not_offered_for_archive(self):
        self.skill("parent", "REQUIRED: Use tools:helper, then deploy.prod. See [loop](../loop) or skills/hammer.")
        for name in ("deploy.prod", "loop", "hammer"):
            self.skill(name)
        self.skill("helper", "See [base](../base/SKILL.md).", listed_as="tools:helper")
        self.skill("base", "Return to `parent` or the helper skill.")
        self.skill("orphan", "A parent of three; not a reference.")
        self.skill("sleeper", "Run /orphan.")
        self.log(self.home / "session-state", "one", [self.use("parent", 1)])
        self.describe("base", "orphan")  # helper stays unproven, and must still pass protection on
        rows = self.audit("--grace", "0")
        self.assertEqual({name: row["needed_by"] for name, row in rows.items()},
                         {"parent": [], "tools:helper": ["parent", "base"], "base": ["tools:helper"],
                          "deploy.prod": ["parent"], "loop": ["parent"], "hammer": ["parent"],
                          "orphan": [], "sleeper": []})
        self.assertEqual(rows["base"]["verdict"], "protected")
        offered = self.report.split("ARCHIVE")[1]
        self.assertRegex(offered, "orphan .*named by 1: sleeper")
        self.assertNotIn("base", offered)
        self.assertIn("5 protected", offered)

    def test_common_ways_of_writing_a_skill_name_protect_it(self):
        plugin = self.root / "plugins/tools/skills"
        self.skill("deploy", root=plugin, listed_as="tools:deploy", source="plugin")
        forms = {"lint": "invoke the **lint** skill", "plan": 'the "plan" skill', "review": "[review] skill",
                 "tidy": 'Run with skill: "tidy"', "check": "the check skills",
                 "note": "the _note_ skill", "tools:deploy": "Run /agency-tools-deploy."}
        for name in forms:
            if ":" not in name:
                self.skill(name)
        self.skill("parent", "\n\n".join(forms.values()) + "\n\nA **common** word.")
        self.skill("common")
        self.log(self.home / "session-state", "one", [self.use("parent", 1)])
        rows = self.audit("--grace", "0")
        self.assertEqual({name for name, row in rows.items() if row["needed_by"]}, set(forms))

    def test_a_scout_load_counts_for_the_plugin_skill_it_names_not_a_similar_one(self):
        self.skill("plan", root=self.root / "plugins/tools/skills", listed_as="tools:plan", source="plugin")
        self.skill("tools-plan")
        day = dt.date.today() - dt.timedelta(days=1)
        self.log(self.scout, "one", [{"type": "tool.execution_start", "timestamp": f"{day}T12:00:00Z", "data": {
            "toolName": "m_get_skill", "arguments": {"name": "agency-tools-plan"}}}])
        rows = self.audit("--grace", "0")
        self.assertEqual((rows["tools:plan"]["sessions"], rows["tools-plan"]["sessions"]), (1, 0))

    def test_a_name_that_fits_several_skills_protects_all_and_is_evidence_against_none(self):
        for plugin, name in (("tools", "plan"), ("a", "b-c"), ("a-b", "c")):
            self.skill(name, root=self.root / f"plugins/{plugin}/skills", listed_as=f"{plugin}:{name}", source="plugin")
        self.skill("agency-tools-plan")  # also Scout's name for tools:plan, as agency-a-b-c is for two skills
        self.describe("agency-tools-plan", "agency-a-b-c")
        rows = self.audit("--grace", "0")
        self.assertEqual({row["verdict"] for row in rows.values()}, {"unproven"})
        parent = self.skill("parent", "Run /agency-tools-plan, then /agency-a-b-c.")
        self.log(self.home / "session-state", "parent", [self.use("parent", 1)])
        rows = self.audit("--grace", "0")
        self.assertEqual({name for name, row in rows.items() if row["needed_by"]}, rows.keys() - {parent.name})
        self.log(self.home / "session-state", "one", [self.use("agency-tools-plan", 1), self.use("agency-a-b-c", 1)])
        self.assertEqual({row["verdict"] for row in self.audit("--grace", "0").values()}, {"active"})

    def test_a_load_without_a_plugin_name_counts_for_every_skill_it_could_mean(self):
        self.skill("plan")
        self.skill("plan", root=self.root / "plugins/tools/skills", listed_as="tools:plan", source="plugin")
        self.log(self.home / "session-state", "one", [self.use("tools:plan", 1)])
        self.assertEqual({name: row["sessions"] for name, row in self.audit().items()}, {"plan": 0, "tools:plan": 1})
        self.log(self.home / "session-state", "two", [self.use("plan", 1)])
        self.assertEqual({name: row["sessions"] for name, row in self.audit().items()}, {"plan": 1, "tools:plan": 2})

    def test_unreadable_session_details_do_not_stop_the_audit(self):
        self.skill("good")
        self.log(self.home / "session-state", "one", [self.use("good", 1)])
        details = self.home / "session-state/one/workspace.yaml"
        details.unlink()
        details.mkdir()  # unreadable as a file on every platform
        self.assertEqual(self.audit()["good"]["repos"], ["?"])

    def test_every_day_of_a_resumed_session_counts(self):
        self.skill("idle")
        self.skill("pushy")
        listing = "<skill><name>idle</name><description>Test.</description></skill>"
        self.log(self.home / "session-state", "resumed", [self.prompt(listing, day) for day in range(14, 0, -1)])
        for number in range(10):
            self.log(self.home / "session-state", f"load-{number}", [self.use("pushy", 1)])
        self.assertEqual(self.audit("--grace", "0")["idle"]["verdict"], "unused")
        self.assertIn("TEST", self.report)
        self.log(self.scout, "resumed", [{**self.prompt("No skills.", day), "data": {
            "content": "No skills.", "timestamp": f"{dt.date.today()}T12:00:00Z"}} for day in range(14, 0, -1)])
        self.assertEqual(self.audit("--grace", "0")["idle"]["verdict"], "unproven")
        self.assertIn("Scout: 1 session logs", self.report)
        self.assertIn("STOP: Scout", self.report)
        self.assertNotIn("TEST", self.report)

    def test_a_description_counts_only_for_the_plugin_it_names(self):
        for plugin in ("alpha", "beta"):
            self.skill("plan", root=self.root / f"plugins/{plugin}/skills", listed_as=f"{plugin}:plan", source="plugin")
        self.describe("alpha:plan")
        rows = self.audit("--grace", "0")
        self.assertEqual((rows["alpha:plan"]["verdict"], rows["beta:plan"]["verdict"]), ("unused", "unproven"))
        self.describe("plan")  # either plugin's
        self.assertEqual(self.audit("--grace", "0")["beta:plan"]["verdict"], "unproven")
        self.skill("solo")
        self.describe("removed-plugin:solo")  # another skill, no longer installed
        self.assertEqual(self.audit("--grace", "0")["solo"]["verdict"], "unproven")
        self.inventory.pop()
        self.log(self.home / "session-state", "one", [self.use("plan", 1)])
        self.assertEqual({row["verdict"] for row in self.audit("--grace", "0").values()}, {"active"})

    def test_a_skill_protects_its_namesake_in_another_plugin(self):
        for plugin, body in (("alpha", "Then run beta:plan."), ("beta", "")):
            self.skill("plan", body, root=self.root / f"plugins/{plugin}/skills", listed_as=f"{plugin}:plan",
                       source="plugin")
        self.describe("beta:plan")
        self.log(self.home / "session-state", "one", [self.use("alpha:plan", 1)])
        rows = self.audit("--grace", "0")
        self.assertEqual((rows["alpha:plan"]["verdict"], rows["beta:plan"]["verdict"]), ("active", "protected"))
        self.assertEqual((rows["alpha:plan"]["needed_by"], rows["beta:plan"]["needed_by"]), ([], ["alpha:plan"]))

    def test_malformed_events_are_counted_and_do_not_hide_later_ones(self):
        self.skill("good")
        today = dt.date.today().isoformat()
        call = lambda arguments: {"type": "tool.execution_start", "timestamp": f"{today}T12:00:00Z",
                                  "data": {"toolName": "m_get_skill", "arguments": arguments}}
        bad = [call("{not json"), call('["good"]'), call({"name": 7}), call({"name": ""}),
               ["skill.invoked", "m_get_skill"],
               {**self.use("good", 1), "timestamp": "yesterday"}, {**self.use("good", 1), "data": None}]
        renamed = {**self.use("good", 1), "type": "skill.started"}
        self.log(self.scout, "one", [*bad, renamed, call('{"name": "good"}')])
        with (self.scout / "one/events.jsonl").open("a") as log:
            log.write('{"type": "skill.invoked", "da')
        self.assertEqual(self.audit()["good"]["sessions"], 1)
        self.assertIn("8 unreadable events", self.report)
        self.assertIn("new kinds of skill event: skill.started", self.report)

    def test_a_load_with_an_unreadable_size_still_counts_as_use(self):
        self.skill("good")
        sizes = ("unknown", float("inf"), None, [1])
        for number, size in enumerate(sizes):
            event = self.use("good", 1)
            event["data"]["contentLength"] = size
            self.log(self.home / "session-state", f"size-{number}", [event])
        self.assertEqual(self.audit()["good"]["sessions"], len(sizes))

    def test_names_without_a_description_are_not_evidence(self):
        self.skill("helper")
        today = dt.date.today().isoformat()
        prompt = ("<tool><name>helper</name><description>A tool.</description></tool>\n- **/helper**\n"
                  "<skill><name>helper</name><description></description></skill>\n"
                  "Additional skills available (invoke by name): helper")
        for number in range(20):
            self.log(self.home / "session-state", f"named-{number}", [{
                "type": "system.message", "timestamp": f"{today}T12:00:00Z", "data": {"content": prompt}}])
        self.assertEqual(self.audit("--grace", "0")["helper"]["described"], {})

    def test_plugin_and_scout_names_count_toward_the_same_skill(self):
        self.skill("ce-plan", listed_as="compound-engineering:ce-plan")
        today = dt.date.today().isoformat()
        self.log(self.home / "session-state", "one", [self.use("ce-plan", 1, "user-invoked")])
        self.log(self.scout, "two", [{
            "type": "tool.execution_start", "timestamp": f"{today}T12:00:00Z",
            "data": {"toolName": "m_get_skill",
                     "arguments": {"name": "agency-compound-engineering-ce-plan"}}}])
        row = self.audit()["compound-engineering:ce-plan"]
        self.assertEqual((row["sessions"], row["asked"]), (2, 1))

    def test_nothing_is_suggested_once_an_app_in_use_stops_logging_loads(self):
        self.skill("daily", "Uses `helper`.")
        self.skill("helper")
        self.log(self.home / "session-state", "before", [self.use("daily", 90)])
        self.describe("daily", "helper", loads=False)  # e.g. an update renamed the load event
        rows = self.audit("--grace", "0")
        self.assertEqual({row["verdict"] for row in rows.values()}, {"unproven"})
        self.assertIn("STOP: Copilot CLI", self.report)
        self.assertNotIn("ARCHIVE", self.report)
        self.log(self.home / "session-state", "after", [self.use("daily", 0)])
        for number in range(14):  # Scout in use, with neither listings nor loads that can be read
            day = dt.date.today() - dt.timedelta(days=number)
            self.log(self.scout, f"changed-{number}", [])
            (self.scout / f"changed-{number}/events.jsonl").write_text(  # spaced differently, older date last
                f'{{"type" : "session.start", "timestamp" : "{day}T12:00:00Z", '
                '"data" : {"timestamp" : "2020-01-01T12:00:00Z"}}\n')
        self.audit("--grace", "0")
        self.assertNotIn("STOP: Copilot CLI", self.report)
        self.assertIn("STOP: Scout", self.report)
        self.assertEqual(self.audit("--grace", "0", "--scout-sessions", "none")["daily"]["verdict"], "active")
        self.assertNotIn("STOP", self.report)

    def test_scout_descriptions_count_for_the_exact_skill_and_a_disabled_one_is_left_alone(self):
        self.skill("ado", root=self.home / "installed-plugins/market/tools/skills", source="plugin")
        self.skill("plan")
        self.skill("off")
        self.inventory[-1]["enabled"] = False
        prompt = "- **/agency-tools-ado**: Azure DevOps.\n- **/agency-tools-sprint-plan**: Plan.\n- **/off**: Off.\n"
        for number in range(14):
            self.log(self.scout, f"shown-{number}", [self.use("some-other-skill", 1), self.prompt(prompt, number)])
        rows = self.audit("--grace", "0")
        self.assertEqual({name: row["verdict"] for name, row in rows.items()},
                         {"ado": "unused", "plan": "unproven", "off": "disabled"})
        self.assertIn("described on 14 days in Scout; plugin", self.report)
        self.assertNotIn("  off ", self.report)

    def test_a_skill_loaded_often_but_rarely_asked_for_is_put_up_for_testing(self):
        self.skill("pushy")
        self.skill("wanted")
        self.skill("scouted")
        for number in range(10):
            self.log(self.home / "session-state", f"load-{number}", [
                self.use("pushy", 1), self.use("wanted", 1, "user-invoked")])
            self.log(self.scout, f"load-{number}", [{  # Scout does not log who asked, so this proves nothing
                "type": "tool.execution_start", "timestamp": f"{dt.date.today()}T12:00:00Z",
                "data": {"toolName": "m_get_skill", "arguments": {"name": "scouted"}}}])
        self.audit()
        self.assertRegex(self.report.split("TEST")[1], "pushy .*10 sessions, asked for in 0")
        self.assertNotIn("wanted", self.report)
        self.assertNotIn("scouted", self.report)

    def test_kept_and_new_skills_protect_what_their_reference_files_name(self):
        for name in ("kept", "fresh"):
            folder = self.skill(name)
            (folder / "references").mkdir()
            (folder / "references/steps.md").write_text(f"Load the `{name}-helper` skill.")
            self.skill(f"{name}-helper")
            self.describe(f"{name}-helper")
        self.run_script("keep", "kept")
        self.log(self.home / "session-state", "one", [self.use("fresh-helper", 90)])
        rows = self.audit()  # everything was installed just now; only fresh-helper has old use
        self.assertEqual(rows["fresh"]["verdict"], "new")
        self.assertEqual(rows["fresh-helper"]["needed_by"], ["fresh"])
        self.assertEqual(rows["kept-helper"]["needed_by"], [])  # new, so it needs no protection
        self.assertEqual(self.audit("--grace", "0")["kept-helper"]["needed_by"], ["kept"])

    def test_documents_in_a_linked_folder_protect_what_they_name(self):
        parent, docs = self.skill("parent"), self.root / "docs"
        docs.mkdir()
        (docs / "more.md").write_text("Then run /helper.")
        (parent / "references").symlink_to(docs, target_is_directory=True)
        (docs / "back").symlink_to(parent, target_is_directory=True)  # a loop
        self.skill("helper")
        self.describe("helper")
        self.log(self.home / "session-state", "one", [self.use("parent", 1)])
        self.assertEqual(self.audit("--grace", "0")["helper"]["needed_by"], ["parent"])

    def test_nothing_is_suggested_while_a_skill_worth_keeping_has_an_unreadable_document(self):
        parent, idle = self.skill("parent"), self.skill("idle")
        self.describe("idle")
        self.log(self.home / "session-state", "one", [self.use("parent", 1)])
        (parent / "gone.md").symlink_to("no-such-file")  # nothing there for an agent to read either
        (idle / "notes.md").symlink_to("notes.md")  # a link to itself: there, but unreadable on every platform
        self.assertEqual(self.audit("--grace", "0")["idle"]["verdict"], "unused")
        self.assertNotIn("STOP", self.report)
        (parent / "notes.md").symlink_to("notes.md")
        self.assertEqual(self.audit("--grace", "0")["idle"]["verdict"], "unproven")
        self.assertRegex(self.report, r"STOP: .*parent.*notes\.md")
        self.assertNotIn("ARCHIVE", self.report)
        (parent / "notes.md").unlink()
        (parent / "references").symlink_to("references", target_is_directory=True)
        self.assertEqual(self.audit("--grace", "0")["idle"]["verdict"], "unproven")
        self.assertRegex(self.report, r"STOP: .*parent.*references")
        self.assertNotIn("ARCHIVE", self.report)

    def test_what_archive_would_do_to_each_copy_is_pointed_out(self):
        self.skill("Twin")
        self.skill("Twin", root=self.agents)
        self.inventory.pop()  # the CLI lists one of them
        self.skill("Shared")
        self.skill("shared", root=self.home / "installed-plugins/market/tools/skills")
        self.inventory.pop()
        self.skill("elsewhere", root=self.root / "project/.github/skills", source="custom")
        self.describe("Twin", "Shared", "elsewhere")
        self.audit("--grace", "0")
        self.assertRegex(self.report, "Twin .*in both personal folders")
        self.assertRegex(self.report, "Shared .*a plugin has it too")
        self.assertRegex(self.report, "elsewhere .*outside the personal folders, in .*project/.github/skills")

    def test_inventory_comes_from_the_audited_home_and_failures_are_explained(self):
        tools = self.root / "bin"
        tools.mkdir()
        self.home.mkdir()
        cli = tools / "copilot"
        path = f"os.environ.update(PATH={str(tools)!r} + os.pathsep + os.environ['PATH'], COPILOT_HOME='/other')"
        listing = json.dumps([{"name": "one", "source": "personal-copilot", "path": "/x", "enabled": True}])
        for script, code, expected in (
                (f"[ \"$COPILOT_HOME\" = '{self.home}' ] || exit 3\necho '{listing}'\n"
                 "echo '  • /y/SKILL.md: too long' >&2", 0, "/y/SKILL.md: too long"),
                ("echo Welcome", 1, "copilot skill list"), ("exit 4", 1, "copilot skill list")):
            with self.subTest(expected=expected, script=script):
                cli.write_text(f"#!/bin/sh\n{script}\n")
                cli.chmod(0o755)
                result = self.run_script("audit", "--scout-sessions", str(self.scout), patch=path)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(expected, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                relative = self.run_script("--home", self.home.name, "audit", "--scout-sessions", str(self.scout),
                                           patch=f"{path}\nos.chdir({str(self.root)!r})")
                self.assertEqual((relative.returncode, relative.stdout), (code, result.stdout), relative.stderr)

    def test_kept_and_built_in_skills_are_never_offered(self):
        self.skill("incident")
        self.skill("shipped", source="builtin")
        self.assertEqual(self.run_script("keep", "incident", "incidnt").returncode, 0)
        self.describe("incident", "shipped")
        self.assertEqual({row["verdict"] for row in self.audit("--grace", "0").values()}, {"keep"})
        self.assertIn("not installed: incidnt", self.report)

    def test_archive_and_restore_move_the_link_and_leave_its_target(self):
        target = self.skill("linked", root=self.root / "clone")
        link = self.home / "skills/linked"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        self.assertEqual(self.run_script("archive", "linked").returncode, 0)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((target / "SKILL.md").exists())
        self.assertEqual(self.run_script("restore", "--all").returncode, 0)
        self.assertEqual(link.readlink(), target)

    def test_same_name_in_both_personal_folders_round_trips(self):
        first, second = self.skill("twin", "one"), self.skill("twin", "two", root=self.agents)
        before = [(path / "SKILL.md").read_text() for path in (first, second)]
        self.assertEqual(self.run_script("archive", "twin").returncode, 0)
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(self.run_script("restore", "twin").returncode, 0)
        self.assertEqual([(path / "SKILL.md").read_text() for path in (first, second)], before)

    def test_names_that_are_not_direct_skill_folders_are_refused(self):
        self.skill("inner", root=self.root / "elsewhere")
        (self.home / "skills/plain").mkdir(parents=True)
        (self.home / "skills/group").symlink_to(self.root / "elsewhere")
        (self.home / "config.json").write_text("{}")
        before = sorted(self.root.rglob("*"))
        for name in ("../config.json", str(self.home / "config.json"), "", ".", "..",
                     "group/inner", "group", "plain", "plain/"):
            for command in ("archive", "restore"):
                with self.subTest(name=name, command=command):
                    self.assertEqual(self.run_script(command, name).returncode, 1)
                    self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_archive_sits_beside_its_folder_so_relative_links_still_work(self):
        self.skill("linked", root=self.root / "clone")
        link = self.home / "skills/linked"
        link.parent.mkdir(parents=True)
        link.symlink_to("../../clone/linked")
        self.assertEqual(self.run_script("archive", "linked").returncode, 0)
        self.assertTrue((self.home / "skills-sync-archive/linked/SKILL.md").exists())
        self.assertEqual(self.run_script("restore", "linked").returncode, 0)
        self.assertEqual(os.readlink(link), "../../clone/linked")

    def test_broken_link_can_be_archived(self):
        link = self.home / "skills/broken"
        link.parent.mkdir(parents=True)
        link.symlink_to("../gone")
        self.assertEqual(self.run_script("archive", "broken").returncode, 0)
        self.assertFalse(os.path.lexists(link))

    def test_a_crash_around_a_move_leaves_nothing_lost_or_untracked(self):
        source = self.skill("one")
        crash = {"before": "tool.rename_new = lambda *a: os._exit(9)",
                 "after": "real = tool.rename_new\ntool.rename_new = lambda *a: (real(*a), os._exit(9))"}
        for command, undo, start in (("archive", "restore", True), ("restore", "archive", False)):
            for moment, patch in crash.items():
                with self.subTest(command=command, moment=moment):
                    self.assertEqual(self.run_script(command, "one", patch=patch).returncode, 9)
                    in_place = start if moment == "before" else not start
                    self.assertEqual(source.exists(), in_place)
                    self.assertEqual("one" in self.run_script("archived").stdout, not in_place)
                    retry = command if moment == "before" else undo
                    self.assertEqual(self.run_script(retry, "one").returncode, 0)
                    if moment == "before":
                        self.run_script(undo, "one")
                    self.assertEqual(source.exists(), start)
            self.run_script(command, "one")

    def test_a_failed_move_is_reported_and_the_rest_continue(self):
        first, second = self.skill("one"), self.skill("two")
        patch = ("real = tool.rename_new\n"
                 "def rename(source, target):\n"
                 "    if source.name == 'one': raise OSError(18, 'Cross-device link')\n"
                 "    real(source, target)\n"
                 "tool.rename_new = rename")
        result = self.run_script("archive", "one", "two", patch=patch)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Cross-device link", result.stdout)
        self.assertEqual((first.exists(), second.exists()), (True, False))

    def test_a_skill_reinstalled_during_a_restore_is_not_replaced(self):
        for kind in ("link", "folder"):
            for arrival in ("os.symlink('new', target)", "os.mkdir(target)"):
                with self.subTest(kind=kind, arrival=arrival):
                    source = self.home / "skills" / f"{kind}-{'link' if 'sym' in arrival else 'folder'}"
                    source.parent.mkdir(parents=True, exist_ok=True)
                    if kind == "link":
                        source.symlink_to("old")
                    else:
                        self.skill(source.name)
                    self.assertEqual(self.run_script("archive", source.name).returncode, 0)
                    result = self.run_script("restore", source.name, patch=(
                        "real = tool.rename_new\n"
                        f"tool.rename_new = lambda source, target: ({arrival}, real(source, target))"))
                    self.assertEqual(result.returncode, 1)
                    if "sym" in arrival:
                        self.assertEqual(os.readlink(source), "new")
                    else:
                        self.assertEqual(os.listdir(source), [])
                    self.assertIn(source.name, self.run_script("archived").stdout)

    def test_an_archived_skill_stays_restorable_when_it_no_longer_looks_like_one(self):
        folder = self.home / "skills/shared"
        folder.mkdir(parents=True)
        (self.home / "skills/template.md").write_text("Shared entry point.")
        (folder / "SKILL.md").symlink_to("../template.md")  # broken once the folder moves
        self.assertEqual(self.run_script("archive", "shared").returncode, 0)
        self.assertIn("shared", self.run_script("archived").stdout)
        self.assertEqual(self.run_script("restore", "--all").returncode, 0)
        self.assertTrue((folder / "SKILL.md").exists())

    def test_an_archive_that_is_someone_elses_folder_is_refused(self):
        self.skill("theirs", root=self.agents)
        (self.home / "skills").mkdir(parents=True)
        archive = self.home / "skills-sync-archive"
        archive.symlink_to(self.agents)
        self.assertNotEqual(self.run_script("restore", "--all").returncode, 0)
        archive.unlink()
        for place in (archive, archive / "nested"):
            place.parent.mkdir(exist_ok=True)
            self.agents.rename(place)
            self.agents.symlink_to(place)
            self.assertNotEqual(self.run_script("restore", "--all").returncode, 0)
            self.agents.unlink()
            place.rename(self.agents)
        self.assertEqual(os.listdir(self.home / "skills"), [])

    def test_keep_list_edited_by_hand_is_added_to(self):
        self.home.mkdir()
        (self.home / "skills-keep.txt").write_text("incident")  # no final newline
        self.assertEqual(self.run_script("keep", "other").returncode, 0)
        self.skill("incident")
        self.skill("other")
        self.assertEqual({row["verdict"] for row in self.audit("--grace", "0").values()}, {"keep"})

    def test_restore_does_not_overwrite_a_reinstalled_skill(self):
        self.skill("again", "old")
        self.run_script("archive", "again")
        replacement = self.skill("again", "new") / "SKILL.md"
        self.assertEqual(self.run_script("restore", "again").returncode, 1)
        self.assertIn("new", replacement.read_text())
        self.assertIn("again", self.run_script("archived").stdout)

    def test_unknown_or_plugin_skill_is_reported_not_moved(self):
        result = self.run_script("archive", "missing")
        self.assertEqual(result.returncode, 1)
        self.assertIn("copilot skill disable", result.stdout)

    def test_a_restore_that_does_nothing_says_so(self):
        for arguments in ([], ["--all"]):
            self.assertIn("nothing to restore", self.run_script("restore", *arguments).stdout)

    def test_empty_repository_metadata_falls_back_to_git_root_and_scout_none_opts_out(self):
        self.skill("good")
        self.log(self.home / "session-state", "one", [self.use("good", 1)])
        (self.home / "session-state/one/workspace.yaml").write_text(
            "repository:\ngit_root: /work/real-repo\n", encoding="utf-8"
        )
        # Even if a local directory named 'none' exists with Scout logs, --scout-sessions none excludes it
        fake_none = self.root / "none"
        self.log(fake_none, "s1", [self.prompt("No skills.", 1)])
        rows = self.audit("--scout-sessions", "none")
        self.assertEqual(rows["good"]["repos"], ["/work/real-repo"])
        self.assertNotIn("STOP: Scout", self.report)


if __name__ == "__main__":
    unittest.main()
