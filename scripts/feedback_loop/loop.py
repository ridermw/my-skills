"""Triage reports, enforce approval and prepare the weekly review.

Each run calculates the result from the current state on GitHub. The event supplies only an issue number.
Issue text is data: it is parsed here and it is never copied into a comment, a label or a log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re
from typing import Any

from . import report
from .github_api import Api

BOT = "github-actions[bot]"
STATUS_MARK = "<!-- my-skills-feedback-status:v1 -->"
REPLACED = "The first status comment in this issue replaces this comment."
APPROVE_RE = re.compile(r"sim-factory approve ([0-9a-f]{64})")
FIX_RE = re.compile(r"^(?:Report|Fixes|Closes|Resolves):?[ \t]+#([1-9][0-9]{0,8})[ \t]*$", re.M | re.I)
TEST_RE = re.compile(r"^Regression-test:[ \t]*`?([^\s`]{1,300})", re.M | re.I)

PROPOSED, APPROVED, VERIFYING, BLOCKED = "status:proposed", "status:approved", "status:verifying", "status:blocked"
NEEDS_INFO, DUPLICATE, SECRET = "status:needs-info", "possible-duplicate", "possible-secret"
KIND_LABELS = {"bug": "bug", "improvement": "enhancement", "feedback": "skill-feedback"}
LABELS = {
    PROPOSED: ("FBCA04", "Waits for an owner decision"),
    APPROVED: ("0E8A16", "An owner approved this exact text"),
    VERIFYING: ("1D76DB", "A fix is merged and the outcome check is open"),
    BLOCKED: ("B60205", "An owner stopped this item"),
    NEEDS_INFO: ("D876E3", "The report misses facts"),
    DUPLICATE: ("CFD3D7", "Similar to another report"),
    SECRET: ("B60205", "The text can contain a secret"),
    "skill-feedback": ("A2EEEF", "Feedback about a skill from another repository"),
    "tracking-only": ("D4C5F9", "Records progress only"),
    "bug": ("D73A4A", "Something isn't working"),
    "enhancement": ("A2EEEF", "New feature or request"),
}
ISSUE_PAGES, CLOSED_PAGES, PULL_PAGES, COMMENT_PAGES = 5, 3, 3, 10
SIMILAR = 0.5
TRIAGE_RESERVE = 300  # GitHub gives the job token 1,000 requests in an hour for the whole repository.


class LoopError(Exception):
    """A condition that stops the run. The message never contains issue text."""


@dataclass
class Item:
    """One issue with its parsed report."""
    number: int
    author: str
    title: str
    body: str
    created: datetime
    updated: datetime
    state: str
    reason: str | None
    labels: set[str]
    report: report.Report | None
    words: frozenset[str]


@dataclass
class Fix:
    number: int
    merged: datetime
    reports: set[int]
    test: str | None


@dataclass
class State:
    """The repository facts that every issue needs."""
    items: dict[int, Item]
    fixes: list[Fix]
    more_open: bool = False
    # Start of the complete data in each list. None means that the list contains everything.
    issues_since: datetime | None = None
    fixes_since: datetime | None = None
    approved: set[int] = field(default_factory=set)  # Issues whose current text has a valid approval.
    known_labels: set[str] = field(default_factory=set)

    @property
    def complete_since(self) -> datetime | None:
        return max((since for since in (self.issues_since, self.fixes_since) if since), default=None)


@dataclass
class Decision:
    status: str
    problems: list[str]
    duplicates: list[int]
    secrets: list[str]


def check_config(raw: Any, owner: str) -> dict[str, Any]:
    numbers = ("maxReportsPerAuthorPerDay", "maxReportsPerHour", "staleDays", "outcomeDays")
    if not isinstance(raw, dict) or set(raw) != {"maintainers", "paidOptions", *numbers}:
        raise LoopError("feedback.json: the fields are not correct")
    names = raw["maintainers"]
    if not isinstance(names, list) or not all(
            isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}", name) for name in [owner, *names]):
        raise LoopError("feedback.json: maintainers must be a list of user logins")
    for name in numbers:
        if type(raw[name]) is not int or not 1 <= raw[name] <= 1000:
            raise LoopError(f"feedback.json: {name} must be 1 to 1000")
    if raw["paidOptions"] != {"aiSummary": False, "codingAgent": False}:
        raise LoopError("feedback.json: paid options have no code. Read CONTRIBUTING.md before you add one")
    return {**raw, "approvers": {name.casefold() for name in [owner, *names]}}


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def login(value: Any) -> str:
    return ((value or {}).get("login") or "ghost").casefold()


def make_item(raw: dict[str, Any], skills: set[str]) -> Item:
    parsed = report.parse(raw.get("body"), skills)
    text = " ".join([raw["title"], *(parsed.sections.get(name, "") for name in ("What happened", "What you expected"))]
                    ) if parsed else ""
    return Item(raw["number"], login(raw["user"]), raw["title"], raw.get("body") or "", parse_time(raw["created_at"]),
                parse_time(raw["updated_at"]), raw["state"], raw.get("state_reason"),
                {label["name"] for label in raw["labels"]}, parsed, report.words(text))


def read_state(api: Api, skills: set[str], tests: set[str] = frozenset()) -> State:
    opened, more_open = api.pages("issues?state=open&sort=created&direction=desc", ISSUE_PAGES)
    approved, _ = api.pages(f"issues?state=open&labels={APPROVED}&sort=created&direction=asc", ISSUE_PAGES)
    closed, more_closed = api.pages("issues?state=closed&sort=updated&direction=desc", CLOSED_PAGES)
    pulls, more_pulls = api.pages("pulls?state=closed&sort=updated&direction=desc", PULL_PAGES)
    items = {raw["number"]: make_item(raw, skills) for raw in [*closed, *approved, *opened] if "pull_request" not in raw}
    fixes = []
    for pull in pulls:
        numbers = {int(n) for n in FIX_RE.findall(report.normal(pull["body"])[:report.MAX_TEXT])}
        if not pull["merged_at"] or pull["base"]["ref"] != pull["base"]["repo"]["default_branch"] or not numbers:
            continue
        # The text selects a known test file. It is never used as a path.
        named = {match.partition("::")[0] for match in TEST_RE.findall(report.normal(pull["body"])[:report.MAX_TEXT])}
        fixes.append(Fix(pull["number"], parse_time(pull["merged_at"]), numbers, min(named & tests, default=None)))
    # Each list is in descending order, so the last row of a cut list shows where complete data starts.
    fixes_since = parse_time(pulls[-1]["updated_at"]) if more_pulls else None
    starts = [parse_time(rows[-1][key]) for rows, more, key in (
        (opened, more_open, "created_at"), (closed, more_closed, "updated_at")) if more]
    return State(items, fixes, more_open, max(starts, default=None), fixes_since)


def is_managed(item: Item, config: dict[str, Any]) -> bool:
    """Plain issues from an approver are ordinary repository work, so the loop does not touch them.

    An approver can also remove the format from a report. Then only the status comment shows that the loop manages it.
    """
    return item.author != BOT and (item.report is not None or item.author not in config["approvers"])


def approved_at(api: Api, item: Item, comments: list[dict[str, Any]], config: dict[str, Any]) -> datetime | None:
    """Find the latest approval of the current text. An edited comment is not proof of what an approver wrote."""
    current = report.revision(item.number, item.title, item.body)
    found = {}
    for comment in comments:
        match = APPROVE_RE.fullmatch(report.normal(comment["body"]).strip())
        if (match and match[1] == current and login(comment["user"]) in config["approvers"]
                and comment["created_at"] == comment["updated_at"]):
            found[comment["node_id"]] = parse_time(comment["created_at"])
    if not found:
        return None
    unedited = api.unedited(list(found)[-100:])  # GitHub accepts at most 100 IDs in one query.
    return max((time for node, time in found.items() if node in unedited), default=None)


def same_problem(left: Item, right: Item) -> bool:
    """Compare two reports for one skill by their explicit link or their words."""
    if not (left.report and right.report and left.report.skill and left.report.skill == right.report.skill):
        return False
    return (left.report.related == right.number or right.report.related == left.number
            or report.similar(left.words, right.words) >= SIMILAR)


def is_covered(item: Item, approval: datetime, state: State) -> bool:
    """Tell if a fix merged after the approval. GitHub times have no fractions, so equal times also count."""
    return any(item.number in fix.reports and fix.merged >= approval for fix in state.fixes)


def decide(item: Item, approval: datetime | None, state: State, config: dict[str, Any]) -> Decision:
    """Only approved text can be in verification, because a fix does not cover text that changed after the merge."""
    if BLOCKED in item.labels:
        status = BLOCKED
    elif approval is None:
        status = PROPOSED
    elif is_covered(item, approval, state):
        status = VERIFYING
    elif VERIFYING in item.labels and state.fixes_since and state.fixes_since > approval:
        status = VERIFYING  # The fix can be older than the pull requests that this run read.
    else:
        status = APPROVED
    problems = item.report.problems if item.report else ["Report format"]
    likely = [(report.similar(item.words, other.words), -number) for number, other in state.items.items()
              if number != item.number and same_problem(item, other)]
    text = f"{item.title}\n{item.body}"
    return Decision(status, problems, [-number for _, number in sorted(likely, reverse=True)[:3]],
                    report.secret_kinds(text))


def status_comment(item: Item, found: Decision) -> str:
    """Write the one status comment from fixed text, section names and issue numbers."""
    heads = {PROPOSED: "waits for an owner decision", APPROVED: "approved for work",
             VERIFYING: "fix merged, outcome check open", BLOCKED: "stopped by an owner"}
    text = report.normal(f"{item.title}\n{item.body}")
    lines = [STATUS_MARK, f"**Feedback status: {heads[found.status]}**", ""]
    if found.secrets:
        lines += [f"- **Possible secret: {', '.join(found.secrets)}.** Revoke it now. Then edit this issue and remove it. "
                  "The edit history keeps the old text, so removal alone is not sufficient."]
    private = report.private_kinds(text)
    if private:
        lines += [f"- **Possible private details: {', '.join(private)}.** This page is public. Edit the issue and remove them."]
    if item.report is None:
        lines += ["- This issue does not use the report format. Edit it to match the format in CONTRIBUTING.md, "
                  "or close it and use an issue form."]
    elif found.problems:
        lines += ["- Edit this issue and correct or complete these sections. Use each heading one time:",
                  *(f"  - {name}" for name in found.problems)]
    else:
        lines += ["- The report is complete."]
    if found.duplicates:
        lines += ["- Similar reports: " + ", ".join(f"#{number}" for number in found.duplicates) + "."]
    if report.hidden_text(text):
        lines += ["- **This issue contains hidden text.** The page does not show it, but an agent can read it. "
                  "Read the source text before you decide."]
    if found.status == PROPOSED and not found.secrets:
        lines += ["", "An owner or a configured maintainer can approve this exact text. Reload the page, read the source text, "
                  "and then send only this line as a new comment:", "", "```text",
                  f"sim-factory approve {report.revision(item.number, item.title, item.body)}", "```"]
    if found.status == APPROVED:
        lines += ["", "If the title or the text changes, the item needs a new approval."]
    return "\n".join(lines)


def create_labels(api: Api, names: set[str], state: State) -> None:
    if names and not state.known_labels:
        state.known_labels = {label["name"].casefold() for label in api.pages("labels", 5)[0]}
    for name in sorted(names):
        if name.casefold() not in state.known_labels:
            color, description = LABELS.get(name, ("5319E7", "Report about this skill"))
            api.write("POST", "labels", {"name": name, "color": color, "description": description})
            state.known_labels.add(name.casefold())


def set_labels(api: Api, item: Item, wanted: set[str], owned: set[str], state: State) -> None:
    """Change only the labels that the loop owns. Remove an approval first, because a later request can fail."""
    for name in sorted((item.labels & owned) - wanted, key=lambda name: (name != APPROVED, name)):
        api.remove_label(item.number, name)
    missing = wanted - item.labels
    create_labels(api, missing, state)
    if missing:
        api.write("POST", f"issues/{item.number}/labels", {"labels": sorted(missing)})


def is_flood(item: Item, state: State, config: dict[str, Any]) -> bool:
    """Compare creation times, so that a delayed run gives the same answer."""
    if item.author in config["approvers"]:
        return False
    if state.issues_since and state.issues_since > item.created - timedelta(days=1):
        return True  # The lists do not contain all reports of that day.
    earlier = [other for other in state.items.values()
               if (other.created, other.number) < (item.created, item.number) and other.author not in config["approvers"]]
    day = sum(o.author == item.author and o.created > item.created - timedelta(days=1) for o in earlier)
    hour = sum(o.created > item.created - timedelta(hours=1) for o in earlier)
    return day >= config["maxReportsPerAuthorPerDay"] or hour >= config["maxReportsPerHour"]


def reconcile(api: Api, config: dict[str, Any], skills: set[str], state: State, number: int,
              limit_flood: bool) -> Decision | None:
    """Read one issue again and make its labels and status comment correct."""
    raw = api.get(f"issues/{number}")
    if not raw or "pull_request" in raw or raw["state"] != "open":
        return None
    item = state.items[number] = make_item(raw, skills)
    if item.author == BOT:
        return None
    comments, more = api.pages(f"issues/{number}/comments", COMMENT_PAGES)
    own = [c for c in comments if login(c["user"]) == BOT and c["body"].startswith(STATUS_MARK)]
    if not own and not is_managed(item, config):
        return None
    if more:
        if APPROVED in item.labels:
            api.remove_label(number, APPROVED)
        raise LoopError(f"#{number} has too many comments; an owner must check it")
    status = own[0] if own else None
    known = status or any(login(c["user"]) in config["approvers"] for c in comments)
    if limit_flood and not known and is_flood(item, state, config):
        print(f"#{number}: the report limit is reached; the weekly review will read this issue")
        return None

    approval = approved_at(api, item, comments, config)
    found = decide(item, approval, state, config)
    skill_labels = {f"skill:{name}" for name in skills}
    wanted = {found.status}
    if item.report and item.report.skill:
        wanted.add(f"skill:{item.report.skill}")
    if item.report and item.report.kind and not item.labels & set(KIND_LABELS.values()):
        wanted.add(KIND_LABELS[item.report.kind])
    if found.problems:
        wanted.add(NEEDS_INFO)
    if found.duplicates:
        wanted.add(DUPLICATE)
    if found.secrets:
        wanted.add(SECRET)
    if found.status in (APPROVED, VERIFYING):
        # The text can change while this run reads the comments.
        fresh = api.get(f"issues/{number}")
        if not fresh or report.revision(number, fresh["title"], fresh.get("body")) != report.revision(
                number, item.title, item.body):
            if APPROVED in item.labels:
                api.remove_label(number, APPROVED)
            raise LoopError(f"#{number} changed during the run; its next triage run will read the new text")
    set_labels(api, item, wanted, {PROPOSED, APPROVED, VERIFYING, NEEDS_INFO, DUPLICATE, SECRET} | skill_labels, state)
    text = status_comment(item, found)
    if status is None:
        api.write("POST", f"issues/{number}/comments", {"body": text})
    elif status["body"] != text:
        api.write("PATCH", f"issues/comments/{status['id']}", {"body": text})
    # Triage and the weekly review can each write a first comment at the same time.
    for extra in own[1:]:
        api.write("PATCH", f"issues/comments/{extra['id']}", {"body": REPLACED})
    # Record the approval last, so that a failed check never counts as approved.
    if approval:
        state.approved.add(number)
    return found


def check_closed(api: Api, config: dict[str, Any], state: State, number: int) -> None:
    """Record a closed report if an approver approved its current text and a fix covers it. Write nothing."""
    item = state.items[number]
    comments, more = api.pages(f"issues/{number}/comments", COMMENT_PAGES)
    approval = None if more else approved_at(api, item, comments, config)
    # Read the text again after all other checks, because its author can still edit it.
    fresh = api.get(f"issues/{number}")
    if more or not fresh or report.revision(number, fresh["title"], fresh.get("body")) != report.revision(
            number, item.title, item.body):
        raise LoopError(f"#{number} could not be checked")
    blocked = BLOCKED in {label["name"] for label in fresh["labels"]}  # This label withdraws an approval.
    if approval and not blocked and is_covered(item, approval, state):
        state.approved.add(number)


def triage(api: Api, config: dict[str, Any], skills: set[str], number: int, urgent: bool = False) -> None:
    """Keep the last requests of the hour for approvals. Visitors can start many runs with edits."""
    if not urgent and api.remaining() < TRIAGE_RESERVE:
        print(f"#{number}: the request quota is low; the weekly review will read this issue")
        return
    reconcile(api, config, skills, read_state(api, skills), number, limit_flood=True)
