# Show the work in a GitHub Project

This part is optional. It gives people a board with the state of each issue. Without the `project` field in the
config, each command works as before.

**The claims in Git decide who owns the work. A card only shows it.** If the two differ, the claim is correct.

**A move to Todo is not an approval.** It means that someone plans the work. `select` and `claim` never read the
board. Approve the issue itself, as [reference.md](reference.md#approval) describes.

## 1. Make the project

Only one person does this, one time. The `gh` login needs the `project` scope:

```bash
gh auth refresh --hostname github.com --scopes project
factory setup                     # Shows the plan. It writes nothing.
factory setup --apply
```

`setup --apply` adds only the parts that do not exist:

| Part | Content |
|---|---|
| Labels | Each label that the config names |
| Project | One private project, linked to the repository. The name is the repository name, or `--title` |
| Columns | Backlog, Todo, In Progress, In Review, Done |
| Board | Open issues by column |
| Milestones | Open issues by milestone |
| Needs you | Open issues in Backlog (decide) and In Review (merge) |
| Done | Issues that are closed as completed |

- You can run it again at any time. It continues after an error.
- It never removes or changes a column, view, label or card of a person.
- If a project with the same name exists, it stops and shows that project. To use it, give `--project NUMBER`.
- Do not edit the columns while it runs. GitHub replaces the complete list of columns in one call, so a change in the
  same second can get lost.
- It writes the project number to your local config. Commit the config to the base branch.

Then add the open issues that exist:

```bash
factory sync --add-issues         # Shows which issues it would add.
factory sync --add-issues --apply
factory doctor
```

## 2. Complete it in the browser

GitHub has no API for these steps. Open the project, then the menu, then **Workflows**.

1. **Turn on "Sync with issue status".** It is off in a new project. A new issue then starts in Backlog, and a
   worker without the `project` scope can move cards. `doctor` cannot see this setting.
2. **Turn on "Auto-add to project".** Select the repository and use the filter `is:issue`. It adds only new and
   changed issues, so use `sync --add-issues` for the others.
3. If you cannot use the sync, open "Item added to project" and change its status to Backlog. The default is Todo.

Make the milestones yourself on the milestone page of the repository. Use one for each goal. The tool does not
invent names. The view "Milestones" shows them when issues use them.

## 3. Daily use

| Event | Card |
|---|---|
| Someone opens an issue | Backlog |
| You approve an issue | Move the card to Todo yourself. It then leaves "Needs you" |
| `claim --apply` | In Progress |
| `release --outcome review --apply` | In Review |
| `release --outcome abandon --apply` | Todo, but only from In Progress or In Review |
| The claim expires | No change. The work can continue from its checkpoint. `sync` lists the issue in `expired` |
| You merge, and the issue closes | Done. GitHub does this |

- Open the pull request **before** `release`. Without the sync, GitHub moves a card back to In Progress when
  someone links a pull request.
- With "Auto-close issue" on, a card that you move to Done closes its issue.
- A label stops work. A column does not. To block an issue, add a `stop` label. You can also add your own column,
  such as Blocked. `sync` leaves a card in your column. A new claim moves it.

## If a card is wrong

A failed card update does not fail or undo a claim. The result has the fault in `project`. Correct the cards with:

```bash
factory sync                      # Shows the difference. It writes nothing.
factory sync --apply
```

`sync` reads the claims from Git. It does not change a claim, a closed issue, an expired claim or an issue without a
claim. With `--add-issues`, each open issue without a card gets one, in the column of its issue status. If the issue
has no status, the column is Backlog. The exit code is 1 if GitHub refused an update.

## Permissions

| Login | Needs | Effect |
|---|---|---|
| The person who runs `setup` | `project` scope, and permission to make labels | Makes the project |
| The person who runs `sync` | `project` scope and write access to the project | Corrects the cards |
| A worker with the `project` scope and write access to the project | Nothing more | Moves the card and the issue status |
| A worker without the scope | Permission to triage issues | Changes the issue status. The card moves only if the sync is on |

`doctor` shows `"ok": null` for a part that a login cannot check. That is not a pass and not a fault.

If a variable such as `GH_TOKEN` is set, `gh auth refresh` has no effect on it. Give that token the scope.

## Config

```json
"project": {
  "number": 12,
  "owner": "example",
  "statuses": { "backlog": "Backlog", "ready": "Todo", "inProgress": "In Progress",
                "inReview": "In Review", "done": "Done" }
}
```

`setup` writes `number`. The default `owner` is the owner of the repository. Change `statuses` to use the columns of
your project. GitHub closes an issue that gets the status Done, Not planned or Duplicate, so only `done` can use these
names.

If you change a name, keep the names of GitHub where you can: Backlog, Todo, In progress, In review, Done. Another name
has no issue status, so only a login with the `project` scope can move the card.

## Limits

- Tested on github.com with a project of a user. A project of an organization and a GitHub Enterprise host are not
  tested. The API description of one Enterprise Cloud host has the same calls.
- Issue statuses are a preview of GitHub and can change. A host without them uses only the card.
- The tool checks that an issue is open before it changes the status. If someone closes the issue in the same second,
  the change can open it again.
- A worker without the `project` scope cannot see the column of a card. If it abandons work, the card can leave your
  own column, such as Blocked.
- A card that you remove can come back: a new claim, `sync` for work in progress or in review, and
  `sync --add-issues` add it again.
- To remove the integration, delete the `project` field from the config. The project stays until you delete it.
