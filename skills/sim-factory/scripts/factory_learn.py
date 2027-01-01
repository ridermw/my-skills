"""Find repeated failures in the local history and the shared record, and propose a few improvements."""

from __future__ import annotations

import contextlib
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any, NamedTuple

from factory_claims import LEDGER_FILE, ClaimStore
from factory_git import git
from factory_queue import format_time, index_issues, is_finished, is_local, parse_time

IDEAS_FILE = "improve/ideas.json"
MIN_CASES = 2
MAX_COMMITS = 500
LONG_WAIT_HOURS = 24


class Pattern(NamedTuple):
    weight: int
    title: str
    hypothesis: str
    measure: str
    safety: bool = False


CATALOG = {
    "branch_moved": Pattern(
        9, "A push did not use the tool",
        "If the instructions show checkpoint before any other Git command, direct pushes stop",
        "branch_moved refusals in the next 10 claims", True),
    "unrecorded_commit": Pattern(
        9, "A pull request had a commit that no claim recorded",
        "If the work branch rejects direct pushes, this blocker stops",
        "unrecorded_commit blockers in the next 10 reviews", True),
    "rerun_failed": Pattern(
        9, "A second run contradicted a receipt",
        "If the check uses fixed inputs, two runs agree",
        "rerun_failed blockers in the next 10 reviews", True),
    "receipt_tree": Pattern(
        9, "A receipt was for a different combined result",
        "If only the tool writes receipts, this blocker stops",
        "receipt_tree blockers in the next 10 reviews", True),
    "check_failed": Pattern(
        5, "The combined result failed its checks",
        "If workers run the same commands before checkpoint, fewer receipts fail",
        "failed receipts for each 10 receipts"),
    "changes_requested": Pattern(
        5, "A reviewer requested changes",
        "If the issue states the acceptance test, fewer reviews request changes",
        "requests for changes for each 10 reviews"),
    "returned_work": Pattern(
        4, "Work went back to a worker after its release for review",
        "If review runs before release, less work returns",
        "returned issues for each 10 releases"),
    "base_moved": Pattern(
        4, "A receipt became stale because the base moved",
        "If a person merges one ready pull request at a time, in order, fewer receipts become stale",
        "base_moved blockers for each 10 reviews"),
    "outside_paths": Pattern(
        3, "Work changed files outside its claim",
        "If the worker sees the changed files at each checkpoint, fewer reviews find them",
        "outside_paths blockers for each 10 reviews"),
    "stale_owner": Pattern(
        3, "A claim expired before the work was complete",
        "If the lease is longer than the usual time between checkpoints, fewer claims expire",
        "expired claims for each 10 claims"),
    "long_wait": Pattern(
        3, f"Work waited more than {LONG_WAIT_HOURS} hours after its release for review",
        "If ready work is reported one time each day, the wait becomes shorter",
        "median hours from release to the next action"),
    "path_conflict": Pattern(
        2, "Issues that are ready declare the same paths",
        "If issues declare smaller paths, fewer claims are refused",
        "path_conflict refusals for each 10 claims"),
    "revision_changed": Pattern(
        2, "An issue changed during the work",
        "If authors complete the scope before approval, fewer claims stop",
        "revision_changed refusals for each 10 claims"),
    "claimed": Pattern(
        1, "Workers tried to take an issue that had an owner",
        "If workers run select immediately before claim, fewer claims are refused",
        "claimed refusals for each 10 claims"),
}
ALIASES = {"claim_expired": "stale_owner", "conflict": "check_failed"}


def local_folder(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "sim-factory"


def log_event(repo: Path, event: dict[str, Any]) -> None:
    """Add one line to the local history. A failure here must not stop the command."""
    with contextlib.suppress(OSError):
        folder = local_folder(repo)
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "history.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps(event) + "\n")


def read_history(repo: Path) -> list[dict[str, Any]]:
    path, events = local_folder(repo) / "history.jsonl", []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):  # A stopped process can leave half a line.
                event = json.loads(line)
                if (isinstance(event, dict) and type(event.get("issue")) is int
                        and isinstance(event.get("codes"), list) and all(isinstance(c, str) for c in event["codes"])):
                    events.append(event)
    return events


def _case(code: str, issue: int, subject: str, at: str, source: str) -> dict[str, Any]:
    return {"code": ALIASES.get(code, code), "issue": issue, "subject": subject, "at": at, "source": source}


def local_cases(repo: Path) -> list[dict[str, Any]]:
    # A worker can ask again many times. The same refusal for one issue is therefore one case.
    return [_case(code, event["issue"], "", str(event.get("at", "")), f"local {event.get('command')}")
            for event in read_history(repo) for code in event["codes"]]


def _batch(repo: Path, names: list[str]) -> list[Any]:
    """Read many JSON files from Git in one process. The tool writes ASCII, so bytes and characters agree."""
    if not names:
        return []
    text, found, position = git(repo, "cat-file", "--batch", data="\n".join(names) + "\n") + "\n", [], 0
    for _ in names:
        end = text.index("\n", position)
        size = int(text[position:end].split()[-1])
        found.append(json.loads(text[end + 1:end + 1 + size]))
        position = end + size + 2
    return found


def _is_long(start: str, end: datetime) -> bool:
    return (end - parse_time(start)).total_seconds() > LONG_WAIT_HOURS * 3600


def _waiting(episodes: dict[Any, dict[str, Any]], claims: dict[str, Any], snapshot: dict[str, Any],
             now: datetime) -> list[dict[str, Any]]:
    """Find submitted work that waited too long, whether it merged later or still waits."""
    by_number, cases = index_issues(snapshot)[0], []
    for (issue, token), old in episodes.items():
        item, current = by_number.get(issue), claims[str(issue)]
        merged = [p["mergedAt"] for p in (item or {"pullRequests": []})["pullRequests"]
                  if is_local(p) and p.get("head") == old["branch"] and p.get("mergedAt")]
        waits = (item and current["token"] == token and current["state"] == "in_review"
                 and not is_finished(current, item))
        if (merged or waits) and _is_long(old["releasedAt"], parse_time(merged[0]) if merged else now):
            cases.append(_case("long_wait", issue, token, old["releasedAt"], "claim record"))
    return cases


def shared_cases(store: ClaimStore, now: datetime, snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Compare each saved state of the claim ref with the state before it. Then read receipts and reviews."""
    ledger, cases = store.read(), []
    if ledger.oid is None:
        return cases
    commits = git(store.repo, "rev-list", f"--max-count={MAX_COMMITS}", ledger.oid).split()[::-1]
    before: dict[str, Any] = {}
    episodes: dict[Any, dict[str, Any]] = {}
    for state in _batch(store.repo, [f"{commit}:{LEDGER_FILE}" for commit in commits]):
        for key, new in state["claims"].items():
            if new["state"] == "in_review":
                episodes[new["issue"], new["token"]] = new
            old = before.get(key)
            if not old or old["token"] == new["token"] or old["state"] == "released":
                continue
            facts = (new["issue"], old["token"], new["claimedAt"], "claim record")
            if old["state"] == "active":
                cases.append(_case("stale_owner", *facts))
                continue
            cases.append(_case("returned_work", *facts))
            episodes.pop((old["issue"], old["token"]), None)
            if _is_long(old["releasedAt"], parse_time(new["claimedAt"])):
                cases.append(_case("long_wait", *facts))
        before = state["claims"]
    if snapshot:
        cases += _waiting(episodes, ledger.data["claims"], snapshot, now)
    files = [name for name in git(store.repo, "ls-tree", "-r", "--name-only", ledger.oid).splitlines()
             if re.match(r"(receipts|reviews)/", name)]
    for name, value in zip(files, _batch(store.repo, [f"{ledger.oid}:{name}" for name in files])):
        commit = Path(name).stem
        if name.startswith("receipts/"):
            if not value["passed"] or any(not run["passed"] for run in value.get("combinations", [])):
                cases.append(_case("check_failed", value["issue"], commit, value["finishedAt"], "receipt"))
            continue
        issue = int(name.split("/")[1].partition("-")[2])
        cases += [_case("changes_requested", issue, commit, entry["at"], "recorded review")
                  for entry in value["reviews"] if entry["verdict"] != "approve"]
    return cases


def group(cases: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Count separate cases. If both sources name the same issue, the shared record counts."""
    shared = {(case["code"], case["issue"]) for case in cases if case["subject"]}
    found: dict[str, dict[Any, dict[str, Any]]] = {}
    for case in cases:
        if case["code"] in CATALOG and (case["subject"] or (case["code"], case["issue"]) not in shared):
            found.setdefault(case["code"], {}).setdefault((case["issue"], case["subject"]), case)
    return {code: list(items.values()) for code, items in found.items()}


def _all(store: ClaimStore, now: datetime, snapshot: dict[str, Any] | None = None) -> dict[str, list[dict[str, Any]]]:
    return group(local_cases(store.repo) + shared_cases(store, now, snapshot))


def _keys(cases: list[dict[str, Any]]) -> list[list[Any]]:
    return sorted([case["issue"], case["subject"]] for case in cases)


def case_keys(store: ClaimStore, code: str, now: datetime,
              snapshot: dict[str, Any] | None = None) -> list[list[Any]]:
    """Identify the cases that exist now, so that a later check can count only new ones."""
    return _keys(_all(store, now, snapshot).get(code, []))


def count_new(current: list[Any], old: list[Any]) -> int:
    """Count cases that are not in the old list. A case without a subject matches each case of its issue."""
    exact, issues = {tuple(key) for key in old}, {key[0] for key in old}
    general = {key[0] for key in old if not key[1]}
    return sum(tuple(key) not in exact and key[0] not in general and not (not key[1] and key[0] in issues)
               for key in current)


def propose(store: ClaimStore, now: datetime, limit: int = 3, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a few ranked proposals. A safety fault needs one case. All others need two."""
    ideas = (store.read_file(store.read(), IDEAS_FILE) or {"ideas": []})["ideas"]
    proposals, rejected = [], []
    for code, cases in _all(store, now, snapshot).items():
        pattern = CATALOG[code]
        if len(cases) < (1 if pattern.safety else MIN_CASES):
            continue
        old = [idea for idea in ideas if idea["idea"] == code]
        if old and count_new(_keys(cases), [key for idea in old for key in idea["cases"]]) < MIN_CASES:
            rejected.append({"id": code, "reason": old[-1]["reason"], "hypothesis": old[-1]["hypothesis"]})
            continue
        proposals.append({
            "id": code, "title": pattern.title, "safety": pattern.safety, "cases": len(cases),
            "score": pattern.weight * len(cases), "hypothesis": pattern.hypothesis, "measure": pattern.measure,
            "evidence": [{key: case[key] for key in ("issue", "at", "source")} for case in cases[:5]],
            "rejectedBefore": [idea["hypothesis"] for idea in old],
        })
    proposals.sort(key=lambda p: (not p["safety"], -p["score"], p["id"]))
    return {"at": format_time(now), "proposals": proposals[:limit], "notShown": max(0, len(proposals) - limit),
            "rejected": rejected,
            "next": "Write one proposal as an issue. A person must approve it before work starts."}
