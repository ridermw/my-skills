# my-skills

Portable, self-contained **agent skills** for GitHub Copilot CLI, Claude Code,
and Cursor.

A "skill" is a folder with a `SKILL.md` entry point and YAML frontmatter that an
AI coding agent loads and follows. Larger skills include supporting Markdown
files loaded on demand. Copy the whole folder, not just the entry point; the
skill's own instructions travel together without a build or installation step.

## Skills

| Skill | Author | What it does |
| --- | --- | --- |
| [`project-room`](skills/project-room/) | this repo | Turn a messy pile of sources into an inspectable "project room" — source inventory, duplicate/conflict/missing-context logs, per-source summaries, working brief — then draft a **grounded, source-cited deliverable** from the reviewed room. Preparation before drafting; stable source IDs; never overwrites originals or invents facts. Works with zero prior setup. |
| [`adversarial-review`](skills/adversarial-review/) | this repo | Pressure-test an idea, plan, or change with genuinely independent reviewers instead of a generic pros/cons list. One optional intensity control (`low`, default `auto`, or `max`) governs history reuse and reviewer investment; the skill infers SPAR for decisions and Rubber Duck for selected paths unless explicitly forced. At `max`, and at `auto` when material disagreement or suspected overstatement appears, the review challenges those claims to prioritize actionable, high-impact findings: cross-examination when reviewer follow-up is available, or a disclosed independent- or self-challenge fallback otherwise. A full panel prefers the latest frontier GPT Astra and Gemini Carbon plus Claude or Grok. It requests `xhigh` where available, then `high`, without pinning versions. |
| [`sync-repos`](skills/sync-repos/) | this repo | Bulk-update a folder of git clones in one pass: fetch, fast-forward, and report what advanced, what's dirty, what diverged, and what errored. Deliberately safe — `fetch` and `--ff-only` only; never force, reset, stash, or push. |
| [`skills-sync`](skills/skills-sync/) | this repo | Refresh installed skills with the CLI's own commands, then find the ones not earning their place. A read-only audit reads Copilot CLI and Scout session logs to list skills that are never used, no longer used, too heavy, or broken. Approved removals are moved to an archive and can be restored. |
| [`game-lab`](skills/game-lab/) | this repo | Gate browser games with deterministic captures, visual diffs, frame timing, gameplay evidence and council scores. Standard runs stay bounded; opt-in overnight and budgeted sessions pivot between campaigns, protect verified builds and package an offline morning report. |
| [`sim-factory`](skills/sim-factory/) | this repo | Move approved GitHub issues to reviewed pull requests when several agents share one queue. Explains which issue is next, gives one worker an exclusive claim that expires, records test receipts for the exact commit merged with its base, and lists what blocks a merge. Works with any project on github.com or GitHub Enterprise. A person merges; the tool has no merge, deploy or settings command. A read-only [board](skills/sim-factory/SKILL.md#see-the-board) shows what waits for you, what moves and what is next. It can learn from repeated failures and [measure its own changes](skills/sim-factory/improving.md). |
| [`ado-pr-build-monitor`](skills/ado-pr-build-monitor/) | this repo | Watch an Azure DevOps PR's build/policy gates to a terminal state, confirm work-item linkage, and on failure surface the failing stage plus root-cause log lines. Read-only: never comments, votes, or completes the PR. |
| [`plan-exit-review`](skills/plan-exit-review/) | [Garry Tan](https://github.com/garrytan/gstack) (MIT), adapted | Bounded, interactive engineering-readiness review of a plan before coding: scope challenge → architecture → code → tests → performance, with recommendation-first questions. Review only. |
| [`plan-mega-review`](skills/plan-mega-review/) | [Garry Tan](https://github.com/garrytan/gstack) (MIT), adapted | Maximum-rigor review for high-risk/cross-cutting plans (EXPANSION / HOLD / REDUCTION): system audit, failure-mode registry, threat model, observability + deploy. Review only. |

## Extensions

One optional extra lives outside `skills/`:
[`extensions/project-room-browser`](extensions/project-room-browser/) — a Copilot
CLI **canvas** that browses a `project-room` folder (inventory, drift signals,
Teams conversation coverage, files). It is a JavaScript canvas with a native
read-only filesystem helper, not a portable skill, and
is kept in this repo so it stays in step with the skill whose rules it reads.
It uses private per-instance launch links, bounded in-room file reads, and
separate capture/reconciliation signals. Coverage freshness uses current evidence;
historical or ambiguous sources cannot certify it. Its README includes the
development test commands. Install it with `npm run install:canvas`; Rust/Cargo
is required to build the host helper, but not during normal canvas use.
This does not change the skills' copy-a-folder installation.

## Install

Each skill is a folder under `skills/`. Install one by copying (or symlinking)
its folder into your tool's skills directory as `<skill-name>/SKILL.md`.

**GitHub Copilot CLI**
```bash
git clone https://github.com/ridermw/my-skills
cp -R my-skills/skills/<skill-name> ~/.copilot/skills/<skill-name>
```

**Claude Code**
```bash
cp -R my-skills/skills/<skill-name> ~/.claude/skills/<skill-name>
```

**Cursor / other agents**: copy `skills/<skill-name>/` into your tool's skills
directory.

Install all of them at once:
```bash
cp -R my-skills/skills/* ~/.copilot/skills/
```

Then invoke one — say "use the project-room skill", or use a trigger phrase from
the skill's description (e.g. "organize my sources", "sync all my repos",
"pressure-test this plan").

### Requirements

Most skill folders contain Markdown instructions only. Script-backed skills
keep their helper scripts self-contained under `scripts/` and declare any
runtime prerequisites below:

- `skills-sync` — needs Python 3.9 or later and the Copilot CLI. Its usage evidence
  comes from local session logs, so it knows nothing about use on other machines.
  Archiving is tested on macOS and Linux; the Windows path is untested.
- `game-lab` — Python 3.9+ stdlib for session policy, scoring, retention,
  reporting and WAV metrology; `gh` for `wait-pr`, `ffmpeg` for other audio.
  Browser capture needs Node.js 18+, `playwright` or `playwright-core` and a
  compatible browser. `Pillow` and `numpy` enable contact sheets and are
  required for `diff`, `run` and `session verify` (including blank-frame checks).
  See the [overnight example](skills/game-lab/SKILL.md#overnight-example-bash).
  Start in a fresh lab; existing ledgers retain standard stopping behavior.

- `sim-factory` — Python 3.9+ stdlib, Git 2.38+ and the `gh` CLI. Workers need permission to
  push branches. GitHub Actions is not necessary. Try it without an account or network:
  `python3 skills/sim-factory/examples/dry_run.py`. Commands write to the remote only with
  `--apply`. See [Connect a project](skills/sim-factory/SKILL.md#connect-a-project) and the
  [limits](skills/sim-factory/SKILL.md#limits).
- `sync-repos` — needs `git` on `PATH` and an agent that can run shell commands.
  Its reference loop uses Bash/POSIX utilities; native Windows hosts need Git
  Bash/WSL or a faithful PowerShell translation. Fetch filters are preserved;
  stale or unverifiable selected refs produce errors, not guessed sync results.
  One captured checkout state governs reports and updates; changed state is
  skipped, and behind-counts use the captured HEAD rather than a moving ref.
- `ado-pr-build-monitor` — needs Azure DevOps access, via either the
  [Azure DevOps MCP server](https://github.com/microsoft/azure-devops-mcp) or the
  Azure CLI with the `azure-devops` extension. Logs require authenticated GET
  access to the Build API when the connector does not expose them.
- `plan-mega-review` — works locally on its own. Its optional independent pass
  reuses an installed `adversarial-review` skill and available subagent tools;
  missing optional capabilities are disclosed rather than guessed.

## Updating

```bash
cd my-skills && git pull
cp -R skills/<skill-name> ~/.copilot/skills/<skill-name>   # re-copy after pull
```
(Or symlink `~/.copilot/skills/<skill-name>` → this repo's folder to skip the copy.)

A copied folder does not change when you pull. For `adversarial-review`, use a
symbolic link to a persistent clone, not a temporary worktree. Keep the old copy
as a backup:

```bash
mv ~/.copilot/skills/adversarial-review ~/.copilot/skills/adversarial-review.backup-$(date +%Y%m%d)
ln -s "$PWD/skills/adversarial-review" ~/.copilot/skills/adversarial-review
```

### Check the installed version

`adversarial-review` shows `Updated: <Month Day, Year>` under its title. Change
that date in the same commit as any change to the skill text. Two changes on the
same day have the same date, so compare the content too:

```bash
readlink ~/.copilot/skills/adversarial-review
diff -u ~/.copilot/skills/adversarial-review/SKILL.md skills/adversarial-review/SKILL.md
```

No output from `diff` means that the installed text and the repository text are
the same. Agents load the text that existed when the session started. Start a new
session after you change the installed skill.

### Follow-up audit

`scripts/audit_adversarial_review.py` reads local Copilot CLI session logs and
writes nothing. It compares real loads of the current skill text with the
thresholds in `scripts/adversarial-review-audit-baseline.json`. The baseline
records the rules and the metrics before the change.

```bash
python3 scripts/audit_adversarial_review.py          # summary
python3 scripts/audit_adversarial_review.py --json   # full result
```

Exit code 2 means pending: fewer than 50 successful loads since the current
text first loaded. Stale or unknown loads in that window count toward the 50
and fail the content check.
Exit code 0 means that all thresholds pass. Exit code 1 means that at least one
threshold fails. Do not make test loads to reach the count. Add the session IDs
of test or verification sessions to `exclude_sessions`.

## Contributing

To report a bug, an idea or a result from your own repository, open
[a new issue](https://github.com/ridermw/my-skills/issues/new/choose).
[CONTRIBUTING.md](CONTRIBUTING.md) explains the report format, the approval step
and the outcome check.

Each skill must stay **self-contained** — a single `SKILL.md`, plus optional
supporting `.md` files (or self-contained helper scripts under `scripts/` when
deterministic verification belongs in code rather than prose) in the same
folder. No machine-specific paths, no private tools, and any runtime
prerequisites for script-backed skills must be explicitly documented in
`SKILL.md` and `README.md`. A skill must work by copying its folder and
installing only its documented runtimes. Be honest about guardrails. PRs
welcome.

Keep `description` within the Agent Skills specification's 1,024-character
limit. `allowed-tools`, where used, is a space-separated scalar; its
host-specific preapproval hints do not replace a skill's written safety rules.

### Verification

Repository-only regression coverage lives outside the distributable skill
folders. With Python 3.9+, Git, and Bash:

```bash
python3 -B -m unittest discover -s tests -v
```

With the browser prerequisites above, run the synthetic eight-hour game-lab
replay in seconds: `GAME_LAB_BROWSER=1 python3 -B -m unittest discover -s tests -p test_game_lab_browser.py`.
It uses real local captures and an injected session clock, not live reviewers.

The suite executes the shipped shell examples in temporary local Git
repositories and room fixtures, and checks scalar frontmatter constraints.
Metadata regressions reject empty values and unquoted YAML flow collections
while preserving plain and quoted scalars.
It needs no network, Azure credentials, or third-party Python packages.
`tests/skill_scenarios.json` supplies dry-run agent scenarios for the ADO,
review-mode, and room-maintenance instructions; run them against the full
affected skills before changing their workflow. These are separate from the
automated suite and do not claim live Azure integration coverage.

## Credits & third-party skills

`plan-exit-review` and `plan-mega-review` are adapted from **Garry Tan's** skills
in [gstack](https://github.com/garrytan/gstack) (MIT © Garry Tan, upstream
version 2.0.0), modified for standalone, cross-stack use — portability,
tool-independent questions, a review-only boundary, and safety fixes. Each skill
folder keeps its own `LICENSE` preserving Garry's copyright alongside the
modifications. See [`NOTICE`](NOTICE).

- Original source: https://github.com/garrytan/gstack
- The suite these evolved into (plan-eng/ceo/design/devex-review + autoplan): same repo.

## License

[MIT](LICENSE) © Matthew Williams covers this repo's own work (`project-room`,
`adversarial-review`, `sync-repos`, `skills-sync`, `game-lab`, `sim-factory`,
`ado-pr-build-monitor`).
The adapted `plan-exit-review` / `plan-mega-review` are MIT © Garry Tan with
modifications MIT © Matthew Williams — see each folder's `LICENSE` and
[`NOTICE`](NOTICE).
