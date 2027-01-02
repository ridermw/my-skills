"""Opt-in offline CLI replay: SIM_LAB_BROWSER=1 with the skill's browser prerequisites."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(os.getenv("SIM_LAB_BROWSER") == "1", "opt-in Playwright integration")
class OvernightReplay(unittest.TestCase):
    def test_page_that_looks_for_the_old_step_function_opens_its_lab_mode(self):
        script = Path(__file__).resolve().parents[1] / "skills/sim-lab/scripts/sim_lab.py"
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "play.html").write_text("""<!doctype html><body>Play<script>
                for (const name of ['__simLabStep', '__gameLabStep'])
                    if (!(name in window)) throw new Error(name + ' is absent');
                if (window.__gameLabStep !== window.__simLabStep) throw new Error('two clocks');
                </script>""")
            proc = subprocess.run([sys.executable, "-B", str(script), "capture", "check", "--target", "play.html"],
                                  cwd=tmp, text=True, capture_output=True, timeout=90)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["pageErrors"], [])

    def test_eight_hours_in_fresh_cli_processes(self):
        scripts = Path(__file__).resolve().parents[1] / "skills/sim-lab/scripts"
        if os.getenv("SIM_LAB_REPLAY_OUT"):
            root = Path(os.environ["SIM_LAB_REPLAY_OUT"]).resolve()
            root.mkdir()
        else:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            root = Path(tmp.name)
        start = datetime(2027, 1, 1, 23, tzinfo=timezone(timedelta(hours=-8)))
        play = root / "play.html"
        lab = root / ".sim-lab"
        models = {"Gameplay": "GPT-5.4", "Art direction": "Claude Opus 4.6", "Engineering": "Gemini 3.1 Pro"}
        reviewers = [f"{role} ({model})" for role, model in models.items()]

        def cli(minutes, *args, code=0):
            stamp = (start + timedelta(minutes=minutes)).isoformat()
            runner = ("import sys; from datetime import datetime; sys.path.insert(0, sys.argv[1]); "
                      "import sim_lab; now = datetime.fromisoformat(sys.argv[2]); "
                      "sys.exit(sim_lab.main(sys.argv[3:], clock=lambda: now))")
            proc = subprocess.run([sys.executable, "-B", "-c", runner, str(scripts), stamp, *args],
                                  cwd=root, text=True, capture_output=True, timeout=90)
            self.assertEqual(proc.returncode, code, (args, proc.stderr, proc.stdout))
            return json.loads(proc.stdout)

        def run(minutes, name, color, score, slow=False):
            play.write_text(f"""<!doctype html><style>body{{background:linear-gradient(120deg,{color},white)}}</style>
                <button onclick="this.textContent='Moved'">Move</button>
                <script>function tick(){{const t=performance.now();while(performance.now()-t<{80 if slow else 0}){{}}
                requestAnimationFrame(tick)}} tick()</script>""")
            gate = cli(minutes, "run", name, code=int(slow))
            self.assertEqual(gate["passed"], not slow)
            if slow:
                self.assertGreater(gate["timing"]["p95Ms"], 50)
            return cli(minutes, "score", name, "--scores", json.dumps({key: [score] for key in reviewers}),
                       "--evidence", json.dumps({key: "Synthetic fixture" for key in reviewers}),
                       "--disclosure", "Synthetic fixture, not actual reviewers")

        def keep(minutes, name):
            shutil.copyfile(play, root / (name + ".html"))
            return cli(minutes, "keep", name, "--artifact", name + ".html", "--reason", "fixture input passed")

        def campaign(minutes, name):
            cli(minutes, "campaign", "start", name, "--objective", name, "--hypothesis", "try " + name,
                "--targets", "fun", "--impact", "faster response", "--estimate", "1h")

        cli(0, "init", "--target", "play.html", "--test-cmd",
            f'"{sys.executable}" -c "assert b\'Move\' in open(\'play.html\',\'rb\').read()"')
        path = lab / "config.json"
        config = json.loads(path.read_text())
        config.update(maxRounds=4, fixedStepMs=0, timingFrames=15, maxMedianMs=35, maxP95Ms=50,
                      shots=[{"name": "move", "actions": [{"click": "button"}, {"waitForSelector": "text=Moved"}]}])
        path.write_text(json.dumps(config))
        cli(0, "session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "fun")
        run(5, "baseline", "navy", 4)
        keep(10, "baseline")
        campaign(15, "movement")
        run(60, "responsive", "teal", 6)
        keep(65, "responsive")
        run(110, "flat1", "teal", 6)
        plateau = run(180, "flat2", "teal", 6)
        self.assertEqual(plateau["decision"], "pivot_objective")
        cli(180, "campaign", "end", "--outcome", "completed", "--reason", "movement plateau")
        campaign(185, "navigation")
        rejected = run(210, "slow", "maroon", 10, slow=True)
        self.assertEqual(rejected["decision"], "investigate_regression")
        self.assertEqual(rejected["integrated"], "responsive")
        run(310, "waypoints", "indigo", 8)
        self.assertEqual(keep(315, "waypoints")["integrated"], "waypoints")
        cli(400, "campaign", "end", "--outcome", "completed", "--reason", "input route tested")
        self.assertEqual(cli(408, "session", "resume")["decision"], "begin_finalization")
        cli(425, "session", "verify")
        cli(465, "prune", "--keep-last", "1")
        cli(479, "session", "finish", "--reason", "completed", "--evidence", "Synthetic offline replay")
        cli(480, "pack")
        out = lab / "showcase"
        report = json.loads((out / "morning.json").read_text())
        self.assertEqual(report["completed"], 2)
        self.assertEqual(report["categoryDelta"], {"fun": 4})
        review = report["candidates"]["waypoints"]["review"]
        page = (out / "Start.html").read_text()
        for key in reviewers:
            self.assertIn(key, review["evidence"])
            self.assertIn(key, review["reviewerMeans"])
        self.assertIn("Synthetic fixture, not actual reviewers", page)
        for section in ("Reviewer evidence", "Council scores"):
            table = page.split(f"<h2>{section}</h2>", 1)[1].split("</table>", 1)[0]
            for role, model in models.items():
                self.assertIn(f'<strong>{role}</strong> <span class="muted">({model})</span>', table)
        self.assertEqual(report["finalizationSeconds"], 4260)
        self.assertTrue((out / "move-before.jpg").is_file())
        self.assertTrue((out / "move-after.jpg").is_file())
        self.assertIn("morning.json", (out / "SHA256SUMS.txt").read_text())
