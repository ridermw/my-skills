#!/usr/bin/env python3
"""game-lab: deterministic verification, diff, audio, ledger, pruning, and packaging CLI."""

from __future__ import annotations

import argparse
import array
import hashlib
import html
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import wave
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
CAPTURE_MJS = SCRIPT_DIR / "capture.mjs"
DEFAULT_LAB_DIR = ".game-lab"
ROUND_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def resolve_round_dir(lab_dir: Path, round_name: str, *, allow_best: bool = False) -> Path:
    """Validate round_name as a single safe path component strictly inside <lab_dir>/rounds."""
    if not isinstance(round_name, str) or not ROUND_NAME_RE.match(round_name) or round_name in {".", ".."}:
        raise ValueError(
            f"Invalid round name {round_name!r}: must be a single name matching [A-Za-z0-9][A-Za-z0-9._-]*."
        )
    rounds_root = (lab_dir / "rounds").resolve()
    raw_target = rounds_root / round_name
    if raw_target.is_symlink():
        raise ValueError(f"Round path {round_name!r} must not be a symlink.")
    target = raw_target.resolve()
    if target.parent != rounds_root:
        raise ValueError(f"Round path {round_name!r} escapes {rounds_root}.")
    best_resolved = (rounds_root / "best").resolve()
    if not allow_best and (round_name == "best" or target == best_resolved):
        raise ValueError("Round name 'best' is reserved; use 'game-lab keep <round>' to promote.")
    return target


def validate_shots(shots: list[dict[str, Any]]) -> list[str]:
    """Normalize and validate shot names, rejecting reserved or colliding names."""
    seen: dict[str, str] = {}
    normalized_names: list[str] = []
    for idx, shot in enumerate(shots):
        raw = str(shot.get("name") or f"shot-{idx}")
        norm = re.sub(r"[^a-zA-Z0-9_-]", "_", raw)
        low = norm.lower()
        if not norm or low in {"contact-sheet", "diff-sheet"} or low.startswith("diff-"):
            raise ValueError(f"Reserved or invalid shot name {raw!r} (normalized: {norm!r}).")
        if low in seen:
            raise ValueError(
                f"Colliding shot names {seen[low]!r} and {raw!r} both normalize to {norm!r}."
            )
        seen[low] = raw
        normalized_names.append(norm)
    return normalized_names


def _require_imaging():
    try:
        import numpy as np
        from PIL import Image, ImageDraw
        return np, Image, ImageDraw
    except ImportError as exc:
        raise RuntimeError("Pillow and numpy are required for image diffing and contact sheets.") from exc


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def git_head(cwd: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Contact sheet & visual metrology
# ---------------------------------------------------------------------------

def stitch_contact_sheet(
    images: list[tuple[str, Path]],
    out_path: Path,
    tile_w: int = 640,
    tile_h: int = 360,
    cols: int | None = None,
    quality: int = 85,
) -> Path | None:
    if not images:
        return None
    _, Image, ImageDraw = _require_imaging()
    n = len(images)
    if cols is None:
        cols = 1 if n == 1 else (2 if n <= 4 else 3)
    rows = math.ceil(n / cols)
    label_h = 26
    cell_h = tile_h + label_h
    canvas = Image.new("RGB", (cols * tile_w, rows * cell_h), (12, 18, 24))
    draw = ImageDraw.Draw(canvas)

    for idx, (label, img_path) in enumerate(images):
        r, c = divmod(idx, cols)
        x0, y0 = c * tile_w, r * cell_h
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
            px = x0 + (tile_w - rgb.width) // 2
            py = y0 + label_h + (tile_h - rgb.height) // 2
            canvas.paste(rgb, (px, py))
        draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + label_h - 1], fill=(22, 34, 44))
        draw.text((x0 + 8, y0 + 6), label[:70], fill=(235, 244, 245))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=quality, optimize=True)
    return out_path


def image_metrics(arr: Any) -> dict[str, float]:
    np, _, _ = _require_imaging()
    luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    dark_ratio = float(np.mean(luma < 8.0))
    clip_ratio = float(np.mean(luma > 247.0))
    return {
        "meanLuma": round(float(np.mean(luma)), 2),
        "stdLuma": round(float(np.std(luma)), 2),
        "darkPct": round(dark_ratio * 100.0, 2),
        "clippedPct": round(clip_ratio * 100.0, 2),
    }


def _list_shot_images(d: Path) -> dict[str, Path]:
    exts = {".jpg", ".jpeg", ".png", ".webp"}
    skip = {"contact-sheet", "diff-sheet"}
    found: dict[str, Path] = {}
    if not d.is_dir():
        return found
    for p in sorted(d.iterdir()):
        if p.is_file() and p.suffix.lower() in exts and p.stem not in skip and not p.stem.startswith("diff-"):
            found[p.stem] = p
    return found


def check_void_frames(round_dir: Path) -> list[str]:
    """Inspect every shot image in round_dir for blank/void output regardless of whether a baseline exists."""
    np, Image, _ = _require_imaging()
    warnings: list[str] = []
    for name, path in _list_shot_images(round_dir).items():
        with Image.open(path) as im:
            arr = np.asarray(im.convert("RGB"), dtype=np.float32)
        m = image_metrics(arr)
        if m["darkPct"] >= 95.0 or m["stdLuma"] < 1.5:
            warnings.append(f"{name}: near-blank/void frame (darkPct={m['darkPct']}%, stdLuma={m['stdLuma']})")
    return warnings


def compute_diff(before_dir: Path, after_dir: Path, out_dir: Path, amp: float = 4.0) -> dict[str, Any]:
    np, Image, _ = _require_imaging()
    out_dir.mkdir(parents=True, exist_ok=True)

    b_map = _list_shot_images(before_dir)
    a_map = _list_shot_images(after_dir)
    common = sorted(set(b_map) & set(a_map))

    shots_report: list[dict[str, Any]] = []
    strip_tiles: list[tuple[str, Path]] = []
    void_warnings: list[str] = []

    for name in common:
        with Image.open(b_map[name]) as ib, Image.open(a_map[name]) as ia:
            rb = ib.convert("RGB")
            ra = ia.convert("RGB")
            if ra.size != rb.size:
                ra = ra.resize(rb.size, Image.Resampling.LANCZOS)
            ab = np.asarray(rb, dtype=np.float32)
            aa = np.asarray(ra, dtype=np.float32)

        delta = np.abs(aa - ab)
        mae = float(np.mean(delta))
        mse = float(np.mean(delta ** 2))
        rmse = math.sqrt(mse)
        psnr = 99.9 if mse < 1e-6 else round(20.0 * math.log10(255.0 / rmse), 2)
        changed_pct = float(np.mean(np.max(delta, axis=2) > 8.0) * 100.0)

        m_before = image_metrics(ab)
        m_after = image_metrics(aa)
        if m_after["darkPct"] >= 95.0 or m_after["stdLuma"] < 1.5:
            void_warnings.append(f"{name}: near-blank/void frame (darkPct={m_after['darkPct']}%, stdLuma={m_after['stdLuma']})")

        amp_img = np.clip(delta * amp, 0, 255).astype(np.uint8)
        diff_path = out_dir / f"diff-{name}.jpg"
        Image.fromarray(amp_img).save(diff_path, format="JPEG", quality=85, optimize=True)

        strip_tiles.append((f"{name} / before", b_map[name]))
        strip_tiles.append((f"{name} / after", a_map[name]))
        strip_tiles.append((f"{name} / diff x{int(amp)} (MAE {mae:.1f})", diff_path))

        shots_report.append({
            "name": name,
            "mae": round(mae, 2),
            "rmse": round(rmse, 2),
            "psnrDb": psnr,
            "changedPixelsPct": round(changed_pct, 2),
            "lumaDelta": round(m_after["meanLuma"] - m_before["meanLuma"], 2),
            "before": m_before,
            "after": m_after,
            "diffImage": diff_path.name,
        })

    # Also validate newly added candidate shots (onlyInAfter) for blank/void content
    for name in sorted(set(a_map) - set(b_map)):
        with Image.open(a_map[name]) as ia:
            aa = np.asarray(ia.convert("RGB"), dtype=np.float32)
        m_after = image_metrics(aa)
        if m_after["darkPct"] >= 95.0 or m_after["stdLuma"] < 1.5:
            void_warnings.append(f"{name}: near-blank/void frame (darkPct={m_after['darkPct']}%, stdLuma={m_after['stdLuma']})")

    diff_sheet = stitch_contact_sheet(strip_tiles, out_dir / "diff-sheet.jpg", tile_w=420, tile_h=236, cols=3)
    report = {
        "beforeDir": str(before_dir),
        "afterDir": str(after_dir),
        "matchedShots": len(common),
        "onlyInBefore": sorted(set(b_map) - set(a_map)),
        "onlyInAfter": sorted(set(a_map) - set(b_map)),
        "voidWarnings": void_warnings,
        "diffSheet": diff_sheet.name if diff_sheet else None,
        "shots": shots_report,
    }
    save_json(out_dir / "diff.json", report)
    return report


def validate_diff_gate(diff_report: dict[str, Any]) -> list[str]:
    """Return gate failure strings for missing reference shots, zero matches, or void frames."""
    failures: list[str] = []
    if diff_report.get("matchedShots", 0) == 0:
        failures.append("diff matched 0 shots against best")
    missing = diff_report.get("onlyInBefore") or []
    if missing:
        failures.append(f"missing reference shots from best: {missing}")
    failures.extend(diff_report.get("voidWarnings") or [])
    return failures


# ---------------------------------------------------------------------------
# Deterministic audio metrology
# ---------------------------------------------------------------------------

def read_wav_channels(wav_path: Path) -> tuple[int, list[list[float]]]:
    """Read WAV into per-channel sample lists without phase-cancelling downmix."""
    with wave.open(str(wav_path), "rb") as w:
        sr = w.getframerate()
        ch = max(1, w.getnchannels())
        sw = w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if sw == 2:
        raw = array.array("h")
        raw.frombytes(frames)
        if sys.byteorder == "big":
            raw.byteswap()
        interleaved = [v / 32768.0 for v in raw]
    elif sw == 4:
        raw = array.array("i")
        raw.frombytes(frames)
        if sys.byteorder == "big":
            raw.byteswap()
        interleaved = [v / 2147483648.0 for v in raw]
    elif sw == 1:
        interleaved = [(b - 128.0) / 128.0 for b in frames]
    else:
        raise ValueError(f"Unsupported WAV sample width: {sw}")
    n_frames = len(interleaved) // ch
    channels = [interleaved[c : n_frames * ch : ch] for c in range(ch)]
    return sr, channels


def analyze_audio_file(media_path: Path) -> dict[str, Any]:
    if not media_path.exists():
        raise FileNotFoundError(f"Audio file not found: {media_path}")
    tmp_wav: Path | None = None
    try:
        if media_path.suffix.lower() == ".wav":
            sr, channels = read_wav_channels(media_path)
        else:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ffmpeg is required to decode non-WAV media files")
            fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="gamelab-audio-")
            os.close(fd)
            tmp_wav = Path(tmp_name)
            res = subprocess.run(
                [ffmpeg, "-y", "-i", str(media_path), "-ar", "44100", "-sample_fmt", "s16", str(tmp_wav)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if res.returncode != 0:
                raise RuntimeError(f"ffmpeg decode failed: {res.stderr[-300:]}")
            sr, channels = read_wav_channels(tmp_wav)
    finally:
        if tmp_wav and tmp_wav.exists():
            tmp_wav.unlink()

    n_ch = len(channels)
    n_frames = len(channels[0]) if channels else 0
    duration = n_frames / sr if sr and n_frames else 0.0
    if n_frames == 0:
        return {
            "file": str(media_path),
            "method": "decoded_waveform_not_ear",
            "channels": n_ch,
            "durationSec": 0.0,
            "rmsDbfs": -120.0,
            "peakDbfs": -120.0,
            "clippedSamples": 0,
            "silencePct": 100.0,
            "onsetCount": 0,
            "onsetRateHz": 0.0,
        }

    sum_sq = 0.0
    peak = 0.0
    clipped = 0
    for ch_samples in channels:
        for s in ch_samples:
            a = abs(s)
            sum_sq += s * s
            if a > peak:
                peak = a
            if a >= 0.995:
                clipped += 1
    rms = math.sqrt(sum_sq / (n_frames * n_ch))
    rms_db = round(20.0 * math.log10(max(rms, 1e-6)), 2)
    peak_db = round(20.0 * math.log10(max(peak, 1e-6)), 2)

    # 20 ms frame energy across all channels (immune to opposite-phase cancellation)
    hop = max(1, int(sr * 0.02))
    n_blocks = n_frames // hop
    if n_blocks >= 1:
        env: list[float] = []
        for i in range(n_blocks):
            start = i * hop
            end = start + hop
            block_sq = 0.0
            for ch_samples in channels:
                for v in ch_samples[start:end]:
                    block_sq += v * v
            env.append(math.sqrt(block_sq / (hop * n_ch)))
        silent_blocks = sum(1 for e in env if e < 1e-3)
        silence_pct = round(silent_blocks / n_blocks * 100.0, 2)
        mean_env = statistics.mean(env)
        std_env = statistics.pstdev(env) if n_blocks > 1 else 0.0
        thresh = max(0.015, (mean_env + 2.0 * std_env) * 0.35)
        onsets = 0
        last_idx = -10
        prev = env[0]
        for idx, val in enumerate(env):
            if (val - prev) > thresh and (idx - last_idx) >= 5:
                onsets += 1
                last_idx = idx
            prev = val
    else:
        silence_pct = 100.0 if rms < 1e-3 else 0.0
        onsets = 0

    return {
        "file": str(media_path),
        "method": "decoded_waveform_not_ear",
        "channels": n_ch,
        "sampleRate": sr,
        "durationSec": round(duration, 2),
        "rmsDbfs": rms_db,
        "peakDbfs": peak_db,
        "clippedSamples": clipped,
        "silencePct": silence_pct,
        "onsetCount": onsets,
        "onsetRateHz": round(onsets / duration, 2) if duration > 0 else 0.0,
    }


# ---------------------------------------------------------------------------
# Ledger, scoring, plateau detection, pruning, and showcase packager
# ---------------------------------------------------------------------------

def default_config(target: str = "dist/index.html", test_cmd: str = "npm test") -> dict[str, Any]:
    return {
        "target": target,
        "testCommand": test_cmd,
        "viewport": {"width": 1280, "height": 720},
        "quality": 85,
        "maxWidth": 1280,
        "seed": 1337,
        "fixedStepMs": 16.6667,
        "strictWebgl2": False,
        "offline": True,
        "reducedMotion": False,
        "engine": "chromium",
        "maxMedianMs": 16.7,
        "maxP95Ms": 25.0,
        "maxRounds": 3,
        "plateauDelta": 0.5,
        "plateauWindow": 2,
        "timingFrames": 120,
        "shots": [{"name": "start", "waitMs": 600, "actions": []}],
    }


def load_ledger(lab_dir: Path) -> dict[str, Any]:
    return load_json(lab_dir / "ledger.json", {"best": None, "rounds": []})


def save_ledger(lab_dir: Path, ledger: dict[str, Any]) -> None:
    save_json(lab_dir / "ledger.json", ledger)


def record_scores(
    lab_dir: Path,
    round_name: str,
    scores: dict[str, list[float]],
    max_rounds: int = 3,
    plateau_delta: float = 0.5,
    plateau_window: int = 2,
) -> dict[str, Any]:
    if not scores:
        raise ValueError("scores must map reviewer names to non-empty lists of numbers")
    reviewer_means: dict[str, float] = {}
    all_vals: list[float] = []
    for reviewer, vals in scores.items():
        if not vals:
            raise ValueError(f"Reviewer '{reviewer}' has an empty score list")
        nums = [float(v) for v in vals]
        reviewer_means[reviewer] = round(statistics.mean(nums), 2)
        all_vals.extend(nums)

    overall_median = round(statistics.median(all_vals), 2)
    overall_mean = round(statistics.mean(all_vals), 2)

    ledger = load_ledger(lab_dir)
    # Replace existing entry in place so re-scoring preserves chronological order
    entry = {
        "round": round_name,
        "timestamp": utc_now(),
        "scores": scores,
        "reviewerMeans": reviewer_means,
        "overallMean": overall_mean,
        "overallMedian": overall_median,
    }
    rounds = list(ledger.get("rounds", []))
    existing_idx = next((i for i, r in enumerate(rounds) if r.get("round") == round_name), None)
    if existing_idx is not None:
        rounds[existing_idx] = entry
        rounds = [r for i, r in enumerate(rounds) if i == existing_idx or r.get("round") != round_name]
    else:
        rounds.append(entry)
    ledger["rounds"] = rounds
    save_ledger(lab_dir, ledger)

    # Exclude baseline from iteration count & plateau checks
    iter_rounds = [r for r in rounds if r["round"] != "baseline"]
    decision = "continue"
    reason = f"Round {len(iter_rounds)} of {max_rounds}."

    if len(iter_rounds) >= max_rounds:
        decision = "stop_max_rounds"
        reason = f"Reached maxRounds={max_rounds}. Pause for human playtesting."
    elif len(iter_rounds) >= plateau_window + 1:
        recent = iter_rounds[-(plateau_window + 1):]
        deltas = [
            round(recent[i + 1]["overallMedian"] - recent[i]["overallMedian"], 2)
            for i in range(plateau_window)
        ]
        if all(d < plateau_delta for d in deltas):
            decision = "stop_plateau"
            reason = (
                f"Plateau detected: median score deltas {deltas} were all < {plateau_delta} "
                f"for {plateau_window} consecutive rounds. Stop and steer with a human playtest."
            )

    return {
        "round": round_name,
        "overallMean": overall_mean,
        "overallMedian": overall_median,
        "reviewerMeans": reviewer_means,
        "iterationCount": len(iter_rounds),
        "decision": decision,
        "reason": reason,
    }


def promote_best(lab_dir: Path, round_name: str, cwd: Path) -> dict[str, Any]:
    src = resolve_round_dir(lab_dir, round_name, allow_best=False)
    best_dir = (lab_dir / "rounds").resolve() / "best"
    if not src.is_dir():
        raise FileNotFoundError(f"Round directory does not exist: {src}")
    if best_dir.is_symlink() or best_dir.is_file():
        best_dir.unlink()
    elif best_dir.is_dir():
        shutil.rmtree(best_dir)
    shutil.copytree(src, best_dir)

    ledger = load_ledger(lab_dir)
    ledger["best"] = {
        "round": round_name,
        "gitHead": git_head(cwd),
        "updatedAt": utc_now(),
    }
    save_ledger(lab_dir, ledger)
    return ledger["best"]


def prune_lab(lab_dir: Path, keep_last: int = 2, *, preserve=()) -> dict[str, Any]:
    rounds_dir = lab_dir / "rounds"
    if rounds_dir.is_symlink():
        raise ValueError("Unsafe rounds symlink")
    if not rounds_dir.is_dir():
        return {"removedDirs": [], "removedFiles": 0, "freedBytes": 0, "freedMb": 0.0}

    ledger = load_ledger(lab_dir)
    best_round = (ledger.get("best") or {}).get("round")
    protected = {"baseline", "best", *preserve}
    if best_round:
        protected.add(best_round)

    candidates = [
        p for p in rounds_dir.iterdir()
        if p.is_dir() and not p.is_symlink() and p.name not in protected
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime)
    to_remove = candidates[:-keep_last] if keep_last > 0 else candidates

    freed = 0
    removed_dirs: list[str] = []
    removed_files = 0

    for d in to_remove:
        for root_str, _, filenames in os.walk(d, followlinks=False):
            for fname in filenames:
                f = Path(root_str) / fname
                if not f.is_symlink():
                    freed += f.stat().st_size
                removed_files += 1
        shutil.rmtree(d)
        removed_dirs.append(d.name)

    # Also prune raw bulky media (.png, .mp4, .webm) inside non-protected surviving folders
    bloat_exts = {".png", ".mp4", ".webm"}
    for d in rounds_dir.iterdir():
        if not d.is_dir() or d.is_symlink() or d.name in protected:
            continue
        for root_str, dirs, filenames in os.walk(d, followlinks=False):
            # Never descend into symlinked subdirectories
            dirs[:] = [sub for sub in dirs if not (Path(root_str) / sub).is_symlink()]
            for fname in filenames:
                f = Path(root_str) / fname
                if not f.is_symlink() and f.suffix.lower() in bloat_exts:
                    freed += f.stat().st_size
                    f.unlink()
                    removed_files += 1

    return {
        "keptProtected": sorted(protected),
        "removedDirs": removed_dirs,
        "removedFiles": removed_files,
        "freedBytes": freed,
        "freedMb": round(freed / (1024 * 1024), 2),
    }


def pack_showcase(lab_dir: Path, out_dir: Path, title: str = "Game Lab Showcase", *, report=None,
                  report_html="") -> dict[str, Any]:
    from lab_report import reviewer_label

    rounds_dir = lab_dir / "rounds"
    baseline_dir = rounds_dir / ((report["baseline"] or "baseline") if report else "baseline")
    best_dir = rounds_dir / ((report["integrated"] or "best") if report else "best")
    if not report and not best_dir.is_dir():
        raise FileNotFoundError(f"No best round promoted yet ({best_dir}). Run `game-lab keep <round>` first.")

    out_dir.mkdir(parents=True, exist_ok=True)
    pairs: list[tuple[str, str, str]] = []
    final_only = []

    def available(key):
        return not report or report["candidates"].get(report[key], {}).get("evidenceStatus") == "available"

    for p in sorted(best_dir.glob("*.jpg")) if available("integrated") else []:
        if p.stem in {"contact-sheet", "diff-sheet"} or p.stem.startswith("diff-"):
            continue
        after_name = f"{p.stem}-after.jpg"
        shutil.copy2(p, out_dir / after_name)
        b_src = baseline_dir / p.name
        if available("baseline") and b_src.exists():
            before_name = f"{p.stem}-before.jpg"
            shutil.copy2(b_src, out_dir / before_name)
            pairs.append((p.stem, before_name, after_name))
        elif report:
            final_only.append(after_name)
        else:
            pairs.append((p.stem, after_name, after_name))

    if final_only:
        report_html += "<section><h2>Integrated build</h2><p>No verified baseline for these captures.</p>"
        for name in final_only:
            report_html += f'<div class="stage"><img src="{html.escape(name)}" alt="{html.escape(name)}"></div>'
        report_html += "</section>"

    timing = load_json(best_dir / "timing.json", {}) if available("integrated") else {}
    if report:
        ledger = {"best": {"round": report["integrated"] or "none"},
                  "rounds": [dict(round=k, **v["review"]) for k, v in report["candidates"].items() if v.get("review")]}
    else:
        ledger = load_ledger(lab_dir)

    timing_rows = ""
    if timing:
        timing_rows = (
            f"<tr><td>{html.escape(str(timing.get('viewport', '')))}</td>"
            f"<td>{timing.get('frames', '')}</td>"
            f"<td>{timing.get('medianMs', '')}</td>"
            f"<td>{timing.get('p95Ms', '')}</td>"
            f"<td>{timing.get('p99Ms', '')}</td>"
            f"<td>{timing.get('lateFramesOver20ms', '')}</td></tr>"
        )

    score_rows = ""
    for r in ledger.get("rounds", []):
        means = "<br>".join(f"{reviewer_label(k)}: {html.escape(str(v))}"
                            for k, v in (r.get("reviewerMeans") or {}).items())
        if r.get("disclosure"):
            means += f'<br><small>{html.escape(r["disclosure"])}</small>'
        score_rows += (
            f"<tr><td>{html.escape(str(r.get('round', '')))}</td>"
            f"<td>{r.get('overallMean', '')}</td>"
            f"<td>{r.get('overallMedian', '')}</td>"
            f"<td>{means}</td></tr>"
        )

    pairs_js = json.dumps(pairs).replace("<", "\\u003c")
    first_before = pairs[0][1] if pairs else ""
    first_after = pairs[0][2] if pairs else ""

    page_html = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#09161d;color:#edf5f5;font:16px/1.55 system-ui,sans-serif}}
main{{width:min(1080px,92%);margin:auto;padding:28px 0 56px}}
h1,h2{{letter-spacing:-.03em}}h1{{margin:0 0 8px}}section{{padding:22px 0;border-bottom:1px solid #2b3f4a}}
.stage{{position:relative;overflow:hidden;border-radius:6px;background:#040b0f}}.stage img{{display:block;width:100%;height:auto}}
.stage #after{{position:absolute;inset:0;clip-path:inset(0 0 0 var(--at))}}
.line{{position:absolute;left:var(--at);top:0;bottom:0;border-left:2px solid #ffcb52;pointer-events:none}}
nav{{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}}
button{{border:1px solid #45616e;border-radius:5px;padding:8px 14px;background:#132a36;color:#edf5f5;cursor:pointer;font-weight:600}}
button[aria-pressed=true]{{background:#ffcb52;color:#09161d;border-color:#ffcb52}}
input[type=range]{{width:100%;accent-color:#ffcb52;margin-top:10px}}
table{{border-collapse:collapse;width:100%;margin-top:12px;font-variant-numeric:tabular-nums}}
th,td{{padding:8px 10px;border-bottom:1px solid #243944;text-align:left}}th{{color:#7cebd4}}
.muted{{color:#9cb3bd;font-size:.9rem}}
</style>
<main>
<h1>{html.escape(title)}</h1>
<p class="muted">Best round: <b>{html.escape(str((ledger.get('best') or {}).get('round', 'best')))}</b> · {"As of " + html.escape(report["asOf"]) if report else "Packed " + utc_now()}</p>
{report_html}
<section{'' if pairs else ' hidden'}>
<h2>Before and after</h2>
<nav id="views"></nav>
<div class="stage" style="--at:50%"><img id="before" src="{html.escape(first_before)}" alt="Before"><img id="after" src="{html.escape(first_after)}" alt="After"><i class="line"></i></div>
<input id="split" type="range" min="0" max="100" value="50" aria-label="Before and after split">
</section>
<section>
<h2>Frame timing</h2>
<table><thead><tr><th>Viewport</th><th>Frames</th><th>Median (ms)</th><th>p95 (ms)</th><th>p99 (ms)</th><th>Late &gt;20ms</th></tr></thead><tbody>{timing_rows}</tbody></table>
<p class="muted">{html.escape(str(timing.get('note', '')))}</p>
</section>
<section>
<h2>Council scores</h2>
<table><thead><tr><th>Round</th><th>Mean</th><th>Median</th><th>Reviewers</th></tr></thead><tbody>{score_rows}</tbody></table>
<p class="muted">Council scores are not human playtester ratings. Waveform measurements do not establish listening by ear.</p>
</section>
</main>
<script>
const pairs={pairs_js};
const nav=document.getElementById('views'),b=document.getElementById('before'),a=document.getElementById('after'),s=document.getElementById('split'),st=document.querySelector('.stage');
s.oninput=()=>st.style.setProperty('--at',s.value+'%');
pairs.forEach(([name,bf,af],i)=>{{
 const btn=document.createElement('button');btn.textContent=name;
 btn.onclick=()=>{{[...nav.children].forEach(x=>x.setAttribute('aria-pressed',String(x===btn)));b.src=bf;a.src=af;s.value=50;s.oninput()}};
 nav.appendChild(btn);if(i===0)btn.click();
}});
</script>
</html>
"""
    start_html = out_dir / "Start.html"
    start_html.write_text(page_html, encoding="utf-8")

    if report:
        morning = out_dir / "morning.json"
        try:
            previous = load_json(morning, {})
        except (json.JSONDecodeError, UnicodeDecodeError):
            previous = {}
        managed = previous.get("packedImages") if isinstance(previous, dict) else None
        names = {name for _, before, after in pairs for name in (before, after)} | set(final_only)
        images = {name: sha256_file(out_dir / name) for name in sorted(names)}
        if isinstance(managed, dict):
            # Never resolve paths from the old report or remove user replacements.
            for image in out_dir.iterdir():
                if (image.name in managed and image.name not in images
                        and re.fullmatch(r"[A-Za-z0-9_-]+-(before|after)\.jpg", image.name)
                        and not image.is_symlink() and image.is_file()
                        and sha256_file(image) == managed[image.name]
                        and not any(image.samefile(out_dir / name) for name in names)):
                    image.unlink()
        save_json(morning, dict(report, packedImages=images))
        files = {**images, start_html.name: sha256_file(start_html), morning.name: sha256_file(morning)}
        sums = [f"{files[name]}  {name}" for name in sorted(files)]
    else:
        sums = []
        for f in sorted(out_dir.iterdir()):
            if f.is_file() and f.name != "SHA256SUMS.txt":
                sums.append(f"{sha256_file(f)}  {f.name}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    return {"outDir": str(out_dir), "startHtml": str(start_html), "shotsPacked": len(pairs) + len(final_only)}


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def _clear_round_artifacts(out_dir: Path) -> None:
    if not out_dir.is_dir():
        return
    removable_exts = {".jpg", ".jpeg", ".png", ".webp", ".json"}
    for entry in out_dir.iterdir():
        if entry.is_file() and entry.suffix.lower() in removable_exts:
            entry.unlink()


def run_capture_cmd(
    target: str,
    out_dir: Path,
    shots: list[dict[str, Any]],
    viewport: dict[str, int],
    quality: int = 85,
    max_width: int = 1280,
    seed: int | None = 1337,
    fixed_step_ms: float = 16.6667,
    strict_webgl2: bool = False,
    offline: bool = True,
    reduced_motion: bool = False,
    engine: str = "chromium",
    timing_frames: int = 120,
) -> tuple[dict[str, Any], int]:
    validate_shots(shots)
    out_dir.mkdir(parents=True, exist_ok=True)
    _clear_round_artifacts(out_dir)
    shots_file = out_dir / "_shots.json"
    save_json(shots_file, shots)
    cmd = [
        "node",
        str(CAPTURE_MJS),
        "--target", target,
        "--out", str(out_dir),
        "--shots", str(shots_file),
        "--engine", engine,
        "--width", str(viewport.get("width", 1280)),
        "--height", str(viewport.get("height", 720)),
        "--max-width", str(max_width),
        "--quality", str(quality),
        "--seed", "none" if seed is None else str(seed),
        "--fixed-step-ms", str(fixed_step_ms),
        "--timing-frames", str(timing_frames),
    ]
    if strict_webgl2:
        cmd.append("--strict-webgl2")
    if not offline:
        cmd.append("--online")
    if reduced_motion:
        cmd.append("--reduced-motion")

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    shots_file.unlink(missing_ok=True)
    if res.returncode not in (0, 2):
        raise RuntimeError(f"capture.mjs failed:\n{res.stderr or res.stdout}")
    meta = json.loads(res.stdout)

    # Stitch contact sheet (skip cleanly if Pillow/numpy are absent)
    shot_imgs = [(s["name"], out_dir / s["file"]) for s in meta.get("shots", []) if (out_dir / s["file"]).exists()]
    try:
        sheet = stitch_contact_sheet(shot_imgs, out_dir / "contact-sheet.jpg", quality=quality)
        meta["contactSheet"] = sheet.name if sheet else None
    except RuntimeError:
        meta["contactSheet"] = None
    save_json(out_dir / "capture.json", meta)
    return meta, res.returncode


def cmd_init(args: argparse.Namespace) -> int:
    lab_dir = Path(args.lab_dir)
    target = args.target
    if not target:
        for cand in ("dist/Cel-Shift.html", "dist/index.html", "index.html"):
            if Path(cand).exists():
                target = cand
                break
        target = target or "dist/index.html"
    cfg = default_config(target=target, test_cmd=args.test_cmd)
    cfg_path = lab_dir / "config.json"
    save_json(cfg_path, cfg)
    print(json.dumps({"initialized": str(cfg_path), "config": cfg}, indent=2))
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    lab_dir = Path(args.lab_dir)
    cfg = load_json(lab_dir / "config.json", default_config())
    target = args.target or cfg["target"]
    out_dir = resolve_round_dir(lab_dir, args.round, allow_best=False)
    meta, rc = run_capture_cmd(
        target=target,
        out_dir=out_dir,
        shots=cfg.get("shots", [{"name": "start", "waitMs": 600, "actions": []}]),
        viewport=cfg.get("viewport", {"width": 1280, "height": 720}),
        quality=int(cfg.get("quality", 85)),
        max_width=int(cfg.get("maxWidth", 1280)),
        seed=cfg.get("seed", 1337),
        fixed_step_ms=float(cfg.get("fixedStepMs", 16.6667)),
        strict_webgl2=bool(args.strict_webgl2 or cfg.get("strictWebgl2", False)),
        offline=bool(cfg.get("offline", True)),
        reduced_motion=bool(cfg.get("reducedMotion", False)),
        engine=args.engine or cfg.get("engine", "chromium"),
        timing_frames=int(cfg.get("timingFrames", 120)),
    )
    print(json.dumps(meta, indent=2))
    return 0 if rc == 0 else rc


def cmd_diff(args: argparse.Namespace) -> int:
    before = Path(args.before)
    after = Path(args.after)
    out_dir = Path(args.out) if args.out else after
    report = compute_diff(before, after, out_dir, amp=args.amp)
    print(json.dumps(report, indent=2))
    return 1 if report["voidWarnings"] and args.fail_on_void else 0


def cmd_audio(args: argparse.Namespace) -> int:
    report = analyze_audio_file(Path(args.file))
    print(json.dumps(report, indent=2))
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    lab_dir = Path(args.lab_dir)
    cfg = load_json(lab_dir / "config.json", default_config())
    scores = json.loads(args.scores)
    result = record_scores(
        lab_dir=lab_dir,
        round_name=args.round,
        scores=scores,
        max_rounds=args.max_rounds or int(cfg.get("maxRounds", 3)),
        plateau_delta=args.plateau_delta if args.plateau_delta is not None else float(cfg.get("plateauDelta", 0.5)),
        plateau_window=args.plateau_window or int(cfg.get("plateauWindow", 2)),
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_keep(args: argparse.Namespace) -> int:
    res = promote_best(Path(args.lab_dir), args.round, Path.cwd())
    print(json.dumps({"promoted": res}, indent=2))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    res = prune_lab(Path(args.lab_dir), keep_last=args.keep_last)
    print(json.dumps(res, indent=2))
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    lab_dir = Path(args.lab_dir)
    out_dir = Path(args.out) if args.out else lab_dir / "showcase"
    res = pack_showcase(lab_dir, out_dir, title=args.title)
    print(json.dumps(res, indent=2))
    return 0


def validate_capture_gate(meta: dict[str, Any], out_dir: Path) -> list[str]:
    """Validate that a capture produced at least one non-blank shot, even without a baseline."""
    failures: list[str] = []
    shots = meta.get("shots") or []
    if not shots:
        failures.append("capture produced 0 shots")
        return failures
    missing_files = [s["file"] for s in shots if not (out_dir / s["file"]).is_file()]
    if missing_files:
        failures.append(f"captured shot files missing on disk: {missing_files}")
    try:
        failures.extend(check_void_frames(out_dir))
    except RuntimeError as exc:
        failures.append(f"blank-frame validation unavailable: {exc}")
    return failures


def cmd_run(args: argparse.Namespace) -> int:
    lab_dir = Path(args.lab_dir)
    cfg_path = Path(args.config) if args.config else lab_dir / "config.json"
    cfg = load_json(cfg_path)
    if cfg is None:
        raise FileNotFoundError(f"Config not found: {cfg_path}. Run `game-lab init` first.")

    summary = run_gate(args, cfg, (lab_dir / "rounds").resolve() / "best")
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


def run_gate(args, cfg, best_dir):
    out_dir = resolve_round_dir(Path(args.lab_dir), args.round, allow_best=False)
    failures: list[str] = []
    test_cmd = cfg.get("testCommand")
    test_ok = True
    if test_cmd and not args.skip_tests:
        t_res = subprocess.run(test_cmd, shell=True, capture_output=True, text=True, timeout=300)
        if t_res.returncode != 0:
            test_ok = False
            failures.append(f"testCommand failed (exit {t_res.returncode}): {(t_res.stderr or t_res.stdout)[-400:]}")

    offline = bool(cfg.get("offline", True))
    meta, _ = run_capture_cmd(
        target=args.target or cfg["target"],
        out_dir=out_dir,
        shots=cfg.get("shots", [{"name": "start", "waitMs": 600, "actions": []}]),
        viewport=cfg.get("viewport", {"width": 1280, "height": 720}),
        quality=int(cfg.get("quality", 85)),
        max_width=int(cfg.get("maxWidth", 1280)),
        seed=cfg.get("seed", 1337),
        fixed_step_ms=float(cfg.get("fixedStepMs", 16.6667)),
        strict_webgl2=bool(cfg.get("strictWebgl2", False)),
        offline=offline,
        reduced_motion=bool(cfg.get("reducedMotion", False)),
        engine=cfg.get("engine", "chromium"),
        timing_frames=int(cfg.get("timingFrames", 120)),
    )

    if meta.get("pageErrors"):
        failures.append(f"pageErrors: {meta['pageErrors']}")
    if meta.get("consoleErrors"):
        failures.append(f"consoleErrors: {meta['consoleErrors']}")
    if offline and meta.get("externalRequests"):
        failures.append(f"externalRequests: {meta['externalRequests']}")
    if cfg.get("strictWebgl2") and (meta.get("webgl2") or {}).get("floatTargets", 0) > 0:
        failures.append(f"strictWebgl2 floatTargets > 0: {meta['webgl2']}")

    timing = meta.get("timing") or {}
    if meta.get("profilingErrors"):
        failures.append(f"profilingErrors: {meta['profilingErrors']}")
    if int(timing.get("frames", 0)) <= 0 or timing.get("mainFrameProfiled") is False:
        failures.append(f"main-frame timing measurement missing or incomplete: {timing}")
    max_med = float(cfg.get("maxMedianMs", 16.7))
    max_p95 = float(cfg.get("maxP95Ms", 25.0))
    if timing.get("medianMs", 0) > max_med:
        failures.append(f"medianMs {timing['medianMs']} > maxMedianMs {max_med}")
    if timing.get("p95Ms", 0) > max_p95:
        failures.append(f"p95Ms {timing['p95Ms']} > maxP95Ms {max_p95}")

    diff_report = None
    if best_dir is not None and best_dir.is_dir():
        diff_report = compute_diff(best_dir, out_dir, out_dir)
        failures.extend(validate_diff_gate(diff_report))
        if not (meta.get("shots") or []):
            failures.append("capture produced 0 shots")
    else:
        failures.extend(validate_capture_gate(meta, out_dir))

    summary = {
        "round": args.round,
        "passed": len(failures) == 0,
        "testPassed": test_ok,
        "timing": timing,
        "contactSheet": str(out_dir / meta["contactSheet"]) if meta.get("contactSheet") else None,
        "diffSheet": str(out_dir / diff_report["diffSheet"]) if (diff_report and diff_report.get("diffSheet")) else None,
        "failures": failures,
    }
    save_json(out_dir / "gate.json", summary)
    return summary


def cmd_wait_pr(args: argparse.Namespace) -> int:
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("gh CLI not found on PATH")
    events = "com.github.pull_request.review.submitted.v1,com.github.pull_request.state.changed.v1"
    cmd = [gh, "event", "listen", "--resource", args.pr, "--event", events, "--timeout", args.timeout]
    res = subprocess.run(cmd)
    return res.returncode


def load_session_module():
    # A path-based import need not register this module or put its directory on sys.path.
    sys.path.insert(0, str(SCRIPT_DIR))
    try:
        import lab_session
        return lab_session
    finally:
        sys.path.pop(0)


sessions = load_session_module()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="game-lab", description="Standard: bounded V1 rounds. Use session start in a fresh lab for overnight or budgeted campaigns.")
    p.add_argument("--lab-dir", default=DEFAULT_LAB_DIR, help="Lab working directory (default: .game-lab)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="Create .game-lab/config.json")
    sp.add_argument("--target", default="", help="Path to HTML file or http(s) URL")
    sp.add_argument("--test-cmd", default="npm test", help="Unit test command")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("capture", help="Capture JPEG shots, contact sheet, and timing.json")
    sp.add_argument("round", help="Round name (e.g. baseline, round-1)")
    sp.add_argument("--target", default="", help="Override target HTML/URL")
    sp.add_argument("--engine", default="", choices=["", "chromium", "firefox", "webkit"])
    sp.add_argument("--strict-webgl2", action="store_true", help="Mask float color targets and fail if used")
    sp.set_defaults(func=cmd_capture)

    sp = sub.add_parser("diff", help="Compare two capture directories")
    sp.add_argument("before", help="Baseline/best directory")
    sp.add_argument("after", help="Candidate directory")
    sp.add_argument("--out", default="", help="Output directory (defaults to after)")
    sp.add_argument("--amp", type=float, default=4.0, help="Difference amplification factor")
    sp.add_argument("--fail-on-void", action="store_true", help="Exit 1 if any shot looks near-blank")
    sp.set_defaults(func=cmd_diff)

    sp = sub.add_parser("audio", help="Measure decoded waveform RMS/peak/clipping/onsets")
    sp.add_argument("file", help="WAV/MP4/WebM/MP3 file")
    sp.set_defaults(func=cmd_audio)

    sp = sub.add_parser("score", help="Record council scores and compute plateau/stop decision")
    sp.add_argument("round", help="Round name")
    sp.add_argument("--scores", required=True, help='JSON keyed by role (full model name and version), e.g. \'{"Art direction (Claude Opus 4.6)":[4,6]}\'')
    sp.add_argument("--max-rounds", type=int, default=0)
    sp.add_argument("--plateau-delta", type=float, default=None)
    sp.add_argument("--plateau-window", type=int, default=0)
    sp.add_argument("--experiment", action="store_true", help="Session: compare without advancing rounds")
    sp.add_argument("--evidence", help="Session: same reviewer keys as --scores, each mapped to a list of {kind,ref} observations")
    sp.add_argument("--disclosure", help="Session: explain fewer than three reviewers")
    sp.add_argument("--metrics", help="Session: JSON scenario observations (see SKILL.md)")
    sp.set_defaults(func=cmd_score)

    sp = sub.add_parser("keep", help="Promote a round to best")
    sp.add_argument("round", help="Round name to promote")
    sp.add_argument("--artifact", help="Session: independent, immutable copy of the gated standalone file")
    sp.add_argument("--reason", help="Session: integration rationale and playability checks")
    sp.set_defaults(func=cmd_keep)

    sp = sub.add_parser("run", help="Run full gate: tests -> capture -> timing/WebGL2 -> diff vs best")
    sp.add_argument("round", help="Round name")
    sp.add_argument("--config", default="", help="Path to config.json")
    sp.add_argument("--target", default="", help="Override target HTML/URL")
    sp.add_argument("--skip-tests", action="store_true", help="Skip testCommand")
    sp.add_argument("--approach", help="Session: implementation tried in this round")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("prune", help="Remove superseded round captures and raw media bloat")
    sp.add_argument("--keep-last", type=int, default=2, help="Number of recent candidate rounds to keep")
    sp.set_defaults(func=cmd_prune)

    sp = sub.add_parser("pack", help="Build offline Start.html showcase and SHA256SUMS.txt")
    sp.add_argument("--out", default="", help="Output showcase directory")
    sp.add_argument("--title", default="Game Lab Showcase", help="Showcase page title")
    sp.set_defaults(func=cmd_pack)

    sp = sub.add_parser("wait-pr", help="Event-driven PR wait via gh event listen")
    sp.add_argument("pr", help="Full PR URL (e.g. https://github.com/owner/repo/pull/22)")
    sp.add_argument("--timeout", default="30m", help="Wait timeout (default: 30m)")
    sp.set_defaults(func=cmd_wait_pr)

    sessions.add_commands(sub)
    return p


def main(argv: list[str] | None = None, *, clock=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        module = sys.modules.get(__name__) or SimpleNamespace(**globals())
        return sessions.dispatch(args, module, clock or (lambda: datetime.now(timezone.utc)))
    except Exception as exc:
        sys.stderr.write(f"game-lab error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
