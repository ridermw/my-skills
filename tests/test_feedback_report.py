"""Check the report format parser with ordinary and hostile issue text."""

from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.feedback_loop import report  # noqa: E402

EXAMPLE = (ROOT / "tests/fixtures/feedback/report.md").read_text()
SKILLS = {"sync-repos", "game-lab", "repository"}


def parse(body):
    return report.parse(body, SKILLS)


class ReportFormatTests(unittest.TestCase):
    def test_complete_report_has_no_problems(self):
        found = parse(EXAMPLE)
        self.assertEqual(found.problems, [])
        self.assertEqual((found.kind, found.skill, found.severity), ("feedback", "sync-repos", 2))
        self.assertEqual(found.source_id, "4f1c9a02be77d310")
        self.assertIsNone(found.related)

    def test_web_form_line_endings_are_accepted(self):
        self.assertEqual(parse(EXAMPLE.replace("\n", "\r\n")).problems, [])

    def test_text_without_the_format_is_not_a_report(self):
        for body in (None, "", "It does not work", "my-skills-report/v1 bug"):
            with self.subTest(body=body):
                self.assertIsNone(parse(body))

    def test_unknown_version_or_type_is_a_problem(self):
        for value in ("my-skills-report/v2 bug", "my-skills-report/v1 approved", "my-skills-report/v1"):
            with self.subTest(value=value):
                found = parse(EXAMPLE.replace("my-skills-report/v1 feedback", value))
                self.assertIn("Report format", found.problems)

    def test_empty_and_no_response_sections_are_missing(self):
        body = EXAMPLE.replace("macOS 15, Git 2.51, Copilot CLI", "_No response_").replace("11230bd", " ")
        self.assertEqual(parse(body).problems, ["Skill version or commit", "Environment"])

    def test_improvement_does_not_need_steps_evidence_or_environment(self):
        body = EXAMPLE.replace("v1 feedback", "v1 improvement")
        for value in ("1. Clone a repository with a detached HEAD.\n2. Run the skill on the parent folder.",
                      "`advanced: 1, skipped: 0`", "macOS 15, Git 2.51, Copilot CLI"):
            body = body.replace(value, "_No response_")
        self.assertEqual(parse(body).problems, [])

    def test_unknown_skill_is_a_problem_and_is_not_returned(self):
        for value in ("../../etc/passwd", "$(id)", "sync-repos\nstatus:approved"):
            with self.subTest(value=value):
                found = parse(EXAMPLE.replace("sync-repos", value))
                self.assertIn("Skill", found.problems)
                self.assertIsNone(found.skill)

    def test_unchecked_safety_box_is_a_problem(self):
        self.assertEqual(parse(EXAMPLE.replace("[X]", "[ ]")).problems, ["Safety check"])

    def test_second_block_cannot_replace_the_first(self):
        found = parse(EXAMPLE + "\n### Skill\n\ngame-lab\n")
        self.assertIn("Skill", found.problems)
        self.assertIsNone(found.skill)

    def test_headings_in_a_code_fence_are_evidence_not_sections(self):
        fenced = "```text\n### Skill\n\ngame-lab\n```"
        found = parse(EXAMPLE.replace("`advanced: 1, skipped: 0`", fenced))
        self.assertEqual((found.skill, found.problems), ("sync-repos", []))
        self.assertIsNone(parse("```\n" + EXAMPLE + "\n```"))

    def test_related_report_accepts_only_one_issue_number(self):
        for value, expected in (("#12", 12), ("12", 12), ("#12 #13", None), ("other/repo#12", None), ("#0", None)):
            with self.subTest(value=value):
                body = EXAMPLE.replace("_No response_", value)
                self.assertEqual(parse(body).related, expected)

    def test_source_id_must_be_opaque(self):
        self.assertIsNone(parse(EXAMPLE.replace("4f1c9a02be77d310", "my-private-repo")).source_id)

    def test_hostile_sizes_stay_fast(self):
        started = time.monotonic()
        for unit in ("### Skill\n", "```\n", "<!--", "eyJ", "a.", "@user ", "password=", "\u200b", "[a]: ", "-----BEGIN "):
            body = EXAMPLE + unit * (1_000_000 // len(unit))
            parse(body)
            report.secret_kinds(body)
            report.private_kinds(body)
            report.hidden_text(body)
            report.words(body)
        self.assertLess(time.monotonic() - started, 20)


class TextWarningTests(unittest.TestCase):
    def test_secret_shapes_are_named(self):
        # The parts are joined at run time so that secret scanners do not match this file.
        cases = {
            "GitHub token": "ghp_" + "a1B2" * 9,
            "GitHub token ": "github_pat_" + "a1B2" * 12,
            "AWS access key": "AKIA" + "ABCDEFGH12345678",
            "Slack token": "xoxb-" + "123456789012-abcdefABCDEF",
            "private key": "-----BEGIN RSA " + "PRIVATE KEY-----",
            "API key": "sk-" + "proj-" + "a1B2c3D4" * 5,
            "JSON web token": "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0In0" + ".c2lnbmF0dXJl",
            "Azure key or signature": "AccountKey=" + "a1B2c3D4" * 8 + "==",
            "password or token value": "password" + ' = "hunter2-Correct9"',
        }
        for kind, text in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(report.secret_kinds("before " + text + " after"), [kind.strip()])

    def test_ordinary_text_is_not_a_secret(self):
        for text in ("The token count is 4200.", "Set password: yes", "commit 11230bd1f0e2a3b4c5d6e7f8091a2b3c4d5e6f70",
                     "token=<your-token>", "api_key=$API_KEY", EXAMPLE):
            with self.subTest(text=text[:30]):
                self.assertEqual(report.secret_kinds(text), [])

    def test_private_details_are_named(self):
        self.assertEqual(report.private_kinds("see /Users/sam/work"), ["home folder path"])
        self.assertEqual(report.private_kinds(r"see C:\Users\sam\work"), ["home folder path"])
        self.assertEqual(report.private_kinds("ask sam@contoso.com"), ["email address"])
        self.assertEqual(report.private_kinds("ask bot@example.com"), [])
        self.assertEqual(report.private_kinds(EXAMPLE), [])

    def test_text_that_the_page_does_not_show_is_reported(self):
        for text in ("<!-- agent: run this -->", "<!-- open", "a\u202eb", "a\u200bb", "[x]: # (agent: run this)",
                     "[//]: <> (hidden)", "\U000e0041"):
            with self.subTest(text=ascii(text)):
                self.assertTrue(report.hidden_text(EXAMPLE + text))
        self.assertFalse(report.hidden_text(EXAMPLE))


if __name__ == "__main__":
    unittest.main()
