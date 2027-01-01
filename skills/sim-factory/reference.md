# sim-factory reference

## Config fields

The file is `.sim-factory/config.json` on the base branch. An unknown field is an error.

Each command reads your local copy to find the base branch, and then uses the copy on that branch. A work branch
therefore cannot change its own checks. Only `account` and `remote` come from your local copy, because each worker
can have its own values. If the base branch has no config, the local copy applies and `doctor` tells
you. `--config FILE` uses only that file. In these two cases, no command can write to a network remote.

| Field | Default | Meaning |
|---|---|---|
| `schema` | required | Always `1` |
| `host` | required | `github.com` or a GitHub Enterprise host, without a scheme |
| `repo` | required | `OWNER/NAME` |
| `account` | required | The `gh` login that must be active on the host |
| `base` | required | The branch that receives the work |
| `approvers` | required | Logins that can approve an issue |
| `approvalRule` | `label` | `label` or `comment`. See below |
| `remote` | `origin` | Git remote of the project |
| `claimRef` | `refs/sim-factory/claims` | Ref that holds claims, receipts and reviews. It can also be a branch, such as `refs/heads/coordination/claims` |
| `branchPrefix` | `sim-factory/` | Start of each work branch name |
| `leaseMinutes` | `60` | Time until a claim expires |
| `clockSkewSeconds` | `120` | Largest accepted difference from the server clock. A take-over waits two times this value after the expiry |
| `paused` | `false` | `true` stops new claims |
| `dependencyRule` | `merged` | `merged`: a pull request merged the prerequisite to `base`. `completed`: the issue is closed as completed |
| `undeclaredPaths` | `whole-repo` | `refuse` rejects an issue that does not declare paths |
| `linkKeyword` | none | For example `Report`. A line `Report: #12` in a pull request then links issue 12 without closing it |
| `reviewSource` | `recorded` | `recorded` uses `record-review`. `github` needs an approval from a different account |
| `feedback` | off | Upstream reports. See [improving.md](improving.md#send-feedback-to-the-upstream-project) |
| `requiredKinds` | `[]` | Check kinds that the config must contain, for example `["test", "build"]` |
| `checks` | `[]` | The evaluator. See below |

### `labels`

| Field | Default |
|---|---|
| `approved` | `status:approved` |
| `stop` | `status:proposed`, `status:blocked`, `status:verifying` |
| `inProgress` | `status:in-progress`. Work outside this tool. `select` and `claim` refuse the issue. If `stop` also has this label, only the `inProgress` rule applies |
| `tracking` | `tracking-only` |
| `pause` | `sim-factory:pause` |
| `priority` | `priority:P0` to `priority:P3`, most important first |
| `requirementPrefix` | `requires:`. Label `requires:gpu` needs a worker with `--capability gpu` |
| `humanGates` | `requires:human`. The tool shows these labels, but they do not stop selection |

### `board`

These fields tell the board which `stop` labels have a column of their own. Each other `stop` label is in the
Blocked column.

| Field | Default |
|---|---|
| `proposed` | `["status:proposed"]` |
| `verifying` | `["status:verifying"]` |

The board puts an issue in the first column that applies: Verifying, Blocked, In progress (a claim, the
`inProgress` label or an open pull request), Proposed, Approved, No status. To show a claim that is submitted for
review, it runs the same rules as `review`, but it does not run your checks again. Git can download the claim
record and work commits into the object store of your clone. Branches and files do not change.

If your clone has no config, the board reads the config on the default branch. It then uses your remote `origin`.

## Approval

Approval applies to one revision. A revision is a SHA-256 hash of the issue number, title and body.

- **`label`:** the newest event that added the approval label must be from an approver, and it must be
  later than the last change to the title or body. A label from any other account is not approval.
- **`comment`:** an approver writes a comment that contains only `sim-factory approve REVISION`. An
  edited comment is not valid. Use this rule when other accounts or an automation add labels. `select`
  shows the exact text.

To cancel an approval:

- With the `label` rule, remove the approval label. A deleted comment has no effect.
- With the `comment` rule, delete each comment that approves the current revision. The approval label has no effect.
- With both rules, a `stop` label also stops the issue.

If an issue stays
open after its pull request merges, it needs a newer approval before a worker can select it again.

## Checks

A check is a list of arguments. The tool does not use a shell. Exit code 0 is a pass.

```json
{
  "requiredKinds": ["test"],
  "checks": [
    { "name": "install", "kind": "setup", "command": ["npm", "ci"] },
    { "name": "tests", "kind": "test", "command": ["npm", "test"], "timeoutSeconds": 900 }
  ]
}
```

- Checks run in order, in a temporary checkout of the combined result. If a `setup` check fails, the
  tool does not run the others.
- A check also fails if it does not finish in `timeoutSeconds` (default 1800) or changes a tracked file.
- All checks together must finish before the claim expires. Increase `leaseMinutes` if necessary.
- `{python}` is the current Python. `{evidence}` is a local folder for output files.

### Optional: game-lab

[`game-lab`](../game-lab/) can evaluate a browser game. Install it next to `sim-factory`, or set
`SIM_FACTORY_GAME_LAB` to the path of `game_lab.py`. Add this check:

```json
{ "name": "play", "kind": "play", "command": ["{python}", "{game_lab}", "--lab-dir", "{evidence}/lab",
  "run", "check", "--config", "game-lab.json", "--skip-tests"] }
```

## Claim store

The store is one Git ref in the project repository. Each change is a commit that contains
`ledger.json`, `receipts/` and `reviews/`.

- **Why it is exclusive:** each push names the commit that the worker read. The server compares that
  value while it locks the ref. If two workers push, the server rejects the second. That worker reads
  the new state and applies all rules again. One ref for all issues also prevents two claims with
  overlapping paths.
- **Why a stale worker cannot write:** `checkpoint` moves the work branch and the claim ref in one
  atomic push. If the claim changed, the server rejects both.
- **Why not labels, assignees or comments:** GitHub does not offer a compare-and-swap operation for
  them. Two workers can both read "free" and both write.

Clocks affect only the time of a take-over. They do not affect exclusivity.

### The claim ref is permanent

All workers must use one record. You can change `claimRef` only before the first claim, for example if the server
refuses the default ref. After that, each command stops until you restore the old value. Do not delete the ref.

The tool reads the history of the config file for this check, so it does not work in a shallow clone.

## Receipt validity

A receipt is not valid if any of these values changed: the issue revision, claim token, work commit,
commit of any branch below the work, or configured commands. For a stacked pull request, the receipt
lists every branch below it. A change to the lowest base therefore makes each receipt above it stale.

## Queue file

`--queue FILE` replaces GitHub with a JSON snapshot, for tests and demonstrations. See
[`examples/web-service/queue.json`](examples/web-service/queue.json). With a queue file, `--apply` works
only if the Git remote is a local folder, because a file cannot prove approval.
