#!/usr/bin/env python3
"""sim-factory: move an approved issue to a reviewed pull request. A person merges."""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import platform
import secrets
import shlex
import sys
import tempfile
from typing import Any

import factory_benchmark as benchmark
import factory_board as board
import factory_claims as claims
import factory_feedback as feedback
import factory_git as git
import factory_github as github
import factory_improve as improve
import factory_learn as learn
import factory_page as page
import factory_receipt as receipts
import factory_review as reviews
from factory_queue import FactoryError, check_config, decide, format_time, load_json, revision

CONFIG_NAME = ".sim-factory/config.json"
EXIT_OK, EXIT_ERROR, EXIT_REFUSED = 0, 1, 3


def check_snapshot(value: Any, config: dict[str, Any]) -> dict[str, Any]:
    try:
        if value["schema"] != 1 or value["repo"] != config["repo"]:
            raise ValueError(f"schema must be 1 and repo must be {config['repo']}")
        for item in value["issues"]:
            for name, kind in (("number", int), ("title", str), ("state", str), ("labels", list),
                               ("assignees", list), ("blockedBy", list), ("pullRequests", list)):
                if not isinstance(item[name], kind):
                    raise ValueError(f"issue field {name} has the wrong type")
    except (KeyError, TypeError, ValueError) as exc:
        raise FactoryError(f"The queue snapshot is not valid: {exc!r}") from exc
    return value


class Context:
    """The config, the queue source and the claim store for one command."""

    def __init__(self, args: argparse.Namespace, clock):
        self.args, self.now, self.codes, self.config, self.connected = args, clock, [], None, True
        if args.cmd == "benchmark":
            return  # It uses only temporary repositories.
        self.repo = Path(git.git(Path(args.repo_dir), "rev-parse", "--show-toplevel"))
        self.config_file = Path(args.config).resolve() if args.config else self.repo / CONFIG_NAME
        if args.cmd == "init":
            return
        discovered = args.cmd == "board" and not args.config and not self.config_file.exists()
        self.config = self.discover() if discovered else check_config(load_json(self.config_file))
        self.config_commit = None
        self.queue = getattr(args, "queue", None)
        self.reader = github.GitHub(self.config)
        local = git.is_local_remote(self.repo, self.config["remote"])
        writes = getattr(args, "apply", False)
        if self.queue and writes and not local:
            raise FactoryError("--queue and --apply work only with a local remote. A file cannot prove "
                               "approval for a real repository.")
        needs_github = hasattr(args, "queue") and not self.queue
        if args.cmd != "doctor" and (needs_github or (writes and not local)):
            github.check_remote(self.repo, self.config)
            skew = self.reader.check_account(self.now())["skew"]
            if not self.connected:
                return  # There is no config and no claim on the server.
            self.use_base_config()
            self.reader.check_clock(skew)  # The base branch can have a smaller limit.
        elif args.cmd != "doctor":
            self.use_base_config()
        if writes and not local and not self.config_commit:
            raise FactoryError(f"A write to a network remote needs {CONFIG_NAME} on branch {self.config['base']}, so "
                               "that all workers use one claim record. Commit and push it, and do not use --config")

    def discover(self) -> dict[str, Any]:
        """Find the settings of a clone without a config. A board must be useful before a team connects its project."""
        found = None if git.is_local_remote(self.repo, "origin") else github.parse_remote(
            git.remote_url(self.repo, "origin"))
        if not found:
            raise FactoryError(f"There is no {CONFIG_NAME}, and remote origin is not a GitHub address. Run init")
        login = github.read_login(found[0])
        config = {"schema": 1, "host": found[0], "repo": found[1], "account": login, "base": "main",
                  "approvers": [login]}
        branch, text = github.GitHub(check_config(config)).read_setup(CONFIG_NAME)
        if text:
            try:
                # The account and the remote name can differ for each worker.
                return check_config({**json.loads(text), "account": login, "remote": "origin"})
            except (TypeError, ValueError) as exc:
                raise FactoryError(f"{CONFIG_NAME} on {branch} is not valid JSON: {exc}") from exc
        self.connected = False
        # Nobody is an approver until a config names one.
        return {**check_config(config), "base": branch or "main", "approvers": []}

    @property
    def store(self) -> claims.ClaimStore:
        return claims.ClaimStore(self.repo, self.config["remote"], self.config["claimRef"], self.confirm_config)

    def use_base_config(self) -> str:
        """Use the config on the base branch. A work branch can have an old copy, or a copy that it changed."""
        if self.args.config:
            return "the file that --config names"
        base = receipts.base_tip(claims.ClaimStore(self.repo, self.config["remote"], ""), self.config["base"])
        name = f"{base['commit']}:{CONFIG_NAME}"
        if git.run_git(self.repo, "cat-file", "-e", name).returncode:
            return "only the local file. Commit it to the base branch, so that all workers use the same rules"
        try:
            found = check_config(json.loads(git.git(self.repo, "show", name)))
        except ValueError as exc:
            raise FactoryError(f"{CONFIG_NAME} on {base['ref']} is not valid JSON: {exc}") from exc
        for field in ("host", "repo", "base"):
            if found[field] != self.config[field]:
                raise FactoryError(f"{field} is {self.config[field]!r} in the local config, but {found[field]!r} on "
                                   f"branch {base['ref']}. Correct the local file")
        own = {name: self.config[name] for name in ("account", "remote")}  # These can differ for each worker.
        self.config, self.config_commit = {**found, **own}, base["commit"]
        self.reader = github.GitHub(self.config)
        self.check_claim_ref(base["commit"])
        return f"{CONFIG_NAME} on {base['ref']}"

    def check_claim_ref(self, base: str) -> None:
        """Refuse a second claim record. claimRef cannot change after its first use."""
        if git.git(self.repo, "rev-parse", "--is-shallow-repository") == "true":
            raise FactoryError("This clone is shallow, so earlier values of claimRef are not visible. "
                               "Run: git fetch --unshallow")
        current, earlier = self.config["claimRef"], set()
        for commit in git.git(self.repo, "log", "--full-history", "--format=%H", base, "--", CONFIG_NAME).split():
            result = git.run_git(self.repo, "show", f"{commit}:{CONFIG_NAME}")
            with contextlib.suppress(FactoryError, ValueError):  # No worker could use a config that is not valid.
                earlier.add(check_config(json.loads(result.stdout))["claimRef"])
        for ref in sorted(earlier - {current}):
            if git.remote_tip(self.repo, self.config["remote"], ref):
                raise FactoryError(f"claimRef changed to {current}, but {ref} is in use. Restore {ref} in the config "
                                   f"on {self.config['base']}. Two records would permit two claims for the same work")

    def confirm_config(self) -> None:
        """Check before the first record is created, because the base config can name another ref since the start."""
        base = git.remote_tip(self.repo, self.config["remote"], receipts.heads(self.config["base"]))
        if self.config_commit and base != self.config_commit:
            raise claims.Refused("base_moved", f"{self.config['base']} changed during this command. Run it again.")

    def log(self) -> None:
        """Keep refusals and blockers in the local history, so that `learn` can find patterns."""
        if self.config and self.codes and getattr(self.args, "issue", None):
            learn.log_event(self.repo, {"at": format_time(self.now()), "command": self.args.cmd,
                                        "issue": self.args.issue, "codes": self.codes})

    def read_queue(self) -> dict[str, Any]:
        value = load_json(Path(self.queue)) if self.queue else self.reader.read_queue()
        return check_snapshot(value, self.config)

    def read_pull(self) -> dict[str, Any]:
        if not self.queue:
            return self.reader.read_pull(self.args.pr)
        for pull in self.read_queue().get("pulls", []):
            if pull["number"] == self.args.pr:
                return pull
        raise FactoryError(f"Pull request #{self.args.pr} is not in {self.queue}")


def show(value: dict[str, Any]) -> None:
    print(json.dumps(value, indent=2))


def cmd_select(ctx: Context) -> int:
    result = decide(ctx.read_queue(), ctx.config, ctx.store.read().data["claims"],
                    ctx.args.capability, ctx.now())
    show(result)
    return EXIT_OK if result["selected"] else EXIT_REFUSED


def write_board(path: Path, text: str, start: str) -> str:
    """Replace only a file that this command made before."""
    path = path.absolute()
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise FactoryError(f"{path} is not a file, so it was not replaced. Give another file name")
        if path.exists() and not path.read_bytes().startswith(start.encode()):
            raise FactoryError(f"{path} is not a board, so it was not replaced. Give another file name")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".board-", delete=False, encoding="utf-8",
                                         newline="\n") as output:
            output.write(text)
        os.replace(output.name, path)
    except OSError as exc:
        raise FactoryError(f"Cannot write {path}: {exc}") from exc
    return str(path)


def cmd_board(ctx: Context) -> int:
    args, snapshot = ctx.args, ctx.read_queue()
    if not ctx.queue:
        snapshot.update(milestones=ctx.reader.read_milestones(), pulls=ctx.reader.read_open_pulls())
    for pull in snapshot.get("pulls", []):
        board.check_pull(pull)
    common = {"now": ctx.now(), "capabilities": args.capability}
    if ctx.connected:
        notices = []
        if not ctx.queue and not ctx.config_commit:
            notices.append([f"The config is not on branch {ctx.config['base']}, so no worker can claim an issue."])
        path = ctx.config_file.relative_to(ctx.repo.resolve()).as_posix() \
            if ctx.config_file.is_relative_to(ctx.repo.resolve()) else None
        facts = board.collect(ctx.store, ctx.config, snapshot, read_pull=None if ctx.queue else ctx.reader.read_pull,
                              read_queue=None if ctx.queue else ctx.read_queue, config_path=path,
                              config_commit=ctx.config_commit, notices=notices, **common)
    else:
        facts = board.build(snapshot, ctx.config, {}, {}, connected=False, **common)
    # The default file is in the Git folder, because the page can contain private titles.
    target = Path(args.output) if args.output else learn.local_folder(ctx.repo) / "board.html"
    result = {"board": write_board(target, page.render_html(facts), page.HTML_START)}
    if args.markdown:
        result["markdown"] = write_board(Path(args.markdown), page.render_markdown(facts), page.MARKDOWN_START)
    show({**result, "connected": ctx.connected, "counts": facts["counts"],
          "next": facts["next"]["link"].number if facts["next"] else None})
    return EXIT_OK


def show_claim(ctx: Context, held: dict[str, Any]) -> int:
    show({"applied": ctx.args.apply, "claim": held})
    return EXIT_OK


def cmd_claim(ctx: Context) -> int:
    args = ctx.args
    expected = args.revision or revision(claims.find_issue(ctx.read_queue(), args.issue))
    return show_claim(ctx, claims.claim(
        ctx.store, ctx.read_queue, ctx.config, args.issue, revision=expected, owner=args.owner, now=ctx.now,
        capabilities=args.capability, take_over=args.take_over, apply=args.apply))


def cmd_checkpoint(ctx: Context) -> int:
    args = ctx.args
    return show_claim(ctx, claims.checkpoint(
        ctx.store, ctx.read_queue, ctx.config, args.issue, owner=args.owner, token=args.token, now=ctx.now,
        commit=args.commit, note=args.note, next_step=args.next, apply=args.apply))


def cmd_release(ctx: Context) -> int:
    args = ctx.args
    return show_claim(ctx, claims.release(ctx.store, args.issue, owner=args.owner, token=args.token,
                                          outcome=args.outcome, now=ctx.now, apply=args.apply))


def cmd_status(ctx: Context) -> int:
    ledger = ctx.store.read()
    show({"claimRef": ctx.config["claimRef"], "commit": ledger.oid, "claims": ledger.data["claims"]})
    return EXIT_OK


def cmd_receipt(ctx: Context) -> int:
    args = ctx.args
    if (args.cost is None) != (args.cost_unit is None):
        raise FactoryError("Give --cost and --cost-unit together, or give neither if the cost is not known")
    cost = None if args.cost is None else {"amount": args.cost, "unit": args.cost_unit}
    result = receipts.record(ctx.store, ctx.read_queue, ctx.config, args.issue, owner=args.owner, token=args.token,
                             now=ctx.now, base=args.base, combine_with=args.combine_with, cost=cost,
                             config_commit=ctx.config_commit,
                             apply=args.apply)
    show({"applied": args.apply, **result})
    if not args.apply:
        return EXIT_OK
    receipt = result["receipt"]
    return EXIT_OK if receipt["passed"] and all(c["passed"] for c in receipt["combinations"]) else EXIT_REFUSED


def cmd_record_review(ctx: Context) -> int:
    args = ctx.args
    try:
        report = Path(args.report).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise FactoryError(f"Cannot read the report: {exc}") from exc
    entry = receipts.record_review(ctx.store, args.issue, commit=args.commit, reviewer=args.reviewer,
                                   verdict=args.verdict, report=report, now=ctx.now, apply=args.apply)
    show({"applied": args.apply, "review": entry})
    return EXIT_OK


def cmd_review(ctx: Context) -> int:
    config_path = None
    if ctx.config_file.is_relative_to(ctx.repo.resolve()):
        config_path = ctx.config_file.relative_to(ctx.repo.resolve()).as_posix()
    result = reviews.review(ctx.store, ctx.read_queue, ctx.read_pull, ctx.config, ctx.args.issue, now=ctx.now,
                            rerun=ctx.args.rerun, config_path=config_path, config_commit=ctx.config_commit)
    show(result)
    ctx.codes = [b["code"] for b in result["blockers"]]
    return EXIT_OK if result["ready"] else EXIT_REFUSED


def cmd_learn(ctx: Context) -> int:
    show(learn.propose(ctx.store, ctx.now(), ctx.args.limit, ctx.read_queue()))
    return EXIT_OK


def cmd_benchmark(ctx: Context) -> int:
    args = ctx.args
    tool = Path(args.tool_dir).resolve() if args.tool_dir else Path(__file__).resolve().parent
    seed = secrets.randbelow(2 ** 31) if args.seed is None else args.seed
    if bool(args.baseline_dir) != bool(args.target):
        raise FactoryError("Give --baseline-dir and --target together")
    if args.baseline_dir:
        result = benchmark.compare_tools(Path(args.baseline_dir).resolve(), tool, args.target, seed)
        show(result)
        return EXIT_OK if result["verdict"] == "improved" else EXIT_REFUSED
    result = benchmark.run(tool, seed)
    show(result)
    return EXIT_OK if benchmark.is_good(result) else EXIT_REFUSED


def cmd_improve(ctx: Context) -> int:
    args = ctx.args
    result = improve.run_round(
        ctx.store, ctx.read_queue, ctx.config, args.issue, owner=args.owner, token=args.token, idea=args.idea,
        hypothesis=args.hypothesis, target=args.target, now=ctx.now, config_commit=ctx.config_commit,
        apply=args.apply)
    show({"applied": args.apply, **result})
    return EXIT_OK if "plan" in result or result["round"]["verdict"] == "improved" else EXIT_REFUSED


def cmd_reject_idea(ctx: Context) -> int:
    args = ctx.args
    entry = improve.reject_idea(ctx.store, args.idea, hypothesis=args.hypothesis, reason=args.reason,
                                snapshot=ctx.read_queue(), now=ctx.now, apply=args.apply)
    show({"applied": args.apply, "rejected": entry})
    return EXIT_OK


def cmd_feedback(ctx: Context) -> int:
    args = ctx.args
    if args.send:
        show({"sent": feedback.send(ctx.repo, ctx.config, args.send)})
        return EXIT_OK
    if not (args.severity and args.what and args.expected):
        raise FactoryError("Give --severity, --what and --expected, or --send DIGEST")
    private = [getpass.getuser(), platform.node(), platform.node().partition(".")[0], ctx.repo.name]
    for held in ctx.store.read().data["claims"].values():
        private += [*held["workers"], held["branch"]]
    result = feedback.draft(ctx.repo, ctx.config, kind=args.kind, severity=args.severity, what=args.what,
                            expected=args.expected, steps=args.steps or "", related=args.related, private=private)
    print(result["text"])
    print("-" * 72)
    print(f"This text is not sent. A person must read all of it, because it will be public.\n"
          f"File: {result['file']}\n"
          "The command below sends this text. It changes only the check box, to show that a person read the text:\n"
          f"feedback --send {result['digest']}")
    return EXIT_OK


def cmd_init(ctx: Context) -> int:
    args = ctx.args
    if ctx.config_file.exists():
        raise FactoryError(f"{ctx.config_file} already exists. Edit it, or remove it first")
    if not args.approver:
        raise FactoryError("Give --approver LOGIN for each person who can approve work")
    found = github.parse_remote(git.remote_url(ctx.repo, args.remote)) or (None, None)
    host, repo = args.host or found[0], args.repo or found[1]
    if not host or not repo:
        raise FactoryError(f"Cannot read a GitHub host and repository from remote {args.remote}. "
                           "Give --host and --repo")
    checks = []
    for text in args.check:
        name, separator, command = text.partition("=")
        if not separator:
            raise FactoryError(f"--check {text!r}: use NAME=COMMAND, for example tests='npm test'")
        checks.append({"name": name, "kind": name, "command": shlex.split(command)})
    config = {
        "schema": 1, "host": host, "repo": repo, "account": args.account or github.read_login(host),
        "remote": args.remote, "base": args.base or git.default_branch(ctx.repo, args.remote),
        "approvers": args.approver, "approvalRule": args.approval_rule, "checks": checks,
    }
    check_config(config)
    ctx.config_file.parent.mkdir(parents=True, exist_ok=True)
    with ctx.config_file.open("x", encoding="utf-8") as output:
        output.write(json.dumps(config, indent=2) + "\n")
    show({"config": str(ctx.config_file), "next": [
        "Read the config. Add at least one check if the list is empty.",
        "Run doctor to test the host, account and permissions.",
        "Run select to see the next issue. It writes nothing."]})
    return EXIT_OK


def cmd_doctor(ctx: Context) -> int:
    results = []

    def check(name: str, run) -> Any:
        try:
            value = run()
        except FactoryError as exc:
            results.append({"name": name, "ok": False, "detail": str(exc)})
            return None
        results.append({"name": name, "ok": True, "detail": value})
        return value

    local = ctx.config
    check("remote", lambda: github.check_remote(ctx.repo, local) or f"{local['host']}/{local['repo']}")
    account = {}
    signed_in = check("account", lambda: account.update(ctx.reader.check_account(ctx.now())) or account["login"])
    check("config", ctx.use_base_config)  # All later checks use the rules on the base branch.
    if signed_in:
        check("clock", lambda: ctx.reader.check_clock(account["skew"]))

        def permission() -> str:
            write = ctx.read_queue()["permissions"]["write"]
            if write is not True:
                raise FactoryError("the account cannot write" if write is False else "the permission is not known")
            return "write"
        check("permission", permission)
        results.append({"name": "actions", "ok": True, "detail": ctx.reader.actions_state() +
                        ". Local receipts do not need Actions."})
    check("claims", lambda: f"{len(ctx.store.read().data['claims'])} claims in {ctx.config['claimRef']}")
    check("checks", lambda: receipts.require_checks(ctx.config))
    show({"ok": all(r["ok"] for r in results), "checks": results})
    return EXIT_OK if all(r["ok"] for r in results) else EXIT_REFUSED


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sim-factory", description="Select, claim, check and review approved issues. "
        "Without --apply, no command writes to the remote. Only receipt --apply and review --rerun "
        "run the configured checks. No command merges, deploys or changes settings.")
    parser.add_argument("--config", help=f"Config file (default: {CONFIG_NAME} in the project)")
    parser.add_argument("--repo-dir", default=".", help="Clone of the project (default: current directory)")
    commands = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, func, text: str, *, issue: bool = False, writes: bool = False, token: bool = False,
            capability: bool = False, queue: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(func=func)
        if issue:
            sub.add_argument("issue", type=int)
        if queue:
            sub.add_argument("--queue", metavar="FILE", help="Read this JSON snapshot instead of GitHub")
        if capability:
            sub.add_argument("--capability", action="append", default=[], help="For example gpu. Repeat as needed")
        if token:
            sub.add_argument("--owner", required=True)
            sub.add_argument("--token", required=True, help="The token that claim returned")
        if writes:
            sub.add_argument("--apply", action="store_true", help="Write the change. Without it, only show it")
        return sub

    add("select", cmd_select, "Show the next issue and why the others wait (SF-01)", capability=True)
    sub = add("board", cmd_board, "Write an offline page that shows what moves, what waits for you and what is next",
              capability=True)
    sub.add_argument("--output", metavar="FILE", help="HTML file (default: sim-factory/board.html in the Git folder)")
    sub.add_argument("--markdown", metavar="FILE", help="Also write the same facts as Markdown, for an issue")
    sub = add("claim", cmd_claim, "Claim one issue revision (SF-02)", issue=True, writes=True, capability=True)
    sub.add_argument("--owner", required=True, help="Unique name for this worker")
    sub.add_argument("--revision", help="Revision from select. The claim fails if the issue changed")
    sub.add_argument("--take-over", metavar="TOKEN", help="Replace this expired or in-review claim")
    sub = add("checkpoint", cmd_checkpoint, "Extend the claim, push a commit and record progress",
              issue=True, writes=True, token=True)
    sub.add_argument("--commit", help="Commit to push to the work branch")
    sub.add_argument("--note", help="What is complete")
    sub.add_argument("--next", help="What the next worker must do")
    sub = add("release", cmd_release, "Submit for review or abandon", issue=True, writes=True, token=True,
              queue=False)
    sub.add_argument("--outcome", required=True, choices=("review", "abandon"))
    sub = add("receipt", cmd_receipt, "Run the configured checks on the combined result (SF-03)",
              issue=True, writes=True, token=True)
    sub.add_argument("--base", help="Branch below this work, for a stacked pull request (default: the base)")
    sub.add_argument("--combine-with", action="append", default=[], metavar="BRANCH",
                     help="Run the checks again with this open branch, as an early warning. Repeat as needed")
    sub.add_argument("--cost", type=float, help="Known cost. Do not guess")
    sub.add_argument("--cost-unit", help="For example USD or credits")
    sub = add("record-review", cmd_record_review, "Record the verdict of an independent reviewer (SF-03)",
              issue=True, writes=True, queue=False)
    sub.add_argument("--commit", required=True, help="Full ID of the commit that was reviewed")
    sub.add_argument("--reviewer", required=True)
    sub.add_argument("--verdict", required=True, choices=("approve", "changes"))
    sub.add_argument("--report", required=True, metavar="FILE", help="Text file with the findings")
    sub = add("review", cmd_review, "Show if a pull request is ready for a person to merge (SF-04)", issue=True)
    sub.add_argument("--pr", type=int, required=True)
    sub.add_argument("--rerun", action="store_true",
                     help="Run the configured commands again, and do not trust the receipt")
    sub = add("init", cmd_init, "Write a local config file for this project", queue=False)
    sub.add_argument("--approver", action="append", default=[], metavar="LOGIN")
    sub.add_argument("--check", action="append", default=[], metavar="NAME=COMMAND")
    sub.add_argument("--approval-rule", choices=("label", "comment"), default="label")
    sub.add_argument("--remote", default="origin")
    for name in ("host", "repo", "base", "account"):
        sub.add_argument("--" + name, help="Found automatically if possible")
    sub = add("learn", cmd_learn, "Propose improvements from repeated failures")
    sub.add_argument("--limit", type=int, default=3, choices=range(1, 4))
    sub = add("benchmark", cmd_benchmark, "Run the fixed scenarios, or compare two versions of the tool", queue=False)
    sub.add_argument("--tool-dir", help="Scripts folder of the version to test (default: this version)")
    sub.add_argument("--baseline-dir", help="Scripts folder of the version before the change")
    sub.add_argument("--target", help="Scenario that the change must repair")
    sub.add_argument("--seed", type=int, help="Repeat the held-out values of an earlier run")
    sub = add("improve", cmd_improve, "Measure one change to this tool for a claimed issue", issue=True, writes=True,
              token=True)
    sub.add_argument("--target", required=True, help="Scenario that the change must repair")
    reject = add("reject-idea", cmd_reject_idea, "Record why an idea must not be tried again", writes=True)
    for item in (sub, reject):
        item.add_argument("--idea", required=True, help="ID from learn")
        item.add_argument("--hypothesis", required=True)
    reject.add_argument("--reason", required=True)
    sub = add("feedback", cmd_feedback, "Draft a public report for the upstream project", queue=False)
    sub.add_argument("--kind", choices=feedback.KINDS, default="feedback")
    sub.add_argument("--severity", choices=feedback.SEVERITIES)
    for name in ("what", "expected", "steps"):
        sub.add_argument("--" + name)
    sub.add_argument("--related", type=int, help="Issue number in the upstream project")
    sub.add_argument("--send", metavar="DIGEST", help="Send this draft after a person read and confirmed it")
    add("doctor", cmd_doctor, "Test the config, host, account and permissions", queue=False)
    add("status", cmd_status, "Show all claims", queue=False)
    return parser


def main(argv: list[str] | None = None, *, clock=None) -> int:
    args, ctx = build_parser().parse_args(argv), None
    try:
        ctx = Context(args, clock or (lambda: datetime.now(timezone.utc)))
        code = args.func(ctx)
        ctx.log()
        return code
    except claims.Refused as exc:
        if ctx:
            ctx.codes = [exc.code]
            ctx.log()
        show({"refused": exc.code, "message": str(exc)})
        return EXIT_REFUSED
    except FactoryError as exc:
        sys.stderr.write(f"sim-factory error: {exc}\n")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
