"""The optional GitHub Project. It shows the claims to people. Git stays the only record of ownership.

This is the only module that writes to GitHub through the API. It adds labels, one project with its columns and
views, and it changes the status of open issues. It never removes, renames or replaces content of a person.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any, Callable

import factory_queue as queue
from factory_claims import Refused
from factory_github import TOKEN_NAMES, GitHub, QueryError
from factory_queue import FactoryError, parse_time, status_key

ROLES = ("backlog", "ready", "inProgress", "inReview", "done")
COLORS = dict(zip(ROLES, ("GRAY", "GREEN", "YELLOW", "BLUE", "PURPLE")))
ABOUT = dict(zip(ROLES, ("Nobody planned this yet", "Planned. This is not an approval", "A worker has a claim",
                         "A person must review and merge", "Complete")))
LABEL_COLORS = {"approved": "0e8a16", "stop": "d93f0b", "tracking": "c5def5", "pause": "b60205", "priority": "fbca04",
                "humanGates": "5319e7"}
NO_ACCESS = {"INSUFFICIENT_SCOPES", "FORBIDDEN"}
SYNC = "Sync with issue status"
TRY_AGAIN = "The claim is correct. Run sync --apply to try the card again."
README = """sim-factory keeps this board for {repo}.

- A card shows the work. The claims in Git decide who owns it.
- A move to {ready} is a plan. It is not an approval. Approve the issue itself.
"""

FIELDS = """fields(first:100){nodes{... on ProjectV2FieldCommon{name dataType} ... on ProjectV2Field{id databaseId}
 ... on ProjectV2SingleSelectField{id databaseId options{id name color description}}}}"""
PARTS = f"""id number title closed readme url viewerCanUpdate repositories(first:100){{nodes{{nameWithOwner}}}}
 views(first:100){{nodes{{id name layout filter}}}} {FIELDS}"""
OWNER = "repositoryOwner(login:$login){__typename id ... on User{databaseId} ... on Organization{databaseId} "
PROJECT_QUERY = "query($login:String!,$project:Int!){" + OWNER + \
    "... on ProjectV2Owner{projectV2(number:$project){" + PARTS + "}}}}"
SEARCH_QUERY = "query($login:String!,$title:String!,$after:String){" + OWNER + \
    "... on ProjectV2Owner{projectsV2(first:100,after:$after,query:$title){pageInfo{hasNextPage endCursor}" \
    " nodes{number title closed readme url}}}}}"
LABEL_QUERY = """query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){id
 labels(first:100,after:$after){pageInfo{hasNextPage endCursor} nodes{name}}}}"""
STATUS_QUERY = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
 planningStatuses(first:50){nodes{id name}} issue(number:$number){id state status{name}}}}"""
ISSUE_QUERY = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
 issue(number:$number){id state}}}"""
CARD_QUERY = """query($owner:String!,$name:String!,$number:Int!,$login:String!,$project:Int!){
 repository(owner:$owner,name:$name){issue(number:$number){id projectItems(first:100){nodes{id project{id}
  fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}
 repositoryOwner(login:$login){... on ProjectV2Owner{projectV2(number:$project){id
  field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name}}}}}}}"""
ITEMS_QUERY = """query($login:String!,$project:Int!,$after:String){repositoryOwner(login:$login){
 ... on ProjectV2Owner{projectV2(number:$project){items(first:100,after:$after){pageInfo{hasNextPage endCursor}
  nodes{content{... on Issue{number repository{nameWithOwner}}}}}}}}}"""


def _word(name: str) -> str:
    return name if name.replace("-", "").isalnum() else f'"{name}"'


def _always(now: str | None) -> bool:
    """A new claim moves its card from each column."""
    return True


class Project:
    def __init__(self, reader: GitHub, config: dict[str, Any]):
        self.reader, self.config = reader, config
        found = config["project"] or queue.check_config({**config, "project": {}})["project"]
        self.number, self.names = found["number"], found["statuses"]
        self.login, self.repo = found["owner"] or reader.owner, config["repo"]

    # Requests -------------------------------------------------------------------------------------------------

    def _read(self, query: str, **values: Any) -> dict[str, Any]:
        known = {"login": self.login, "owner": self.reader.owner, "name": self.reader.name, **values}
        return self.reader.graphql(query, {k: v for k, v in known.items() if f"${k}:" in query})

    def _change(self, name: str, result: str, /, **values: Any) -> dict[str, Any]:
        text = "mutation($input:%sInput!){ %s(input:$input){%s} }" % (name[0].upper() + name[1:], name, result)
        return self.reader.graphql(text, {"input": values})[name]

    def _post(self, path: str, value: dict[str, Any]) -> None:
        result = self.reader.run(["api", "--hostname", self.config["host"], "--method", "POST", path, "--input", "-"],
                                 json.dumps(value))
        if result.returncode:
            raise FactoryError(f"GitHub refused {path}: {(result.stderr or result.stdout).strip()[-300:]}")

    def scope_help(self) -> str:
        token = next((name for name in TOKEN_NAMES if os.environ.get(name)), None)
        other = f" {token} is set and replaces the stored login, so give that token the scope." if token else ""
        return f"Run: gh auth refresh --hostname {self.config['host']} --scopes project.{other}"

    def _owner(self, query: str, **values: Any) -> dict[str, Any]:
        try:
            return self._read(query, **values)["repositoryOwner"] or {}
        except QueryError as exc:
            if exc.kinds & NO_ACCESS:
                raise QueryError(f"This login cannot use projects of {self.login}. {self.scope_help()}", [],
                                 exc.kinds) from exc
            if "NOT_FOUND" in exc.kinds:
                return {}
            raise

    def read(self) -> dict[str, Any]:
        """Read the project, and refuse one that this command cannot use."""
        owner = self._owner(PROJECT_QUERY, project=self.number)
        found = owner.get("projectV2")
        if not found:
            raise FactoryError(f"Project {self.number} of {self.login} does not exist, or this login cannot see it")
        if found["closed"]:
            raise FactoryError(f"Project {self.number} of {self.login} is closed")
        if not found["viewerCanUpdate"]:
            raise FactoryError(f"This login cannot change project {self.number} of {self.login}")
        fields = {f["name"]: f for f in found["fields"]["nodes"] if f}
        status = fields.get("Status", {})
        if status.get("dataType") != "SINGLE_SELECT":
            raise FactoryError(f"Project {self.number} has no single select field with the name Status")
        return {**found, "status": status, "milestone": fields.get("Milestone"),
                "person": owner["__typename"] == "User", "ownerNumber": owner["databaseId"]}

    # Setup ----------------------------------------------------------------------------------------------------

    def _labels(self) -> tuple[str, dict[str, str]]:
        """Return the repository ID, and the labels of the config that do not exist with their colors."""
        known, after, more = set(), None, True
        while more:
            found = self._read(LABEL_QUERY, after=after)["repository"]
            known |= {n["name"].casefold() for n in found["labels"]["nodes"]}
            more, after = found["labels"]["pageInfo"]["hasNextPage"], found["labels"]["pageInfo"].get("endCursor")
        absent: dict[str, str] = {}
        for field, color in LABEL_COLORS.items():
            value = self.config["labels"][field]
            for name in value if isinstance(value, list) else [value]:
                if name.casefold() not in known | {n.casefold() for n in absent}:
                    absent[name] = color
        return found["id"], absent

    def _find(self, title: str) -> tuple[str, int | None]:
        """Return the owner ID, and a project that an earlier run of this command made for this repository."""
        same, after, more = [], None, True
        while more:
            owner = self._owner(SEARCH_QUERY, title=title, after=after)
            if not owner:
                raise FactoryError(f"{self.login} does not exist on {self.config['host']}")
            page = owner["projectsV2"]
            same += [p for p in page["nodes"] if p and status_key(p["title"]) == status_key(title)]
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"].get("endCursor")
        mark = README.partition("\n")[0].format(repo=self.repo)
        mine = [p for p in same if not p["closed"] and (p["readme"] or "").splitlines()[:1] == [mark]]
        if len(mine) == 1:
            return owner["id"], mine[0]["number"]
        if same:
            listed = ", ".join(f"{p['number']} ({p['url']}{', closed' if p['closed'] else ''})" for p in same)
            raise Refused("project_exists", f"{self.login} has a project with the name {title}: {listed}. To use it, "
                          f"give --project {same[0]['number']}. Open it first if it is closed. To make a new one, "
                          "give another --title")
        return owner["id"], None

    def _views(self) -> dict[str, dict[str, str]]:
        wait = ",".join(_word(self.names[role]) for role in ("backlog", "inReview"))
        return {"Board": {"layout": "board", "filter": "is:issue is:open"},
                "Milestones": {"layout": "table", "filter": "is:issue is:open"},
                "Needs you": {"layout": "table", "filter": f"is:issue is:open status:{wait}"},
                "Done": {"layout": "table", "filter": "is:issue is:closed reason:completed"}}

    def absent(self, found: dict[str, Any]) -> tuple[list[str], list[str]]:
        """Return the roles without a column, and the names of the absent views."""
        columns = {status_key(o["name"]) for o in found["status"]["options"]}
        views = {status_key(v["name"]) for v in found["views"]["nodes"]}
        return ([role for role in ROLES if status_key(self.names[role]) not in columns],
                [name for name in self._views() if status_key(name) not in views])

    def _linked(self, found: dict[str, Any]) -> bool:
        return self.repo.casefold() in {r["nameWithOwner"].casefold() for r in found["repositories"]["nodes"]}

    def _steps(self, found: dict[str, Any]) -> dict[str, list[str]]:
        roles, views = self.absent(found)
        return {"link project": [] if self._linked(found) else [self.repo],
                "add columns": [self.names[role] for role in roles], "add views": views}

    def _add_columns(self, found: dict[str, Any], roles: list[str]) -> None:
        """GitHub replaces the complete list, so send each existing column with its ID and its text.

        GitHub has no conditional update for this list. The caller must read it directly before this call.
        """
        options = [{k: o[k] for k in ("id", "name", "color", "description")} for o in found["status"]["options"]]
        for role in roles:
            later = {status_key(self.names[r]) for r in ROLES[ROLES.index(role) + 1:]}
            place = next((i for i, o in enumerate(options) if status_key(o["name"]) in later), len(options))
            options.insert(place, {"name": self.names[role], "color": COLORS[role], "description": ABOUT[role]})
        self._change("updateProjectV2Field", "clientMutationId", fieldId=found["status"]["id"],
                     singleSelectOptions=options)

    def _add_view(self, found: dict[str, Any], name: str) -> None:
        """Only the REST call can group a view."""
        value = {"name": name, **self._views()[name]}
        if name == "Board":
            value["vertical_group_by"] = [found["status"]["databaseId"]]
        elif name == "Needs you":
            value["group_by"] = [found["status"]["databaseId"]]
        elif name == "Milestones" and found["milestone"]:
            value["group_by"] = [found["milestone"]["databaseId"]]
        path = "{}/{}/projectsV2/{}/views".format("users" if found["person"] else "orgs", "{}", self.number)
        try:
            self._post(path.format(self.login), value)
        except FactoryError as exc:
            # The documentation gives the number of the user. github.com accepts only the login.
            if not found["person"] or "404" not in str(exc):
                raise
            self._post(path.format(found["ownerNumber"]), value)

    def _create(self, owner: str, repository: str, title: str) -> None:
        """Make the project, and mark it so that a later run knows it."""
        made = self._change("createProjectV2", "projectV2{id number}", ownerId=owner, repositoryId=repository,
                            title=title)["projectV2"]
        self.number = made["number"]
        self._change("updateProjectV2", "clientMutationId", projectId=made["id"],
                     readme=README.format(repo=self.repo, ready=self.names["ready"]))

    def setup(self, *, title: str | None, apply: bool, save: Callable[[int], None]) -> dict[str, Any]:
        """Show the absent parts, and add them with `apply`. `save` records the number before the next step."""
        created, owner, wanted = False, "", title
        title = title or self.reader.name
        if self.number is None:
            owner, self.number = self._find(title)
        found = self.read() if self.number else None
        if found and wanted and status_key(found["title"]) != status_key(wanted):
            raise FactoryError(f"The config has project {self.number} with the name {found['title']}. To make another "
                               "one, remove project.number from the config")
        repository, labels = self._labels()
        steps = {"create labels": list(labels), **(self._steps(found) if found else {
            "create project": [title], "add columns": list(self.names.values()), "add views": list(self._views())})}
        if apply:
            for name, color in labels.items():
                self._post(f"repos/{self.repo}/labels", {"name": name, "color": color})
            try:
                if not found:
                    created = True
                    self._create(owner, repository, title)
            finally:
                if self.number:
                    save(self.number)
            found = self.read()
            if created:
                first = found["views"]["nodes"]
                if len(first) == 1 and not first[0]["filter"]:  # GitHub adds one empty view to a new project.
                    self._change("updateProjectV2View", "clientMutationId", viewId=first[0]["id"], name="Board",
                                 layout="BOARD_LAYOUT", filter=self._views()["Board"]["filter"])
                    found = self.read()
            if not self._linked(found):
                self._change("linkProjectV2ToRepository", "clientMutationId", projectId=found["id"],
                             repositoryId=repository)
            if self.absent(found)[0]:
                found = self.read()
                self._add_columns(found, self.absent(found)[0])
            views = self.absent(found)[1]
            for name in views:
                self._add_view(found, name)
            found = self.read()
            left = [name for names in self._steps(found).values() for name in names]
            if left:
                raise FactoryError(f"GitHub accepted the changes but does not show {', '.join(left)}. Run setup again")
        place = f"{found['url']}/workflows" if found else "the Workflows page of the project"
        return {"applied": apply, "steps": {action: names for action, names in steps.items() if names},
                "project": {"number": self.number, "title": found["title"], "url": found["url"]} if found else None,
                "browser": [f"Open {place}. Turn on '{SYNC}'.",
                            f"On that page, turn on 'Auto-add to project' for {self.repo} with filter is:issue.",
                            "Make a milestone for each goal. This command does not invent names."]}

    # Status ---------------------------------------------------------------------------------------------------

    def _issue(self, number: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            found = self._read(STATUS_QUERY, number=number)["repository"]
            issue, statuses = found["issue"], found["planningStatuses"]["nodes"]
        except QueryError as exc:
            if not any("doesn't exist on type" in text for text in exc.details):
                raise
            # Issue statuses are a preview, and an older server does not have them.
            issue, statuses = self._read(ISSUE_QUERY, number=number)["repository"]["issue"], []
        if not issue:
            raise FactoryError(f"#{number} does not exist, or this login cannot see it")
        return issue, statuses

    def _card(self, number: int, name: str, may_move: Callable[[str | None], bool], apply: bool) -> str:
        found = self._owner_and_card(number)
        target, item = found["projectV2"], found["item"]
        if not target:
            raise FactoryError(f"project {self.number} of {self.login} does not exist")
        options = {status_key(o["name"]): o["id"] for o in (target["field"] or {}).get("options", [])}
        if status_key(name) not in options:
            raise FactoryError(f"the project has no column {name}. Run setup")
        now = ((item or {}).get("fieldValueByName") or {}).get("name")
        if item and now and status_key(now) == status_key(name):
            return "same"
        if not may_move(now):
            return f"left in {now}" if now else "left without a column"
        if not apply:
            return "would move"
        try:
            key = item["id"] if item else self._change("addProjectV2ItemById", "item{id}", projectId=target["id"],
                                                       contentId=found["issue"])["item"]["id"]
            self._change("updateProjectV2ItemFieldValue", "clientMutationId", projectId=target["id"], itemId=key,
                         fieldId=target["field"]["id"], value={"singleSelectOptionId": options[status_key(name)]})
        except FactoryError as exc:  # The column is known, so this is not the same as a card that nobody could read.
            return f"not changed: {exc}"
        return "moved"

    def _owner_and_card(self, number: int) -> dict[str, Any]:
        found = self._read(CARD_QUERY, number=number, project=self.number)
        issue, target = found["repository"]["issue"], (found["repositoryOwner"] or {}).get("projectV2")
        item = next((i for i in issue["projectItems"]["nodes"]
                     if i and target and i["project"]["id"] == target["id"]), None)
        return {"issue": issue["id"], "projectV2": target, "item": item}

    def move(self, number: int, name: str, *, may_move: Callable[[str | None], bool] = _always,
             apply: bool = True) -> dict[str, Any]:
        """Show the state of the work on the card and on the issue. Report each fault, and never raise one.

        A fault here must not hide the result of a claim, so this also covers an answer with an unknown form.
        """
        try:
            return self._move(number, name, may_move, apply)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError, OSError) as exc:
            return self._failed({"status": name}, f"GitHub gave an answer with an unknown form ({exc!r})")

    def _move(self, number: int, name: str, may_move: Callable[[str | None], bool], apply: bool) -> dict[str, Any]:
        """Change the card, then the issue status.

        The card needs the `project` scope. The issue status needs only permission to triage, and GitHub then moves
        the card if sync is on. A closed issue keeps its status, because a status can open it again.
        """
        report: dict[str, Any] = {"status": name}
        try:
            issue, statuses = self._issue(number)
            if issue["state"] != "OPEN":
                return {**report, "card": "left, because the issue is closed"}
        except FactoryError as exc:
            return self._failed(report, str(exc))
        unknown = True
        try:
            if self.number is None:
                raise FactoryError("the config has no project number. Run setup")
            report["card"] = self._card(number, name, may_move, apply)
            unknown = False
            if report["card"].startswith("not changed"):
                report["next"] = TRY_AGAIN
        except QueryError as exc:
            if not exc.kinds & NO_ACCESS:
                self._failed(report, str(exc))
            else:
                report.update(card="not checked", note="This login cannot use the project, so the card moves only "
                              f"if '{SYNC}' is on. {self.scope_help()}")
        except FactoryError as exc:
            self._failed(report, str(exc))
        if report["card"].startswith("left"):
            return report
        same = next((s["id"] for s in statuses if status_key(s["name"]) == status_key(name)), None)
        now = (issue.get("status") or {}).get("name")
        if same is None:
            report["issueStatus"] = "GitHub has no issue status with this name"
        elif now and status_key(now) == status_key(name):
            report["issueStatus"] = "same"
        elif unknown and "note" not in report and may_move is not _always:
            # A fault hides the column, and it can be a column of a person.
            report["issueStatus"] = "left, because the column of the card is not known"
        elif "note" in report and not may_move(now):
            report["issueStatus"] = f"left in {now}" if now else "left without a status"
        elif not apply:
            report["issueStatus"] = "would move"
        else:
            try:
                self._change("setIssueStatus", "clientMutationId", issueId=issue["id"], statusId=same)
                report["issueStatus"] = "moved"
            except FactoryError as exc:
                report["issueStatus"] = f"not changed: {exc}"
        return report

    @staticmethod
    def _failed(report: dict[str, Any], why: str) -> dict[str, Any]:
        report.update(card=f"not changed: {why}", next=TRY_AGAIN)
        return report

    def report(self, number: int, role: str) -> dict[str, Any]:
        """Use this after a claim changed."""
        return self.move(number, self.names[role], may_move=self._rule(role))

    def _rule(self, role: str, *, repair: bool = False) -> Callable[[str | None], bool]:
        """A claim always moves its card. Work that ended, and sync, leave a column that a person chose."""
        from_any = repair and role != "ready"
        known = {status_key(self.names[r]) for r in (ROLES if from_any else ("inProgress", "inReview"))}
        if role != "ready" and not repair:
            return _always
        return lambda now: (now is None and role != "ready") or (now is not None and status_key(now) in known)

    def sync(self, records: dict[str, Any], snapshot: dict[str, Any], *, now: datetime, add_issues: bool,
             apply: bool) -> dict[str, Any]:
        """Make the cards of open issues agree with the claims. This needs the project, to see each column."""
        columns = {status_key(o["name"]): o["name"] for o in self.read()["status"]["options"]}
        issues = {i["number"]: i for i in snapshot["issues"] if i["state"] == "OPEN"}
        cards, expired = [], []
        for key, held in sorted(records.items(), key=lambda pair: int(pair[0])):
            number, item = int(key), issues.get(int(key))
            # A released claim is always finished for the queue, so ask only if its work merged.
            if not item or queue.is_finished({**held, "state": "active"}, item):
                continue
            role = {"active": "inProgress", "in_review": "inReview", "released": "ready"}[held["state"]]
            if role == "inProgress" and now >= parse_time(held["expiresAt"]):
                expired.append(number)
                continue
            cards.append({"issue": number, **self.move(number, self.names[role], apply=apply,
                                                       may_move=self._rule(role, repair=True))})
        added = []
        if add_issues:
            shown = self._shown() | {c["issue"] for c in cards if not c["card"].startswith("left")}
            for number in sorted(set(issues) - shown):
                added.append({"issue": number, **self._add(number, columns, apply)})
        return {"applied": apply, "cards": cards, "expired": expired, "added": added}

    def _shown(self) -> set[int]:
        found, after, more = set(), None, True
        while more:
            page = self._owner(ITEMS_QUERY, project=self.number, after=after)["projectV2"]["items"]
            found |= {n["content"]["number"] for n in page["nodes"] if n and (n["content"] or {}).get("number")
                      and n["content"]["repository"]["nameWithOwner"].casefold() == self.repo.casefold()}
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"].get("endCursor")
        return found

    def _add(self, number: int, columns: dict[str, str], apply: bool) -> dict[str, Any]:
        """Keep the status that the issue has, because sync would copy another one to the issue."""
        try:
            now = (self._issue(number)[0].get("status") or {}).get("name")
        except FactoryError as exc:
            return {"card": f"not changed: {exc}"}
        name = columns.get(status_key(now or self.names["backlog"]))
        if name is None:
            return {"status": now, "card": f"left, because the project has no column {now or self.names['backlog']}"}
        if not apply:
            return {"status": name}
        report = self.move(number, name)
        if "next" in report:
            report["next"] = "Look at this card, and correct it yourself. sync moves only the cards of claims."
        return report

    # Doctor ---------------------------------------------------------------------------------------------------

    def inspect(self) -> list[dict[str, Any]]:
        """Return the checks. `ok: null` means that this login could not check it."""
        names = ("project", "project columns", "project views")
        try:
            if self.number is None:
                raise FactoryError("the config has no project number. Run setup")
            found = self.read()
        except QueryError as exc:
            if exc.kinds & NO_ACCESS:
                text = f"Not checked. {exc} Without the scope, a claim changes only the issue status."
                return [{"name": name, "ok": None, "detail": text} for name in names]
            return [{"name": "project", "ok": False, "detail": str(exc)}]
        except FactoryError as exc:
            return [{"name": "project", "ok": False, "detail": str(exc)}]
        roles, views = self.absent(found)
        again = f". Run setup --project {self.number}"
        rows = [(self._linked(found), found["url"], f"{found['url']} is not linked to {self.repo}{again}"),
                (not roles, ", ".join(self.names.values()),
                 "absent: " + ", ".join(self.names[r] for r in roles) + again),
                (not views, ", ".join(self._views()), "absent: " + ", ".join(views) + again)]
        return [*({"name": name, "ok": ok, "detail": good if ok else bad}
                  for name, (ok, good, bad) in zip(names, rows)),
                {"name": "project sync", "ok": None,
                 "detail": f"Not checked, because the API does not show it. Make sure that '{SYNC}' is on: "
                           f"{found['url']}/workflows"}]
