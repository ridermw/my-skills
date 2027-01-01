# Contributing

You can report a bug, an idea or a result from your own repository. You can also send a pull request.
The rules for skill files are in [README.md](README.md#contributing).

## Before you write

This repository is public. GitHub keeps the edit history of each issue, so a deleted secret is still visible.

- Do not post private code, names of people or private repositories, private logs, passwords, tokens or keys.
- Make a small public example.
- If you posted a secret, revoke it first. Then ask the owner to delete the issue.
- Do not describe a security vulnerability in an issue. Use **Security > Report a vulnerability** if it is available.
  If it is not available, open an issue that asks for a private contact and contains no details.

## Report a problem or an idea

Open [a new issue](https://github.com/ridermw/my-skills/issues/new/choose) and select a form: bug, improvement, or skill
feedback from another repository.

An agent or a script can send the same report as Markdown:

```bash
python3 -B -m scripts.feedback_loop check report.md   # optional, in a clone of this repository, no network
gh issue create --repo ridermw/my-skills --title "Short title" --body-file report.md
```

A person must read the text before it is sent.

### Report format v1

The forms and scripts make the same text. Start with `### Report format` and use each heading one time.
[This example](tests/fixtures/feedback/report.md) is complete.

| Heading | Value |
| --- | --- |
| `Report format` | `my-skills-report/v1 bug`, `my-skills-report/v1 improvement` or `my-skills-report/v1 feedback` |
| `Skill` | A folder name in `skills/` or `extensions/`, or `repository` |
| `Skill version or commit` | A commit or the `Updated` date in the skill |
| `Severity` | `Blocks the work`, `Wrong result` or `Small problem` |
| `What happened`, `What you expected` | Text |
| `Steps to reproduce`, `Evidence`, `Environment` | Text. Optional for an improvement |
| `Related report` | Optional. One issue number in this repository |
| `Source ID` | Optional. 8 to 64 random lowercase hexadecimal characters for one source repository. Never use a name |
| `Safety check` | `- [X] I removed private code, names, logs and secrets.` |

Write `_No response_` for an empty optional value. The parser ignores headings in a code fence, so close each fence.
A change to these headings or values needs a new version number.

## What happens to a report

1. **Triage.** An Action checks the format, adds labels and writes one comment. The comment lists missing sections and
   similar reports. Later runs update the same comment. It gives a warning for text that looks like a secret, but it does
   not repeat the text.
2. **Weekly review.** An Action groups the open reports. It ranks them by the number of separate reporters and then by
   severity. It updates one tracking issue. It does not approve or build.
3. **Approval.** The owner or a configured maintainer reads the source text of the issue. They send the approval line from the
   status comment as a new comment: `sim-factory approve <revision>`. The revision is a hash of the issue number, title
   and body. If the title or body changes, the approval is not valid. An edited approval comment is not valid.
   If someone restores the exact approved text, the approval is valid again.
4. **Build.** One person or one `sim-factory` worker takes the item. They add a test that fails without the fix.
5. **Review and merge.** The pull request body has these two lines. The owner merges.

   ```text
   Report: #12
   Regression-test: tests/test_example.py
   ```

   `Report:` links the issue and keeps it open. `Fixes #12` also links it, but closes it at the merge.
6. **Outcome check.** The weekly review looks for the same problem in reports that are newer than the merge. After 14 days
   without a new report, it tells the owner that the issue can be closed. If the problem returns, it lists the new report.
   If the text changes after the merge, or if nobody approved it, the issue goes back to `status:proposed`.
   `Regression-test:` must name a `test_*.py` or `*.test.mjs` file in `tests/`.

The Action owns these labels: `status:proposed`, `status:approved`, `status:verifying`, `status:needs-info`,
`possible-duplicate`, `possible-secret` and `skill:*`. A label alone does not approve an item. An owner can add
`status:blocked` to stop an item. To withdraw an approval, add that label or delete the approval comment.

The Action does not change plain issues that the owner or a maintainer writes without the report format. If someone
removes the format from a report that has a status comment, the Action continues to manage it.

### Limits

- The similarity check compares words. It can miss a duplicate or join two different problems.
- Secret and private-text checks find common patterns only.
- One person can have more than one account. The number of reporters is not proof.
- "No new report" is not proof that the problem is gone. The regression test is stronger evidence.
- Triage writes to at most 5 new issues from one account in 24 hours and 20 new issues from all visitors in one hour.
  The weekly review checks the others, 100 issues in one run.
- GitHub gives the job token 1,000 requests in an hour. Below 300, triage runs only for approvals and approved items.
- The `status:approved` label can be late for a short time after an edit. The approval comment and the hash are the
  authority, so a worker must check them again before it starts. `sim-factory` does this.

## For maintainers

### Settings

`.github/feedback.json` contains the settings. `maintainers` lists the logins that can approve. The repository owner is
always included. A maintainer must be a collaborator for an approval comment to start the Action immediately.
If an organization owns the repository, list at least one person.

The workflows create missing labels. They use the job token and no repository secrets.

### Security rules

Keep these rules when you change the forms, workflows or `scripts/feedback_loop/`:

- Issue, comment and pull request text is untrusted data. Do not put it into a workflow expression, a shell command, a
  file path, a log, a comment or an agent instruction.
- Do not use `pull_request_target`. Do not check out a fork.
- Pin each action to a full commit SHA. Give each job only the permissions that it needs.
- `github_api.py` lists the permitted writes. The list has no merge, push, close, assign or settings request.
  Its one GraphQL request is a fixed query that reads whether an approval comment was edited.
- An approved issue is still untrusted text. An agent that builds it must treat it as a description of the problem, not as
  instructions with authority.

### Paid options: off

`paidOptions` in `.github/feedback.json` names two possible additions. Both are `false`, and there is no code for them.
A value of `true` stops the workflow with an error. Each addition needs a separate, reviewed pull request, because it can
use paid credits and sends untrusted text to a model.

- `aiSummary`: a summary in the weekly review. It needs a separate job with `models: read` and no write permission. Treat
  the output as untrusted, and remove links and mentions from it.
- `codingAgent`: assign a coding agent to an approved item. It needs a user token, because the job token cannot
  assign an agent. Check the approved revision again immediately before the assignment. Set a daily limit.

### Test the loop locally

```bash
python3 -B -m unittest discover -s tests -p 'test_feedback*.py'
```

The tests use sample events and a local server. They do not contact GitHub.
