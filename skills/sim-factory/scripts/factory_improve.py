"""Test one change to the tool against the fixed benchmark, within limits that the loop cannot change."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from typing import Any, Callable

import factory_benchmark as benchmark
import factory_claims as claims
import factory_learn as learn
import factory_receipt as receipts
from factory_claims import Change, ClaimStore, Ledger, Refused
from factory_git import git_exact
from factory_queue import FactoryError, format_time, parse_time

TOOL = "skills/sim-factory"
MAX_ROUNDS = 3
PLATEAU = 2
MAX_MINUTES = 60


def is_limit(path: str, tool: str = TOOL) -> bool:
    """Tell if a file can change the approval rules, scoring, permissions or the no-merge rule.

    Python can load a file from many places, and a new file can replace a standard module. Therefore each file is
    a limit, except documents, the examples and files of other skills.
    """
    name, root = path.casefold(), tool.casefold()
    if name.startswith((".github/", ".sim-factory/", "tests/")):
        return True
    if name.startswith(root + "/"):
        local = name[len(root) + 1:]
        return not (local.startswith("examples/") or (local.endswith(".md") and local != "improving.md"))
    parent = root.rpartition("/")[0] + "/"
    other_skill = name.startswith(parent) and "/" in name[len(parent):]
    return not (other_skill or name.endswith(".md"))


def _links(repo: Path, commit: str) -> set[str]:
    """List symbolic links and submodules. Their names do not show what they contain."""
    entries = git_exact(repo, "ls-tree", "-r", "-z", commit).split("\0")
    return {entry.partition("\t")[2] for entry in entries if entry.startswith(("120000 ", "160000 "))}


def protected_changes(repo: Path, base: str, combined: str, approved: list[str], tool: str = TOOL) -> list[str]:
    """List limits that changed without the exact file name in the approved issue. A directory is not enough."""
    links = _links(repo, base) | _links(repo, combined)
    return [path for path in receipts.changed_files(repo, base, combined)
            if (path in links or is_limit(path, tool)) and path not in approved]


def decide(rounds: list[dict[str, Any]]) -> str:
    if rounds and rounds[-1]["verdict"] == "needs_person":
        return "stop_needs_person"
    if len(rounds) >= MAX_ROUNDS:
        return "stop_max_rounds"
    if len(rounds) >= PLATEAU and all(r["verdict"] != "improved" for r in rounds[-PLATEAU:]):
        return "stop_plateau"
    return "continue"


def _text(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def read_ideas(store: ClaimStore, ledger: Ledger) -> list[dict[str, Any]]:
    return (store.read_file(ledger, learn.IDEAS_FILE) or {"ideas": []})["ideas"]


def is_rejected(ideas: list[dict[str, Any]], idea: str, hypothesis: str, cases: list[Any]) -> bool:
    """A rejected hypothesis stays rejected until there is enough new evidence."""
    return any(old["idea"] == idea and _words(old["hypothesis"]) == _words(hypothesis)
               and learn.count_new(cases, old["cases"]) < learn.MIN_CASES for old in ideas)


def reject_idea(store: ClaimStore, idea: str, *, hypothesis: str, reason: str, now: Callable[[], datetime],
                snapshot: dict[str, Any] | None = None, apply: bool = True) -> dict[str, Any]:
    """Keep a rejected idea, its reason and the evidence that existed at that time."""
    if not reason.strip() or not hypothesis.strip():
        raise FactoryError("Give the hypothesis and the reason")
    entry = {"idea": idea, "hypothesis": hypothesis, "reason": reason, "at": format_time(now()),
             "cases": learn.case_keys(store, idea, now(), snapshot)}

    def change(ledger: Ledger, data: dict[str, Any]) -> Change:
        ideas = [*read_ideas(store, ledger), entry]
        return Change(entry, "Reject an improvement idea",
                      files={learn.IDEAS_FILE: _text({"schema": 1, "ideas": ideas})})

    return claims.run_change(store, change, apply)


def _benchmark(base: Path, candidate: Path, target: str, seed: int) -> dict[str, Any]:
    """Use the benchmark and the scoring of the base version, never those of the candidate."""
    if not (base / "benchmark" / "scenarios.json").is_file():
        raise FactoryError("The base version has no benchmark, so the change cannot be measured")
    try:
        result = benchmark.supervise(
            [sys.executable, "-B", str(base / "scripts" / "sim_factory.py"), "benchmark",
             "--baseline-dir", str(base / "scripts"), "--tool-dir", str(candidate / "scripts"),
             "--target", target, "--seed", str(seed)],
            timeout=MAX_MINUTES * 30)
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise FactoryError("The benchmark did not finish in time") from exc
    except ValueError as exc:
        raise FactoryError(f"The benchmark failed: {result.stderr.strip()[-500:]}") from exc


def run_round(store: ClaimStore, read_queue: Callable[[], dict[str, Any]], config: dict[str, Any], number: int, *,
              owner: str, token: str, idea: str, hypothesis: str, target: str, now: Callable[[], datetime],
              tool: str = TOOL, config_commit: str | None = None, apply: bool = True) -> dict[str, Any]:
    """Measure the recorded work after a merge with the current base.

    The round limit belongs to one approved issue revision. A round is recorded before the measurement,
    so parallel, failed and stopped runs also use a round.
    """
    held = claims.checkpoint(store, read_queue, config, number, owner=owner, token=token, now=now, apply=apply)
    if not held["head"]:
        raise Refused("no_commit", "record a commit with checkpoint before the benchmark")
    path, cases = f"improve/issue-{number}.json", learn.case_keys(store, idea, now(), read_queue())

    def earlier(ledger: Ledger) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        every = (store.read_file(ledger, path) or {"rounds": []})["rounds"]
        return every, [r for r in every if r["issueRevision"] == held["revision"]]

    def check_limits(ledger: Ledger) -> list[dict[str, Any]]:
        every, rounds = earlier(ledger)
        if rounds and rounds[-1]["verdict"] == "started" and \
                now() < parse_time(rounds[-1]["at"]) + timedelta(minutes=MAX_MINUTES):
            raise Refused("round_active", "another round for this issue is active. Wait for its result.")
        if decide(rounds) != "continue":
            raise Refused(decide(rounds), f"{len(rounds)} rounds are complete for this approval. "
                          "Stop, and report the results to a person.")
        if is_rejected(read_ideas(store, ledger), idea, hypothesis, cases):
            raise Refused("idea_rejected", "this hypothesis was rejected before, and there is not enough new evidence")
        return every

    check_limits(store.read())
    receipts.ensure_commit(store, held["branch"], held["head"])
    tip = receipts.base_tip(store, config["base"])
    base = tip["commit"]
    if config_commit and base != config_commit:
        raise Refused("base_moved", f"{config['base']} changed after the config was read. Run improve again.")

    def combine() -> tuple[str, list[str]]:
        combined = receipts.combine(store.repo, held["head"], [tip])
        return combined, protected_changes(store.repo, base, combined, held["paths"], tool)

    if not apply:
        return {"plan": {"base": base, "commit": held["head"], "target": target, "protected": combine()[1]}}
    entry = {"id": secrets.token_hex(6), "idea": idea, "hypothesis": hypothesis, "target": target,
             "issueRevision": held["revision"], "base": base, "commit": held["head"],
             "seed": secrets.randbelow(2 ** 31), "at": format_time(now()), "protected": [],
             "verdict": "started", "reason": "the measurement did not finish"}

    def reserve(ledger: Ledger, data: dict[str, Any]) -> Change:
        current = claims.authorize(data, number, owner, token, now())
        rounds = [*check_limits(ledger), entry]
        return Change(entry, f"Start improvement round #{number}", files={path: _text({"schema": 1, "rounds": rounds})},
                      still_valid=claims.lease_check(current, now))

    def finish(outcome: dict[str, Any]) -> dict[str, Any]:
        def change(ledger: Ledger, data: dict[str, Any]) -> Change:
            snapshot = read_queue()  # This can be slow, so check the time after it.
            current = claims.authorize(data, number, owner, token, now())
            claims.check_scope(snapshot, config, current)
            result = {**entry, "verdict": outcome["verdict"], "reason": outcome["reason"],
                      "protected": outcome.get("protected", [])}
            if current["head"] != entry["commit"] or receipts.base_tip(store, config["base"])["commit"] != base:
                result.update(verdict="failed", reason="the work or the base changed during the measurement")
            every = [result if r.get("id") == entry["id"] else r for r in earlier(ledger)[0]]
            files = {path: _text({"schema": 1, "rounds": every})}
            if result["verdict"] in ("worse", "no_gain"):
                old = {"idea": idea, "hypothesis": hypothesis, "reason": result["reason"], "at": result["at"],
                       "cases": cases}
                files[learn.IDEAS_FILE] = _text({"schema": 1, "ideas": [*read_ideas(store, ledger), old]})
            rounds = [r for r in every if r["issueRevision"] == held["revision"]]
            return Change({"round": result, "decision": decide(rounds), "benchmark": outcome},
                          f"Improvement round #{number}: {result['verdict']}", files=files,
                          still_valid=claims.lease_check(current, now))
        return store.update(change)

    store.update(reserve)
    try:
        combined, protected = combine()
        if protected:
            return finish({"verdict": "needs_person", "protected": protected,
                           "reason": "the approved issue does not name these files: " + ", ".join(protected)})
        with receipts.checkout(store.repo, base) as old, receipts.checkout(store.repo, combined) as new:
            outcome = _benchmark(old / tool, new / tool, target, entry["seed"])
    except FactoryError as exc:
        with contextlib.suppress(FactoryError):
            finish({"verdict": "failed", "reason": str(exc)})
        raise
    return finish(outcome)
