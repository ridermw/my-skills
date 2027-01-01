"""Exclusive claims (SF-02), stored in one Git ref on the game repository.

Each change is a commit whose parent is the state that the worker read. A push with
--force-with-lease sends that old commit ID, and the server compares it while it holds the ref
lock. Two workers can therefore never replace the same state. A work branch moves in the same
--atomic push as the claim record, so a worker that lost its claim cannot move the branch.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import random
import secrets
import tempfile
import time
from typing import Any, Callable, NamedTuple

import factory_queue as queue
from factory_git import commit_id, fetch_ref, git, has_commit, is_ancestor, remote_tip, run_git
from factory_queue import FactoryError, format_time, parse_time

LEDGER_FILE = "ledger.json"
MAX_ATTEMPTS = 40
MAX_UNCHANGED = 5
IDENTITY = {
    "GIT_AUTHOR_NAME": "sim-factory", "GIT_AUTHOR_EMAIL": "sim-factory@localhost.invalid",
    "GIT_COMMITTER_NAME": "sim-factory", "GIT_COMMITTER_EMAIL": "sim-factory@localhost.invalid",
}


class Refused(FactoryError):
    """A correct refusal, such as a lost race. It is not a failure of the tool."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Ledger(NamedTuple):
    oid: str | None
    data: dict[str, Any]


class Change(NamedTuple):
    result: Any
    message: str
    files: dict[str, str] = {}
    branch: tuple[str, str | None, str] | None = None  # full ref, expected commit, new commit
    still_valid: Callable[[], None] | None = None  # raises Refused if the lease ended; runs just before the push


CLAIM_STATES = ("active", "in_review", "released")


def _check_claim(key: str, claim: dict[str, Any]) -> None:
    """Refuse an incomplete claim, because each command uses these fields."""
    texts = ("owner", "token", "revision", "branch")
    lists = ("paths", "workers", "accounts")
    valid = (claim["issue"] == int(key) and claim["state"] in CLAIM_STATES
             and all(isinstance(claim[name], str) for name in texts)
             and all(isinstance(claim[name], list) and all(isinstance(v, str) for v in claim[name]) for name in lists)
             and isinstance(claim["head"], (str, type(None)))
             and all(isinstance(claim[name], (dict, type(None))) for name in ("checkpoint", "previous")))
    if not valid:
        raise ValueError("a field has an incorrect value")
    parse_time(claim["expiresAt"])


class ClaimStore:
    def __init__(self, repo: Path, remote: str, ref: str, before_create: Callable[[], None] | None = None):
        self.repo, self.remote, self.ref, self.before_create = Path(repo), remote, ref, before_create

    def read(self) -> Ledger:
        if remote_tip(self.repo, self.remote, self.ref) is None:
            return Ledger(None, {"schema": 1, "nextToken": 1, "claims": {}})
        oid = fetch_ref(self.repo, self.remote, self.ref)
        try:
            data = json.loads(git(self.repo, "show", f"{oid}:{LEDGER_FILE}"))
            valid, held = data["schema"] == 1 and type(data["nextToken"]) is int, list(data["claims"].items())
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise FactoryError(f"The claim record at {self.ref} is damaged: {exc}") from exc
        if not valid:
            raise FactoryError(f"The claim record at {self.ref} has an unknown format")
        for key, claim in held:
            try:
                _check_claim(key, claim)
            except (FactoryError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise FactoryError(f"The claim of #{key} at {self.ref} is damaged: {exc}") from exc
        return Ledger(oid, data)

    def read_file(self, ledger: Ledger, path: str) -> Any:
        if ledger.oid is None or not git(self.repo, "ls-tree", ledger.oid, "--", path):
            return None
        try:
            return json.loads(git(self.repo, "show", f"{ledger.oid}:{path}"))
        except ValueError as exc:
            raise FactoryError(f"{path} in {self.ref} is damaged: {exc}") from exc

    def push(self, old: str | None, new: str, branch: tuple[str, str | None, str] | None) -> tuple[bool, str]:
        args = ["push", "--porcelain", "--atomic", "--no-follow-tags", "--recurse-submodules=no",
                f"--force-with-lease={self.ref}:{old or ''}"]
        refspecs = [f"{new}:{self.ref}"]
        if branch:
            args.append(f"--force-with-lease={branch[0]}:{branch[1] or ''}")
            refspecs.append(f"{branch[2]}:{branch[0]}")
        result = run_git(self.repo, *args, self.remote, *refspecs)
        return result.returncode == 0, (result.stderr + result.stdout).strip()

    def _commit(self, ledger: Ledger, data: dict[str, Any], change: Change) -> str:
        files = {LEDGER_FILE: json.dumps(data, indent=2, sort_keys=True) + "\n", **change.files}
        with tempfile.TemporaryDirectory(prefix="sim-factory-index-") as folder:
            env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            if ledger.oid:
                git(self.repo, "read-tree", ledger.oid, env=env)
            for path, text in files.items():
                blob = git(self.repo, "hash-object", "-w", "--stdin", data=text)
                git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
            tree = git(self.repo, "write-tree", env=env)
        parent = ["-p", ledger.oid] if ledger.oid else []
        return git(self.repo, "commit-tree", tree, *parent, "-m", change.message, env=IDENTITY)

    def update(self, decide: Callable[[Ledger, dict[str, Any]], Change]) -> Any:
        """Apply `decide` to the newest state. Run it again after each lost race."""
        unchanged, exists = 0, False
        for attempt in range(MAX_ATTEMPTS):
            ledger = self.read()
            if exists and ledger.oid is None:
                raise FactoryError(f"{self.ref} was deleted during this command. Restore the ref on the server, "
                                   "because a new record would forget all claims.")
            exists = ledger.oid is not None
            data = copy.deepcopy(ledger.data)
            change = decide(ledger, data)
            new = self._commit(ledger, data, change)
            if not exists and self.before_create:
                self.before_create()
            if change.still_valid:
                change.still_valid()
            pushed, detail = self.push(ledger.oid, new, change.branch)
            if pushed:
                return change.result
            tip = remote_tip(self.repo, self.remote, self.ref)
            if tip and tip != ledger.oid and is_ancestor(
                    self.repo, new, fetch_ref(self.repo, self.remote, self.ref)):
                return change.result  # The server applied the push, but the response was lost.
            if tip != ledger.oid:
                unchanged = 0
            else:
                branch = change.branch
                if branch and remote_tip(self.repo, self.remote, branch[0]) != branch[1]:
                    raise Refused("branch_moved", f"{branch[0]} has a commit that no claim recorded. "
                                  "Another process pushed to it directly. Inspect it before more work.")
                unchanged += 1
                if unchanged == MAX_UNCHANGED:
                    raise FactoryError(f"The server rejected the push: {detail[-800:]}")
            time.sleep(random.uniform(0, min(1.0, 0.05 * (attempt + 1))))
        raise FactoryError(f"No update after {MAX_ATTEMPTS} attempts because other workers are busy. Try again.")


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def find_issue(snapshot: dict[str, Any], number: int) -> dict[str, Any]:
    by_number, conflicts = queue.index_issues(snapshot)
    if number not in by_number:
        raise Refused("issue_unknown", f"#{number} is not in the queue")
    if number in conflicts:
        raise Refused("snapshot_conflict", f"the snapshot has two versions of #{number}")
    return by_number[number]


def lease_check(held: dict[str, Any], now: Callable[[], datetime]) -> Callable[[], None]:
    """Make the last check before a push. Keep the current expiry, because a checkpoint changes it in the record."""
    expires, token = held["expiresAt"], held["token"]

    def check() -> None:
        if now() >= parse_time(expires):
            raise Refused("claim_expired", f"the claim expired at {expires}. Use --take-over {token}.")
    return check


def authorize(data: dict[str, Any], number: int, owner: str, token: str, now: datetime) -> dict[str, Any]:
    """Return the claim only if this worker holds it now."""
    held = data["claims"].get(str(number))
    if not held or held["token"] != token or held["owner"] != owner or held["state"] != "active":
        raise Refused("claim_lost", f"{owner} does not hold #{number} with token {token}. Stop work on it.")
    lease_check(held, lambda: now)()
    return held


def check_scope(snapshot: dict[str, Any], config: dict[str, Any], held: dict[str, Any]) -> dict[str, Any]:
    """Check that the claimed revision is still the approved revision."""
    item = find_issue(snapshot, held["issue"])
    if snapshot.get("complete") is not True:
        raise Refused("snapshot_incomplete", "the queue was not read completely, so the scope is not certain")
    if item["state"] == "OPEN" and queue.is_finished(held, item):
        raise Refused("already_merged", f"branch {held['branch']} is merged. Stop work on it.")
    if queue.revision(item) != held["revision"]:
        raise Refused("revision_changed", "the issue changed after this claim. Release the claim, "
                      "then approve the new scope.")
    problems = queue.approval_problems(item, config)
    if problems:
        raise Refused(problems[0]["code"], problems[0]["message"])
    return item


def _lease_end(config: dict[str, Any], now: datetime) -> str:
    return format_time(now + timedelta(minutes=config["leaseMinutes"]))


def run_change(store: ClaimStore, decide: Callable[[Ledger, dict[str, Any]], Change], apply: bool) -> Any:
    if apply:
        return store.update(decide)
    ledger = store.read()
    return decide(ledger, copy.deepcopy(ledger.data)).result


def claim(store: ClaimStore, read_queue: Callable[[], dict[str, Any]], config: dict[str, Any], number: int, *,
          revision: str, owner: str, now: Callable[[], datetime], capabilities: Any = (),
          take_over: str | None = None, apply: bool = True) -> dict[str, Any]:
    if not owner or len(owner) > 100 or not owner.isprintable() or owner != owner.strip():
        raise FactoryError("owner: use a short printable name that is unique for each worker")

    def decide(ledger: Ledger, data: dict[str, Any]) -> Change:
        snapshot, time_now = read_queue(), now()
        item, by_number = find_issue(snapshot, number), queue.index_issues(snapshot)[0]
        current = queue.revision(item)
        if current != revision:
            raise Refused("revision_changed", f"#{number} is now at revision {current}. Run select again.")
        claims = data["claims"]
        old = claims.get(str(number))
        if take_over:
            if not old or old["token"] != take_over or old["state"] == "released":
                raise Refused("claim_lost", f"token {take_over} is not the current claim of #{number}")
            if queue.is_finished(old, item):
                raise Refused("already_merged", f"the work of #{number} is merged. Claim it without --take-over.")
            # One clock can be slow and the other fast, so the difference can be two times the limit.
            margin = timedelta(seconds=2 * config["clockSkewSeconds"])
            if old["state"] == "active" and time_now < parse_time(old["expiresAt"]) + margin:
                raise Refused("claimed", f"{old['owner']} can hold #{number} until {old['expiresAt']} plus "
                              f"{margin.total_seconds():.0f} seconds")
            claims = {key: value for key, value in claims.items() if key != str(number)}
            # The label and the pull request can belong to the work that this claim continues.
            item = {**item, "labels": [n for n in item["labels"] if n != config["labels"]["inProgress"]],
                    "pullRequests": [p for p in item["pullRequests"]
                                     if p.get("head") != old["branch"] or not queue.is_local(p)]}
        problems = queue.stops(snapshot, config) + queue.issue_problems(
            item, by_number, config, claims, capabilities, time_now)
        if problems:
            held = next((p for p in problems if p["code"] in ("claimed", "stale_owner", "in_review")), None)
            first = held or problems[0]
            raise Refused(first["code"], first["message"])
        for key, other in data["claims"].items():
            live = int(key) != number and other["state"] != "released"
            if live and queue.is_finished(other, by_number.get(int(key))):
                # Its paths are free now. End its token too, in case someone opens that issue again.
                other.update(state="released", releasedAt=format_time(time_now))
        serial = data["nextToken"]
        same_scope = bool(take_over) and old["revision"] == current
        record = {
            "issue": number, "revision": current, "owner": owner, "state": "active",
            "token": f"{serial}-{secrets.token_hex(6)}", "paths": queue.declaration(item)["paths"],
            "branch": old["branch"] if take_over else f"{config['branchPrefix']}issue-{number}-{serial}",
            "head": old["head"] if take_over else None,
            # A person that worked on this issue before is never an independent reviewer of it.
            "workers": list(dict.fromkeys([*(old["workers"] if old else []), owner])),
            "accounts": list(dict.fromkeys([*(old["accounts"] if old else []), config["account"]])),
            "claimedAt": format_time(time_now), "expiresAt": _lease_end(config, time_now),
            "checkpoint": old["checkpoint"] if same_scope else None,
            "previous": {key: old[key] for key in ("owner", "token", "state", "revision", "branch", "head",
                                                   "checkpoint")} if old else None,
        }
        data["nextToken"] = serial + 1
        data["claims"][str(number)] = record
        return Change(record, f"Claim #{number} for {owner}")

    return run_change(store, decide, apply)


def checkpoint(store: ClaimStore, read_queue: Callable[[], dict[str, Any]], config: dict[str, Any], number: int, *,
               owner: str, token: str, now: Callable[[], datetime], commit: str | None = None,
               note: str | None = None, next_step: str | None = None, apply: bool = True) -> dict[str, Any]:
    """Extend the lease, and record progress that another machine can resume."""
    new_head = commit_id(store.repo, commit) if commit else None

    def decide(ledger: Ledger, data: dict[str, Any]) -> Change:
        snapshot = read_queue()  # This can be slow, so check the time after it.
        time_now = now()
        held = authorize(data, number, owner, token, time_now)
        still_valid = lease_check(held, now)
        check_scope(snapshot, config, held)
        branch = None
        if new_head and new_head != held["head"]:
            if held["head"]:
                if not has_commit(store.repo, held["head"]):
                    fetch_ref(store.repo, store.remote, "refs/heads/" + held["branch"])
                if not is_ancestor(store.repo, held["head"], new_head):
                    raise Refused("not_a_descendant", f"{new_head[:12]} does not contain the recorded commit "
                                  f"{held['head'][:12]}. Merge that commit. Do not rewrite the work branch.")
            branch = ("refs/heads/" + held["branch"], held["head"], new_head)
            held["head"] = new_head
        last = held["checkpoint"] or {}
        if new_head or note or next_step:
            held["checkpoint"] = {"commit": held["head"], "note": note or last.get("note"),
                                  "next": next_step or last.get("next"), "at": format_time(time_now)}
        held["expiresAt"] = _lease_end(config, time_now)
        return Change(held, f"Checkpoint #{number} for {owner}", branch=branch, still_valid=still_valid)

    return run_change(store, decide, apply)


def release(store: ClaimStore, number: int, *, owner: str, token: str, outcome: str,
            now: Callable[[], datetime], apply: bool = True) -> dict[str, Any]:
    """Submit work for review (its paths stay reserved) or abandon it."""
    def decide(ledger: Ledger, data: dict[str, Any]) -> Change:
        held = authorize(data, number, owner, token, now())
        if outcome == "review" and not held["head"]:
            raise Refused("no_commit", "record a commit with checkpoint before review")
        held["state"] = {"review": "in_review", "abandon": "released"}[outcome]
        held["releasedAt"] = format_time(now())
        return Change(held, f"Release #{number} for {owner}: {outcome}", still_valid=lease_check(held, now))

    return run_change(store, decide, apply)
