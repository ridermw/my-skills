"""Read issues and pull requests with the gh CLI. This module never writes to GitHub."""

from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable

from factory_git import is_local_remote, remote_url
from factory_queue import FactoryError

TIMEOUT = 90
TOKEN_NAMES = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
URL_RE = re.compile(r"(https?|ssh|git)://(?:[^@/]+@)?([^/:]+)(?::(\d+))?/([^/]+/[^/]+?)(?:\.git)?/?")
WEB_PORTS = {"https": "443", "http": "80"}
SCP_RE = re.compile(r"(?:[^@/:]+@)?([^/:]+):([^/]+/[^/]+?)(?:\.git)?/?")
APPROVE_RE = re.compile(r"\s*sim-factory approve ([0-9a-f]{64})\s*")

BLOCKED_BY = "blockedBy(first:50){pageInfo{hasNextPage} nodes{number repository{nameWithOwner}}}"
QUEUE_QUERY = """query($owner:String!,$name:String!,$after:String,$comments:Boolean!){
 repository(owner:$owner,name:$name){viewerPermission
  issues(first:50,after:$after,orderBy:{field:CREATED_AT,direction:ASC}){pageInfo{hasNextPage endCursor}
   nodes{number title body state stateReason lastEditedAt
    labels(first:100){pageInfo{hasNextPage} nodes{name}}
    assignees(first:20){nodes{login}}
    """ + BLOCKED_BY + """
    closedByPullRequestsReferences(first:50,includeClosedPrs:true){pageInfo{hasNextPage}
     nodes{number state mergedAt baseRefName headRefName repository{nameWithOwner}}}
    labeled:timelineItems(last:100,itemTypes:[LABELED_EVENT]){
     nodes{... on LabeledEvent{createdAt actor{login} label{name}}}}
    renamed:timelineItems(last:1,itemTypes:[RENAMED_TITLE_EVENT]){nodes{... on RenamedTitleEvent{createdAt}}}
    comments(last:100) @include(if:$comments){nodes{author{login} body createdAt lastEditedAt}}}}}}"""
LINK_QUERY = """query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){
 pullRequests(first:100,after:$after){pageInfo{hasNextPage endCursor}
  nodes{number state mergedAt baseRefName headRefName body}}}}"""
MILESTONE_QUERY = """query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){
 milestones(first:100,after:$after){pageInfo{hasNextPage endCursor}
  nodes{number title state dueOn open:issues(states:OPEN){totalCount} closed:issues(states:CLOSED){totalCount}}}}}"""
OPEN_PULLS_QUERY = """query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){
 pullRequests(states:OPEN,first:50,after:$after){pageInfo{hasNextPage endCursor}
  nodes{number title state isDraft body author{login} headRefOid headRefName isCrossRepository baseRefName
   mergeable mergeStateStatus reviewDecision statusCheckRollup{state}
   reviewThreads(first:100){pageInfo{hasNextPage} nodes{isResolved}}
   latestOpinionatedReviews(first:50){pageInfo{hasNextPage} nodes{state}}
   closingIssuesReferences(first:50){nodes{number repository{nameWithOwner}}}}}}}"""
SETUP_QUERY = """query($owner:String!,$name:String!,$file:String!){repository(owner:$owner,name:$name){
 defaultBranchRef{name} object(expression:$file){... on Blob{text}}}}"""
PULL_QUERY = """query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,name:$name){
 pullRequest(number:$number){number state isDraft body author{login} headRefOid headRefName isCrossRepository
  baseRefName mergeable mergeStateStatus statusCheckRollup{state}
  reviewThreads(first:100){pageInfo{hasNextPage} nodes{isResolved}}
  reviews(first:100,after:$after){pageInfo{hasNextPage endCursor} nodes{author{login} state commit{oid}}}
  closingIssuesReferences(first:50){nodes{number repository{nameWithOwner}}}}}}"""


def parse_remote(url: str) -> tuple[str, str] | None:
    """Return the host and repository. A web port is part of the host. An SSH port is only the transport."""
    match = URL_RE.fullmatch(url)
    if match:
        scheme, host, port, repo = match.groups()
        other_service = scheme in WEB_PORTS and port and port != WEB_PORTS[scheme]
        return (f"{host}:{port}" if other_service else host), repo
    match = SCP_RE.fullmatch(url)
    return (match[1], match[2]) if match else None


def check_remote(repo: Path, config: dict[str, Any]) -> None:
    """Make sure that Git and gh use the same repository. A mismatch would claim work in the wrong place."""
    name = config["remote"]
    if is_local_remote(repo, name):
        raise FactoryError(f"remote {name} is a local path, so there is no GitHub queue. Use --queue FILE")
    for push in (False, True):
        url = remote_url(repo, name, push=push)
        found = parse_remote(url)
        host = re.sub(r":443$", "", config["host"])
        if not url.startswith(("https://", "http://")):
            host = host.partition(":")[0]
        if found is None:
            raise FactoryError(f"remote {name} is not a GitHub URL that this tool can read")
        if found[0].casefold() != host.casefold():
            raise FactoryError(f"remote {name} uses host {found[0]}, but the config has host {config['host']}")
        if found[1].casefold() != config["repo"].casefold():
            raise FactoryError(f"remote {name} is repository {found[1]}, but the config has {config['repo']}")


def run_gh(args: list[str], data: str | None) -> subprocess.CompletedProcess:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    try:
        return subprocess.run(["gh", *args], input=data, env=env, text=True, encoding="utf-8",
                              capture_output=True, timeout=TIMEOUT)
    except FileNotFoundError as exc:
        raise FactoryError("The gh CLI is not on PATH. Install it from https://cli.github.com") from exc
    except subprocess.TimeoutExpired as exc:
        raise FactoryError(f"gh did not answer in {TIMEOUT} seconds") from exc


def read_login(host: str) -> str:
    result = run_gh(["api", "--hostname", host, "--method", "GET", "user", "--jq", ".login"], None)
    if result.returncode:
        raise FactoryError(f"gh cannot read the account on {host}. Give --account, or run: "
                           f"gh auth login --hostname {host}")
    return result.stdout.strip()


class QueryError(FactoryError):
    def __init__(self, message: str, details: list[str]):
        super().__init__(message)
        self.details = details


class GitHub:
    def __init__(self, config: dict[str, Any],
                 run: Callable[[list[str], str | None], subprocess.CompletedProcess] = run_gh):
        self.config, self.run = config, run
        self.owner, self.name = config["repo"].split("/")

    def _get(self, path: str) -> tuple[str | None, Any]:
        """Return the server time and the answer."""
        result = self.run(["api", "--hostname", self.config["host"], "--method", "GET", "-i", path], None)
        if result.returncode:
            raise FactoryError((result.stderr or result.stdout).strip()[-500:] or "gh failed")
        head, _, body = result.stdout.replace("\r\n", "\n").partition("\n\n")
        date = re.search(r"^date: (.*)$", head, re.M | re.I)
        return date[1] if date else None, json.loads(body)

    def _query(self, query: str, **variables: Any) -> dict[str, Any]:
        text = json.dumps({"query": query, "variables": {"owner": self.owner, "name": self.name, **variables}})
        result = self.run(["api", "--hostname", self.config["host"], "graphql", "--input", "-"], text)
        try:
            answer = json.loads(result.stdout)
        except ValueError:
            answer = {}
        if result.returncode or answer.get("errors") or not (answer.get("data") or {}).get("repository"):
            details = [str(e.get("message", "")) for e in answer.get("errors") or []]
            detail = "; ".join(details) or result.stderr.strip() or "the repository is not visible to this account"
            raise QueryError(f"Cannot read {self.config['repo']} on {self.config['host']}: {detail[-500:]}", details)
        return answer["data"]["repository"]

    def check_account(self, now: datetime) -> dict[str, Any]:
        """Check the login and the clock before any other request."""
        host, wanted = self.config["host"], self.config["account"]
        names = [name for name in TOKEN_NAMES if os.environ.get(name)]
        hint = f" {', '.join(names)} is set and replaces the stored login." if names else ""
        try:
            date, user = self._get("user")
        except FactoryError as exc:
            raise FactoryError(f"gh cannot use {host}: {exc}.{hint} Run: gh auth login --hostname {host}") from exc
        login = user["login"]
        if login.casefold() != wanted.casefold():
            raise FactoryError(f"gh uses account {login} on {host}, but the config has {wanted}.{hint} "
                               f"Run: gh auth switch --hostname {host} --user {wanted}")
        try:
            skew = abs((parsedate_to_datetime(date) - now).total_seconds())
        except (TypeError, ValueError) as exc:
            raise FactoryError(f"{host} did not report its time, so the clock could not be checked") from exc
        self.check_clock(skew)
        return {"login": login, "skew": skew}

    def check_clock(self, skew: float) -> str:
        if skew > self.config["clockSkewSeconds"]:
            raise FactoryError(f"The clock of this computer differs from {self.config['host']} by {skew:.0f} seconds. "
                               "Correct it, because claims expire by time.")
        return f"differs by {skew:.0f} seconds"

    def actions_state(self) -> str:
        """Read if Actions is on. Only an administrator can see this, so it is information and not a check."""
        try:
            return "enabled" if self._get(f"repos/{self.config['repo']}/actions/permissions")[1]["enabled"] \
                else "disabled"
        except (FactoryError, KeyError, TypeError, ValueError):
            return "unknown"

    def _links(self, body: str | None) -> list[int]:
        """Read `Keyword: #12` lines. They link an issue that must stay open after the merge."""
        keyword = self.config["linkKeyword"]
        if not keyword:
            return []
        pattern = rf"^{re.escape(keyword)}:[ \t]*#([1-9]\d*)[ \t]*$"
        return [int(n) for n in re.findall(pattern, (body or "").replace("\r\n", "\n"), re.M)]

    def _add_links(self, issues: dict[int, dict[str, Any]]) -> None:
        after, more = None, bool(self.config["linkKeyword"])
        while more:
            page = self._query(LINK_QUERY, after=after)["pullRequests"]
            for raw in page["nodes"]:
                for number in self._links(raw["body"]):
                    known = issues.get(number, {"pullRequests": []})["pullRequests"]
                    if raw["number"] not in [p["number"] for p in known]:
                        known.append(self._pull(raw, raw["baseRefName"]))
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"].get("endCursor")

    @staticmethod
    def _pull(raw: dict[str, Any], base: str) -> dict[str, Any]:
        return {"number": raw["number"], "state": raw["state"], "head": raw["headRefName"], "base": base,
                "mergedAt": raw.get("mergedAt")}

    def read_queue(self) -> dict[str, Any]:
        issues, after, query = [], None, QUEUE_QUERY
        comments = self.config["approvalRule"] == "comment"
        while True:
            try:
                page = self._query(query, after=after, comments=comments)
            except QueryError as exc:
                absent = exc.details and all(d.startswith("Field 'blockedBy' doesn't exist") for d in exc.details)
                if not absent or query is not QUEUE_QUERY:
                    raise
                query = QUEUE_QUERY.replace(BLOCKED_BY, "")  # This server has no issue dependencies.
                continue
            issues += page["issues"]["nodes"]
            info = page["issues"]["pageInfo"]
            if not info["hasNextPage"]:
                break
            after = info["endCursor"]
        write = {"ADMIN": True, "MAINTAIN": True, "WRITE": True, "TRIAGE": False, "READ": False}
        complete = not any(raw.get(field, {}).get("pageInfo", {}).get("hasNextPage") for raw in issues
                           for field in ("labels", "blockedBy", "closedByPullRequestsReferences"))
        found = {raw["number"]: self._issue(raw) for raw in issues}
        self._add_links(found)
        return {"schema": 1, "repo": self.config["repo"], "complete": complete,
                "permissions": {"write": write.get(page["viewerPermission"])},
                "issues": list(found.values()), "pulls": []}

    def read_setup(self, file: str) -> tuple[str | None, str | None]:
        """Return the default branch and the text of one file on it."""
        found = self._query(SETUP_QUERY, file=f"HEAD:{file}")
        return (found["defaultBranchRef"] or {}).get("name"), (found["object"] or {}).get("text")

    def _pages(self, query: str, field: str) -> list[dict[str, Any]]:
        found, after, more = [], None, True
        while more:
            page = self._query(query, after=after)[field]
            found += page["nodes"]
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"].get("endCursor")
        return found

    def read_milestones(self) -> list[dict[str, Any]]:
        return [{**{key: raw[key] for key in ("number", "title", "state", "dueOn")},
                 "open": raw["open"]["totalCount"], "closed": raw["closed"]["totalCount"]}
                for raw in self._pages(MILESTONE_QUERY, "milestones")]

    def read_open_pulls(self, wait: Callable[[float], None] = time.sleep) -> list[dict[str, Any]]:
        """Read all open pull requests. GitHub calculates conflicts after the first question, so ask again one time."""
        found = self._pages(OPEN_PULLS_QUERY, "pullRequests")
        if any("UNKNOWN" in (raw["mergeable"], raw["mergeStateStatus"]) for raw in found):
            wait(3)
            found = self._pages(OPEN_PULLS_QUERY, "pullRequests")
        pulls = []
        for raw in found:
            opinions = raw["latestOpinionatedReviews"]
            against = any(n["state"] == "CHANGES_REQUESTED" for n in opinions["nodes"])
            pulls.append({
                **self._pull_facts(raw), "title": raw["title"], "reviewDecision": raw["reviewDecision"],
                "changesRequested": True if against else None if opinions["pageInfo"]["hasNextPage"] else False})
        return pulls

    def _here(self, item: dict[str, Any]) -> bool:
        return item["repository"]["nameWithOwner"].casefold() == self.config["repo"].casefold()

    def _issue(self, raw: dict[str, Any]) -> dict[str, Any]:
        label = self.config["labels"]["approved"]
        events = [e for e in raw["labeled"]["nodes"] if e and e["label"]["name"] == label]
        newest = events[-1] if events else None  # GitHub returns the timeline in time order.
        edits = [t for t in [raw["lastEditedAt"], *(e["createdAt"] for e in raw["renamed"]["nodes"])] if t]
        # A person with write access can edit a comment of an approver, so an edited comment is not approval.
        approvals = [{"actor": (c["author"] or {}).get("login"), "revision": APPROVE_RE.fullmatch(c["body"])[1],
                      "at": c["createdAt"]}
                     for c in (raw.get("comments") or {"nodes": []})["nodes"]
                     if c["lastEditedAt"] is None and APPROVE_RE.fullmatch(c["body"])]
        return {
            "number": raw["number"], "title": raw["title"], "body": raw["body"], "state": raw["state"],
            "stateReason": raw["stateReason"], "labels": [n["name"] for n in raw["labels"]["nodes"]],
            "assignees": [n["login"] for n in raw["assignees"]["nodes"]], "editedAt": max(edits, default=None),
            "approval": {"actor": (newest["actor"] or {}).get("login"), "at": newest["createdAt"]} if newest else None,
            "approvedRevisions": approvals,
            "blockedBy": [n["number"] if self._here(n) else f"{n['repository']['nameWithOwner']}#{n['number']}"
                          for n in raw.get("blockedBy", {"nodes": []})["nodes"]],
            "pullRequests": [self._pull(n, n["baseRefName"] if self._here(n)
                                        else f"{n['repository']['nameWithOwner']}:{n['baseRefName']}")
                             for n in raw["closedByPullRequestsReferences"]["nodes"]],
        }

    def read_pull(self, number: int) -> dict[str, Any]:
        raw = self._query(PULL_QUERY, number=number)["pullRequest"]
        if raw is None:
            raise FactoryError(f"Pull request #{number} does not exist in {self.config['repo']}")
        opinions, page = list(raw["reviews"]["nodes"]), raw["reviews"]["pageInfo"]
        while page["hasNextPage"]:
            raw = self._query(PULL_QUERY, number=number, after=page["endCursor"])["pullRequest"]  # Newer facts.
            opinions, page = opinions + raw["reviews"]["nodes"], raw["reviews"]["pageInfo"]
        return {
            **self._pull_facts(raw),
            "reviews": [{"author": (n["author"] or {}).get("login"), "state": n["state"],
                         "commit": (n["commit"] or {}).get("oid")} for n in opinions],
        }

    def _pull_facts(self, raw: dict[str, Any]) -> dict[str, Any]:
        threads = raw["reviewThreads"]
        unresolved = sum(not n["isResolved"] for n in threads["nodes"])
        return {
            "number": raw["number"], "state": raw["state"], "isDraft": raw["isDraft"],
            "author": (raw["author"] or {}).get("login"), "headCommit": raw["headRefOid"],
            "headBranch": raw["headRefName"], "crossRepo": raw["isCrossRepository"],
            "baseBranch": raw["baseRefName"], "mergeable": raw["mergeable"],
            "mergeState": raw.get("mergeStateStatus"), "knownThreads": unresolved,
            "unresolvedThreads": None if threads["pageInfo"]["hasNextPage"] else unresolved,
            "checks": (raw["statusCheckRollup"] or {}).get("state"),
            "closes": [*(n["number"] for n in raw["closingIssuesReferences"]["nodes"] if self._here(n)),
                       *self._links(raw.get("body"))],
        }
