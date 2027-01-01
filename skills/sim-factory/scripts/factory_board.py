"""Collect the facts for a read-only board. factory_page writes them as HTML or Markdown.

Text from the repository is untrusted. It stays in `Raw` parts until a format escapes it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
import re
from typing import Any, Callable, NamedTuple

import factory_queue as queue
import factory_receipt as receipts
import factory_review as reviews
from factory_claims import ClaimStore
from factory_queue import FactoryError, parse_time

COLUMNS = (("proposed", "Proposed"), ("approved", "Approved"), ("progress", "In progress"),
           ("verifying", "Verifying"), ("blocked", "Blocked"), ("none", "No status"))
OPEN_DEPENDENCY = ("dependency_open", "dependency_unknown", "dependency_not_merged", "dependency_not_completed")
HISTORY_FACTS = ("number", "headBranch", "crossRepo", "baseBranch", "closes")
OPEN_FACTS = (*HISTORY_FACTS, "isDraft", "mergeable", "unresolvedThreads", "checks")
REVIEW_FACTS = ("state", "author", "headCommit", "reviews")


class Raw(str):
    """Text from the repository, or a message that contains some."""


class Link(NamedTuple):
    kind: str  # issue, pull or milestone
    number: int


Text = list  # of str, Raw and Link


def plain(text: Text) -> str:
    return "".join(f"#{part.number}" if isinstance(part, Link) else str(part) for part in text)


def _join(texts: list[Text], separator: str = "; ") -> Text:
    return [part for index, text in enumerate(texts) for part in ([separator] if index else []) + text]


def _span(value: timedelta) -> str:
    minutes = int(abs(value.total_seconds()) // 60)
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 24 * 60:
        return f"{minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")
    return f"{minutes // (24 * 60)} d"


# ---------------------------------------------------------------------------
# Claims and pull requests
# ---------------------------------------------------------------------------

def _is_open(pull: dict[str, Any]) -> bool:
    return (pull.get("state") or "OPEN") == "OPEN"


def check_pull(pull: dict[str, Any], names: tuple[str, ...] = ()) -> None:
    """A queue file can lack a fact that the board or a review cannot work without."""
    names = names or (OPEN_FACTS if _is_open(pull) else HISTORY_FACTS)
    absent = [name for name in names if name not in pull]
    if absent:
        raise FactoryError(f"Pull request #{pull.get('number')} has no {', '.join(absent)}")


def _claim_pulls(held: dict[str, Any], pulls: list[dict[str, Any]], base: str) -> list[dict[str, Any]]:
    """A branch can have one open pull request for each base. The first is for the configured base, if it exists."""
    found = [p for p in pulls if _is_open(p) and p["headBranch"] == held["branch"] and not p["crossRepo"]]
    return sorted(found, key=lambda p: p["baseBranch"] != base)


def _with_pulls(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Put the facts of the pull requests into their issues, because the queue was read earlier. Keep the open ones."""
    issues, pulls = [], snapshot.get("pulls", [])
    for item in snapshot["issues"]:
        newer = {p["number"]: p for p in pulls if item["number"] in p["closes"]}
        known = [p for p in item["pullRequests"] if p["number"] in newer and queue.is_local(p)]
        merged = {p["number"]: p.get("mergedAt") for p in known}
        facts = [{"number": number, "state": p.get("state") or "OPEN", "base": p["baseBranch"],
                  # A branch of a fork is never the branch of a claim, also if it has the same name.
                  "head": None if p["crossRepo"] else p["headBranch"],
                  "mergedAt": p.get("mergedAt") or merged.get(number)}
                 for number, p in newer.items()]
        issues.append({**item, "pullRequests": [*(p for p in item["pullRequests"] if p not in known), *facts]})
    return {**snapshot, "issues": issues, "pulls": [p for p in pulls if _is_open(p)]}


def _ended_claim(pull: dict[str, Any], records: dict[str, Any], config: dict[str, Any]) -> int | None:
    """Return the issue, if this branch is from a claim. Ask only about a pull request that no live claim has."""
    if pull["crossRepo"]:
        return None
    for key, held in records.items():
        if pull["headBranch"] in (held["branch"], (held.get("previous") or {}).get("branch")):
            return int(key)
    older = re.fullmatch(re.escape(config["branchPrefix"]) + r"issue-(\d+)-\d+", pull["headBranch"])
    return int(older[1]) if older else None


def _live(records: dict[str, Any], by_number: dict[int, Any]) -> dict[int, dict[str, Any]]:
    return {int(key): held for key, held in records.items() if not queue.is_finished(held, by_number.get(int(key)))}


def _twice(first: Any, read: Callable[[], Any] | None) -> Callable[[], Any]:
    """Return the value that is known, and then read it again each time."""
    known = [first]
    return lambda: known.pop() if known else read() if read else first


def collect(store: ClaimStore, config: dict[str, Any], snapshot: dict[str, Any], *, now: datetime,
            read_pull: Callable[[int], dict[str, Any]] | None = None,
            read_queue: Callable[[], dict[str, Any]] | None = None, config_path: str | None = None,
            config_commit: str | None = None, **options: Any) -> dict[str, Any]:
    """Read the claims, and ask the receipt and review rules about each one. This changes nothing on the server.

    `read_pull` and `read_queue` read GitHub again, so that a review can find a change that occurs during it.
    Without them, the snapshot is a file.
    """
    try:
        ledger = store.read()
    except FactoryError as exc:
        return build(snapshot, config, None, {}, now=now, unreadable=str(exc), **options)
    records, pulls, results = ledger.data["claims"], list(snapshot.get("pulls", [])), {}
    for number, held in _live(records, queue.index_issues(snapshot)[0]).items():
        try:
            if held["state"] == "active":
                receipt = receipts.load(store, ledger, number, held["head"])
                found = receipts.problems(store, receipt, held, config) if receipt else []
                results[number] = {"ready": False, "problems": [p["message"] for p in found]}
                continue
            pull = next(iter(_claim_pulls(held, pulls, config["base"])), None)
            if pull is None:
                problem = "it is submitted for review, but no open pull request uses its branch"
                results[number] = {"ready": False, "problems": [problem]}
                continue
            fresh = read_pull(pull["number"]) if read_pull else pull
            pulls[pulls.index(pull)] = {**pull, **fresh}
            results[number] = {"pull": pull["number"]}
            check_pull(fresh, REVIEW_FACTS)
            answer = reviews.review(
                store, _twice(snapshot, read_queue), _twice(fresh, read_pull and partial(read_pull, pull["number"])),
                config, number, now=lambda: now, config_path=config_path, config_commit=config_commit)
            results[number].update(ready=answer["ready"], problems=[b["message"] for b in answer["blockers"]])
        except FactoryError as exc:
            results.setdefault(number, {}).update(ready=False, problems=[f"it could not be checked: {exc}"])
    return build({**snapshot, "pulls": pulls}, config, records, results, now=now, **options)


def _pull_state(pull: dict[str, Any], config: dict[str, Any]) -> tuple[list[Text], list[Text], bool]:
    """Return the faults, the facts that are not faults but stop a merge, and if only a review is absent.

    An unknown fact stops a merge.
    """
    faults: list[Text] = []
    waits: list[Text] = []
    if pull["checks"] in ("FAILURE", "ERROR"):
        faults.append(["checks failed"])
    elif pull["checks"] not in (None, "SUCCESS"):
        waits.append(["checks are not complete"])
    partly = pull["unresolvedThreads"] is None
    count = (pull.get("knownThreads") or 0) if partly else pull["unresolvedThreads"]
    if count:
        least = "at least " if partly else ""
        faults.append([f"{least}{count} open review thread{'s' if count > 1 else ''}"])
    elif partly:
        waits.append(["review threads are not known"])
    if pull["mergeable"] == "CONFLICTING":
        faults.append(["merge conflict"])
    elif pull["mergeable"] != "MERGEABLE":
        waits.append(["conflicts are not known"])
    if pull.get("changesRequested"):
        faults.append(["changes requested"])
    elif pull.get("changesRequested") is None:
        waits.append(["reviews are not known"])
    review = pull.get("reviewDecision") == "REVIEW_REQUIRED"
    state = pull.get("mergeState")
    if state == "BEHIND":
        waits.append(["behind its base"])
    elif state == "BLOCKED":
        if not review and not pull["isDraft"]:
            waits.append(["a branch rule blocks the merge"])
    elif state == "DIRTY" or state == "DRAFT":
        # GitHub can report a conflict or a draft here before the other fields agree.
        if not (pull["mergeable"] == "CONFLICTING" if state == "DIRTY" else pull["isDraft"]):
            waits.append(["it cannot merge" if state == "DIRTY" else "draft"])
    elif state not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        waits.append(["the merge state is not known"])
    if not pull.get("state"):
        waits.append(["the state is not known"])
    if pull["isDraft"]:
        waits.insert(0, ["draft"])
    elif pull["isDraft"] is None:
        waits.append(["the draft state is not known"])
    if pull["baseBranch"] != config["base"]:
        waits.append(["on top of ", Raw(pull["baseBranch"])])
    only_review = review and not faults and not waits
    return faults, waits + ([["needs a review"]] if review else []), only_review


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------

def _column(item: dict[str, Any], codes: set[str], held: dict[str, Any] | None, open_pulls: Any,
            config: dict[str, Any]) -> str:
    labels, status, names = config["labels"], config["board"], set(item["labels"])
    if names & set(status["verifying"]):
        return "verifying"
    if names & (set(labels["stop"]) - set(status["proposed"])):
        return "blocked"
    if held or labels["inProgress"] in names or open_pulls:
        return "progress"
    approved = "not_approved" not in codes
    if names & set(status["proposed"]):
        return "proposed"
    if approved and "already_merged" in codes:
        return "verifying"
    return "approved" if approved else "none"


def _short(row: dict[str, Any], column: str, connected: bool) -> Text:
    """Shorten the reasons of `select`. Leave out a reason that the column already shows."""
    codes = {r["code"] for r in row["reasons"]}
    found: list[Text] = []
    for entry in row["reasons"]:
        code, message = entry["code"], entry["message"]
        first, last = re.match(r"#(\d+) ", message), re.search(r"#(\d+)$", message)
        if code == "not_approved":
            if column != "blocked":
                found.append(["needs approval"])
        elif code == "status_label":
            if column == "blocked" and not codes & set(OPEN_DEPENDENCY):
                found.append(["label ", Raw(message[len("label "):].rpartition(" stops ")[0])])
            elif column == "proposed" and "not_approved" not in codes:
                found.append(["it still has the label for a proposal"])
        elif code == "scope_changed":
            found.append(["the text changed after the approval"])
        elif code == "approver_unknown":
            found.append(["the approval is not from a listed approver" if connected else "no approver is configured"])
        elif code == "dependency_open" and first:
            found.append(["waits for ", Link("issue", int(first[1]))])
        elif code in ("dependency_not_merged", "dependency_not_completed") and first:
            found.append([Link("issue", int(first[1])), " closed without a merge" if code == "dependency_not_merged"
                          else " closed, but not as completed"])
        elif code == "capability_missing":
            found.append(["needs a worker with ", Raw(message.partition(" does not have ")[2])])
        elif code == "path_conflict" and last:
            found.append(["paths overlap with ", Link("issue", int(last[1]))])
        elif code == "lower_order" and first:
            found.append(["after ", Link("issue", int(first[1]))])
        elif code == "assigned":
            found.append(["assigned to ", Raw(message.removesuffix(" is assigned"))])
        else:
            found.append([Raw(message)])
    hidden = len(found) - 3
    return _join(found[:3]) + ([f"; {hidden} more"] if hidden > 0 else [])


def _worker(held: dict[str, Any], now: datetime) -> Text:
    if held["state"] == "in_review":
        return [Raw(held["owner"]), ", in review"]
    left = parse_time(held["expiresAt"]) - now
    return [Raw(held["owner"]), f", claim ends in {_span(left)}" if left > timedelta(0)
            else f", claim ended {_span(left)} ago"]


def _priority(item: dict[str, Any], config: dict[str, Any]) -> tuple[Raw | None, int]:
    order = config["labels"]["priority"]
    found = [name for name in order if name in item["labels"]]
    return (Raw(found[0].rpartition(":")[2] or found[0]), order.index(found[0])) if found else (None, len(order))


def _approval_text(entry: dict[str, Any], column: str, gates: list[str], connected: bool) -> Text | None:
    """Say what is special about this approval. Return None if the issue does not wait for one."""
    codes = {r["code"] for r in entry["reasons"]}
    if "scope_changed" in codes:
        texts: list[Text] = [["The text changed after the approval. Approve it again"]]
    elif "approver_unknown" in codes and connected:
        texts = [["The approval is not from a listed approver"]]
    elif column == "proposed":
        texts = [] if "not_approved" in codes else [
            ["It is approved, but it still has the label for a proposal. Remove that label"]]
    else:
        return None
    first = [re.match(r"#(\d+) ", r["message"]) for r in entry["reasons"] if r["code"] == "dependency_open"]
    waits: list[Text] = [[Link("issue", int(m[1]))] for m in first if m]
    if waits:
        hidden = len(waits) - 5
        more = [f" and {hidden} more"] if hidden > 0 else []
        texts.append(["It still waits for ", *_join(waits[:5], ", "), *more])
    if gates:
        texts.append(["It also needs a person: ", Raw(", ".join(gates))])
    return _join(texts, ". ")


def _milestones(rows: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    found = []
    for row in rows:
        total, due = row["open"] + row["closed"], parse_time(row["dueOn"]) if row["dueOn"] else None
        found.append({
            "link": Link("milestone", row["number"]), "title": Raw(row["title"]), "open": row["open"],
            "closed": row["closed"], "ended": row["state"] == "CLOSED", "due": due,
            # Rounding must not show 100 % while work is open.
            "percent": min(round(100 * row["closed"] / total), 99 if row["open"] else 100) if total else 0,
            "late": bool(due and due < now and row["state"] == "OPEN"),
        })
    return sorted(found, key=lambda m: (m["ended"], m["due"].timestamp() if m["due"] else float("inf"),
                                        m["link"].number))


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------

def build(snapshot: dict[str, Any], config: dict[str, Any], records: dict[str, Any] | None,
          results: dict[int, dict[str, Any]], *, now: datetime, capabilities: Any = (), connected: bool = True,
          unreadable: str | None = None, notices: Any = ()) -> dict[str, Any]:
    """Turn the facts into the sections of the board. This function reads and writes nothing."""
    snapshot = _with_pulls(snapshot)
    by_number, _ = queue.index_issues(snapshot)
    decision = queue.decide(snapshot, config, records or {}, capabilities, now)
    live, pulls = _live(records or {}, by_number), snapshot["pulls"]
    told = [list(n) for n in notices]
    if not connected:
        told.append(["This repository is not connected to sim-factory. The board uses the default labels, and it has "
                     "no claims and no next issue. To connect it, run init."])
    if unreadable:
        told.append(["The claims could not be read, so the next issue is not known: ", Raw(unreadable)])
    told += [["No new work can start: ", Raw(stop["message"])] for stop in decision["stops"]]

    linked: dict[int, list[dict[str, Any]]] = {}
    of_claim: dict[int, int] = {}
    reviewed: dict[int, dict[str, Any]] = {}  # The pull request that the result of a claim is about.
    for pull in pulls:
        for number in pull["closes"]:
            linked.setdefault(number, []).append(pull)
    for number, held in live.items():
        for pull in _claim_pulls(held, pulls, config["base"]):
            if results.get(number, {}).get("pull", pull["number"]) == pull["number"]:
                reviewed.setdefault(number, pull)
            of_claim[pull["number"]] = number
            if pull not in linked.setdefault(number, []):
                linked[number].append(pull)

    needs: dict[str, list[dict[str, Any]]] = {"merge": [], "gate": [], "approve": []}
    problems: dict[Link, dict[str, Any]] = {}

    def row(link: Link, title: str, text: Text) -> dict[str, Any]:
        return {"link": link, "title": Raw(title), "text": text}

    def problem(link: Link, title: str, text: Text) -> None:
        if link in problems:
            problems[link]["text"] += ["; ", *text]
        else:
            problems[link] = row(link, title, text)

    states = {}
    for pull in pulls:
        link, owner = Link("pull", pull["number"]), of_claim.get(pull["number"])
        faults, waits, only_review = _pull_state(pull, config)
        title = pull.get("title") or ""
        if records is None:
            waits.append(["claims are not known"])
            only_review = False
        elif connected and owner is None:
            ended = _ended_claim(pull, records, config)
            if ended is not None:
                waits.append(["its claim on ", Link("issue", ended), " ended"])
                only_review = False
        submitted = owner is not None and live[owner]["state"] == "in_review"
        ready = not faults and not waits
        if owner is not None:
            ready = ready and submitted and reviewed.get(owner) is pull and results.get(owner, {}).get("ready") is True
        refused = submitted and not ready and not faults
        text = ["ready"] if ready else _join([*([["not ready"]] if refused else []), *faults, *waits]) or ["open"]
        states[pull["number"]] = {"link": link, "text": text,
                                  "tone": "good" if ready else "bad" if faults or refused else "quiet"}
        if ready:
            approved = pull.get("reviewDecision") == "APPROVED"
            text = "All sim-factory checks passed" if owner is not None else ". ".join([
                "GitHub shows no blocker",
                "It is approved on GitHub" if approved else "Nobody approved it on GitHub",
                *(["GitHub has no checks for it"] if pull["checks"] is None else []),
                *(["It has no receipt"] if connected else [])])
            needs["merge"].append(row(link, title, [text]))
        elif only_review and owner is None:
            needs["gate"].append(row(link, title, ["Needs a review on GitHub"]))
        elif faults and not (submitted and reviewed.get(owner) is pull):
            problem(link, title, _join(faults))

    for number, held in sorted(live.items()):
        item = by_number.get(number, {"title": "", "number": number})
        pull = reviewed.get(number)
        link, title = Link("issue", number), item["title"]
        if held["state"] == "active" and now >= parse_time(held["expiresAt"]):
            problem(link, title, ["the claim of ", Raw(held["owner"]),
                                  f" ended {_span(now - parse_time(held['expiresAt']))} ago"])
        told_by_rules = results.get(number, {}).get("problems", [])
        found = [[Raw(text)] for text in told_by_rules[:5]]
        if len(told_by_rules) > 5:
            found.append([f"{len(told_by_rules) - 5} more"])
        if held["state"] == "in_review" and pull:
            link, title = Link("pull", pull["number"]), pull.get("title") or ""
        if found:
            problem(link, title, _join(found))

    columns: dict[str, list[dict[str, Any]]] = {name: [] for name, _ in COLUMNS}
    tracking, waiting, gate_labels = [], [], config["labels"]["humanGates"]
    for entry in decision["issues"]:
        item, link = by_number[entry["issue"]], Link("issue", entry["issue"])
        codes = {r["code"] for r in entry["reasons"]}
        if "tracking_only" in codes:
            tracking.append(row(link, item["title"], []))
            continue
        held, mine = live.get(link.number), linked.get(link.number, [])
        column = _column(item, codes, held, mine, config)
        gates = [name for name in item["labels"] if name in gate_labels]
        priority, rank = _priority(item, config)
        prefix = config["labels"]["requirementPrefix"]
        columns[column].append({
            **row(link, item["title"], []), "priority": priority, "rank": rank, "number": link.number,
            "worker": _worker(held, now) if held else [Raw(", ".join(item["assignees"]))] if item["assignees"] else [],
            "late": bool(held and held["state"] == "active" and now >= parse_time(held["expiresAt"])),
            "tags": [Raw(name) for name in item["labels"] if name.startswith(prefix) or name in gate_labels],
            "pulls": [states[p["number"]] for p in mine],
        })
        approval = _approval_text(entry, column, gates, connected)
        if held and held["state"] == "active" and "not_approved" in codes:
            problem(link, item["title"], [Raw(held["owner"]), " holds it, but its approval is absent"])
        # A worker with a claim cannot continue after a change of the text. Work outside the tool can.
        if approval is not None and (held or column not in ("progress", "verifying")):
            needs["approve"].append(row(link, item["title"], approval))
        elif gates and column != "none" and not codes & set(OPEN_DEPENDENCY):
            needs["gate"].append(row(link, item["title"], ["Needs a person: ", Raw(", ".join(gates))]))
        if entry["decision"] != "recommend" and column not in ("progress", "verifying"):
            waiting.append(row(link, item["title"], _short(entry, column, connected)))

    chosen = decision["selected"] if records is not None and connected else None
    following = None
    if chosen:
        gates = chosen["humanGates"]
        following = row(Link("issue", chosen["issue"]), chosen["title"],
                        ["It also needs a person: ", Raw(", ".join(gates))] if gates else [])
    shown = {p["number"] for cards in columns.values() for c in cards for p in linked.get(c["number"], [])}
    return {
        "host": config["host"], "repo": config["repo"], "at": now, "connected": connected, "notices": told,
        "needs": needs, "milestones": _milestones(snapshot.get("milestones", []), now),
        "columns": [{"id": name, "name": title, "cards": columns[name]} for name, title in COLUMNS
                    if name != "none" or columns[name]],
        "tracking": tracking, "next": following, "waiting": waiting, "problems": list(problems.values()),
        "otherPulls": [{**states[p["number"]], "title": Raw(p.get("title") or "")}
                       for p in pulls if p["number"] not in shown],
        "counts": {"needs": sum(map(len, needs.values())), "problems": len(problems),
                   **{name: len(cards) for name, cards in columns.items()}},
    }
