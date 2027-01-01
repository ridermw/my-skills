"""Prepare the weekly review. It proposes work and shows outcomes. It does not approve, build or close."""

from __future__ import annotations

from datetime import datetime, timedelta
import random
from typing import Any
from urllib.parse import quote

from . import loop, report
from .github_api import Api, ApiError

REVIEW_MARK = "<!-- my-skills-feedback-review:v1 -->"
TITLE = "Weekly feedback review"
SWEEP_LIMIT, OUTCOME_WINDOW_DAYS = 100, 90
REQUEST_RESERVE = 100  # More than one issue and the tracking issue can use.
TRIAGE_TIME = timedelta(minutes=10)  # Longer than the time limit of a triage job.
MAX_CANDIDATES, MAX_ROWS, MAX_LINKS = 10, 20, 10
SEVERITY_NAMES = {0: "not given", **{value: name for name, value in report.SEVERITIES.items()}}


def links(numbers: list[int]) -> str:
    text = ", ".join(f"#{number}" for number in numbers[:MAX_LINKS])
    return text + (f" and {len(numbers) - MAX_LINKS} more" if len(numbers) > MAX_LINKS else "")


def table(header: list[str], rows: list[list[str]], limit: int, empty: str) -> list[str]:
    if not rows:
        return [empty]
    lines = ["| " + " | ".join(cells) + " |" for cells in [header, ["---"] * len(header), *rows[:limit]]]
    return lines + (["", f"{len(rows) - limit} more items are not shown."] if len(rows) > limit else [])


def groups(items: list[loop.Item]) -> list[list[loop.Item]]:
    """Join reports about the same problem. Each item goes into one group."""
    parent = list(range(len(items)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for right in range(len(items)):
        for left in range(right):
            if root(left) != root(right) and loop.same_problem(items[left], items[right]):
                parent[root(right)] = root(left)
    found: dict[int, list[loop.Item]] = {}
    for index, item in enumerate(items):
        found.setdefault(root(index), []).append(item)
    return list(found.values())


def reporter(item: loop.Item, config: dict[str, Any]) -> tuple[str, str | None]:
    """Count accounts. Only an approver can separate reports by Source ID, because anyone can invent an ID."""
    return item.author, item.report.source_id if item.author in config["approvers"] else None


def candidates(state: loop.State, status: dict[int, str], config: dict[str, Any]) -> list[list[str]]:
    usable = sorted((i for i in state.items.values() if i.report and i.report.skill
                     and (i.state == "open" or i.reason == "duplicate")), key=lambda i: i.number)
    # Compare each report directly with approved work. A link in another report must not hide it.
    decided = [i for i in usable if status.get(i.number) in (loop.APPROVED, loop.BLOCKED)]
    unchecked = [i for i in usable if i.number not in status and i.labels & {loop.APPROVED, loop.BLOCKED}]
    usable = [i for i in usable if i not in decided and i not in unchecked and not any(loop.same_problem(i, d) for d in decided)]
    ranked = []
    for group in groups(usable):
        waiting = [i for i in group if status.get(i.number) != loop.VERIFYING]
        opened = [i for i in waiting if i.state == "open"]
        if not opened:
            continue
        reporters = len({reporter(i, config) for i in waiting})
        severity = max(i.report.severity for i in waiting)
        numbers = [i.number for i in opened] + [i.number for i in waiting if i.state != "open"]
        complete = "yes" if any(not i.report.problems for i in opened) else "no"
        latest = max(i.created for i in waiting)
        ranked.append(((-reporters, -severity, opened[0].number), [
            links(numbers), opened[0].report.skill, str(reporters), SEVERITY_NAMES[severity], complete,
            f"{latest:%Y-%m-%d}"]))
    return [[str(place), *row] for place, (_, row) in enumerate(sorted(ranked), 1)]


def stale(state: loop.State, status: dict[int, str], config: dict[str, Any], now: datetime) -> list[list[str]]:
    reasons = {loop.APPROVED: "Approved, but no fix is merged", loop.PROPOSED: "Waits for a decision or for facts",
               loop.BLOCKED: "Stopped by an owner"}
    limit = now - timedelta(days=config["staleDays"])
    old = sorted((i for i in state.items.values() if status.get(i.number) in reasons and i.updated < limit),
                 key=lambda i: (i.updated, i.number))
    return [[f"#{i.number}", reasons[status[i.number]], f"{i.updated:%Y-%m-%d}"] for i in old]


def outcomes(state: loop.State, status: dict[int, str], config: dict[str, Any], now: datetime) -> list[list[str]]:
    rows = []
    for item in sorted(state.items.values(), key=lambda i: i.number):
        fixes = [fix for fix in state.fixes if item.number in fix.reports and fix.merged > item.created]
        verifying = status.get(item.number) == loop.VERIFYING
        if not item.report or (item.state == "open" and not verifying):
            continue
        if not fixes:
            if verifying:
                rows.append([f"#{item.number}", "not found", "missing", "Not known. The fix is too old to read"])
            continue
        fix = max(fixes, key=lambda f: f.merged)
        days = (now - fix.merged).days
        if item.state != "open" and days > OUTCOME_WINDOW_DAYS:
            continue
        again = sorted(other.number for other in state.items.values() if other.number != item.number
                       and other.created > fix.merged and loop.same_problem(item, other))
        if again:
            result = f"**Reported again: {links(again)}.** Check the version in the new report"
        elif state.complete_since and state.complete_since > fix.merged:
            result = "Not known, because the review could not read all reports. See Limits"
        elif days < config["outcomeDays"]:
            result = f"No new report. Waits: {days} of {config['outcomeDays']} days"
        elif not fix.test:
            result = f"No new report in {days} days. Add a `Regression-test:` line to the pull request"
        else:
            result = f"No new report in {days} days. " + (
                "An owner can close it with this result" if item.state == "open" else "Closed")
        rows.append([f"#{item.number}", f"#{fix.number}", f"`{fix.test}`" if fix.test else "missing", result])
    return rows


def page(state: loop.State, status: dict[int, str], notes: list[str], config: dict[str, Any], now: datetime) -> str:
    return "\n".join([
        REVIEW_MARK, f"Updated {now:%Y-%m-%d}. This page proposes work. An owner decides.", "",
        "## Top candidates", "Order: separate reporters, then highest severity. Reporters give the severity, and one person "
        "can have more than one account. Read the reports before you decide.", "",
        *table(["Rank", "Reports", "Skill", "Separate reporters", "Highest severity", "Complete report", "Latest"],
               candidates(state, status, config), MAX_CANDIDATES, "There are no candidates."), "",
        "## Outcome of merged fixes", "",
        *table(["Report", "Fix", "Regression test", "Result"], outcomes(state, status, config, now), MAX_ROWS,
               "There are no fixes to check."), "",
        "## Stale items", "",
        *table(["Issue", "Reason", "Last change"], stale(state, status, config, now), MAX_ROWS,
               "There are no stale items."), "",
        "## Limits", "", *([f"- {note}" for note in notes] or ["The review read all open issues."]), ""])


def weekly(api: Api, config: dict[str, Any], skills: set[str], tests: set[str], now: datetime) -> int:
    """Repair missed triage, then update the one tracking issue. Return the number of issues that failed."""
    state = loop.read_state(api, skills, tests)
    waiting = [i for i in state.items.values() if i.state == "open" and loop.is_managed(i, config)]
    # Check approvals first, then new issues, so that a flood cannot hide a withdrawn approval.
    # The random order lets repeated reviews reach each issue when one run cannot check them all.
    random.shuffle(waiting)
    waiting.sort(key=lambda i: (loop.APPROVED not in i.labels, loop.PROPOSED in i.labels))
    # A triage run can be active for an issue that changed now. Two writers could make two comments.
    settled = [i for i in waiting if i.updated < now - TRIAGE_TIME]
    status = {i.number: name for i in waiting for name in (loop.VERIFYING, loop.BLOCKED) if name in i.labels}
    failed: list[int] = []
    checked = 0
    for item in settled[:SWEEP_LIMIT]:
        if api.remaining() < REQUEST_RESERVE:
            break
        checked += 1
        try:
            found = loop.reconcile(api, config, skills, state, item.number, limit_flood=False)
        except (ApiError, loop.LoopError):
            failed.append(item.number)
            status.pop(item.number, None)
            continue
        if found:
            status[item.number] = found.status
    notes = []
    if failed:
        notes.append(f"The review could not check {links(sorted(failed))}.")
    if len(settled) > checked:
        notes.append(f"{len(settled) - checked} open issues were not checked. Start the review again after one hour.")
    if state.more_open:
        notes.append("There are more open issues than the review can read.")
    if state.complete_since:
        notes.append(f"The review has complete data only since {state.complete_since:%Y-%m-%d}.")

    text = page(state, status, notes, config, now)
    found, _ = api.pages(f"issues?state=all&creator={quote(loop.BOT)}&labels=tracking-only&sort=created&direction=asc", 1)
    current = next((raw for raw in found if loop.login(raw["user"]) == loop.BOT
                    and (raw.get("body") or "").startswith(REVIEW_MARK)), None)
    if current is None:
        loop.create_labels(api, {"tracking-only"}, state)
        api.write("POST", "issues", {"title": TITLE, "body": text, "labels": ["tracking-only"]})
    elif report.normal(current["body"]) != text:
        api.write("PATCH", f"issues/{current['number']}", {"body": text})
    return len(failed)
