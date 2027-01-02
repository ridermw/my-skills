"""Select the next issue (SF-01). Pure functions: no network, no Git and no writes."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import unicodedata

HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*(:\d+)?")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
REF_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
RESERVED_REFS = ("refs/tags/", "refs/pull/", "refs/remotes/", "refs/replace/", "refs/notes/", "refs/sim-factory-tmp/")
DECLARATION_RE = re.compile(r"^```sim-factory[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)
WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

DEFAULTS: dict[str, Any] = {
    "paused": False,
    "remote": "origin",
    "claimRef": "refs/sim-factory/claims",
    "branchPrefix": "sim-factory/",
    "approvalRule": "label",
    "dependencyRule": "merged",
    "undeclaredPaths": "whole-repo",
    "linkKeyword": None,
    "leaseMinutes": 60,
    "clockSkewSeconds": 120,
    "labels": {
        "approved": "status:approved",
        "stop": ["status:proposed", "status:blocked", "status:verifying"],
        "tracking": "tracking-only",
        "pause": "sim-factory:pause",
        "priority": ["priority:P0", "priority:P1", "priority:P2", "priority:P3"],
        "requirementPrefix": "requires:",
        "humanGates": ["requires:human"],
    },
    "requiredKinds": [],
    "checks": [],
    "reviewSource": "recorded",
    "feedback": {"enabled": False, "repo": None, "host": "github.com"},
    "project": None,
}
PROJECT: dict[str, Any] = {
    "number": None, "owner": None,
    "statuses": {"backlog": "Backlog", "ready": "Todo", "inProgress": "In Progress", "inReview": "In Review",
                 "done": "Done"},
}
CLOSED_STATUSES = ("done", "not planned", "duplicate")  # GitHub closes an issue that gets one of these.
REQUIRED = ("schema", "host", "repo", "account", "base", "approvers")


class FactoryError(Exception):
    """An error that the operator must correct."""


def status_key(name: str) -> str:
    """GitHub compares status names without regard to case and extra spaces."""
    return " ".join(name.split()).casefold()


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise FactoryError(f"Time has no time zone: {value!r}")
    return parsed.astimezone(timezone.utc)


def format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_ref(name: Any, field: str) -> str:
    if (not isinstance(name, str) or not REF_RE.fullmatch(name) or ".." in name
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in name.split("/"))):
        raise FactoryError(f"{field}: {name!r} is not a safe branch or ref name")
    return name


def check_config(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise FactoryError("config: must be a JSON object")
    unknown = sorted(set(raw) - set(DEFAULTS) - set(REQUIRED))
    if unknown:
        raise FactoryError(f"config: unknown field {', '.join(unknown)}")
    missing = [name for name in REQUIRED if name not in raw]
    if missing:
        raise FactoryError(f"config: missing field {', '.join(missing)}")
    config = copy.deepcopy({**DEFAULTS, **raw})
    labels = raw.get("labels", {})
    if not isinstance(labels, dict) or set(labels) - set(DEFAULTS["labels"]):
        raise FactoryError("labels: unknown label field")
    config["labels"] = copy.deepcopy({**DEFAULTS["labels"], **labels})
    feedback = raw.get("feedback", {})
    if not isinstance(feedback, dict) or set(feedback) - set(DEFAULTS["feedback"]):
        raise FactoryError("feedback: unknown field")
    config["feedback"] = feedback = {**DEFAULTS["feedback"], **feedback}
    project = raw.get("project")
    if project is not None:
        names = project.get("statuses", {}) if isinstance(project, dict) else None
        if not isinstance(names, dict) or set(project) - set(PROJECT) or set(names) - set(PROJECT["statuses"]):
            raise FactoryError("project: unknown field")
        config["project"] = project = {**PROJECT, **project, "statuses": {**PROJECT["statuses"], **names}}

    def require(condition: bool, message: str) -> None:
        if not condition:
            raise FactoryError(message)

    def strings(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(v, str) and v for v in value)

    require(isinstance(feedback["enabled"], bool) and bool(HOST_RE.fullmatch(str(feedback["host"])))
            and (feedback["repo"] is None or bool(REPO_RE.fullmatch(str(feedback["repo"])))),
            "feedback: give enabled, host, and repo as OWNER/NAME")
    require(config["schema"] == 1, "schema: only version 1 is supported")
    if project is not None:
        number, owner, names = project["number"], project["owner"], project["statuses"]
        require(number is None or (type(number) is int and number > 0), "project: number must be 1 or more")
        require(owner is None or (isinstance(owner, str) and bool(WORD_RE.fullmatch(owner))),
                "project: owner must be a login")
        require(all(isinstance(n, str) and n.strip() for n in names.values())
                and len({status_key(n) for n in names.values()}) == len(names),
                "project: each status needs its own name")
        require(not any(status_key(n) in CLOSED_STATUSES for role, n in names.items() if role != "done"),
                "project: GitHub closes an issue that gets status Done, Not planned or Duplicate. "
                "Use these names only for done")
    require(isinstance(config["host"], str) and bool(HOST_RE.fullmatch(config["host"])),
            "host: give a host name without a scheme or path")
    require(isinstance(config["repo"], str) and bool(REPO_RE.fullmatch(config["repo"])),
            "repo: use OWNER/NAME")
    require(isinstance(config["account"], str) and bool(config["account"]), "account: give the login")
    check_ref(config["base"], "base")
    require(isinstance(config["remote"], str) and bool(config["remote"])
            and not config["remote"].startswith("-"), "remote: give a Git remote name")
    require(isinstance(config["branchPrefix"], str), "branchPrefix: must be text")
    work = check_ref(config["branchPrefix"] + "issue-1", "branchPrefix")[:-1]
    require(not config["base"].startswith(work) and not work.startswith(config["base"] + "/"),
            "branchPrefix: work branches and the base cannot share this name")
    claim_ref = check_ref(config["claimRef"], "claimRef")
    branch = claim_ref[len("refs/heads/"):] if claim_ref.startswith("refs/heads/") else None
    require(claim_ref.count("/") >= 2 and claim_ref.startswith("refs/") and not claim_ref.startswith(RESERVED_REFS),
            "claimRef: use a full ref such as refs/sim-factory/claims")
    require(branch is None or not (branch == config["base"] or branch.startswith((work, config["base"] + "/"))
                                   or work.startswith(branch + "/")
                                   or config["base"].startswith(branch + "/")),
            "claimRef: this branch name is used for the base or for work")
    for field, values in (("approvalRule", ("label", "comment")), ("dependencyRule", ("merged", "completed")),
                          ("undeclaredPaths", ("whole-repo", "refuse")), ("reviewSource", ("recorded", "github"))):
        require(config[field] in values, f"{field}: use {' or '.join(values)}")
    keyword = config["linkKeyword"]
    require(keyword is None or (isinstance(keyword, str) and bool(WORD_RE.fullmatch(keyword))),
            "linkKeyword: use one word, such as Report, or null")
    for field, value in config["labels"].items():
        valid = strings(value) if field in ("stop", "priority", "humanGates") else isinstance(value, str) and value
        require(bool(valid), f"labels: {field} has the wrong type")
    require(isinstance(config["paused"], bool), "paused: use true or false")
    require(strings(config["approvers"]) and bool(config["approvers"]), "approvers: list at least one login")
    require(type(config["leaseMinutes"]) is int and 1 <= config["leaseMinutes"] <= 1440,
            "leaseMinutes: use 1 to 1440")
    require(type(config["clockSkewSeconds"]) is int and 0 <= config["clockSkewSeconds"] <= 3600,
            "clockSkewSeconds: use 0 to 3600")
    require(strings(config["requiredKinds"]), "requiredKinds: must be a list of kinds")
    require(isinstance(config["checks"], list), "checks: must be a list")
    names = set()
    for item in config["checks"]:
        require(isinstance(item, dict) and set(item) <= {"name", "kind", "command", "timeoutSeconds"},
                "checks: each check has name, kind, command and optional timeoutSeconds")
        require(isinstance(item.get("name"), str) and bool(WORD_RE.fullmatch(item["name"]))
                and item["name"] not in names, "checks: each name must be a unique simple word")
        names.add(item["name"])
        require(isinstance(item.get("kind"), str) and bool(WORD_RE.fullmatch(item["kind"])),
                f"checks: {item['name']}: kind must be a simple word")
        require(strings(item.get("command")) and bool(item["command"]),
                f"checks: {item['name']}: command must be a list of arguments")
        timeout = item.get("timeoutSeconds", 1800)
        require(type(timeout) is int and timeout > 0, f"checks: {item['name']}: timeoutSeconds is not valid")
    absent = sorted(set(config["requiredKinds"]) - {item["kind"] for item in config["checks"]})
    require(not absent, f"requiredKinds: no check has kind {', '.join(absent)}")
    return config


def load_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FactoryError(f"Cannot read JSON from {path}: {exc}") from exc


# ---------------------------------------------------------------------------
# Issue scope
# ---------------------------------------------------------------------------

def _path_key(path: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFC", path.strip())
    if text.endswith("/**"):
        text = text[:-3]
    if text == "**":
        return ()
    text = text[:-1] if text.endswith("/") else text
    parts = text.split("/")
    if ("\\" in text or any(char in text for char in "*?[]{}:") or text.startswith("-")
            or any(part in ("", ".", "..") or part.casefold() == ".git" for part in parts)):
        raise FactoryError(f"path {path!r}: use an exact file, a directory or **")
    return tuple(part.casefold() for part in parts)


def parse_paths(text: str) -> list[str]:
    paths = [part.strip() for part in text.split(",")]
    for path in paths:
        _path_key(path)
    return paths


def overlap(left: list[str], right: list[str]) -> list[tuple[str, str]]:
    """Return each pair where one path contains the other. Case is ignored for macOS and Windows."""
    pairs = []
    for a in left:
        for b in right:
            ka, kb = _path_key(a), _path_key(b)
            size = min(len(ka), len(kb))
            if ka[:size] == kb[:size]:
                pairs.append((a, b))
    return pairs


def covers(paths: list[str], name: str) -> bool:
    """Tell if a changed file is in the declared paths. Git can report names that a path cannot declare."""
    parts = tuple(unicodedata.normalize("NFC", part).casefold() for part in name.split("/"))
    return any(parts[:len(key)] == key for key in map(_path_key, paths))


def declaration(issue: dict[str, Any]) -> dict[str, Any]:
    """Read the sim-factory block. An issue without paths owns the whole repository."""
    blocks = DECLARATION_RE.findall(_text(issue.get("body")))
    if len(blocks) > 1:
        raise FactoryError("the body has more than one sim-factory block")
    found: dict[str, Any] = {"paths": ["**"], "dependsOn": [], "declared": False}
    seen = set()
    for line in (blocks[0].splitlines() if blocks else []):
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or key not in ("paths", "depends-on") or key in seen:
            raise FactoryError(f"line {line.strip()!r}: use one paths line and one depends-on line")
        seen.add(key)
        if key == "paths":
            found.update(paths=parse_paths(value), declared=True)
        else:
            numbers = [part.strip() for part in value.split(",")]
            if not all(re.fullmatch(r"#[1-9]\d*", part) for part in numbers):
                raise FactoryError(f"depends-on {value.strip()!r}: use issue numbers such as #12, #13")
            found["dependsOn"] = [int(part[1:]) for part in numbers]
    return found


def _text(value: Any) -> str:
    return (value or "").replace("\r\n", "\n").replace("\r", "\n")


def revision(issue: dict[str, Any]) -> str:
    """Identify the exact scope: number, title and body. Labels and comments are not scope."""
    scope = [issue["number"], _text(issue["title"]), _text(issue.get("body"))]
    return hashlib.sha256(json.dumps(scope, ensure_ascii=True).encode()).hexdigest()


def reason(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def is_approver(login: Any, config: dict[str, Any]) -> bool:
    return isinstance(login, str) and login.casefold() in {name.casefold() for name in config["approvers"]}


def _label_problems(issue: dict[str, Any], config: dict[str, Any]) -> list[dict[str, str]]:
    """A label is approval only if an approver added it after the last change to the title or body."""
    label, approval = config["labels"]["approved"], issue.get("approval")
    if label not in issue["labels"]:
        return [reason("not_approved", f"label {label} is absent")]
    if not approval or not is_approver(approval.get("actor"), config):
        return [reason("approver_unknown", "a listed approver did not apply the approval label")]
    if issue.get("editedAt") and parse_time(issue["editedAt"]) >= parse_time(approval["at"]):
        return [reason("scope_changed", "the title or body changed after approval; approve it again")]
    return []


def _approver_comments(issue: dict[str, Any], config: dict[str, Any]) -> list[dict[str, Any]]:
    return [a for a in issue.get("approvedRevisions", []) if is_approver(a["actor"], config)]


def _merged_after_approval(issue: dict[str, Any], config: dict[str, Any]) -> int | None:
    """Find work that merged after the approval. An issue can stay open after its merge for verification."""
    if config["approvalRule"] == "comment":
        times = [a.get("at") for a in _approver_comments(issue, config) if a["revision"] == revision(issue)]
        approved = max((t for t in times if t), default=None)
    else:
        approved = (issue.get("approval") or {}).get("at")
    for pull in issue["pullRequests"]:
        if pull["state"] == "MERGED" and is_local(pull) and (not approved or not pull.get("mergedAt")
                                          or parse_time(pull["mergedAt"]) >= parse_time(approved)):
            return pull["number"]
    return None


def is_local(pull: dict[str, Any]) -> bool:
    """The reader marks the base of a pull request in another repository as OWNER/NAME:BRANCH."""
    return ":" not in pull["base"]


def is_finished(claim: dict[str, Any], issue: dict[str, Any] | None) -> bool:
    """Tell if a claim no longer reserves anything, because its work merged or its issue closed."""
    return claim["state"] == "released" or (issue is not None and not issue.get("conflict") and (
        issue["state"] != "OPEN" or any(p["state"] == "MERGED" and is_local(p) and p.get("head") == claim.get("branch")
                                        for p in issue["pullRequests"])))


def _comment_problems(issue: dict[str, Any], config: dict[str, Any]) -> list[dict[str, str]]:
    """An approver must write the exact revision in a comment."""
    revisions = [a["revision"] for a in _approver_comments(issue, config)]
    current = revision(issue)
    if current in revisions:
        return []
    text = f"an approver must comment: sim-factory approve {current}"
    return [reason("scope_changed", f"approval is for an older revision; {text}") if revisions
            else reason("not_approved", text)]


def approval_problems(issue: dict[str, Any], config: dict[str, Any]) -> list[dict[str, str]]:
    """Check that the current scope is open and approved. Claims check this again before each write."""
    labels, names = config["labels"], set(issue["labels"])
    found = []
    if issue["state"] != "OPEN":
        found.append(reason("closed", "the issue is closed"))
    found += _comment_problems(issue, config) if config["approvalRule"] == "comment" else _label_problems(issue, config)
    stops = sorted(names & set(labels["stop"]))
    if stops:
        found.append(reason("status_label", f"label {', '.join(stops)} stops this issue"))
    return found


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------

def _dependency_problem(number: int | str, by_number: dict[int, Any], config: dict[str, Any]) -> dict[str, str] | None:
    target = by_number.get(number)
    if target is None:
        name = f"#{number}" if isinstance(number, int) else number
        return reason("dependency_unknown", f"{name} is not in the snapshot")
    if target.get("conflict"):
        return reason("dependency_unknown", f"the snapshot has two versions of #{number}")
    if target["state"] == "OPEN":
        return reason("dependency_open", f"#{number} is open")
    if config["dependencyRule"] == "completed":
        return None if target["stateReason"] == "COMPLETED" else reason(
            "dependency_not_completed", f"#{number} is closed, but not as completed")
    base = config["base"]
    if not any(p["state"] == "MERGED" and p["base"] == base for p in target["pullRequests"]):
        return reason("dependency_not_merged", f"#{number} is closed, but no pull request merged it to {base}")
    return None


def dependency_problems(issue: dict[str, Any], by_number: dict[int, Any],
                        config: dict[str, Any]) -> list[dict[str, str]]:
    """Check the declared prerequisites and the native GitHub relations."""
    numbers = dict.fromkeys([*declaration(issue)["dependsOn"], *issue["blockedBy"]])
    return [problem for problem in (_dependency_problem(n, by_number, config) for n in numbers) if problem]


def claim_problem(claim: dict[str, Any] | None, now: datetime) -> dict[str, str] | None:
    if not claim or claim["state"] == "released":
        return None
    if claim["state"] == "in_review":
        return reason("in_review", f"{claim['owner']} submitted this work; a person must merge or return it")
    if now < parse_time(claim["expiresAt"]):
        return reason("claimed", f"{claim['owner']} holds it until {claim['expiresAt']}")
    return reason("stale_owner", f"the claim of {claim['owner']} expired at {claim['expiresAt']}; "
                  f"reconcile the work, then claim with --take-over {claim['token']}")


def stops(snapshot: dict[str, Any], config: dict[str, Any]) -> list[dict[str, str]]:
    """Return the conditions that stop all new claims."""
    found = []
    pause = config["labels"]["pause"]
    holders = [i["number"] for i in snapshot["issues"] if i["state"] == "OPEN" and pause in i["labels"]]
    if config["paused"] or holders:
        found.append(reason("paused", f"label {pause} is on #{holders[0]}" if holders else "the config is paused"))
    write = snapshot.get("permissions", {}).get("write")
    if write is None:
        found.append(reason("permission_unknown", "the write permission could not be read"))
    elif write is not True:
        found.append(reason("permission_denied", "the account cannot write to the repository"))
    if snapshot.get("complete") is not True:
        found.append(reason("snapshot_incomplete", "the queue was not read completely"))
    return found


def index_issues(snapshot: dict[str, Any]) -> tuple[dict[int, Any], set[int]]:
    by_number: dict[int, Any] = {}
    conflicts = set()
    for item in snapshot["issues"]:
        if by_number.setdefault(item["number"], item) != item:
            conflicts.add(item["number"])
    for number in conflicts:
        by_number[number] = {**by_number[number], "conflict": True}
    return by_number, conflicts


def issue_problems(item: dict[str, Any], by_number: dict[int, Any], config: dict[str, Any],
                   claims: dict[str, Any], capabilities: Any, now: datetime) -> list[dict[str, str]]:
    labels, number = config["labels"], item["number"]
    if labels["tracking"] in item["labels"]:
        return [reason("tracking_only", "this issue only records progress")]
    found = approval_problems(item, config)
    try:
        declared = declaration(item)
    except FactoryError as exc:
        return found + [reason("invalid_declaration", str(exc))]
    if config["undeclaredPaths"] == "refuse" and not declared["declared"]:
        found.append(reason("paths_missing", "the issue does not declare the paths that it owns"))
    found += dependency_problems(item, by_number, config)
    prefix = labels["requirementPrefix"]
    for name in item["labels"]:
        needed = name[len(prefix):]
        if name.startswith(prefix) and name not in labels["humanGates"] and needed not in capabilities:
            found.append(reason("capability_missing", f"this worker does not have {needed}"))
    merged = _merged_after_approval(item, config)
    if merged:
        found.append(reason("already_merged", f"pull request #{merged} merged after the approval; "
                            "approve the issue again if more work is necessary"))
    own = claims.get(str(number))
    held = None if own and is_finished(own, item) else claim_problem(own, now)
    if held:
        found.append(held)
    else:
        pulls = [p["number"] for p in item["pullRequests"] if p["state"] == "OPEN"]
        if pulls:
            found.append(reason("existing_work", f"pull request #{pulls[0]} is already open for this issue"))
        if item["assignees"]:
            found.append(reason("assigned", f"{', '.join(item['assignees'])} is assigned"))
    for key, claim in sorted(claims.items(), key=lambda pair: int(pair[0])):
        if int(key) == number or is_finished(claim, by_number.get(int(key))):
            continue
        shared = overlap(declared["paths"], claim["paths"])
        if shared:
            found.append(reason("path_conflict", f"{shared[0][0]} overlaps {shared[0][1]}, held by #{key}"))
    return found


def _rank(item: dict[str, Any], config: dict[str, Any]) -> tuple[int, int]:
    order = config["labels"]["priority"]
    found = [order.index(name) for name in item["labels"] if name in order]
    return (min(found) if found else len(order), item["number"])


def decide(snapshot: dict[str, Any], config: dict[str, Any], claims: dict[str, Any],
           capabilities: Any, now: datetime) -> dict[str, Any]:
    """Recommend at most one issue and give a reason for each open issue."""
    by_number, conflicts = index_issues(snapshot)
    halted = stops(snapshot, config)
    rows, selected = [], None
    for item in sorted(by_number.values(), key=lambda i: _rank(i, config)):
        if item["state"] != "OPEN":
            continue
        problems = issue_problems(item, by_number, config, claims, capabilities, now)
        if item["number"] in conflicts:
            problems.append(reason("snapshot_conflict", "the snapshot has two versions of this issue"))
        decision = "refuse" if problems else "wait"
        if not problems and halted:
            problems = list(halted)
        elif not problems and selected:
            problems = [reason("lower_order", f"#{selected['issue']} is before it by priority, then number")]
        elif not problems:
            decision = "recommend"
            problems = [reason("next", "approved, unblocked and first by priority, then number")]
            selected = {
                "issue": item["number"], "title": item["title"], "revision": revision(item),
                "paths": declaration(item)["paths"],
                "humanGates": sorted(set(item["labels"]) & set(config["labels"]["humanGates"])),
            }
        rows.append({"issue": item["number"], "title": item["title"], "decision": decision,
                     "reasons": problems})
    return {"selected": selected, "stops": halted, "issues": rows}
