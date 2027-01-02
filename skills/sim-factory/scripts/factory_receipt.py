"""Receipts and recorded reviews (SF-03).

A receipt records commands that this tool ran itself, on the work commit merged with its base. It is
valid only for one issue revision, one claim, one commit and the exact base commits.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator
import uuid

import factory_claims as claims
import factory_queue as queue
from factory_claims import Change, ClaimStore, Ledger, Refused
from factory_git import UNSAFE_ENV, fetch_ref, git, git_exact, has_commit, remote_tip, run_git
from factory_queue import FactoryError, format_time, reason, time_limit

SIM_LAB = Path(__file__).resolve().parents[2] / "sim-lab" / "scripts" / "sim_lab.py"
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
MAX_REPORT = 20000


def heads(branch: str) -> str:
    return "refs/heads/" + branch


def receipt_path(number: int, commit: str) -> str:
    return f"receipts/issue-{number}/{commit}.json"


def review_path(number: int, commit: str) -> str:
    return f"reviews/issue-{number}/{commit}.json"


def load(store: ClaimStore, ledger: Ledger, number: int, commit: str | None) -> dict[str, Any] | None:
    return store.read_file(ledger, receipt_path(number, commit)) if commit else None


# ---------------------------------------------------------------------------
# Combined result
# ---------------------------------------------------------------------------

def ensure_commit(store: ClaimStore, branch: str, commit: str) -> None:
    if not has_commit(store.repo, commit):
        fetch_ref(store.repo, store.remote, heads(branch))
    if not has_commit(store.repo, commit):
        raise Refused("branch_moved", f"{branch} no longer contains {commit[:12]}")


def base_tip(store: ClaimStore, branch: str) -> dict[str, str]:
    tip = remote_tip(store.repo, store.remote, heads(branch))
    if tip is None:
        raise Refused("base_unknown", f"branch {branch} is not on the remote")
    ensure_commit(store, branch, tip)
    return {"ref": branch, "commit": tip}


def resolve_bases(store: ClaimStore, ledger: Ledger, config: dict[str, Any],
                  base: str) -> list[dict[str, str]]:
    """List each branch below the work. A change to any of them makes the receipt stale."""
    if base == config["base"]:
        return [base_tip(store, base)]
    lower = next((c for c in ledger.data["claims"].values()
                  if c["branch"] == base and c["state"] != "released"), None)
    if lower is None:
        raise Refused("base_unknown", f"{base} is not {config['base']} and not a claimed work branch")
    receipt = load(store, ledger, lower["issue"], lower["head"])
    found = problems(store, receipt, lower, config)
    if found:
        raise Refused("stack_not_ready", f"#{lower['issue']} is below this work and has no valid receipt: "
                      f"{found[0]['message']}")
    return [{"ref": base, "commit": lower["head"]}, *receipt["bases"]]


def combine(repo: Path, head: str, bases: list[dict[str, str]]) -> str:
    """Merge the bases and the work commit without a change to any branch or working file."""
    current = bases[-1]["commit"]
    for other in [*(b["commit"] for b in reversed(bases[:-1])), head]:
        result = run_git(repo, "merge-tree", "--write-tree", "--name-only", "--no-messages", current, other)
        if result.returncode == 1:
            files = ", ".join(result.stdout.splitlines()[1:11])
            raise Refused("conflict", f"{other[:12]} conflicts with {current[:12]} in: {files}")
        if result.returncode:
            raise FactoryError(f"git merge-tree failed. Git 2.38 or later is necessary: {result.stderr.strip()}")
        tree = result.stdout.split()[0]
        current = git(repo, "commit-tree", tree, "-p", current, "-p", other, "-m", "Combined result",
                      env=claims.IDENTITY)
    return current


def tree_of(repo: Path, commit: str) -> str:
    return git(repo, "rev-parse", commit + "^{tree}")


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    """List each path that the work changed. A moved file counts at its old and its new path."""
    fork = git(repo, "merge-base", base, head)
    names = git_exact(repo, "diff", "--name-only", "--no-renames", "-z", fork, head).split("\0")
    return [name for name in names if name]


def outside_paths(repo: Path, base: str, head: str, paths: list[str]) -> list[str]:
    return [name for name in changed_files(repo, base, head) if not queue.covers(paths, name)]


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def checkout(repo: Path, commit: str) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="sim-factory-check-") as folder:
        path = Path(folder).resolve() / "tree"
        git(repo, "-c", f"core.hooksPath={os.devnull}", "worktree", "add", "--quiet", "--detach", str(path), commit)
        try:
            yield path
        finally:
            run_git(repo, "worktree", "remove", "--force", str(path))


def _execute(command: list[str], cwd: Path, log: Path, timeout: int) -> int | None:
    env = {key: value for key, value in os.environ.items() if key not in TOKEN_ENV + UNSAFE_ENV}
    with log.open("wb") as output:
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            output.write(f"cannot start: {exc}\n".encode())
            return 127
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            with contextlib.suppress(OSError):
                if hasattr(os, "killpg"):
                    os.killpg(process.pid, signal.SIGKILL)  # Also stop servers that the check started.
                else:
                    process.kill()
            process.wait()


def require_checks(config: dict[str, Any]) -> str:
    names = [check["name"] for check in config["checks"] if check["kind"] != "setup"]
    if not names:
        raise FactoryError("checks: the config has no command that evaluates the work")
    return ", ".join(names)


def check_lease(config: dict[str, Any]) -> str:
    """A receipt starts a full lease and then runs each check one time. Its claim must not expire during the checks."""
    needed, lease = sum(map(time_limit, config["checks"])), config["leaseMinutes"] * 60
    if needed >= lease:
        raise FactoryError(f"the time limits of all checks are {needed} s in total, but a claim expires after "
                           f"{lease} s. Set leaseMinutes to {needed // 60 + 1} or more (maximum 1440), or decrease "
                           "timeoutSeconds")
    return f"{needed} s for all checks, {lease} s for a claim"


def _log_facts(path: Path) -> dict[str, Any]:
    """Read in parts, because a log can be larger than the memory."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for part in iter(lambda: source.read(1 << 20), b""):
            digest.update(part)
    return {"logSha256": digest.hexdigest(), "logBytes": path.stat().st_size}


def run_checks(repo: Path, commit: str, config: dict[str, Any], evidence: Path,
               now: Callable[[], datetime]) -> list[dict[str, Any]]:
    require_checks(config)
    # sim-lab was named game-lab. Configs and environments can still have the old names.
    lab = os.environ.get("SIM_FACTORY_SIM_LAB") or os.environ.get("SIM_FACTORY_GAME_LAB") or str(SIM_LAB)
    values = {"{python}": sys.executable, "{evidence}": str(evidence), "{sim_lab}": lab, "{game_lab}": lab}
    if any(name in part for name in ("{sim_lab}", "{game_lab}") for check in config["checks"]
           for part in check["command"]) and not Path(lab).is_file():
        raise FactoryError("sim-lab is not installed next to sim-factory. Install it or set SIM_FACTORY_SIM_LAB")
    evidence.mkdir(parents=True)
    results = []
    with checkout(repo, commit) as cwd:
        for check in config["checks"]:
            command = check["command"]
            for name, value in values.items():
                command = [part.replace(name, value) for part in command]
            log = evidence / f"{check['name']}.log"
            started, clock = format_time(now()), time.monotonic()
            code = _execute(command, cwd, log, time_limit(check))
            seconds = round(time.monotonic() - clock, 3)
            changed = (git(cwd, "status", "--porcelain", "--untracked-files=no") != ""
                       or git(cwd, "rev-parse", "HEAD") != commit)
            results.append({
                "name": check["name"], "kind": check["kind"], "command": check["command"], "exitCode": code,
                "changedFiles": changed, "startedAt": started, "seconds": seconds,
                **_log_facts(log),
            })
            if check["kind"] == "setup" and not check_passed(results[-1]):
                break
    return results


def check_passed(check: dict[str, Any]) -> bool:
    code = check.get("exitCode")
    return type(code) is int and code == 0 and check.get("changedFiles") is False


def check_problems(checks: Any, config: dict[str, Any]) -> list[dict[str, str]]:
    """Compare the results with the configured commands. Do not trust a summary field."""
    found = []
    results = {c["name"]: c for c in checks if isinstance(c, dict) and "name" in c}
    for expected in config["checks"]:
        actual = results.get(expected["name"])
        if not actual or any(actual.get(key) != expected[key] for key in ("kind", "command")):
            found.append(reason("check_missing", f"no result for the configured check {expected['name']}"))
        elif not check_passed(actual):
            code = "did not finish" if actual.get("exitCode") is None else f"had exit code {actual['exitCode']}"
            detail = "changed tracked files" if actual.get("changedFiles") else code
            found.append(reason("check_failed", f"{expected['name']} {detail}"))
    if not found and [c.get("name") for c in checks] != [c["name"] for c in config["checks"]]:
        found.append(reason("checks_differ", "the receipt has a different list of checks"))
    if not config["checks"]:
        found.append(reason("check_missing", "the config has no checks"))
    return found


def new_evidence_folder(repo: Path, number: int, commit: str) -> Path:
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return common / "sim-factory" / "evidence" / f"issue-{number}" / f"{commit[:12]}-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------------------
# Record and verify
# ---------------------------------------------------------------------------

def record(store: ClaimStore, read_queue: Callable[[], dict[str, Any]], config: dict[str, Any], number: int, *,
           owner: str, token: str, now: Callable[[], datetime], base: str | None = None, combine_with: Any = (),
           cost: dict[str, Any] | None = None, config_commit: str | None = None,
           apply: bool = True) -> dict[str, Any]:
    """Run the configured checks on the combined result and record what occurred.

    `combine_with` adds separate runs with other open branches. They give an early warning. They are not
    evidence for this work, because its pull request does not deliver the other branches.
    """
    # This call checks the claim and the scope. With `apply` it also starts a full period for the checks.
    held = claims.checkpoint(store, read_queue, config, number, owner=owner, token=token, now=now, apply=apply)
    head = held["head"]
    if not head:
        raise Refused("no_commit", "record a commit with checkpoint before the checks")
    ensure_commit(store, held["branch"], head)
    bases = resolve_bases(store, store.read(), config, base or config["base"])
    if config_commit and bases[-1]["commit"] != config_commit:
        raise Refused("base_moved", f"{config['base']} changed after the config was read. Run receipt again.")
    combined = combine(store.repo, head, bases)
    if not apply:
        return {"plan": {"commit": head, "bases": bases, "combinedTree": tree_of(store.repo, combined),
                         "checks": config["checks"], "combineWith": list(combine_with)}}
    evidence = new_evidence_folder(store.repo, number, head)
    started, clock = format_time(now()), time.monotonic()
    checks = run_checks(store.repo, combined, config, evidence, now)
    combinations = []
    for number_of_run, branch in enumerate(combine_with, 1):
        other = base_tip(store, branch)
        try:
            both = combine(store.repo, combined, [other])
            results = run_checks(store.repo, both, config, evidence / f"with-{number_of_run}", now)
            found = check_problems(results, config)
        except Refused as exc:
            found = [reason(exc.code, str(exc))]
        combinations.append({"with": other, "passed": not found, "problems": found})
    receipt = {
        "schema": 1, "issue": number, "issueRevision": held["revision"], "worker": owner, "token": token,
        "commit": head, "bases": bases, "combinedTree": tree_of(store.repo, combined), "checks": checks,
        "combinations": combinations,
        "outsidePaths": outside_paths(store.repo, bases[0]["commit"], head, held["paths"]),
        "startedAt": started, "finishedAt": format_time(now()),
        "seconds": round(time.monotonic() - clock, 3), "cost": cost,
        "passed": not check_problems(checks, config),
    }

    def decide(ledger: Ledger, data: dict[str, Any]) -> Change:
        snapshot = read_queue()  # This can be slow, so check the time after it.
        current = claims.authorize(data, number, owner, token, now())
        claims.check_scope(snapshot, config, current)
        if current["head"] != head:
            raise Refused("wrong_commit", "the work commit changed during the checks. Run them again.")
        text = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
        return Change(receipt, f"Receipt #{number} for {head[:12]}", files={receipt_path(number, head): text},
                      still_valid=claims.lease_check(current, now))

    return {"receipt": store.update(decide), "evidence": str(evidence)}


def _check_format(receipt: dict[str, Any]) -> None:
    valid = (receipt["schema"] == 1 and isinstance(receipt["combinedTree"], str)
             and isinstance(receipt["checks"], list) and bool(receipt["bases"])
             and all(isinstance(b["ref"], str) and isinstance(b["commit"], str) for b in receipt["bases"])
             and all(isinstance(c["passed"], bool) and isinstance(c["with"]["ref"], str)
                     for c in receipt["combinations"]))
    if not valid:
        raise ValueError("unknown format")


def problems(store: ClaimStore, receipt: dict[str, Any] | None, held: dict[str, Any],
             config: dict[str, Any]) -> list[dict[str, str]]:
    """Check a receipt against the current claim, the config and the branches on the server."""
    if receipt is None:
        return [reason("receipt_missing", f"no receipt for commit {(held['head'] or 'none')[:12]}")]
    try:
        _check_format(receipt)
        found = []
        for field, expected, code in (("issueRevision", held["revision"], "receipt_revision"),
                                      ("commit", held["head"], "receipt_commit"),
                                      ("token", held["token"], "receipt_token")):
            if receipt[field] != expected:
                found.append(reason(code, f"the receipt has {field} {str(receipt[field])[:12]}, "
                                    f"but {str(expected)[:12]} is current"))
        moved = [b["ref"] for b in receipt["bases"]
                 if remote_tip(store.repo, store.remote, heads(b["ref"])) != b["commit"]]
        if moved:
            found.append(reason("base_moved", f"{', '.join(moved)} changed after the checks; "
                                "claim the work again and run receipt"))
        found += check_problems(receipt["checks"], config)
        if receipt["commit"] == held["head"] and not moved:
            ensure_commit(store, held["branch"], held["head"])
            ensure_commit(store, receipt["bases"][0]["ref"], receipt["bases"][0]["commit"])
            outside = outside_paths(store.repo, receipt["bases"][0]["commit"], held["head"], held["paths"])
            if outside:
                found.append(reason("outside_paths", f"files outside the declared paths: {', '.join(outside[:10])}"))
        return found
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return [reason("receipt_invalid", f"the receipt is not valid: {exc!r}")]


def record_review(store: ClaimStore, number: int, *, commit: str, reviewer: str, verdict: str, report: str,
                  now: Callable[[], datetime], apply: bool = True) -> dict[str, Any]:
    """Record the verdict of a reviewer that did not work on this issue."""
    if not reviewer.strip() or not report.strip() or len(report) > MAX_REPORT:
        raise FactoryError(f"Give a reviewer name and a report of 1 to {MAX_REPORT} characters")

    def decide(ledger: Ledger, data: dict[str, Any]) -> Change:
        held = data["claims"].get(str(number))
        if not held or held["state"] == "released":
            raise Refused("claim_missing", f"#{number} has no work to review")
        if held["head"] != commit:
            raise Refused("wrong_commit", f"the current work commit is {held['head']}")
        if reviewer.strip().casefold() in {name.casefold() for name in held["workers"]}:
            raise Refused("not_independent", f"{reviewer} worked on #{number}")
        path = review_path(number, commit)
        saved = store.read_file(ledger, path) or {"schema": 1, "reviews": []}
        entry = {"reviewer": reviewer.strip(), "verdict": verdict, "commit": commit,
                 "issueRevision": held["revision"], "report": report, "at": format_time(now())}
        saved["reviews"].append(entry)
        return Change(entry, f"Review #{number} by {reviewer.strip()}: {verdict}",
                      files={path: json.dumps(saved, indent=2, sort_keys=True) + "\n"})

    return claims.run_change(store, decide, apply)


def review_problems(store: ClaimStore, ledger: Ledger, held: dict[str, Any]) -> list[dict[str, str]]:
    saved = store.read_file(ledger, review_path(held["issue"], held["head"])) if held["head"] else None
    workers = {name.casefold() for name in held["workers"]}
    newest = {}
    for entry in (saved or {"reviews": []})["reviews"]:
        name = entry["reviewer"].casefold()
        if name not in workers and entry["issueRevision"] == held["revision"] and entry["commit"] == held["head"]:
            newest[name] = entry
    against = [e["reviewer"] for e in newest.values() if e["verdict"] != "approve"]
    if against:
        return [reason("changes_requested", f"{', '.join(against)} requested changes")]
    if not newest:
        return [reason("review_missing", "no independent reviewer approved this commit")]
    return []
