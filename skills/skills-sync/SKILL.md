---
name: skills-sync
description: Refresh installed agent skills and remove the ones not earning their place. Use when asked to sync, update, audit, prune or clean up skills, or when skills bloat context or add needless steps.
---

# Skills Sync

Alias: `sync-skills`. Refreshing is built into the CLI, so use the commands below. This skill adds
what the CLI lacks: deciding which skills to remove, from evidence.

Prefix every `copilot` command here with `COPILOT_HOME="$HOME/.copilot"`. Some hosts, such as Scout,
point that variable at their own folder, so without it the command changes the wrong installation.

## Refresh

Only when the user asked to sync or update. A request to audit, prune or clean up starts at Prune.

| Installed from | Command |
| --- | --- |
| Plugin | `COPILOT_HOME="$HOME/.copilot" copilot plugin update --all` |
| GitHub, via `gh skill` | `gh skill update --dry-run`, then `gh skill update <name>` |
| Symlink to a git clone | `git -C <clone> pull --ff-only` |

Then run `/skills reload`. Never overwrite a skill with local edits; show the difference and ask.
If you will prune as well, run the audit first, so that you compare the same skills the logs saw.

## Prune

1. Run `python3 <this skill's folder>/scripts/skill_audit.py audit`. It is read-only. If it prints
   STOP or Incomplete, tell the user first: some use may be missing from the evidence.
2. Give the user a short list to approve, using the table below. Lead with what they gain, and in
   which app: Scout sends every description in every session, while Copilot CLI has a fixed limit.
3. Act only on what they approve: the skill, the action and, for a copy into a repo, the exact path.
4. Run the audit again and start a new session. Check that the skills they use most still appear.

| Audit section | Suggest |
| --- | --- |
| ARCHIVE | Archive. Mention any that support rare but urgent work, such as incident response. |
| REVIEW | Personal skill used in one git repo: copy it into that repo's `.github/skills/`, then archive it. Otherwise archive. |
| TEST | Heavy use shows cost, not harm. Run the test below before suggesting removal. |
| BROKEN | Shorten the description at its source, or ask whether the skill is still wanted. This comes from the CLI, not the logs, so it says nothing about use. |
| Leave alone | Nothing. A skill worth keeping mentions these, or agents rarely saw what they do. |

Pass on what a line notes:

- **plugin** or **outside the personal folders**: `archive` cannot move it, and may move a personal
  skill of the same name instead. Use the `disable` command below.
- **in both personal folders**: `archive` moves both copies, which may differ.
- **a plugin has it too**: archiving the personal copy brings the plugin's back, so nothing is saved
  unless that is disabled as well.
- **named by**: other idle skills refer to it. Leave it if any of those is staying.

```bash
skill_audit.py archive <name>...   # move personal skills out of discovery; reversible
skill_audit.py archived            # list them
skill_audit.py restore <name>...   # or: restore --all
skill_audit.py keep <name>...      # never suggest these again
COPILOT_HOME="$HOME/.copilot" copilot skill disable <name>   # for plugin skills; `enable` undoes it
```

Archived skills move to a `skills-sync-archive` folder beside the one they came from. That folder is
the only record, so moving a skill back by hand also works. `disable` is a Copilot CLI setting. After
using it, check in a new Scout session whether Scout dropped the skill too.

Limits on the evidence:

- Copilot CLI lists some skills by name only and hides the rest. The audit counts a day toward a
  skill only if a log from that day shows its description.
- Logs give a skill's name, not where it came from. A skill that replaced another of the same name
  inherits its record.
- Few Scout sessions load any skill, so "58 days in Scout" is weaker evidence than it sounds.
- Logs cover this machine only, and miss a skill whose script was run directly. The audit finds
  references by name in skills' own Markdown files, not in scripts or in the user's instructions.

## Test a skill that may be holding the model back

Pick three or more real tasks with a checkable result, including one the model sometimes fails. Run
each with the skill on and off, in fresh sessions, with everything else the same. Compare pass rate
first, then turns, time and credits. If results are no worse without it, suggest archiving it. For a
workflow the user still wants on request, suggest adding `disable-model-invocation: true` to its
frontmatter instead: the slash command stays, and the model stops loading it unasked. Either way, wait
for approval, and never use `copilot skill remove`, which deletes the skill.
