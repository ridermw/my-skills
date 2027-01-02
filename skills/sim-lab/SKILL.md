---
name: sim-lab
description: Use when iterating on browser games or web exports, comparing gameplay and visual candidates, measuring Playwright frame times or audio, evaluating council plateaus, or running overnight or budgeted improvement campaigns.
---

# sim-lab

The CLI measures and advises; the calling agent explores, builds, evaluates and integrates. **User scope, absolute caps, launcher limits and explicit stop instructions always win.**

## Choose the policy first

| Policy | Authorization and stopping behavior |
|---|---|
| Standard (default, no `session start`) | Existing configs, `ledger.json`, commands and JSON. Obey `continue`, `stop_plateau` or `stop_max_rounds` (default 3). `keep` copies evidence, not a recoverable build. |
| Overnight | Explicit `session start --mode overnight --duration 8h` or `--deadline 2027-01-01T07:00:00-08:00`. Optional `--budget`. A round cap ends **one campaign**. |
| Budgeted | `session start --mode budgeted --budget 5000 --unit credits`; optional duration or deadline. Supply reliable usage and a campaign `--cost` estimate. |

For authorized continuous development:

Completing the requested features establishes the minimum deliverable. When authorized time and resources remain, identify and pursue the next most valuable improvement. Reaching a campaign limit is not a reason to end an overnight session.

At each boundary, rank remaining opportunities by player impact, risk and available time. Consider a new activity, explorable area, emergent NPC behavior, more convincing motion, better onboarding or accessibility, not just polish. Return to an objective only with a materially different hypothesis or new evidence; never rename work to bypass limits. No cosmetic pixel churn, sleeping to fill time or spending to exhaust a budget.

## Prerequisites & invocation

- **Core policy, reporting and WAV:** Python 3.9+ standard library. Copy the entire skill folder. `wait-pr` also requires `gh`.
- **Browser capture (`capture`, `run`):** Node.js 18+ and `playwright` or `playwright-core` (resolved from `SIM_LAB_PLAYWRIGHT_PATH`, active repo `node_modules`, or `~/.cache/sim-lab/node_modules`).
- **`run`, `session verify`, `diff` and contact sheets:** Python `Pillow` and `numpy`; gates fail closed without image validation.
- **Non-WAV audio (`audio` on `.mp4`/`.webm`/`.mp3`):** `ffmpeg`.

### Projects that used `game-lab`

`sim-lab` is the new name of `game-lab`. Rename `.game-lab` to `.sim-lab` in the project and in its `.gitignore`. The CLI stops if it finds evidence only in the old folder; `--lab-dir .game-lab` continues to use that folder. Do not rename it while an open session has its build or artifact inside `.game-lab`, because the session stores those paths; finish that session with `--lab-dir` first. These old names still work when the new ones are absent: `GAME_LAB_PLAYWRIGHT_PATH` and `~/.cache/game-lab`. Pages can still look for `window.__gameLabStep`.

## Overnight example (Bash)

Run in the game repository, in stages. Start with a fresh ignored lab; never reset an existing session. This example assumes a standalone `dist/index.html`, `npm test` covering controls and **real** council JSON files supplied at each review. For multi-file exports set `"buildRoot": "dist"` in `config.json` before starting and snapshot the entire directory instead. Use standard capture for URLs; session verification needs local build bytes.

```bash
lab() { python3 "$HOME/.copilot/skills/sim-lab/scripts/sim_lab.py" --lab-dir .sim-lab/night "$@"; }
review() { lab score "$1" --scores "$(cat "$1.scores.json")" --evidence "$(cat "$1.refs.json")"; }
integrate() {
  mkdir -p snapshots && test ! -e "snapshots/$1.html" &&
  cp dist/index.html "snapshots/$1.html" &&
  lab keep "$1" --artifact "snapshots/$1.html" --reason "$2"
}
lab init --target dist/index.html --test-cmd 'npm test'
# Configure repeatable input routes, timing thresholds and buildRoot now.
lab session start --mode overnight --duration 8h --rubric animation,fun,performance
lab run baseline
# Obtain the independent reviews before invoking review; check each result.
review baseline
integrate baseline 'Initial build; movement and restart passed'
lab campaign start movement --objective 'Responsive traversal' --hypothesis 'Buffer jumps' \
  --impact 'Fewer missed ledges' --targets animation,fun --estimate 90m
# Implement and build; check status again after interruptions.
lab session status
lab run jump1 --approach 'Buffer one jump just before touchdown'
review jump1
# Only if justified by the gate, input route and reviews:
integrate jump1 'Fewer missed jumps; controls and timing passed'
lab campaign end --outcome completed --reason 'Input goal met' --opportunities 'Explore new paths'
lab session note --regressions 'None observed on the test route' --opportunities 'Try a hillside shortcut'
lab prune --keep-last 2
lab session resume
# Repeat the campaign block with the highest-value feasible new hypothesis.
# Only when entering finalization, with the integrated bytes in dist:
lab session finalize
lab session verify && lab session finish --reason completed --evidence 'Full gate and traversal passed'
lab pack
```

## Session decisions and pitfalls

Read `decision`, `reason`, `evidence`, `next`, `sessionMayContinue` and `constraints` after each step. Baselines do not count as improvement rounds unless the user explicitly counts them. `status` and `resume` recompute UTC wall time (sleep counts; no deadline reset). `--reserve 0.15` holds back 72 minutes of the original eight hours and 15% of any budget. Commands do not interrupt work already running.

| Decision or red flag | Action |
|---|---|
| `establish_baseline` / `continue_campaign` | Gate and assess a build. Compare competing hypotheses from the same integration with `score ... --experiment`; `candidate select NAME` counts one, not all. Never auto-promote the latest. |
| `investigate_regression` / `recommend_restore_best` | Failed gates are rejected. For a scored setback use `candidate reject NAME --reason ...`. Investigate; verify the known-good artifact before any manual recovery. Never reset Git or discard uncommitted work. |
| `pivot_objective` / `start_next_campaign` | Close the active campaign (`--outcome completed` or `abandoned`, reason and remaining opportunities). Reassess from the verified integration. Plateau is a direction change, not a session stop. |
| `try_smaller_improvement` | Historical median campaign time no longer fits. Estimate a smaller meaningful task or finalize. |
| `begin_finalization` | No speculation. Resolve outstanding candidates, recheck actual gameplay, run `session verify`, finish and pack. |
| `stop_deadline`, `stop_budget`, `stop_blocked` | Stop discretionary work. If usage alone is stale or absent, refresh it before resuming. If no reliable reading is available, do not wait or guess. Record `session finish --reason deadline`, `budget` or `blocked` with `--evidence`. |
| No valuable work or explicit stop | `session finish --reason no_valuable_work --evidence '...'` or `--reason user`; give concrete evidence, `--regressions` and `--opportunities`. Pack even early exits. All finished sessions are terminal. |

For budgets, `session usage --observed 120 --at 2027-01-01T01:00:00Z` records **cumulative session** units, not deltas. Omit `--at` only for a current reading. An optional `--estimated` total never replaces measured usage. Unknown or stale (`--fresh-for 30m`) blocks work; never invent zero. Use authorized aggregate counters only. No provider access, private logs or billing enforcement; launcher credit caps may be soft.

For handoff, update `session note` as issues change. A fresh agent starts with `session resume`: read the live constraints and decision, recorded build path and hash, latest objective, experiments, rejections and open work. Verify the artifact before use. Follow `handoff.history` into `session.json` only for earlier campaigns or more detail. `usageHistory` holds timestamped totals, **not** charges to the active campaign; future role, model and token-category breakdowns belong alongside these observations, not in budget arithmetic.

## Evidence and Council of Three

- Use three fresh independent reviewers for substantial candidates, milestones and final acceptance. Prefer different frontier families and complementary craft, gameplay and engineering expertise. Every reviewer scores **every** category, in rubric order, 0–10 or `null` for unassessed. Never invent reviewers. `--disclosure` explains fewer than three for probes; integration requires three. Small probes can just use `capture`.
- Lead with the **role** and put the full model name, including version, in parentheses: **Gameplay** (GPT-5.4), **Art direction** (Claude Opus 4.6), **Engineering** (Gemini 3.1 Pro). Use the actual assignments and identical `Role (Full model name)` keys in `--scores` and `--evidence`. Never guess a missing version. Keep sheets and timing/diff JSON in short-lived review contexts, not raw frames in the parent.
- Default score order: intended-style fidelity, visual fidelity, lighting, materials/textures, environmental detail, effects, animation, physics, sound design, immersion, gameplay enjoyment, art direction, performance, wow. See `session start --help` for exact keys.
- Record what each reviewer actually experienced, not what was available. Example reference entry: `{"Art direction (Claude Opus 4.6)":[{"kind":"frame_sequence","ref":"walk.jpg"}]}`. Other kinds: `screenshot`, `contact_sheet`, `video_playback`, `waveform`, `listening`, `interactive`, `human_playtest`, `measurement`. Legacy strings mean unspecified. Use `null` for `animation` without actual playback (`video_playback`) or interactive traversal (`interactive`), and for `sound` without `listening`. A chronological sheet proves neither. Apply the same discipline to custom categories; the CLI checks declarations, not media consumption.
- A staged screenshot is not traversal. Supply `score ... --metrics '{"tutorial.waitMs":{"value":280,"max":500,"step":-100,"kind":"input","evidence":"route-1 trace"}}'`. Stable scenario/unit keys, same `kind` (`staged`, `scripted`, `input`, `human`), optional signed meaningful `step` and hard `min`/`max`. Repeat gates every round. Neither scripted success nor a model judgment proves fun. Decoded waveform analysis is not listening.
- The session fixes the rubric and capture config. Targeted median, overall mean/median or objective gains can prevent a plateau. Missing targets, fewer than two samples or a spread of four points break comparability. A two-point category loss or adverse metric step blocks integration. Default plateau: two comparable gains below 0.5; at three rounds the campaign cap takes precedence.
- `candidate accept NAME --reason ...` can record a preferred candidate separately. `keep` checks unchanged gated bytes, evidence and an independent matching artifact; preserve all runtime dependencies and source separately. A screenshot, dirty HEAD or hash alone cannot restore a game. No automatic restore. Use unique round names; after interruption resume, retry an uncommitted score or promotion, or run under a fresh name. A busy lab rejects concurrent writers.
- Pruning protects original, active and integrated evidence plus recent rounds. `pack` uses the last persisted timestamp and observations, rechecks evidence availability and writes offline `showcase/Start.html`, `morning.json` and checksums without inference. Check category losses and missing coverage separately from the mean. Inspect local paths and reviewer references before sharing.

## Standard CLI quick reference

| Command | Purpose |
|---|---|
| `sim-lab init [--target FILE_OR_URL] [--test-cmd CMD]` | Create `.sim-lab/config.json` with default shots and performance thresholds. |
| `sim-lab capture <round> [--target ...] [--strict-webgl2]` | Launch headless Chrome/Chromium via Playwright, run declarative `shots`, record `timing.json` (`median`/`p95`/`p99`/`late`), save JPEGs (`q=85`, `<=1280px`), and stitch `contact-sheet.jpg`. |
| `sim-lab diff <before_dir> <after_dir> [--out DIR]` | Compute per-shot MAE, RMSE, PSNR, dark/void %, clipped %, mean luma delta; write amplified-diff images and `diff-sheet.jpg` + `diff.json`. |
| `sim-lab audio <file>` | Decode `.wav`/`.mp4`/`.webm`/`.mp3` into RMS/peak dBFS, clipping count, silence %, and transient onset cadence JSON. Always discloses `"method": "decoded_waveform_not_ear"`. |
| `sim-lab run <round> [--config PATH]` | Full gate: `testCommand` → `capture` (enforcing timing, zero console/page errors, optional strict WebGL 2) → `diff` vs. `best`. Exits non-zero on failure. |
| `sim-lab score <round> --scores JSON` | Append council scores to `.sim-lab/ledger.json`, compute median delta, and return `continue`, `stop_plateau`, or `stop_max_rounds`. |
| `sim-lab keep <round>` | Promote `<round>` to `best` in `.sim-lab/ledger.json` and update `.sim-lab/rounds/best`. |
| `sim-lab prune [--keep-last 2]` | Delete superseded round folders (always preserving `baseline`, `best`, and the latest N rounds) plus stray `.png`/`.mp4`/`.webm` files; print MB freed. |
| `sim-lab pack [--out DIR]` | Generate a self-contained dark-mode `Start.html` showcase (before/after split slider, council scores, timing table) + `SHA256SUMS.txt`. |
| `sim-lab wait-pr <pr> [--timeout 30m]` | Event-driven PR review/state wait via `gh event listen` instead of `sleep` polling loops. |

## Config schema (`.sim-lab/config.json`)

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
