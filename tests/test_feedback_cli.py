"""Run the workflow commands as the Actions runner does, against a local HTTP server."""

import http.server
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/helpers")]

from feedback_fixture import OWNER, FakeGitHub  # noqa: E402
from scripts.feedback_loop import report  # noqa: E402

EXAMPLE = (ROOT / "tests/fixtures/feedback/report.md").read_text()
GITHUB = ROOT / ".github"
WORKFLOWS = [GITHUB / "workflows/feedback-triage.yml", GITHUB / "workflows/feedback-review.yml"]
FORMS = {"bug": "bug.yml", "improvement": "improvement.yml", "feedback": "skill-feedback.yml"}


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.hub = hub = FakeGitHub()
        self.tokens = tokens = set()

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_request(self):
                length = int(self.headers.get("Content-Length") or 0)
                tokens.add(self.headers["Authorization"])
                status, result = hub.send(self.command, self.path, json.loads(self.rfile.read(length)) if length else None)
                body = json.dumps(result if status < 400 else {"message": "SERVER-TEXT"}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PATCH = do_DELETE = handle_request

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def run_command(self, *args, event=None, text=None):
        path = self.folder / "event.json"
        path.write_text(json.dumps(event))
        env = {"PATH": os.environ["PATH"], "GITHUB_TOKEN": "test-token", "GITHUB_REPOSITORY": "octo/skills",
               "GITHUB_REPOSITORY_OWNER": OWNER, "GITHUB_API_URL": self.url, "GITHUB_EVENT_PATH": str(path)}
        return subprocess.run([sys.executable, "-B", "-m", "scripts.feedback_loop", *args], cwd=ROOT, env=env,
                              input=text, text=True, capture_output=True, timeout=60)

    def test_report_goes_through_the_loop(self):
        number = self.hub.issue(EXAMPLE, created="2026-12-01T00:00:00Z")
        event = {"action": "opened", "issue": {"number": number, "title": "$(id)", "body": "stale event text"}}
        self.assertEqual(self.run_command("triage", event=event).returncode, 0)
        self.assertIn("status:proposed", self.hub.names(number))
        command = re.search(r"sim-factory approve [0-9a-f]{64}", self.hub.bot_comments(number)[0])[0]
        self.hub.comment(number, command, OWNER)
        self.hub.remaining = 200
        self.run_command("triage", event={**event, "comment": {"body": "$(id)"}})
        self.assertLess(self.hub.remaining, 200)
        self.hub.remaining = 1000
        self.assertIn("status:approved", self.hub.names(number))
        self.hub.pull(f"Report: #{number}\nRegression-test: tests/test_feedback_cli.py")
        self.assertEqual(self.run_command("weekly").returncode, 0)
        self.assertIn("status:verifying", self.hub.names(number))
        tracking = self.hub.issues[max(self.hub.issues)]["body"]
        self.assertIn("`tests/test_feedback_cli.py`", tracking)
        self.assertEqual(self.tokens, {"Bearer test-token"})

    def test_only_a_test_module_counts_as_a_regression_test(self):
        for path, expected in (("tests/fixtures/feedback/report.md", "missing"), ("tests/skill_scenarios.json", "missing"),
                               ("tests/helpers/feedback_fixture.py", "missing"),
                               ("tests/browser/canvas.test.mjs", "`tests/browser/canvas.test.mjs`"),
                               ("tests/test_game_lab.py::GameLab::test_x", "`tests/test_game_lab.py`")):
            with self.subTest(path=path):
                self.hub.issues.clear()
                self.hub.pulls.clear()
                number = self.hub.issue(EXAMPLE)
                self.hub.comment(number, f"sim-factory approve {report.revision(number, 'Wrong summary', EXAMPLE)}", OWNER)
                self.hub.pull(f"Report: #{number}\nRegression-test: {path}")
                self.assertEqual(self.run_command("weekly").returncode, 0)
                self.assertIn(f"| #{number} | #90 | {expected} |", self.hub.issues[max(self.hub.issues)]["body"])

    def test_an_event_without_a_plain_issue_number_is_refused(self):
        for event in ({}, {"issue": {"number": "1/../../x"}}, {"issue": {"number": True}}, {"issue": {"number": -1}}, []):
            with self.subTest(event=event):
                result = self.run_command("triage", event=event)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.hub.writes, [])

    def test_edits_of_a_closed_approved_issue_use_no_requests(self):
        number = self.hub.issue(EXAMPLE, state="closed", labels=["status:approved"])
        result = self.run_command("triage", event={"action": "edited", "issue": self.hub.issues[number]})
        self.assertEqual((result.returncode, self.hub.remaining), (0, 1000))

    def test_a_failed_request_fails_the_run_without_printing_the_response(self):
        number = self.hub.issue(EXAMPLE)
        self.hub.failing.add(number)
        result = self.run_command("triage", event={"issue": {"number": number}})
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("SERVER-TEXT", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_check_reads_a_report_offline(self):
        self.assertEqual(self.run_command("check", "-", text=EXAMPLE).returncode, 0)
        secret = "ghp_" + "a1B2" * 9
        for text, expected in ((EXAMPLE.replace("Wrong result", "CANARY"), "Severity"),
                               (EXAMPLE.replace("macOS 15", secret), "GitHub token"), ("CANARY", "Report format")):
            result = self.run_command("check", "-", text=text)
            self.assertEqual(result.returncode, 1)
            self.assertIn(expected, result.stdout)
            self.assertNotIn("CANARY", result.stdout)
            self.assertNotIn(secret, result.stdout)
        self.assertEqual(self.tokens, set())

    def test_check_explains_a_file_that_it_cannot_read(self):
        binary = self.folder / "report.md"
        binary.write_bytes(b"\xff\xfe\x00")
        for path in (binary, self.folder / "absent.md", self.folder):
            with self.subTest(path=path.name):
                result = self.run_command("check", str(path))
                self.assertEqual(result.returncode, 1)
                self.assertIn("could not read the report", result.stderr)
                self.assertNotIn("Traceback", result.stderr)


class WorkflowSafetyTests(unittest.TestCase):
    """These checks fail when a later edit gives issue text or the token more power."""

    def test_no_run_step_contains_an_expression(self):
        for path in WORKFLOWS:
            runs = re.findall(r"^[ -]*run:(.*(?:\n(?: {10,}.*|))*)", path.read_text(), re.M)
            self.assertTrue(runs)
            for text in runs:
                self.assertNotIn("${{", text)

    def test_triggers_permissions_and_actions_stay_minimal(self):
        for path in WORKFLOWS:
            with self.subTest(path=path.name):
                text = path.read_text()
                self.assertNotRegex(text, r"pull_request_target|workflow_run|secrets\.|secrets:|head_ref|\bref:")
                self.assertIn("\npermissions: {}\n", text)
                block = text.split("    permissions:\n")
                self.assertEqual(len(block), 2)
                granted = set(re.findall(r"^ {6}(\S+ \S+)", re.match(r"(?: {6}\S.*\n)+", block[1])[0], re.M))
                self.assertEqual(granted, {"contents: read", "issues: write", "pull-requests: read"})
                for used in re.findall(r"uses: *(\S+)", text):
                    self.assertRegex(used, r"@[0-9a-f]{40}$")
                self.assertIn("persist-credentials: false", text)
                self.assertIn("timeout-minutes:", text)
                self.assertIn("concurrency:", text)


class FormTests(unittest.TestCase):
    def fields(self, name):
        text = (GITHUB / "ISSUE_TEMPLATE" / name).read_text()
        blocks = re.split(r"^  - type: ", text, flags=re.M)[1:]
        return {re.search(r"^      label: (.+)$", block, re.M)[1]: block for block in blocks
                if not block.startswith("markdown")}

    def test_each_form_makes_a_valid_report(self):
        skills = {path.parent.name for path in ROOT.glob("skills/*/SKILL.md")}
        for kind, name in FORMS.items():
            with self.subTest(form=name):
                fields = self.fields(name)
                parts = []
                for label, block in fields.items():
                    options = re.findall(r"^        - (?:label: )?(.+)$", block, re.M)
                    value = "Text"
                    if block.startswith("dropdown"):
                        value = options[0]
                    elif block.startswith("checkboxes"):
                        value = f"- [X] {options[0]}"
                    elif "required: true" not in block:
                        value = "_No response_"
                    parts.append(f"### {label}\n\n{value}")
                found = report.parse("\n\n".join(parts), skills)
                self.assertEqual((found.problems, found.kind), ([], kind))

    def test_each_form_lists_each_skill(self):
        expected = {path.parent.name for path in ROOT.glob("skills/*/SKILL.md")}
        expected |= {path.name for path in ROOT.glob("extensions/*") if path.is_dir()} | {"repository"}
        for name in FORMS.values():
            with self.subTest(form=name):
                options = re.findall(r"^        - (.+)$", self.fields(name)["Skill"], re.M)
                self.assertEqual(set(options), expected, f"Correct the Skill list in .github/ISSUE_TEMPLATE/{name}")


if __name__ == "__main__":
    unittest.main()
