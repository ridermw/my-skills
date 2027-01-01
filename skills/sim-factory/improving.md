# Improve sim-factory

sim-factory can learn from its own runs. The loop is: find a repeated problem, write one idea, measure it,
and keep it or reject it. A person approves the work before it starts and merges the result.

The loop cannot approve, merge or change its own limits.

## 1. Learn

```bash
factory learn
```

`learn` reads the local history of refusals and the shared claims, receipts and reviews. It shows at most
three proposals. Each one has the evidence, one hypothesis that a test can disprove, and a measure.

- A proposal needs two separate cases. A safety fault, such as a push that did not use the tool, needs one.
- Many refusals for the same issue are one case.
- A rejected idea appears again only after two new cases.
- The hypothesis is a start and not a conclusion. Read the cases before you write an issue.

The local history is in `.git/sim-factory/history.jsonl`. It contains issue numbers and refusal codes, and
it stays on your computer.

## 2. Get approval

Write one issue for one idea. State the hypothesis and the target scenario. In `paths`, give the **exact name of
each code and test file** that the change needs. Then follow the normal path: approval, `claim`, `checkpoint`.

   ````markdown
   ```sim-factory
   paths: skills/sim-factory/scripts/factory_queue.py, tests/test_sim_factory_queue.py
   ```
   ````

If no scenario shows the problem, a person must add one to [`benchmark/scenarios.json`](benchmark/scenarios.json)
first, in a separate pull request. Give the new scenario `"open": true`, which means a known fault without a
repair. `benchmark` and the tests accept a failure only for an open scenario. After the repair, `benchmark` shows
the scenario in `repaired`. A person then removes the mark, so that the fault cannot return.

## 3. Measure

Run this command in a clone of the repository that contains the tool:

```bash
factory improve 14 --owner worker-a --token TOKEN --idea path_conflict \
  --hypothesis 'A list of free paths in select reduces refused claims' \
  --target overlapping-paths-are-refused --apply
```

The tool merges your commit with the current base in a temporary folder and measures that result. It uses the
benchmark and the scoring of the **base** version, so a candidate cannot change its own score. Candidate
processes get no credentials and an empty home folder. They are not in a sandbox, so read the change first.

| Verdict | Meaning | Next step |
|---|---|---|
| `improved` | The target failed before and passes now. No scenario became worse | `receipt`, `release`, `review` |
| `no_gain` | The target did not change from fail to pass | The tool records the idea as rejected |
| `worse` | At least one scenario became worse | The tool records the idea as rejected |
| `needs_person` | The change touches a limit that the approved issue does not name | Stop. Ask the owner |
| `failed` | The measurement stopped, or the work or base changed | Correct the cause. This also used a round |

**Stop conditions.** One approved issue revision has at most three rounds. Two rounds in sequence without an
improvement also stop the work. More rounds need a changed issue and a new approval.

To reject an idea without a measurement, run `reject-idea` and give the reason.

## Benchmark

```bash
factory benchmark              # Test this version. It uses only temporary local repositories.
```

- **Visible scenarios** have names and include the past faults. The results show each one.
- **Held-out scenarios** get new numbers, names, branches and hash formats for each run. The results show only
  counts. Do not read [`benchmark/held-out.json`](benchmark/held-out.json) while you work on an idea. The file is
  public, so this is a rule and not a lock. The random values are the technical protection.
- `--seed` repeats an earlier run.

The benchmark measures commands and default values. It cannot measure a change to the text of `SKILL.md`. For
such a change, give the old and the new text to independent reviewers without labels, and record the result
with `record-review`. Faults that need a false GitHub answer are in the unit tests and not in the benchmark.

## Limits that need a person

Python can load code from many places, and a new file can replace a standard module. Therefore **each file in the
repository is a limit**, also a new one, except:

- Markdown documents, but not this document and not files in `.github/`, `.sim-factory/` or `tests/`
- the examples of this tool
- files of other skills

A symbolic link or a submodule is always a limit, because its name does not show its contents.

`improve` accepts a change to a limit only if the approved issue names that exact file in `paths`. A directory
name is not sufficient. The approver then knows which parts can change before the work starts. If the issue
changes, the approval ends.

A person who approves an issue that names `benchmark/` files, `factory_improve.py`, `factory_benchmark.py` or
`factory_github.py` permits a change to the limits themselves. Approve such an issue only as separate work, and
not together with an improvement that these files measure.

This is a rule of the tool. A person who can merge can still change these files without it. Use a code owner rule
if you need a technical control.

## Send feedback to the upstream project

Feedback is off by default, and the tool never sends it automatically. To permit it, add this to the config:

```json
{ "feedback": { "enabled": true, "host": "github.com", "repo": "ridermw/my-skills" } }
```

1. Write a draft. The tool removes code, links, paths, IDs and the names in your config. It adds only counts
   from the local history. Write your text before any code block, because the tool removes everything after the
   first fence mark. It also removes quoted lines. Each text can have at most 4000 characters:

   ```bash
   factory feedback --severity 'Wrong result' --what 'Select skipped an approved issue' \
     --expected 'Select shows the issue' --steps 'Approve one issue, then run select'
   ```

2. **Show the complete text to the user.** The filters find known patterns only. They cannot find code that
   looks like a normal sentence or a private word that is not in your config, and the issue will be public.
   Agents must not confirm the text for the user.
3. After the user confirms, use the command that the draft shows. It sends that text one time and changes only the
   check box, to show that a person read it. If the draft changed, the tool refuses it.
4. If the result is not known, look in the upstream project before you make a new draft.
