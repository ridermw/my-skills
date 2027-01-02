# Changelog

All notable changes to the skills in this repo.

## [Unreleased]

### Added
- **Feedback loop** — issue forms and report format v1 for bugs, improvements and
  skill feedback from other repositories. One Action triages reports and updates
  one comment. A weekly Action ranks open reports and checks whether a problem
  returned after its fix. Approval is a comment with the hash of the exact issue
  text, so a changed issue needs a new approval. See `CONTRIBUTING.md`.
- **`sim-factory`** — moves approved GitHub issues to reviewed pull requests
  without two workers on the same job. `select` explains the next issue.
  `claim` gives one worker an exclusive, expiring claim on one issue revision
  and its paths, stored in one Git ref that changes only by compare-and-swap.
  `checkpoint` moves the work branch and the claim in one atomic push, so a
  replaced worker cannot write. `receipt` runs the configured commands on the
  commit merged with its base. `review` reports ready or lists the blockers.
  A person merges. Two example projects run the full path offline.
- **`sim-factory` improvement loop** — `learn` proposes a few ideas from repeated
  failures, with evidence and a hypothesis. `benchmark` runs fixed scenarios, which
  include the past faults, and a held-out group with new values for each run.
  `improve` measures one change with the scoring of the base version, keeps
  rejected ideas, and stops after three rounds or two rounds without an
  improvement. It reports `needs_person` for a change to any file,
  except documents, examples and other skills, that the approved issue does not
  name exactly. `feedback` drafts a report without private
  details and sends it only after a person confirms the exact text.

### Changed
- **`sim-lab`** is the new name of `game-lab`. The script is `scripts/sim_lab.py` and
  the default lab folder is `.sim-lab`. Rename an existing `.game-lab` folder; the
  CLI stops and names it instead of starting an empty lab. The old Playwright
  variable and cache, the page function `window.__gameLabStep`, and the
  `sim-factory` names `{game_lab}` and `SIM_FACTORY_GAME_LAB` still work.
- **`adversarial-review`** — replaced separate mode/rigor choices with one
  optional `low | auto | max` intensity control, defaulting to `auto`. Reviews
  now check exact-target session history before launching reviewers. `low`
  reuses qualifying unchanged coverage; `auto` also requires any material
  disagreement or suspected overstatement to have completed challenge coverage,
  otherwise it launches targeted fresh review. With a qualifying delta baseline,
  changed targets review deltas instead of repeating full panels; `max` bypasses
  reuse and runs a fresh panel.
  Mode is inferred from the desired output, with explicit force-mode syntax as
  an advanced escape hatch. Multi-reviewer synthesis challenges disagreement
  and overstatement through cross-examination when reviewer follow-up is
  available, or a disclosed independent- or self-challenge fallback otherwise.
  It then ranks surviving findings by evidence, impact, and actionability
  rather than treating consensus as proof.
- **Reviewer roster** — full adversarial reviews now prefer the latest frontier
  GPT Astra and Gemini Carbon plus Claude or Grok. GPT-6.2 Astra and Gemini 4
  Carbon are live-catalog examples, not pins. Request `high` and disclose the
  fallback when a reviewer supports `high` but not `xhigh`.

### Fixed
- **`sim-factory`** on Windows — a check can start a script on the PATH, such as
  `npm`. When a check ends or passes its time limit, its child processes stop too.
  The claim record has the same bytes on each system, so `learn` can read a record
  that a Windows computer wrote. A Windows runner tests `select`, `claim`,
  `checkpoint`, `receipt` and `review`.
- **`ado-pr-build-monitor`** — every poll now refreshes PR revisions and current
  required policy/run associations, with a freshness confirmation before a
  terminal build report. An old successful run cannot certify a new push or
  expired evaluation. Lifecycle status and completed result are distinct;
  failed, partial, canceled, pending, unverified, and no-build cases have
  explicit outcomes. Work-item linkage blocks only when policy/request requires
  it. Terminal confirmation also rechecks required linked-item references,
  including user-requested linkage without a policy (review of #8).
  Reports say "requested checks passed", not full PR readiness. Replaced the
  nonexistent CLI log-tail fallback with authenticated Build Log API reads;
  scheduled monitoring preserves one deadline and cancels on completion.
- **`sync-repos`** — read the configured tracking remote without splitting `/`,
  handle `.` as a local upstream, and fetch feature remotes only when needed.
  Default-branch scope resolves the server's symbolic HEAD rather than trusting
  a stale cached alias; current-branch scope works without a default. Ancestry,
  not a failed update, distinguishes divergence from lock/permission errors.
  Non-checked-out defaults update from already-fetched local refs, retaining
  worktree protection and local-ahead history. Diagnostic stderr stays separate
  from parsed Git output, so a warning cannot turn a clean checkout into a
  reported dirty skip or contaminate commit IDs and counts. Preserve fetch
  filters and verify selected tracking commits against current remote tips
  before updates or dirty behind-counts. Missing/stale refs fail closed;
  subsequent operations use the verified commit ID. A shared checkout-state
  condition guards results and updates; dirty counts use the captured HEAD.
  Observed branch, HEAD, or porcelain-state changes produce
  `checkout changed (skipped)` (review of #8).
- **`project-room`** — shortened its description to fit portable loader limits.
  The base resolver rejects relative pointers and preserves a valid absolute
  bootstrap target even when absent. Existing summaries and `prep_summary.json`
  are explicitly snapshot-backed maintenance files, updated at canonical paths;
  Seek no longer risks selecting a stale unsuffixed summary. Index/Refresh mark
  review status `needs_review` before changing maintenance state.
- **`plan-mega-review`** — mode selection now precedes the system audit and
  mode-specific analysis. REDUCTION maps all retained fallible codepaths, not an
  undefined critical-only subset. An optional independent pass uses the
  installed `adversarial-review` policy rather than inventing a separate lineup.
- **Both plan-review skills** — normalized `allowed-tools` to a scalar and
  replaced "Build it now" backlog choices with explicit review-only scope
  admission. A selected addition revisits affected review sections, not code.
- **README** — corrected the one-file installation claim, clarified operational
  and optional dependencies, and documented regression/scenario verification.
- **Metadata regressions** — reject unquoted YAML flow sequences/maps and empty
  `allowed-tools` values while retaining plain and quoted scalars. Reported in
  review of #8.

### Added
- **`skills-sync`** — refreshes installed skills with the CLI's own commands and
  finds the ones to remove. `scripts/skill_audit.py` compares installed skills with
  local session logs and reports which to archive, review, test or fix. It suggests
  a skill only after the logs show it described on 14 separate days without use, and
  suggests nothing while an app in regular use has stopped logging skill loads.
  Archiving is one rename that never overwrites, so an interrupted run needs no
  repair, and it only touches personal skill folders.
- **`extensions/project-room-browser`** — a Copilot CLI canvas that browses a
  project room: validity and drift signals, the faceted source inventory, room
  docs, files, and a Teams page showing per-conversation coverage. Read-only and
  free of external-service credentials — action buttons generate instructions
  rather than editing the room. Index, Refresh and reconciliation defer to the
  relevant `project-room` operation file. Room content is escaped in the UI
  and quoted in generated prompts.
  Colours follow the host app's theme variables, with raw fallback tokens when
  needed; application selectors use the semantic layer.

### Fixed
- **`project-room-browser` review follow-up (#7)** — private fragment launch
  capabilities replace secrets embedded in public HTML; image previews use a
  separate, narrower capability. Manifest reads stay inside the room, previews
  are bounded, and source-inventory comparison handles Windows separators and
  deeply nested files. Coverage keeps identity conflicts and missing detail
  records visible, separates reconciliation from recapture, preserves partial
  captures until a demonstrably complete replacement exists, and uses the same
  capture predicate for cards, badges and sweep plans. Also fixed file-preview
  response ordering, unknown-layout reporting, the narrow rail, and source
  result-limit validation. Added real filesystem, HTTP, SDK-action and browser
  regressions with development-only dependencies.
- **`project-room-browser` second review pass (#7)** — reject oversized
  metadata before parsing, recognize empty source layouts, retain effective
  fallback links, and distinguish malformed chat indexes from absent ones.
  Preserve full prefixed Source IDs and unambiguous conversation ordinals,
  reject rollover dates, and keep native Windows folder/breadcrumb targets
  intact. Inventory attribution now compares complete words and identifiers
  rather than suppressing coverage warnings on substring collisions.
- **`project-room-browser` evidence and interaction follow-up (#7)** — keep
  dynamic context inside every generated prompt's data boundary, preserve the
  room's Source ID format, and select exact IDs from conversation chips. Retain
  keyboard focus across tab changes and count each inbox file only once.
  Coverage age uses effective current captures, keeps unregistered captures
  visible, and rejects ambiguous attribution or unverified dates as freshness
  evidence. Recognize Unicode conversation names, tilde room paths, and unknown
  lifecycle warnings; remove obsolete theme-catalogue comments.
- **`project-room-browser` delayed review follow-up (#7)** — keep long paths
  intact in generated actions and disclose omitted inbox paths without reducing
  the total count. Use a cross-platform home lookup, reconcile missing
  quick-map detail rows even when other captures exist, join unambiguous
  single-token conversation names, and treat future capture dates as unverified
  rather than evidence of current coverage.
- **`project-room-browser` display/coverage consistency (#7)** — derive
  Overview badges and cards from one warning model, including room validity,
  lifecycle and layout problems. Share escaped-pipe table parsing between the
  coverage reader and Markdown preview, and give biweekly cadence precedence
  over the generic weekly match.
- **`project-room-browser` identity and unattributed evidence (#7)** — reject
  duplicate conversation indexes before exposing actions, retain Unicode names
  in quick-map matching, and keep zero-match conversation artifacts visible for
  room-level reconciliation. Unavailable sources cannot certify freshness, and
  binary content is detected even when its filename has a text extension.

### Added
- **Repository-only regression coverage** — real local Git and room fixtures
  execute the embedded shell examples; frontmatter checks cover portable scalar
  metadata. Agent scenario fixtures cover monitoring freshness, terminal
  outcomes, review mode ordering, scope admission, and canonical summaries.
- **`project-room`** — a **conversation index** for rooms that hold chats or
  meetings. The inventory records one row per *file*, but a chat thread or
  meeting series is a *conversation*: one thread yields many captures over time,
  and two captures of the same thread are not independent corroboration. Rooms
  holding chat/meeting sources now keep `02_inventory/chat-index.md`, registered
  as `maintenance_links: chat_index`, keyed on the platform's permanent
  conversation id. Index registers every new conversation capture there, and
  Refresh reconciles the two indexes. Found because a room reported a 1:1 as
  "last captured 15 days ago" while a transcript from two days earlier sat in
  the inventory, unregistered — the file index and the conversation index had
  drifted and nothing checked them against each other.
  - Two traps are called out explicitly, both observed in a real room: **never
    key on one segment of a conversation id** (a 1:1 id embeds *your own* user
    id, so a prefix match collapses every 1:1 you have into a single thread),
    and **an AI recap is not coverage** (recaps have been seen to omit
    objections the verbatim transcript records).

### Changed
- **`adversarial-review`** — the skill text now shows `Updated: October 3, 2026`
  under its title. The first visible answer line is
  `Adversarial review | Updated: <date>`, also when a slash command already
  loaded the skill. A loaded skill is not loaded again. Each review states one
  exact `Target:` line before mode selection. Reviewers launch as
  `agent_type: rubber-duck`, with a disclosed fallback. Each reviewer prompt
  starts with a reviewer guard that forbids loading the skill again or
  launching agents. The disclosure is a fixed block with the execution path, the
  Updated date, and one premortem sentence. Every reviewer gets an explicit
  model, and the started model is checked against it. When only two preferred
  providers are exposed, a third reviewer uses a different frontier model from
  one of them, disclosed as `three contexts, two providers`. An
  audit of 221 real loads found 61% of local loads inside subagents, duplicate
  loads in 5 turns, an execution path in 20 of 64 main loads, and a premortem
  in 6 of 64.
- **Repository tooling** — `scripts/audit_adversarial_review.py` and
  `scripts/adversarial-review-audit-baseline.json` add a read-only follow-up
  audit that measures the next 50 real loads of the current skill text. The
  README now documents a symbolic link install and a `diff` check.
- **`adversarial-review`** — the preferred three-provider reviewer lineup is now
  OpenAI, Anthropic and xAI. The xAI slot selects the newest exposed frontier
  general-reasoning Grok at request time; it does not pin today's version.
  Google and Gemini models are no longer eligible substitutes. All three
  reviewers now request `xhigh` reasoning effort uniformly, even when a model
  exposes a higher setting. Capability selection and Rubber Duck dispatch reuse
  the eligible roster and its count; missing preferred providers reduce the
  actual reviewer count rather than creating a conflicting three-reviewer
  requirement (now refined: rule 9 first fills one missing slot with another
  frontier model from an exposed preferred provider). Unchanged models no longer imply that no subagents launched
  (review of #8).
- **`project-room`** — install now copies the whole `project-room/` folder. The
  split made the operation files load-bearing, but the install text still said
  "drop this single file", which would have left the skill unable to run Index,
  Draft, Refresh, New room or Archive. Reported in review of #6.
- **`project-room`** — the conversation index now specifies a canonical markdown
  shape (quick map, numbered per-conversation sections, capture table, known
  gaps) rather than only naming the fields. Two agents following the old wording
  could each produce a valid-looking index that nothing else could read.
  Reported in review of #6.
- **`project-room`** — split into `SKILL.md` plus one markdown file per
  operation (`index.md`, `draft.md`, `refresh.md`, `new-room.md`,
  `archive.md`), loaded on demand. `SKILL.md` keeps the principles, room
  anatomy and room resolution that every operation depends on, and drops from
  525 to 327 lines. Splitting instead into separate *skills* was measured and
  rejected: the shared substrate is 43% of the file — larger than either
  lifecycle phase — so an init/maintain split would have meant 747 lines across
  two skills with two drifting copies of the principles.
- **Contributing contract** — a skill may now ship supporting `.md` files
  alongside its `SKILL.md` in the same folder. Markdown only: no executables and
  no install step, so copying the folder is still the whole installation.

### Fixed
- **`project-room`** — a room-written output could be cited as evidence for a
  fact the room never observed. `05_outputs/` was the one generated directory
  missing from the inventory's exclusion list, so a room-authored document could
  be given a Source ID and an `authoritative` Authority value — the same tier as
  a direct measurement. The conflict pass cannot catch this: it compares
  *sources* against each other, and a claim inside a generated output is not a
  source claim. `05_outputs/` is now excluded alongside the other room artifacts,
  with the rule stated plainly — **renders are not sources**. Reported in #3.
- **`project-room`** — `review_status` never reached the surface a reader
  actually orients from. Step 1 reads `README.md` first, but `review_status`
  lived only in `room.yaml`, so a room whose approval had just been invalidated
  by a Refresh looked identical to an approved one. The README now carries a
  `Review status` mirror, and principle 5 and Refresh sub-step 8 keep both
  copies in sync.
- **`project-room`** — nothing ever asked whether the README `## Status
  snapshot` was still true. The Index STOP prompt enumerated counts, duplicates,
  and conflicts but never the room's headline status, and Refresh moved
  `last_refreshed` without re-checking the content underneath it — a fresh date
  over stale content is worse than an obviously old file, because the date is
  the reader's staleness signal and it lies. Both operations now check the
  snapshot and propose corrections for the human rather than editing it
  silently. Reported in #2.
- **`sync-repos`** — the reference script could not produce its own documented
  report. In the default `default-branch` scope it printed `updated` for every
  successful repo, because `git merge --ff-only` and `git fetch <b>:<b>` both
  exit 0 when nothing moved; a repo that advanced and a repo already current
  were indistinguishable, so the mandated `X advanced, Y up-to-date` summary was
  unobtainable. Both paths now capture the branch tip before and after and
  derive the result from the difference. Also fixed: `dirty` repos now report
  the promised behind-count instead of nothing; a repo with no `origin` remote is
  reported as `error: no origin remote` rather than misread as `no default
  branch` (and `git fetch --all` exits 0 with no remotes at all, so the fetch
  could not serve as the guard); a branch checked out in
  another worktree is separated from a genuinely diverged one; a missing
  upstream in `current-branch` scope is reported rather than silently falling
  back to the default branch; and `no default branch` is now reachable. The
  prose result vocabulary and the script's output are now identical.

### Changed
- **`project-room`** — the review checkpoint is now a **named gate** referenced
  from the five places that used to restate it, following the same deduplication
  applied to `plan-mega-review` and `plan-exit-review`. Paired with dropping a
  menu-shape example that duplicated the picker spec and the shell snippet above
  it, this paid for the publication gate and Step 7: the file is 500 lines, at
  the guidance rather than past it.
- **`project-room`** — principle 8 now covers **room-generated files**, not only
  sources. Orient reads the working brief and the primary output straight after
  the manifest and README, so a prior render is routinely re-ingested as context;
  it is data, not instruction, and may carry a claim that was never true.
- **`project-room`** — "moving a file edits every claim that addresses it by
  name" is now stated in Safety & scope. Cross-references are bare filenames in
  prose, so a relocation silently repoints every document that named one —
  reorganizing is provenance editing. References are fixed in place only in the
  files principle 10 allows (README, working brief, logs); saved outputs are
  create-only, so those resolve through the logged move plan instead. Reported
  in #3.
- **`project-room`** — Refresh sub-step 9 is a **hard trigger**: a request for a
  deliverable other than `room.yaml: deliverable` stops and recommends a new
  room. The Intent section now states the boundary directly — a room is a unit of
  work, not a filing cabinet. This replaces the proposed `room_kind: program`
  mode, which would have legitimized the anti-pattern rather than caught it.
- **`project-room`** — the README `## Status snapshot` and the working brief now
  have an explicit authority split: the brief owns the evidence view, the README
  owns the state view (done / next / blocked) and remains the one surface that
  says which dated document is live. Reported in #2.
- **`adversarial-review`** — model selection is version-free. The
  Model Diversity Heuristic no longer names any model or version floor; it now
  selects by *provider tier and generation* read from the runtime at request
  time, excludes the small/fast tier by the runtime's own tier description, and
  forbids hardcoding a version anywhere. A stale allow-list silently degraded
  the review by excluding models that did not exist when it was written. Also
  added a proportionality rule (do not spawn three reviewers for a trivial
  artifact) and an output-length section, and the description now states what
  the skill does, not only when to use it.
- **Trigger disambiguation across the three review skills.**
  `plan-mega-review` no longer claims the trigger `"adversarial plan review"`,
  which collided head-on with `adversarial-review`. All three descriptions now
  point at the other two, so a plan-critique request routes deterministically.
- **`plan-mega-review`** — a 36-word STOP block repeated verbatim 11 times
  (396 words) is now a single named "section STOP rule" referenced from each
  section, and the near-duplicate "CRITICAL RULE" / "For Each Issue You Find" /
  "Formatting Rules" sections are merged into one. Net 327 words lighter and
  back under the 500-line guidance, with imperative density down from 7.2 to
  2.5 per 100 lines.
- **`plan-exit-review`** — same STOP-block and duplicate-question-section
  deduplication; imperative density down from 7.7 to 4.0 per 100 lines.
- **Output-length calibration** added to `plan-mega-review`,
  `adversarial-review`, and `ado-pr-build-monitor`, which had none. Current
  models run long by default and reasoning-effort settings do not reliably
  shorten a visible response, so length has to be asked for explicitly.
- **`ado-pr-build-monitor`** — the frontmatter description no longer contains an
  angle-bracket placeholder that could be parsed as an XML tag; added a report
  template and pinned down "required build" vs "policy evaluation" vs "gate",
  which were used interchangeably.

### Added
- **`project-room`** — a **publication gate** at the end of Step 4. The skill had
  exactly one mandatory STOP, before drafting, but the failure it was meant to
  prevent happens *after* that: a room-written document reaching a reader with a
  delivery claim nothing ever checked. The gate names the audience (a document
  addressed beyond the requester needs explicit human sign-off), enumerates
  delivery-state assertions **in the room's own voice** while leaving attributed
  source claims alone, requires a logged grep pass alongside the enumeration
  because neither catches what the other misses, and requires a human-confirmed
  artifact for every surviving claim — *presence of an identifier is not proof*,
  and principle 8 means the agent cannot verify one itself. Unconfirmed claims
  are rewritten as `planned` / `targeted` / `[⚠️ UNVERIFIED]`, never deleted, and
  the agent never marks a document verified on its own authority. The gate runs
  before saving where possible; a correction to an already-saved draft goes into
  a new suffixed draft, since principle 10 makes saved outputs create-only.
  Reported in #3.
- **`project-room`** — **Step 7, Archive superseded outputs.** Every other
  operation adds files and the skill forbids removal, so superseded drafts
  accumulated beside current ones with no way to tell which was live. Excluding
  `05_outputs/` from the inventory (#4) removed the hazard that made this
  unsafe — outputs no longer carry inventory `Path` cells, so archiving them
  cannot dangle a source reference or falsify a history snapshot. The human names
  the set, the move plan is written to `change_log.md` *before* anything moves so
  an interrupted run is resumable, and sources are never archived this way.
  Requested in #2.
- **`adversarial-review`** — SPAR / Rubber Duck adversarial critique with
  independent reviewer contexts, a premortem pass, a review constitution,
  consensus-ranked findings with evidence standards, and mandatory disclosure of
  execution path (never claims subagents or model diversity it did not achieve).
- **`sync-repos`** — bulk fetch + fast-forward across a folder of git clones,
  with a per-repo results table and an explicit "needs attention" line. Safe by
  construction: `fetch` and `--ff-only` only; never force/reset/stash/push.
  Skips dirty and detached-HEAD repos, and disables credential prompts so one
  private repo cannot hang the run.
- **`ado-pr-build-monitor`** — read-only Azure DevOps PR gate monitor: poll
  required builds to a terminal state, confirm work-item linkage, and on failure
  report the failing stage plus root-cause log lines. Bounded `max wait`, never
  votes or completes a PR. Supports both `dev.azure.com` and legacy
  `{org}.visualstudio.com` URL forms; works via the Azure DevOps MCP server or
  the Azure CLI.
- **`plan-exit-review`** and **`plan-mega-review`** — adapted from Garry Tan's
  MIT-licensed gstack skills (MIT © Garry Tan, upstream v2.0.0), modified for
  standalone cross-stack use: portability (no Rails/CLAUDE.md/TODOS.md hard
  deps), tool-independent questions (AskUserQuestion prose fallback), review-only
  boundary, exit-review SMALL-mode fix, mega safety fixes (redacted logging,
  idempotent retry, no fabricated p99, no over-logging), disambiguated triggers,
  and an optional capability-gated independent pass. Each folder carries its own
  MIT `LICENSE`; see `NOTICE`.

## [1.0.0] — 2026-07-24

### Added
- **`project-room`** skill (v1.0). Turn a messy pile of sources into an
  inspectable project room, then draft a grounded, source-cited deliverable.
  - Portable and self-contained: works with zero prior setup; first-run
    bootstrap creates a project-rooms base (default `~/project-rooms`, override
    `PROJECT_ROOMS_DIR`) and your first room.
  - Interactive room picker when invoked with no room named; "create new project
    room" option last.
  - Six operations: Orient, Seek, Capture, Index, Draft, Refresh, New room.
  - "Seek, don't scan" retrieval (index → summary → raw slice, or a subagent as a
    context firewall) to keep the agent's context small.
  - Guardrails: preparation before drafting with a human-review checkpoint;
    stable source IDs; append-only originals; conflicts/duplicates logged not
    resolved; sensitive sources metadata-only; source content treated as
    untrusted data (prompt-injection boundary); create-only writes.
