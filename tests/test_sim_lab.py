"""Offline unit tests for the sim-lab skill and CLI."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave

try:
    import numpy as np
    from PIL import Image
    HAS_IMAGING = True
except ImportError:
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    HAS_IMAGING = False

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "sim-lab"
SCRIPT_PATH = SKILL_DIR / "scripts" / "sim_lab.py"


def load_sim_lab():
    spec = importlib.util.spec_from_file_location("sim_lab", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_test_image(path: Path, color: tuple[int, int, int], box: tuple[int, int, int, int] | None = None) -> None:
    if HAS_IMAGING:
        arr = np.zeros((120, 160, 3), dtype=np.uint8)
        arr[:, :] = color
        if box is not None:
            x0, y0, x1, y1 = box
            arr[y0:y1, x0:x1] = (230, 180, 40)
        Image.fromarray(arr).save(path, format="JPEG", quality=92)
    else:
        # Minimal placeholder bytes for non-imaging tests (prune/pack)
        path.write_bytes(b"\xff\xd8\xff\xe0" + bytes(color) * 32 + b"\xff\xd9")


def write_test_wav(path: Path, sr: int = 16000, seconds: float = 1.0, freq: float = 440.0, amp: float = 0.5) -> None:
    n = int(sr * seconds)
    samples = []
    for i in range(n):
        # First 0.2s silent, then pulsed tone so onset detector fires
        if i < int(sr * 0.2) or (int(sr * 0.5) <= i < int(sr * 0.7)):
            v = 0.0
        else:
            v = amp * math.sin(2.0 * math.pi * freq * i / sr)
        samples.append(max(-32767, min(32767, int(v * 32767))))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


class SimLabTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gl = load_sim_lab()
        self.tmp = tempfile.TemporaryDirectory(prefix="sim-lab-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lab = self.root / ".sim-lab"

    def test_skill_frontmatter_and_scripts_exist(self) -> None:
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: sim-lab", text.split("---")[1])
        self.assertTrue((SKILL_DIR / "scripts" / "sim_lab.py").is_file())
        self.assertTrue((SKILL_DIR / "scripts" / "capture.mjs").is_file())

    @unittest.skipUnless(HAS_IMAGING, "requires Pillow and numpy")
    def test_diff_metrics_and_void_detection(self) -> None:
        before = self.root / "before"
        after = self.root / "after"
        before.mkdir()
        after.mkdir()
        write_test_image(before / "start.jpg", (40, 60, 80), (20, 20, 80, 80))
        write_test_image(after / "start.jpg", (40, 60, 80), (50, 20, 120, 80))
        write_test_image(before / "void.jpg", (40, 60, 80), (10, 10, 50, 50))
        write_test_image(after / "void.jpg", (0, 0, 0))

        report = self.gl.compute_diff(before, after, after)
        self.assertEqual(report["matchedShots"], 2)
        self.assertTrue((after / "diff-sheet.jpg").is_file())
        self.assertTrue((after / "diff.json").is_file())
        self.assertEqual(len(report["voidWarnings"]), 1)
        self.assertIn("void", report["voidWarnings"][0])
        start_row = next(s for s in report["shots"] if s["name"] == "start")
        self.assertGreater(start_row["mae"], 5.0)
        self.assertGreater(start_row["changedPixelsPct"], 10.0)

    def test_audio_waveform_metrology(self) -> None:
        wav_path = self.root / "sample.wav"
        write_test_wav(wav_path, amp=0.5)
        res = self.gl.analyze_audio_file(wav_path)
        self.assertEqual(res["method"], "decoded_waveform_not_ear")
        self.assertAlmostEqual(res["durationSec"], 1.0, places=1)
        self.assertGreater(res["rmsDbfs"], -20.0)
        self.assertGreater(res["silencePct"], 20.0)
        self.assertGreaterEqual(res["onsetCount"], 2)
        self.assertEqual(res["clippedSamples"], 0)

    def test_audio_opposite_phase_stereo_does_not_cancel(self) -> None:
        wav_path = self.root / "antiphase.wav"
        sr = 16000
        n = sr // 2
        interleaved = []
        for i in range(n):
            v = int(0.8 * math.sin(2.0 * math.pi * 440.0 * i / sr) * 32767)
            interleaved.extend([v, -v])
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(interleaved)}h", *interleaved))
        res = self.gl.analyze_audio_file(wav_path)
        self.assertEqual(res["channels"], 2)
        self.assertGreater(res["rmsDbfs"], -10.0)
        self.assertGreater(res["peakDbfs"], -3.0)
        self.assertLess(res["silencePct"], 5.0)

    def test_score_plateau_uses_median_and_max_rounds(self) -> None:
        # Median stays 5.0 across 3 rounds even though mean rises by 0.6 each round
        self.gl.record_scores(self.lab, "baseline", {"g": [2, 2, 2, 2, 2]}, max_rounds=5)
        r1 = self.gl.record_scores(self.lab, "r1", {"g": [1, 5, 5, 5, 6]}, max_rounds=5)
        self.assertEqual(r1["decision"], "continue")
        r2 = self.gl.record_scores(self.lab, "r2", {"g": [1, 5, 5, 5, 9]}, max_rounds=5)
        self.assertEqual(r2["decision"], "continue")
        r3 = self.gl.record_scores(self.lab, "r3", {"g": [4, 5, 5, 5, 9]}, max_rounds=5)
        self.assertEqual(r3["decision"], "stop_plateau")

        # Max rounds cap
        lab2 = self.root / ".sim-lab-2"
        self.gl.record_scores(lab2, "r1", {"g": [4], "k": [4]}, max_rounds=2)
        r2b = self.gl.record_scores(lab2, "r2", {"g": [7], "k": [7]}, max_rounds=2)
        self.assertEqual(r2b["decision"], "stop_max_rounds")

        # Re-scoring an earlier round preserves its chronological position
        lab3 = self.root / ".sim-lab-3"
        self.gl.record_scores(lab3, "r1", {"g": [1]}, max_rounds=5)
        self.gl.record_scores(lab3, "r2", {"g": [5]}, max_rounds=5)
        r3c = self.gl.record_scores(lab3, "r3", {"g": [5]}, max_rounds=5)
        self.assertEqual(r3c["decision"], "continue")
        r1_again = self.gl.record_scores(lab3, "r1", {"g": [1]}, max_rounds=5)
        self.assertEqual(r1_again["decision"], "continue")
        names = [r["round"] for r in self.gl.load_ledger(lab3)["rounds"]]
        self.assertEqual(names, ["r1", "r2", "r3"])

    def test_keep_best_and_traversal_rejected_without_deleting_artifacts(self) -> None:
        r1 = self.lab / "rounds" / "r1"
        r1.mkdir(parents=True)
        write_test_image(r1 / "start.jpg", (50, 70, 90))
        self.gl.promote_best(self.lab, "r1", self.root)
        # Also create an in-lab symlink alias -> best
        (self.lab / "rounds" / "alias").symlink_to("best", target_is_directory=True)
        for bad in ("best", "alias", "..", "../escape", "/tmp/evil", "a/b"):
            with self.assertRaises(ValueError):
                self.gl.promote_best(self.lab, bad, self.root)
            with self.assertRaises(ValueError):
                self.gl.resolve_round_dir(self.lab, bad, allow_best=False)
        self.assertTrue((self.lab / "rounds" / "best" / "start.jpg").is_file())

    def test_validate_shots_rejects_reserved_and_colliding_names(self) -> None:
        self.assertEqual(self.gl.validate_shots([{"name": "start"}, {"name": "valve-1"}]), ["start", "valve-1"])
        for reserved in ("contact-sheet", "diff-sheet", "diff-start", "DIFF-foo"):
            with self.assertRaises(ValueError):
                self.gl.validate_shots([{"name": reserved}])
        with self.assertRaises(ValueError):
            self.gl.validate_shots([{"name": "a.b"}, {"name": "a/b"}])

    def test_validate_capture_gate_fails_closed_without_imaging(self) -> None:
        base = self.lab / "rounds" / "baseline"
        base.mkdir(parents=True)
        write_test_image(base / "start.jpg", (40, 60, 80))
        orig = self.gl._require_imaging
        try:
            def _missing():
                raise RuntimeError("Pillow and numpy are required")
            self.gl._require_imaging = _missing
            failures = self.gl.validate_capture_gate({"shots": [{"name": "start", "file": "start.jpg"}]}, base)
            self.assertTrue(any("blank-frame validation unavailable" in f for f in failures))
        finally:
            self.gl._require_imaging = orig

    @unittest.skipUnless(HAS_IMAGING, "requires Pillow and numpy")
    def test_void_check_catches_first_run_and_newly_added_shots(self) -> None:
        # First-run baseline with a black frame
        base = self.lab / "rounds" / "baseline"
        base.mkdir(parents=True)
        write_test_image(base / "start.jpg", (0, 0, 0))
        first_failures = self.gl.validate_capture_gate({"shots": [{"name": "start", "file": "start.jpg"}]}, base)
        self.assertTrue(any("start" in f for f in first_failures))
        # Zero-shot capture rejected
        zero_failures = self.gl.validate_capture_gate({"shots": []}, base)
        self.assertTrue(any("0 shots" in f for f in zero_failures))
        # Newly added shot in onlyInAfter that is black must fail compute_diff
        before = self.root / "b2"
        after = self.root / "a2"
        before.mkdir()
        after.mkdir()
        write_test_image(before / "start.jpg", (40, 60, 80), (10, 10, 60, 60))
        write_test_image(after / "start.jpg", (40, 60, 80), (10, 10, 60, 60))
        write_test_image(after / "new-black.jpg", (0, 0, 0))
        diff = self.gl.compute_diff(before, after, after)
        self.assertTrue(any("new-black" in w for w in diff["voidWarnings"]))

    def test_validate_diff_gate_rejects_missing_and_zero_matches(self) -> None:
        failures_zero = self.gl.validate_diff_gate({"matchedShots": 0, "onlyInBefore": ["start"], "voidWarnings": []})
        self.assertEqual(len(failures_zero), 2)
        failures_missing = self.gl.validate_diff_gate({"matchedShots": 1, "onlyInBefore": ["valve"], "voidWarnings": []})
        self.assertEqual(len(failures_missing), 1)
        self.assertIn("valve", failures_missing[0])
        self.assertEqual(self.gl.validate_diff_gate({"matchedShots": 2, "onlyInBefore": [], "voidWarnings": []}), [])

    def test_clear_round_artifacts_removes_stale_files(self) -> None:
        d = self.lab / "rounds" / "r1"
        d.mkdir(parents=True)
        (d / "old-shot.jpg").write_bytes(b"stale")
        (d / "diff.json").write_text("{}", encoding="utf-8")
        self.gl._clear_round_artifacts(d)
        self.assertFalse((d / "old-shot.jpg").exists())
        self.assertFalse((d / "diff.json").exists())

    def test_prune_preserves_baseline_best_and_last_n(self) -> None:
        rounds = self.lab / "rounds"
        for i, name in enumerate(["baseline", "r1", "r2", "r3", "r4"]):
            d = rounds / name
            d.mkdir(parents=True)
            write_test_image(d / "start.jpg", (50, 70, 90))
            (d / "raw.png").write_bytes(b"\x89PNG" + b"0" * 4096)
            os.utime(d, (1700000000 + i * 10, 1700000000 + i * 10))
        self.gl.promote_best(self.lab, "r2", self.root)

        res = self.gl.prune_lab(self.lab, keep_last=2)
        self.assertEqual(res["removedDirs"], ["r1"])
        self.assertTrue((rounds / "baseline").is_dir())
        self.assertTrue((rounds / "best").is_dir())
        self.assertTrue((rounds / "r2").is_dir())  # protected as best round
        self.assertTrue((rounds / "r3").is_dir())
        self.assertTrue((rounds / "r4").is_dir())
        self.assertFalse((rounds / "r3" / "raw.png").exists())  # raw PNG bloat pruned
        self.assertGreater(res["freedBytes"], 4000)

    def test_prune_skips_symlinked_round_directories_and_files(self) -> None:
        rounds = self.lab / "rounds"
        rounds.mkdir(parents=True)
        outside = self.root / "outside-assets"
        outside.mkdir()
        keep_png = outside / "precious.png"
        keep_png.write_bytes(b"\x89PNG" + b"1" * 2048)

        # Symlinked round dir pointing outside the lab
        (rounds / "linked-round").symlink_to(outside, target_is_directory=True)
        # Real surviving round with a symlinked subdir and symlinked PNG
        r1 = rounds / "r1"
        r1.mkdir()
        (r1 / "linked-sub").symlink_to(outside, target_is_directory=True)
        (r1 / "alias.png").symlink_to(keep_png)

        self.gl.prune_lab(self.lab, keep_last=2)
        self.assertTrue(keep_png.is_file())
        self.assertTrue((rounds / "linked-round").is_symlink())
        self.assertTrue((r1 / "alias.png").is_symlink())

    def test_pack_showcase(self) -> None:
        for name, box in [("baseline", (10, 10, 40, 40)), ("r1", (40, 40, 120, 100))]:
            d = self.lab / "rounds" / name
            d.mkdir(parents=True)
            write_test_image(d / "start.jpg", (30, 50, 70), box)
            self.gl.save_json(d / "timing.json", {"viewport": "1280x720", "frames": 60, "medianMs": 16.7, "p95Ms": 16.8, "p99Ms": 17.0, "lateFramesOver20ms": 0, "note": "local test"})
        self.gl.record_scores(self.lab, "baseline", {"graphics": [2, 3], "kinetics": [2, 3]})
        self.gl.record_scores(self.lab, "r1", {"graphics": [5, 6], "kinetics": [5, 6]})
        self.gl.promote_best(self.lab, "r1", self.root)

        out = self.root / "showcase"
        res = self.gl.pack_showcase(self.lab, out, title="Smoke Test Showcase")
        self.assertEqual(res["shotsPacked"], 1)
        html_text = (out / "Start.html").read_text(encoding="utf-8")
        self.assertIn("Smoke Test Showcase", html_text)
        self.assertIn("16.7", html_text)
        self.assertTrue((out / "SHA256SUMS.txt").is_file())
        self.assertTrue((out / "start-before.jpg").is_file())
        self.assertTrue((out / "start-after.jpg").is_file())

    def call(self, *argv) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            return self.gl.main([str(arg) for arg in argv]), err.getvalue()

    def test_existing_old_lab_stops_the_command_and_is_named(self) -> None:
        for folder, evidence in (("", "ledger.json"), ("night", "session.json")):
            with self.subTest(folder=folder):
                old, new = self.root / ".game-lab" / folder, self.lab / folder
                self.gl.save_json(old / evidence, {})
                code, err = self.call("--lab-dir", new, "init")
                self.assertEqual(code, 1)
                self.assertIn(f"--lab-dir {old}", err)
                self.assertFalse(new.exists())

    def test_old_folder_without_evidence_does_not_block_a_new_lab(self) -> None:
        (self.root / ".game-lab" / "rounds").mkdir(parents=True)
        self.assertEqual(self.call("--lab-dir", self.lab, "init"), (0, ""))

    def test_old_lab_does_not_block_a_lab_in_use(self) -> None:
        old = self.root / ".game-lab"
        self.gl.save_json(old / "ledger.json", {"best": None, "rounds": []})
        self.assertEqual(self.call("--lab-dir", old, "init"), (0, ""))
        (self.lab / "rounds").mkdir(parents=True)
        self.assertEqual(self.call("--lab-dir", self.lab, "init")[0], 1, "an empty folder is not a lab")
        self.gl.save_json(self.lab / "ledger.json", {"best": None, "rounds": []})
        self.assertEqual(self.call("--lab-dir", self.lab, "init"), (0, ""))

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_playwright_loads_from_new_names_before_old_names(self) -> None:
        def stub(path: Path) -> str:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("module.exports = { get firefox() { throw new Error('loaded ' + __filename); } };")
            return str(path)

        def load(**env) -> str:
            base = {k: v for k, v in os.environ.items() if not k.endswith("_LAB_PLAYWRIGHT_PATH")}
            res = subprocess.run(["node", str(SKILL_DIR / "scripts" / "capture.mjs"), "--target", "play.html",
                                  "--out", "out", "--engine", "firefox"], cwd=self.root, text=True,
                                 capture_output=True, timeout=60,
                                 env={**base, "HOME": str(home), "USERPROFILE": str(home), **env})
            return res.stderr

        home = self.root.resolve() / "home"
        (self.root / "play.html").write_text("<!doctype html>")
        cached = "node_modules/playwright-core/index.js"
        old_cache = stub(home / ".cache/game-lab" / cached)
        self.assertIn("loaded " + old_cache, load())
        new_cache = stub(home / ".cache/sim-lab" / cached)
        self.assertIn("loaded " + new_cache, load())
        old_env, new_env = stub(home / "old-env.js"), stub(home / "new-env.js")
        self.assertIn("loaded " + old_env, load(GAME_LAB_PLAYWRIGHT_PATH=old_env))
        self.assertIn("loaded " + new_env, load(GAME_LAB_PLAYWRIGHT_PATH=old_env, SIM_LAB_PLAYWRIGHT_PATH=new_env))


if __name__ == "__main__":
    unittest.main()
