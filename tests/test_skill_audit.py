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

    def skill(self, name, body="", root=None, listed_as=None):
        directory = (root or self.home / "skills") / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Test.\n---\n{body}\n")
        self.inventory.append({
            "name": listed_as or name, "source": "personal-copilot", "enabled": True,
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

    def run_script(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--home", str(self.home),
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
        rows = self.audit("--grace", "0")
        self.assertEqual({name: row["verdict"] for name, row in rows.items()},
                         {"recent": "active", "old": "stale", "never": "unused"})
        self.assertEqual(rows["old"]["repos"], ["project"])
        self.assertEqual(self.audit()["never"]["verdict"], "new")

    def test_unused_skill_named_by_an_active_skill_is_not_offered_for_archive(self):
        self.skill("parent", "Then run `helper`.")
        self.skill("helper")
        self.log(self.home / "session-state", "one", [self.use("parent", 1)])
        self.assertEqual(self.audit("--grace", "0")["helper"]["needed_by"], ["parent"])
        self.assertNotIn("ARCHIVE", self.report)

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

    def test_kept_skill_is_never_offered(self):
        self.skill("incident")
        self.assertEqual(self.run_script("keep", "incident").returncode, 0)
        self.assertEqual(self.audit("--grace", "0")["incident"]["verdict"], "keep")

    def test_archive_and_restore_move_the_link_and_leave_its_target(self):
        target = self.skill("linked", root=self.root / "clone")
        link = self.home / "skills/linked"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        self.assertEqual(self.run_script("archive", "linked").returncode, 0)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((target / "SKILL.md").exists())
        self.assertEqual(self.run_script("restore", "all").returncode, 0)
        self.assertEqual(link.readlink(), target)

    def test_same_name_in_both_personal_folders_round_trips(self):
        first, second = self.skill("twin", "one"), self.skill("twin", "two", root=self.agents)
        before = [(path / "SKILL.md").read_text() for path in (first, second)]
        self.assertEqual(self.run_script("archive", "twin").returncode, 0)
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(self.run_script("restore", "twin").returncode, 0)
        self.assertEqual([(path / "SKILL.md").read_text() for path in (first, second)], before)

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


if __name__ == "__main__":
    unittest.main()
