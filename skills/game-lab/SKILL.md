---
name: game-lab
description: Deterministic capture, visual diff, frame-time/WebGL2 gate, audio metrology, plateau-guarded hill-climbing ledger, lab pruning, showcase packager, and event-driven PR wait for iterative browser/3D game sessions. Use during long-running or council-driven game builds instead of writing ad-hoc Playwright capture, pixel-diff, timing, or PR-polling scripts.
---

# game-lab

Deterministic harness for iterative browser and 3D game sessions. Replaces ad-hoc `pilot.mjs`, `compare.py`, `cadence.mjs`, `no-target.mjs`, audio-check, showcase, and PR-polling scripts with one CLI (`game-lab`, backed by `scripts/game_lab.py` and `scripts/capture.mjs`).

## Why use it

- **Prevents context & disk bloat:** Captures `<=1280px` JPEGs (`q=85`) + labeled contact sheets (`contact-sheet.jpg`) instead of raw DPR-2 PNGs, and `game-lab prune` keeps only `baseline`, `best`, and the last 2 candidate rounds.
- **Enforces hard gates in code, not prose:** `game-lab run` runs unit tests, headless browser capture, frame-time timing (configured defaults: `median <= 16.7 ms`, `p95 <= 25.0 ms`), zero console/page errors, unconditional blank/void-frame checks on every captured shot, optional strict WebGL 2 no-float-target checks (`--strict-webgl2` / `"strictWebgl2": true`), and before/after visual metrology — exiting non-zero on regression.
- **Stops plateau burns automatically:** `game-lab score` tracks fresh cross-model council JSON scores in `.game-lab/ledger.json` and emits `stop_max_rounds` (default 3) or `stop_plateau` (`< 0.5` median gain across 2 consecutive rounds).

## Prerequisites & invocation

- **Core commands (`init`, `audio` for `.wav`, `score`, `keep`, `prune`, `pack`, `wait-pr`):** Python 3 standard library only (`wait-pr` also requires `gh`).
- **Browser capture (`capture`, `run`):** Node.js 18+ and `playwright` or `playwright-core` (resolved from `GAME_LAB_PLAYWRIGHT_PATH`, active repo `node_modules`, or `~/.cache/game-lab/node_modules`).
- **Image diff & contact sheets (`diff`, contact-sheet stitching, `maxWidth` downscaling):** Python `Pillow` and `numpy`.
- **Non-WAV audio (`audio` on `.mp4`/`.webm`/`.mp3`):** `ffmpeg`.

Invoke via `scripts/game_lab.py` directly (or symlink it onto `PATH` as `game-lab`):

```bash
# Optional one-time launcher symlink
ln -sfn "<skill-dir>/scripts/game_lab.py" ~/.local/bin/game-lab

# Or call directly without installing a launcher
GAME_LAB="python3 <skill-dir>/scripts/game_lab.py"

# 1. Initialize once in the game repo (creates .game-lab/config.json; add .game-lab/ to .gitignore)
$GAME_LAB init --target dist/Cel-Shift.html --test-cmd "npm test"

# 2. Capture & gate the baseline, then promote it to best
$GAME_LAB run baseline
$GAME_LAB keep baseline

# 3. After each builder pass, run the deterministic gate
$GAME_LAB run round-1

# 4. Have FRESH cross-model reviewers (e.g., rubber-duck) inspect ONLY
#    .game-lab/rounds/round-1/contact-sheet.jpg, diff-sheet.jpg, timing.json, diff.json.
#    Never view dozens of raw PNGs in the parent orchestrator thread.

# 5. Record reviewer scores and obey the stopping decision
$GAME_LAB score round-1 --scores '{"graphics":[4,6,5],"kinetics":[3,6,5],"direction":[4,6,5]}'
# -> prints {"decision": "continue" | "stop_plateau" | "stop_max_rounds", ...}

# 6. Keep improvements (or git reset --hard on regression), then prune old captures
$GAME_LAB keep round-1
$GAME_LAB prune --keep-last 2

# 7. Package the final offline before/after showcase
$GAME_LAB pack --out .game-lab/showcase
```

## Subcommands

| Command | Purpose |
|---|---|
| `game-lab init [--target FILE_OR_URL] [--test-cmd CMD]` | Create `.game-lab/config.json` with default shots and performance thresholds. |
| `game-lab capture <round> [--target ...] [--strict-webgl2]` | Launch headless Chrome/Chromium via Playwright, run declarative `shots`, record `timing.json` (`median`/`p95`/`p99`/`late`), save JPEGs (`q=85`, `<=1280px`), and stitch `contact-sheet.jpg`. |
| `game-lab diff <before_dir> <after_dir> [--out DIR]` | Compute per-shot MAE, RMSE, PSNR, dark/void %, clipped %, mean luma delta; write amplified-diff images and `diff-sheet.jpg` + `diff.json`. |
| `game-lab audio <file>` | Decode `.wav`/`.mp4`/`.webm`/`.mp3` into RMS/peak dBFS, clipping count, silence %, and transient onset cadence JSON. Always discloses `"method": "decoded_waveform_not_ear"`. |
| `game-lab run <round> [--config PATH]` | Full gate: `testCommand` → `capture` (enforcing timing, zero console/page errors, optional strict WebGL 2) → `diff` vs. `best`. Exits non-zero on failure. |
| `game-lab score <round> --scores JSON` | Append council scores to `.game-lab/ledger.json`, compute median delta, and return `continue`, `stop_plateau`, or `stop_max_rounds`. |
| `game-lab keep <round>` | Promote `<round>` to `best` in `.game-lab/ledger.json` and update `.game-lab/rounds/best`. |
| `game-lab prune [--keep-last 2]` | Delete superseded round folders (always preserving `baseline`, `best`, and the latest N rounds) plus stray `.png`/`.mp4`/`.webm` files; print MB freed. |
| `game-lab pack [--out DIR]` | Generate a self-contained dark-mode `Start.html` showcase (before/after split slider, council scores, timing table) + `SHA256SUMS.txt`. |
| `game-lab wait-pr <pr> [--timeout 30m]` | Event-driven PR review/state wait via `gh event listen` instead of `sleep` polling loops. |

## Config schema (`.game-lab/config.json`)

```json
{
  "target": "dist/Cel-Shift.html",
  "testCommand": "npm test",
  "viewport": { "width": 1280, "height": 720 },
  "quality": 85,
  "maxWidth": 1280,
  "seed": 1337,
  "fixedStepMs": 16.6667,
  "strictWebgl2": false,
  "offline": true,
  "maxMedianMs": 16.7,
  "maxP95Ms": 25.0,
  "maxRounds": 3,
  "plateauDelta": 0.5,
  "plateauWindow": 2,
  "timingFrames": 120,
  "shots": [
    { "name": "start", "waitMs": 600, "actions": [] }
  ]
}
```

- Each shot's `actions` array supports `{ "click": "<selector>" }`, `{ "press": "<key>" }`, `{ "down": "<key>" }`, `{ "up": "<key>" }`, `{ "waitMs": 250 }`, `{ "stepFrames": 10 }`, and `{ "eval": "<js>" }`.
- When `seed` and `fixedStepMs` are set, `capture.mjs` seeds `Math.random` (Mulberry32) and steps `requestAnimationFrame` / `performance.now` / `Date.now` deterministically during shot capture, then switches back to native real-time `requestAnimationFrame` before running the frame-timing phase. Set `"fixedStepMs": 0` to disable virtual clock stepping.

## Guardrails

- Inspect `contact-sheet.jpg` and `diff-sheet.jpg` inside **short-lived reviewer subagents**, not the long-lived parent thread.
- Always spawn **fresh** reviewer contexts each round; do not reuse a council thread past 2 rounds.
- `game-lab audio` measures waveforms, not human listening — disclose that in any report or showcase.
- Playwright resolution checks `GAME_LAB_PLAYWRIGHT_PATH`, the active repo's `node_modules`, and `~/.cache/game-lab/node_modules`.
