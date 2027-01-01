#!/usr/bin/env python3
"""Make a board from synthetic data. The claims, receipts and reviews are real, on a temporary local Git remote."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile

from dry_run import Demo, git, isolate

APPROVED = {"actor": "octo-owner", "at": "2026-01-05T09:00:00Z"}


def issue(number: int, title: str, *labels: str, path: str = "", after: tuple = (), **changes) -> dict:
    lines = [f"{title}.", "", "```sim-factory", f"paths: {path or f'area-{number}/'}"]
    if after:
        lines.append("depends-on: " + ", ".join(f"#{n}" for n in after))
    return {"number": number, "title": title, "body": "\n".join([*lines, "```"]), "state": "OPEN", "stateReason": None,
            "labels": list(labels), "assignees": [], "editedAt": None, "blockedBy": [], "pullRequests": [],
            "approvedRevisions": [], "approval": APPROVED if "status:approved" in labels else None, **changes}


def pull(number: int, title: str, closes: int, head: str, commit: str = "0" * 40, **changes) -> dict:
    return {"number": number, "title": title, "state": "OPEN", "isDraft": False, "author": "octo-bot",
            "headCommit": commit, "headBranch": head, "crossRepo": False, "baseBranch": "main",
            "mergeable": "MERGEABLE", "unresolvedThreads": 0, "changesRequested": False, "reviewDecision": None,
            "mergeState": "CLEAN",
            "reviews": [], "checks": "SUCCESS", "closes": [closes], **changes}


OK = "status:approved"
QUEUE = [
    issue(1, "Store accounts in a database", "priority:P0", OK, state="CLOSED", stateReason="COMPLETED", pullRequests=[
        {"number": 101, "state": "MERGED", "base": "main", "head": "old", "mergedAt": "2026-01-06T09:00:00Z"}]),
    issue(2, "Sign in with a password", "priority:P0", OK, path="app/auth/", after=(1,)),
    issue(3, "Return request errors as JSON", "priority:P1", OK, path="app/errors/", after=(1,)),
    issue(4, "Limit requests for each account", "priority:P1", OK, path="app/limits/"),
    issue(5, "Write an audit log", "priority:P1", OK, path="app/audit/"),
    issue(6, "Correct the time zone in reports", "priority:P1", "status:in-progress", assignees=["ada-example"]),
    issue(7, "Send a welcome message", "priority:P1", OK, path="app/mail/"),
    issue(8, "Let a user change a password", "priority:P1", OK, path="app/password/", after=(2,)),
    issue(9, "Delete unused accounts after one year", "priority:P2", "status:proposed", "requires:human"),
    issue(10, "Export accounts as CSV", "priority:P2", "status:proposed", after=(1,)),
    issue(11, "Measure sign-in under load", "priority:P2", OK, "requires:load-runner", path="load/"),
    issue(12, "Move the service to a new region", "priority:P2", "status:blocked", after=(11,)),
    issue(13, "Compress large answers", "priority:P2", OK, "status:verifying", path="app/compress/"),
    issue(14, "Release plan for version 2", "tracking-only"),
]
MILESTONES = [
    {"number": 1, "title": "Version 1", "state": "CLOSED", "open": 0, "closed": 12, "dueOn": None},
    {"number": 2, "title": "Accounts", "state": "OPEN", "open": 5, "closed": 9, "dueOn": None},
    {"number": 3, "title": "Operations", "state": "OPEN", "open": 4, "closed": 1, "dueOn": None},
]


def work(demo: Demo, worker: str, number: int, path: str, hours: float, *, finish: bool) -> dict:
    """Claim an issue and push one commit. With `finish`, also check it, review it and submit it."""
    name = str(number)
    held = demo.run(worker, "claim", name, "--owner", f"worker-{worker}", "--apply", hours=hours)["claim"]
    repo, identity = demo.clones[worker], ["--owner", held["owner"], "--token", held["token"]]
    git(repo, "fetch", "-q", "origin")
    git(repo, "checkout", "-q", "--detach", "origin/main")
    (repo / path).mkdir(parents=True, exist_ok=True)
    (repo / path / "notes.txt").write_text("Synthetic work\n", encoding="utf-8")
    commit = demo.commit(repo, "Synthetic work")
    demo.run(worker, "checkpoint", name, *identity, "--commit", commit, "--apply", hours=hours)
    if finish:
        demo.run(worker, "receipt", name, *identity, "--apply", hours=hours)
        report = demo.root / "report.txt"
        report.write_text("I read the synthetic change and found no fault.\n", encoding="utf-8")
        demo.run(worker, "record-review", name, "--commit", commit, "--reviewer", "reviewer-delta",
                 "--verdict", "approve", "--report", str(report), "--apply", hours=hours)
        demo.run(worker, "release", name, *identity, "--outcome", "review", "--apply", hours=hours)
    return {**held, "head": commit}


def make(demo: Demo, output: Path, markdown: Path | None) -> dict:
    due = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%dT00:00:00Z")
    demo.queue.update(issues=QUEUE, milestones=[{**m, "dueOn": due if m["title"] == "Accounts" else None}
                                                for m in MILESTONES])
    demo.save()
    demo.clones["gamma"] = demo.clone("gamma")
    stale = work(demo, "beta", 3, "app/errors", -5, finish=True)
    other = demo.clones["gamma"]
    (other / "CHANGES.txt").write_text("Other work\n", encoding="utf-8")
    git(other, "checkout", "-q", "--detach", "origin/main")
    demo.commit(other, "Other work")
    git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
    work(demo, "gamma", 5, "app/audit", -4, finish=False)
    ready = work(demo, "alpha", 2, "app/auth", -1, finish=True)
    active = work(demo, "beta", 4, "app/limits", -0.3, finish=False)
    demo.queue["pulls"] = [
        pull(102, "Add password sign-in", 2, ready["branch"], ready["head"]),
        pull(103, "Return errors as JSON", 3, stale["branch"], stale["head"]),
        pull(104, "Add request limits", 4, active["branch"], active["head"], isDraft=True, checks="PENDING"),
        pull(106, "Use the zone of the account", 6, "ada/time-zone", checks="FAILURE", unresolvedThreads=2),
    ]
    demo.save()
    extra = ["--markdown", str(markdown)] if markdown else []
    return demo.run("alpha", "board", "--output", str(output), *extra)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("sim-factory-board-demo.html"))
    parser.add_argument("--markdown", type=Path)
    args = parser.parse_args()
    isolate()
    with tempfile.TemporaryDirectory(prefix="sim-factory-board-") as folder:
        result = make(Demo(Path(folder).resolve(), "web-service"), args.output.absolute(),
                      args.markdown and args.markdown.absolute())
    print(f"Board: {result['board']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
