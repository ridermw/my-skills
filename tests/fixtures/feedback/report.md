### Report format

my-skills-report/v1 feedback

### Skill

sync-repos

### Skill version or commit

11230bd

### Severity

Wrong result

### What happened

The summary reports a repository as advanced, but its branch did not move.

### What you expected

The summary reports the repository as skipped.

### Steps to reproduce

1. Clone a repository with a detached HEAD.
2. Run the skill on the parent folder.

### Evidence

`advanced: 1, skipped: 0`

### Environment

macOS 15, Git 2.51, Copilot CLI

### Related report

_No response_

### Source ID

4f1c9a02be77d310

### Safety check

- [X] I removed private code, names, logs and secrets.
