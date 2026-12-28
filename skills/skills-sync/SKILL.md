---
name: skills-sync
description: Refresh installed agent skills and remove the ones not earning their place. Use when asked to sync, update, audit, prune or clean up skills, or when skills bloat context or add needless steps.
---

# Skills Sync

Alias: `sync-skills`. Refreshing is built into the CLI, so use the commands below. This skill adds
what the CLI lacks: deciding which skills to remove, from evidence.

## Refresh

| Installed from | Command |
| --- | --- |
| Plugin | `copilot plugin update --all` |
| GitHub, via `gh skill` | `gh skill update --dry-run`, then `gh skill update <name>` |
| Symlink to a git clone | `git -C <clone> pull --ff-only` |

Then run `/skills reload`. Never overwrite a skill with local edits; show the difference and ask.

## Prune

1. Run `python3 <this skill's folder>/scripts/skill_audit.py audit`. It is read-only.
2. Give the user a short list to approve, using the table below. Lead with what they gain.
3. Act only on the names they approve.
4. Run the audit again and start a new session. Check that the skills they use most still appear.

| Audit section | Suggest |
| --- | --- |
| ARCHIVE | Archive. Mention any that support rare but urgent work, such as incident response. |
| REVIEW | One project only: move it into that repo's `.github/skills/`. Otherwise archive. |
| KEEP FOR NOW | Leave it, or archive it together with the skill that refers to it. |
| TEST | Heavy use shows cost, not harm. Run the test below before suggesting removal. |
| BROKEN | Shorten the description at its source, or archive it. |

```bash
skill_audit.py archive <name>...   # move personal skills out of discovery; reversible
skill_audit.py restore <name>...   # or: restore all
skill_audit.py keep <name>...      # never suggest these again
copilot skill disable <plugin>:<name>   # for plugin skills, which updates would reinstall
```

Two limits on the evidence:

- "Never used" can mean "never seen". Copilot CLI describes only the first 15,000 or so characters
  of skills, alphabetically within each source, and hides the rest.
- When a personal skill and a plugin skill share a name, the personal copy decides how early it is
  listed. Archiving that "duplicate" can hide the skill completely.

## Test a skill that may be holding the model back

Pick three or more real tasks with a checkable result, including one the model sometimes fails. Run
each with the skill on and off, in fresh sessions, with everything else the same. Compare pass rate
first, then turns, time and credits. Remove the skill if results are no worse without it. For a
workflow the user still wants on request, add `disable-model-invocation: true` to its frontmatter
instead: the slash command stays, and the model stops loading it unasked.
