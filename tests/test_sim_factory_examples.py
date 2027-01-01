"""Run the full path in two projects that share no labels, branch names, rules or commands."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers.sim_factory_fixture import ROOT

EXAMPLES = ROOT / "skills" / "sim-factory" / "examples"


class ExampleTests(unittest.TestCase):
    def run_example(self, name):
        result = subprocess.run([sys.executable, "-B", str(EXAMPLES / "dry_run.py"), name, "--json"],
                                text=True, capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def check(self, name, *, base, prefix, commit_length, next_issue):
        steps = self.run_example(name)
        self.assertEqual(steps["select"]["selected"]["issue"], 1)
        self.assertEqual(sorted(r["exit"] for r in steps["race"].values()), [0, 3])
        self.assertEqual(steps["lateWrite"]["refused"], "claim_lost")
        self.assertTrue(steps["takeOver"]["claim"]["branch"].startswith(prefix))
        receipt = steps["receipt"]["receipt"]
        self.assertEqual((receipt["passed"], receipt["bases"][0]["ref"]), (True, base))
        self.assertEqual(len(receipt["commit"]), commit_length)
        self.assertEqual(steps["earlyReview"]["ready"], False)
        self.assertEqual((steps["review"]["ready"], steps["review"]["blockers"]), (True, []))
        self.assertEqual([b["code"] for b in steps["afterBaseMoved"]["blockers"]], ["base_moved"])
        self.assertEqual(steps["selectAfterMerge"]["selected"]["issue"], next_issue)

    def test_web_service(self):
        self.check("web-service", base="main", prefix="sim-factory/", commit_length=40, next_issue=2)

    def test_docs_site(self):
        self.check("docs-site", base="trunk", prefix="work/", commit_length=64, next_issue=2)

    def test_board_demo_shows_each_type_of_fact(self):
        with tempfile.TemporaryDirectory() as folder:
            page, markdown = Path(folder) / "board.html", Path(folder) / "board.md"
            result = subprocess.run(
                [sys.executable, "-B", str(EXAMPLES / "board_demo.py"), "--output", str(page), "--markdown",
                 str(markdown)], text=True, capture_output=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("<h2>Needs you</h2>", page.read_text(encoding="utf-8"))
            text = markdown.read_text(encoding="utf-8")
        sections = {part.partition("\n")[0]: part for part in text.split("\n## ")}
        for name, values in {
            "Needs you": ["issues/9)", "issues/10)", "pull/102)", "All sim-factory checks passed"],
            "Milestones": ["64 %", "20 %", "Complete"],
            "Flow": ["`worker-beta`, claim ends in 4", "`worker-gamma`, claim ended 3 h", "draft"],
            "Next": ["issues/7)", "waits for [#2]", "`load-runner`"],
            "Problems": ["pull/103)", "main changed after the checks", "pull/106)", "checks failed; 2 open review threads",
                         "the claim of `worker-gamma` ended 3 h"],
        }.items():
            for value in values:
                self.assertIn(value, sections[name], name)

    def test_link_check_reads_each_link_on_a_line(self):
        script = EXAMPLES / "docs-site" / "project" / "check_links.sh"
        with tempfile.TemporaryDirectory() as folder:
            pages = Path(folder) / "pages"
            pages.mkdir()
            page = pages / "index.md"
            for text, code in (("[a](index.md) [b](index.md)", 0), ("[a](absent.md) [b](index.md)", 1),
                               ("[a](index.md) [b](absent.md)", 1), ("[a](absent.md#part)", 1),
                               ("[a](index.md#part)", 0), ("[a](https://example.com/absent.md)", 0)):
                page.write_text(text + "\n")
                result = subprocess.run(["sh", str(script)], cwd=folder, capture_output=True)
                self.assertEqual(result.returncode, code, text)

    def test_examples_share_no_policy_values(self):
        web, docs = (json.loads((EXAMPLES / n / "config.json").read_text()) for n in ("web-service", "docs-site"))
        for field in ("host", "base", "account", "approvers", "checks"):
            self.assertNotEqual(web[field], docs[field], field)


if __name__ == "__main__":
    unittest.main()
