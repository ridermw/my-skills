"""Synthetic campaigns. No real reviewer opinions or private game data."""

from __future__ import annotations

import contextlib
import io
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/game-lab/scripts"
sys.path.insert(0, str(SCRIPTS))
import game_lab as gl

REVIEWERS = {"GPT-5.4": "input", "Claude Opus 4.6": "sheet", "Gemini 3.1 Pro": "timing"}


class Sessions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lab = self.root / "lab"
        self.target = self.root / "play.html"
        self.target.write_text("baseline")
        self.now = datetime(2027, 1, 1, 7, tzinfo=timezone.utc)
        self.cfg = gl.default_config(str(self.target), "echo test")
        gl.save_json(self.lab / "config.json", self.cfg)
        self.p95 = 17
        # Substitute only the browser and imaging dependencies; run the real gate.
        for name, func in [
            ("run_capture_cmd", self.capture), ("check_void_frames", lambda path: []),
            ("compute_diff", lambda *a: {"matchedShots": 1, "diffSheet": None}),
        ]:
            hook = patch.object(gl, name, func)
            hook.start()
            self.addCleanup(hook.stop)

    def capture(self, out_dir, **kwargs):
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "start.jpg").write_bytes(self.target.read_bytes())
        timing = {"frames": 120, "medianMs": 16, "p95Ms": self.p95}
        gl.save_json(out_dir / "timing.json", timing)
        return {"shots": [{"file": "start.jpg"}], "timing": timing}, 0

    def cli(self, *args, error=None, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = gl.main(["--lab-dir", str(self.lab), *args], clock=lambda: self.now)
        if error:
            self.assertNotEqual(rc, 0, args)
            self.assertIn(error, err.getvalue())
            return
        self.assertEqual(rc, code, (args, err.getvalue(), out.getvalue()))
        return json.loads(out.getvalue())

    def state(self):
        return gl.load_json(self.lab / "session.json")

    def start(self, baseline=5, *options):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h",
                 "--rubric", "motion,art,fun", *options)
        self.round("baseline", baseline)
        self.keep("baseline")
        self.campaign("motion")

    def campaign(self, name, *options, **kwargs):
        return self.cli("campaign", "start", name, "--objective", name, "--hypothesis",
                        "try " + name, "--impact", "less waiting", "--targets", name, *options, **kwargs)

    def score(self, name, value, *options, **kwargs):
        vector = value if isinstance(value, list) else [value] * 3
        scores = {key: vector for key in REVIEWERS}
        return self.cli("score", name, "--scores", json.dumps(scores), "--evidence",
                        json.dumps(REVIEWERS), *options, **kwargs)

    def round(self, name, value, *options, **kwargs):
        self.target.write_text(name)
        self.cli("run", name, code=int(self.p95 > 25))
        return self.score(name, value, *options, **kwargs)

    def keep(self, name, **kwargs):
        artifact = self.root / (name + ".html")
        artifact.write_text(name)
        return self.cli("keep", name, "--artifact", str(artifact), "--reason", "controls verified", **kwargs)

    def replay_means(self, values):
        # Uniform synthetic vectors reproduce only the observed means, not historical medians.
        self.start(values[0])
        for i, value in enumerate(values[1:], 1):
            self.now += timedelta(hours=1)
            result = self.round(f"r{i}", value)
            self.assertEqual(result["iterationCount"], i)
            self.assertEqual(result["overallMean"], value)
        self.assertTrue(result["sessionMayContinue"])
        self.assertEqual(result["decision"], "start_next_campaign")
        self.assertEqual(result["constraints"]["remainingSeconds"], 18000)

    def test_world_means(self):
        self.replay_means([4.93, 6.37, 5.86, 6.74])

    def test_hero_means(self):
        self.replay_means([6.17, 6.31, 6.72, 6.97])

    def test_campaign_cap_preserves_failed_gates_and_regressions(self):
        gl.save_json(self.lab / "config.json", dict(self.cfg, maxRounds=1))
        self.start()
        self.p95 = 80
        failed = self.round("slow", 10)
        self.assertEqual(failed["decision"], "start_next_campaign")
        self.assertTrue(failed["sessionMayContinue"])
        self.keep("slow", error="gate")
        self.cli("campaign", "end", "--outcome", "abandoned", "--reason", "slow")
        self.campaign("art")
        self.p95 = 17
        regressed = self.round("pretty", [2, 10, 8])
        self.assertEqual(regressed["decision"], "start_next_campaign")
        self.assertEqual(regressed["evidence"]["categoryRegressions"], {"motion": -3})
        self.keep("pretty", error="regression")
        self.assertEqual(self.cli("session", "resume")["integrated"], "baseline")

    def test_flat_median_target_progress_and_session_restart(self):
        self.start([4, 6, 6])
        self.round("a", [4, 6, 6])
        result = self.round("b", [8, 6, 6])
        self.assertEqual(result["overallMedian"], 6)
        self.assertEqual(result["decision"], "continue_campaign")
        self.assertEqual(self.score("b", [8, 6, 6])["iterationCount"], 2)
        self.score("a", 1, error="already")
        self.now += timedelta(hours=3)
        resume = self.cli("session", "resume")
        self.assertEqual(resume["constraints"]["deadline"], "2027-01-01T15:00:00Z")
        self.assertEqual(resume["iterationCount"], 2)
        self.cli("session", "start", "--mode", "overnight", "--duration", "4h", error="already")
        self.now += timedelta(hours=3, minutes=48)
        self.assertEqual(self.cli("session", "status")["decision"], "begin_finalization")
        self.cli("run", "late", error="begin_finalization")
        self.now += timedelta(minutes=72)
        self.assertEqual(self.cli("session", "resume")["decision"], "stop_deadline")

    def test_timezone_and_clock_rollback(self):
        self.now = datetime.fromisoformat("2027-03-14T01:00:00-08:00")
        args = ("session", "start", "--mode", "overnight", "--deadline")
        self.cli(*args, "2027-03-14T04:00:00", error="timezone")
        status = self.cli(*args, "2027-03-14T04:00:00-07:00")
        self.assertEqual(status["constraints"]["reserveSeconds"], 1080)
        self.now -= timedelta(minutes=1)
        self.cli("session", "resume", error="backwards")

    def test_budget_unknown_stale_estimated_exhausted(self):
        self.cli("session", "start", "--mode", "budgeted", error="budget")
        status = self.cli("session", "start", "--mode", "budgeted", "--budget", "100")
        self.assertFalse(status["sessionMayContinue"])
        self.assertEqual(status["constraints"]["usage"], "unavailable")
        self.assertFalse(self.cli("session", "usage", "--estimated", "2")["sessionMayContinue"])
        self.cli("run", "baseline", error="stop_blocked")
        self.assertTrue(self.cli("session", "usage", "--observed", "5")["sessionMayContinue"])
        self.now += timedelta(hours=2)
        self.assertEqual(self.cli("session", "status")["constraints"]["usage"], "stale")
        self.cli("session", "usage", "--observed", "4", error="decrease")
        self.assertEqual(self.cli("session", "usage", "--observed", "100")["decision"], "stop_budget")

    def test_composed_budget_reserve_and_estimates(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--budget", "100",
                 "--unit", "units", "--rubric", "motion,art,fun")
        self.cli("session", "usage", "--observed", "10")
        self.round("baseline", 5)
        self.keep("baseline")
        self.campaign("motion", "--cost", "76", error="budget")
        self.campaign("motion", "--cost", "50")
        self.assertEqual(self.cli("session", "usage", "--observed", "85")["decision"], "begin_finalization")
        self.cli("run", "extra", error="begin_finalization")

    def test_finish_checks_verified_evidence_and_matching_build(self):
        self.start()
        self.cli("session", "finalize")
        verified = self.cli("session", "verify")
        (self.lab / "rounds" / verified["round"] / "gate.json").write_text("{}")
        self.cli("session", "finish", "--reason", "completed", "--evidence", "old", error="changed")

    def test_finish_rechecks_verified_configuration(self):
        self.start()
        self.cli("session", "finalize")
        self.cli("session", "verify")
        other = self.root / "untested.html"
        other.write_text("untested")
        gl.save_json(self.lab / "config.json", dict(self.cfg, target=str(other)))
        self.cli("session", "finish", "--reason", "completed", "--evidence", "old", error="configuration changed")
        self.assertNotIn("finished", self.state())
        self.cli("session", "finish", "--reason", "user", "--evidence", "target changed")

    def test_repack_drops_invalidated_images_and_preserves_unrelated_files(self):
        self.start()
        self.assertEqual(self.cli("pack")["shotsPacked"], 1)
        out = self.lab / "showcase"
        unrelated = out / "personal-before.jpg"
        unrelated.write_bytes(b"mine")
        (self.lab / "rounds/baseline/start.jpg").write_bytes(b"changed")
        self.assertEqual(self.cli("pack")["shotsPacked"], 0)
        self.assertFalse((out / "start-before.jpg").exists())
        self.assertFalse((out / "start-after.jpg").exists())
        self.assertEqual(unrelated.read_bytes(), b"mine")
        self.assertNotIn(".jpg", (out / "SHA256SUMS.txt").read_text())

    def test_pack_rejects_shared_destinations_before_writing(self):
        self.start()
        artifact = Path(self.state()["candidates"]["baseline"]["artifact"])
        self.round("improved", 7)
        self.keep("improved")
        for name in ("start-after.jpg", "Start.html", "SHA256SUMS.txt"):
            with self.subTest(name=name):
                out = self.root / ("pack-" + name)
                out.mkdir()
                os.link(artifact, out / name)
                self.cli("pack", "--out", str(out), error="hard link")
                self.assertEqual(artifact.read_text(), "baseline")
                self.assertEqual(list(out.iterdir()), [out / name])

    def test_missing_baseline_keeps_valid_final_images_and_timing(self):
        self.start()
        self.round("improved", 7)
        self.keep("improved")
        self.cli("pack")
        (self.lab / "rounds/baseline/start.jpg").write_bytes(b"changed")
        self.assertEqual(self.cli("pack")["shotsPacked"], 1)
        out = self.lab / "showcase"
        self.assertFalse((out / "start-before.jpg").exists())
        self.assertEqual((out / "start-after.jpg").read_bytes(), b"improved")
        page = (out / "Start.html").read_text()
        self.assertIn("Integrated build", page)
        self.assertNotIn("start-before.jpg", page)
        self.assertIn("<td>120</td>", page.split("<h2>Frame timing</h2>")[1])
        self.assertIn("start-after.jpg", (out / "SHA256SUMS.txt").read_text())

    def test_repeated_score_is_not_a_new_timeline_event(self):
        self.start()
        self.round("a", 6)
        before = self.state()["timeline"]
        self.score("a", 6)
        self.assertEqual(self.state()["timeline"], before)

    def test_resume_carries_build_opportunities_and_rejected_approach(self):
        self.start()
        self.cli("run", "a", "--approach", "longer stride")
        self.score("a", 5, "--experiment")
        self.cli("candidate", "reject", "a", "--reason", "foot slide")
        self.cli("session", "note", "--regressions", "ledge pop", "--opportunities", "test slopes")
        self.cli("session", "usage", "--observed", "6")
        self.cli("session", "usage", "--estimated", "8")
        self.now += timedelta(hours=2)
        result = self.cli("session", "resume")
        brief = result["handoff"]
        self.assertEqual(brief["campaign"]["hypothesis"], "try motion")
        self.assertEqual(brief["build"]["artifact"], str((self.root / "baseline.html").resolve()))
        self.assertEqual(brief["build"]["sha256"], self.state()["candidates"]["baseline"]["sha256"])
        self.assertEqual(brief["experiments"]["a"]["approach"], "longer stride")
        self.assertEqual(brief["experiments"]["a"]["reason"], "foot slide")
        self.assertIn("evidence", brief["experiments"]["a"])
        self.assertEqual(brief["regressions"], "ledge pop")
        self.assertEqual(brief["opportunities"], "test slopes")
        self.assertEqual(result["constraints"]["usage"], "stale")
        events = self.state()["usageHistory"]
        self.assertEqual([(e["campaign"], e["observed"], e["estimated"]) for e in events],
                         [("motion", 6, None), ("motion", None, 8)])
        self.cli("session", "finish", "--reason", "blocked", "--evidence", "needs device")
        self.cli("pack")
        self.assertEqual(gl.load_json(self.lab / "showcase/morning.json")["regressions"], "ledge pop")

    def test_frames_are_not_playback_and_waveforms_are_not_listening(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h",
                 "--rubric", "environment,animation,sound")
        self.cli("run", "baseline")
        refs = {"GPT-5.4": [{"kind": k, "ref": k + ".data"} for k in
                      ("screenshot", "contact_sheet", "frame_sequence", "waveform")],
                "Claude Opus 4.6": [{"kind": "video_playback", "ref": "run.mp4"}],
                "Gemini 3.1 Pro": [{"kind": k, "ref": "test"} for k in ("interactive", "listening", "human_playtest")]}
        scores = {"GPT-5.4": [4, 8, 7], "Claude Opus 4.6": [4, 8, None], "Gemini 3.1 Pro": [4, 8, 7]}

        def submit(name, **kwargs):
            return self.cli("score", name, "--scores", json.dumps(scores),
                            "--evidence", json.dumps(refs), **kwargs)

        submit("baseline", error="animation")
        scores["GPT-5.4"][1] = None
        submit("baseline", error="sound")
        scores["GPT-5.4"][2] = None
        submit("baseline")
        self.keep("baseline")
        self.campaign("environment")
        self.cli("run", "pretty")
        scores = {"GPT-5.4": [10, None, None], "Claude Opus 4.6": [10, 5, None], "Gemini 3.1 Pro": [10, 5, 7]}
        result = submit("pretty")
        self.assertGreater(result["overallMean"], 6)
        self.assertEqual(result["decision"], "recommend_restore_best")
        self.assertEqual(result["evidence"]["categoryRegressions"], {"animation": -3})
        self.keep("pretty", error="regression")
        self.cli("candidate", "reject", "pretty", "--reason", "slide")
        self.cli("session", "finish", "--reason", "user", "--evidence", "stop")
        with patch.object(gl, "utc_now", return_value="first"):
            self.cli("pack")
        folder = self.lab / "showcase"
        report = gl.load_json(folder / "morning.json")
        self.assertEqual(report["categoryRegressions"]["pretty"], {"animation": -3})
        self.assertEqual(report["candidates"]["pretty"]["review"]["evidence"], refs)
        page = (folder / "Start.html").read_text()
        for label in ("Category regressions", "frame_sequence", "video_playback", "listening", "animation"):
            self.assertIn(label, page)
        with patch.object(gl, "utc_now", return_value="later"):
            self.cli("pack")
        self.assertEqual((folder / "Start.html").read_text(), page)

    def test_lost_animation_coverage_is_visible_when_scenery_improves(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "environment,animation")
        for name, scores, kind in [("baseline", [4, 8], "video_playback"), ("stills", [10, None], "contact_sheet")]:
            self.cli("run", name)
            self.cli("score", name, "--scores", json.dumps({k: scores for k in REVIEWERS}),
                     "--evidence", json.dumps({k: [{"kind": kind, "ref": "route"}] for k in REVIEWERS}))
            if name == "baseline":
                self.keep(name)
                self.campaign("environment")
        self.cli("pack")
        page = (self.lab / "showcase/Start.html").read_text()
        self.assertIn("Unmatched or disputed: animation", page)
        self.assertNotIn("Category regressions", page)

    def test_symlinked_round_root_cannot_be_pruned(self):
        self.start()
        (self.lab / "rounds").rename(self.root / "original")
        try:
            (self.lab / "rounds").symlink_to(self.root / "original", target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        self.cli("prune", "--keep-last", "0", error="symlink")
        self.assertTrue((self.root / "original/baseline/start.jpg").is_file())

    def test_no_work_requires_reason_and_evidence(self):
        self.start()
        self.cli("session", "finish", "--reason", "no_valuable_work", "--evidence", " ", error="evidence")
        result = self.cli("session", "finish", "--reason", "no_valuable_work",
                          "--evidence", "All feasible routes tested; next needs actors")
        self.assertEqual(result["decision"], "stop_no_valuable_work")
        self.assertFalse(self.cli("session", "resume")["sessionMayContinue"])
        self.cli("run", "again", error="finished")

    def test_original_ledger_stays_bounded(self):
        gl.save_json(self.lab / "ledger.json", {"best": None, "rounds": [
            {"round": "old", "overallMedian": 1}, {"round": "second", "overallMedian": 5}]})
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", error="fresh")
        result = self.cli("score", "third", "--scores", '{"GPT-5.4":[7]}')
        self.assertEqual(result["decision"], "stop_max_rounds")
        self.assertFalse((self.lab / "session.json").exists())

    def test_experiments_gate_and_identity(self):
        self.start()
        self.round("first", 7, "--experiment")
        self.p95 = 45
        result = self.round("slow", 10, "--experiment")
        self.assertEqual(result["decision"], "investigate_regression")
        self.assertEqual(result["iterationCount"], 0)
        self.keep("slow", error="gate")
        self.assertEqual(self.state()["integrated"], "baseline")
        self.target.write_text("first")
        self.cli("candidate", "select", "first")
        self.keep("first")
        self.assertEqual(self.state()["integrated"], "first")
        self.cli("capture", "first", error="exists")
        self.cli("run", "baseline", error="exists")
        self.cli("run", "skip", "--skip-tests", error="tests")
        self.p95 = 17
        self.round("better", 9)
        self.target.write_text("different bytes")
        self.keep("better", error="changed")
        self.target.write_text("better")
        (self.lab / "rounds/better/gate.json").write_text("{}")
        self.keep("better", error="changed")
        self.assertEqual(self.state()["integrated"], "first")

    def test_missing_data_rubric_and_gameplay(self):
        self.start()
        self.round("a", [None, 5, 5])
        self.assertEqual(self.round("b", [None, 5, 5])["decision"], "continue_campaign")
        self.cli("run", "c")
        self.score("c", [1, 2], error="rubric")
        self.score("c", [1, 2, float("nan")], error="score")
        result = self.score("c", 9, "--metrics", json.dumps({"input-lag-ms": {
            "value": 300, "max": 100, "kind": "input", "evidence": "traversal"}}))
        self.assertEqual(result["decision"], "start_next_campaign")
        self.assertIn("input-lag-ms", result["reason"])
        self.keep("c", error="gate")

    def test_atomic_promotion_pruning_and_recovery(self):
        self.start()
        self.round("a", 7)
        with patch.object(os, "replace", side_effect=OSError("interrupted")):
            self.keep("a", error="interrupted")
        self.assertEqual(self.state()["integrated"], "baseline")
        self.keep("a")
        self.round("b", 8, "--experiment")
        self.cli("prune", "--keep-last", "0")
        for name in ["baseline", "a", "b"]:
            self.assertTrue((self.lab / "rounds" / name / "gate.json").is_file())
        self.cli("candidate", "reject", "b", "--reason", "too complex")
        with patch("shutil.rmtree", side_effect=OSError("interrupted")):
            self.cli("prune", "--keep-last", "0", error="interrupted")
        self.cli("prune", "--keep-last", "0")
        self.assertFalse((self.lab / "rounds/b").exists())
        self.assertEqual(self.cli("session", "resume")["integrated"], "a")

    def test_lock_release_and_interrupted_score(self):
        from lab_session import locked
        self.start()
        with locked(self.lab):
            self.cli("session", "resume", error="busy")
        self.cli("run", "a")
        with patch.object(os, "replace", side_effect=OSError("interrupted")):
            self.score("a", 6, error="interrupted")
        self.assertEqual(self.cli("session", "resume")["iterationCount"], 0)
        self.assertEqual(self.score("a", 6)["iterationCount"], 1)
        self.cli("diff", str(self.lab / "rounds/a"), str(self.lab / "rounds/baseline"), error="evidence")
        elsewhere = self.root / "other"
        self.cli("--lab-dir", str(elsewhere), "diff", str(self.lab / "rounds/a"),
                 str(self.lab / "rounds/baseline"), error="evidence")

    def test_latest_verification_must_pass_even_after_interruption(self):
        self.start()
        self.now += timedelta(hours=7)
        self.cli("session", "verify")
        with patch.object(gl, "run_gate", side_effect=OSError("browser interrupted")):
            self.cli("session", "verify", error="interrupted")
        self.cli("session", "finish", "--reason", "completed", "--evidence", "reviewed", error="verification")
        self.cli("session", "verify")
        self.cli("session", "finish", "--reason", "completed", "--evidence", "reviewed")

    def test_wrong_sample_mix_is_not_progress(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "motion,art")
        for name, last in [("baseline", [2, None]), ("test", [None, 8])]:
            self.cli("run", name)
            scores = {"GPT-5.4": [2, 8], "Claude Opus 4.6": [2, 8], "Gemini 3.1 Pro": last}
            result = self.cli("score", name, "--scores", json.dumps(scores), "--evidence", json.dumps(REVIEWERS))
            if name == "baseline":
                self.keep(name)
                self.campaign("motion")
        self.assertEqual(result["evidence"]["progress"], [])

    def test_equal_sample_counts_require_the_same_reviewers(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "motion,art")
        for name, motion in [("baseline", [2, 4, None]), ("test", [None, 4, 5])]:
            self.cli("run", name)
            scores = {key: [value, 6] for key, value in zip(REVIEWERS, motion)}
            result = self.cli("score", name, "--scores", json.dumps(scores), "--evidence", json.dumps(REVIEWERS))
            if name == "baseline":
                self.keep(name)
                self.campaign("motion")
        comparison = result["evidence"]
        self.assertEqual(comparison["uncertain"], ["motion"])
        self.assertEqual(comparison["categoryDelta"], {"art": 0})
        self.assertEqual(comparison["progress"], [])
        self.assertFalse(comparison["flat"])

    def test_closed_campaign_cannot_strand_an_accepted_candidate(self):
        self.start()
        self.round("pending", 6)
        self.cli("candidate", "accept", "pending", "--reason", "better")
        self.cli("campaign", "end", "--outcome", "abandoned", "--reason", "scope")
        self.assertEqual(self.state()["accepted"], "baseline")
        self.assertEqual(self.state()["candidates"]["pending"]["status"], "rejected")

    def test_metric_direction_cannot_be_reversed(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "motion,art,fun")
        self.round("baseline", 6, "--metrics",
                   '{"lag":{"value":10,"step":-10,"max":100,"kind":"input","evidence":"trace"}}')
        self.keep("baseline")
        self.campaign("motion")
        result = self.round("bad", 9, "--metrics",
                            '{"lag":{"value":95,"step":10,"max":100,"kind":"input","evidence":"trace"}}')
        self.assertEqual(result["decision"], "investigate_regression")
        self.keep("bad", error="gate")

    def test_imported_cli_can_run_without_module_registration(self):
        spec = importlib.util.spec_from_file_location("standalone_game_lab", SCRIPTS / "game_lab.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(["--lab-dir", str(self.lab), "init"]), 0)

    def test_recovery_requires_a_directory_with_independent_assets(self):
        import shutil
        build = self.root / "dist"
        build.mkdir()
        self.target = build / "index.html"
        asset = build / "movement.js"
        asset.write_text("movement")
        gl.save_json(self.lab / "config.json", dict(self.cfg, target=str(self.target), buildRoot=str(build)))
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "motion,art,fun")
        self.round("baseline", 5)
        manifest = self.root / "manifest.json"
        manifest.write_bytes(json.dumps({p.name: gl.sha256_file(p) for p in build.iterdir()}, sort_keys=True).encode())
        snapshot = self.root / "copy"
        snapshot.mkdir()
        shutil.copy2(self.target, snapshot / "index.html")
        saved = snapshot / asset.name
        os.link(asset, saved)
        for invalid in (manifest, snapshot):
            with self.subTest(artifact=invalid.name):
                self.cli("keep", "baseline", "--artifact", str(invalid), "--reason", "test", error="artifact")
                self.assertIsNone(self.state()["integrated"])
        saved.unlink()
        shutil.copy2(asset, saved)
        self.cli("keep", "baseline", "--artifact", str(snapshot), "--reason", "test")
        self.cli("session", "finalize")
        self.cli("session", "verify")
        saved.unlink()
        os.link(asset, saved)
        self.cli("session", "finish", "--reason", "completed", "--evidence", "test", error="artifact")
        self.cli("pack")
        report = gl.load_json(self.lab / "showcase/morning.json")
        self.assertEqual(report["candidates"]["baseline"]["artifactStatus"], "unavailable or changed")

    def test_separate_acceptance_and_verified_multifile_integration(self):
        import shutil
        build = self.root / "dist"
        build.mkdir()
        self.target = build / "index.html"
        asset = build / "movement.js"
        asset.write_text("initial")
        self.cfg.update(target=str(self.target), buildRoot=str(build))
        gl.save_json(self.lab / "config.json", self.cfg)
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "motion,art,fun")
        self.round("baseline", 5)
        folder = self.root / "original"
        shutil.copytree(build, folder)
        self.cli("keep", "baseline", "--artifact", str(folder), "--reason", "initial playtest")
        for out in (folder, folder / "report", build):
            self.cli("pack", "--out", str(out), error="overlap")
        self.assertFalse((folder / "Start.html").exists())
        self.campaign("motion")
        self.round("a", 7)
        status = self.cli("candidate", "accept", "a", "--reason", "more responsive")
        self.assertEqual((status["accepted"], status["integrated"]), ("a", "baseline"))
        artifact = self.root / "snapshot"
        shutil.copytree(build, artifact)
        asset.write_text("untested")
        self.cli("keep", "a", "--artifact", str(artifact), "--reason", "test", error="changed")
        asset.write_text("initial")
        self.cli("keep", "a", "--artifact", str(artifact), "--reason", "input check")
        self.cli("session", "finalize")
        self.p95 = 40
        self.cli("session", "verify", code=1)
        self.cli("session", "finish", "--reason", "completed", "--evidence", "test", error="verification")
        self.p95 = 17
        self.assertTrue(self.cli("session", "verify")["passed"])
        (artifact / "movement.js").write_text("lost")
        self.cli("session", "finish", "--reason", "completed", "--evidence", "test", error="artifact")

    def test_regression_disagreement_and_missing_reviewers(self):
        self.start([5, 6, 8])
        result = self.round("a", [9, 9, 4])
        self.assertEqual(result["decision"], "recommend_restore_best")
        self.keep("a", error="regression")
        self.cli("candidate", "reject", "a", "--reason", "lost controls")
        self.cli("run", "b")
        result = self.cli("score", "b", "--scores", '{"GPT-5.4":[1,6,8],"Claude Opus 4.6":[9,6,8]}',
                          "--evidence", '{"GPT-5.4":"ref","Claude Opus 4.6":"ref"}', "--disclosure", "two available")
        self.assertIn("motion", result["evidence"]["uncertain"])
        self.keep("b", error="three")

    def test_metric_progress_and_missing_required_gate(self):
        self.cli("session", "start", "--mode", "overnight", "--duration", "8h", "--rubric", "motion,art,fun")
        def metric(lag):
            return json.dumps({"lag-ms": {"kind": "input", "value": lag, "max": 100, "step": -10, "evidence": "trace"}})
        self.round("baseline", 6, "--metrics", metric(90))
        self.keep("baseline")
        self.campaign("motion")
        self.round("a", 6, "--metrics", metric(89))
        self.assertEqual(self.round("b", 6, "--metrics", metric(55))["decision"], "continue_campaign")
        result = self.round("c", 10)
        self.assertEqual(result["decision"], "start_next_campaign")
        self.assertIn("Missing or changed gameplay gate: lag-ms", result["reason"])
        self.keep("c", error="gate")

    def test_plateau_pivot_smaller_campaign_and_offline_morning_report(self):
        self.start()
        self.round("a", 5)
        self.now += timedelta(hours=3)
        self.assertEqual(self.round("b", 5.1)["decision"], "pivot_objective")
        self.cli("campaign", "end", "--outcome", "abandoned", "--reason", "flat",
                 "--opportunities", "shorter tutorial")
        self.now += timedelta(hours=2)
        self.assertEqual(self.cli("session", "resume")["decision"], "try_smaller_improvement")
        self.campaign("fun", "--estimate", "30m")
        self.assertEqual(self.round("c", 7)["iterationCount"], 1)
        self.keep("c")
        self.cli("campaign", "end", "--outcome", "completed", "--reason", "faster onboarding")
        self.cli("prune", "--keep-last", "0")
        self.now += timedelta(hours=2)
        self.assertEqual(self.cli("session", "resume")["decision"], "begin_finalization")
        self.campaign("art", error="begin_finalization")
        self.cli("session", "verify")
        self.now += timedelta(minutes=30)
        self.cli("session", "finish", "--reason", "completed", "--evidence", "tested <offline>")
        self.cli("pack")
        report = gl.load_json(self.lab / "showcase/morning.json")
        self.assertEqual(report["finalizationSeconds"], 1800)
        self.assertEqual(report["earlySeconds"], 1800)
        self.assertEqual(report["categoryDelta"]["fun"], 2)
        self.assertEqual(report["candidates"]["a"]["evidenceStatus"], "unavailable")
        page = (self.lab / "showcase/Start.html").read_text()
        for phrase in ("tested &lt;offline&gt;", "shorter tutorial", "pivot_objective", "faster onboarding"):
            self.assertIn(phrase, page)
