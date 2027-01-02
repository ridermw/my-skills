"""The optional GitHub Project: setup, status updates, sync and doctor."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import re
import unittest
from unittest import mock

from helpers.sim_factory_fixture import CONFIG, NOW, SCRIPTS, body, later
from test_sim_factory_claims import ClaimFixture
from test_sim_factory_github import FakeGh, nodes, raw_issue

import factory_git
import factory_github as github
import factory_project as project
import factory_queue as queue
import sim_factory

COLUMNS = ["Backlog", "Todo", "In Progress", "In Review", "Done"]
VIEWS = ["Board", "Milestones", "Needs you", "Done"]
PLANNING = ["Draft", "Backlog", "Todo", "In progress", "In review", "Done", "Not planned", "Duplicate"]


def option(name, number):
    return {"id": f"option-{number}", "name": name, "color": "GREEN", "description": f"About {name}"}


class FakeHub(FakeGh):
    """GitHub with labels, projects and issue statuses. The shapes come from a live test on github.com."""

    def __init__(self, *issues, scope=True, sync=False, statuses=True, organization=False, **options):
        super().__init__(list(issues) or [raw_issue(4)], **options)
        self.scope, self.sync, self.statuses, self.organization = scope, sync, statuses, organization
        self.projects, self.labels, self.status, self.writes, self.broken = {}, ["bug"], {}, [], ()
        self.deleted, self.before_columns, self.fault = (), None, "INTERNAL"

    def add_project(self, number=8, title="service", *, columns=("Todo", "In Progress", "Done"), views=("View 1",),
                    linked=True, readme="", update=True, closed=False):
        self.projects[number] = {
            "id": f"project-{number}", "number": number, "title": title, "closed": closed, "readme": readme,
            "url": f"https://github.example.com/users/example/projects/{number}", "viewerCanUpdate": update,
            "repositories": ["example/service"] if linked else [], "items": {},
            "options": [option(name, i) for i, name in enumerate(columns)],
            "views": [{"id": f"view-{i}-project-{number}", "name": name, "layout": "TABLE_LAYOUT", "filter": None}
                      for i, name in enumerate(views)]}
        return self.projects[number]

    def card(self, issue, number=8):
        return self.projects[number]["items"].get(issue)

    def columns(self, number=8):
        return [o["name"] for o in self.projects[number]["options"]]

    def issue(self, number):
        return next(i for page in self.pages for i in page if i["number"] == number)

    def fail(self, message, kind="FORBIDDEN"):
        errors = [{"type": kind, "message": message}]
        return self.reply(json.dumps({"data": None, "errors": errors}), 1, f"gh: {message}")

    def shown(self, value):
        fields = [{"id": f"field-{value['id']}", "databaseId": 11, "name": "Status", "dataType": "SINGLE_SELECT",
                   "options": copy.deepcopy(value["options"])},
                  {"id": "field-milestone", "databaseId": 12, "name": "Milestone", "dataType": "MILESTONE"}]
        return {**{k: value[k] for k in ("id", "number", "title", "closed", "readme", "url", "viewerCanUpdate")},
                "repositories": nodes(*({"nameWithOwner": name} for name in value["repositories"])),
                "fields": nodes(*fields), "field": fields[0], "views": nodes(*copy.deepcopy(value["views"])),
                "items": nodes(None, {"content": None}, *(
                    {"content": {"number": n, "repository": {"nameWithOwner": "example/service"}}}
                    for n in value["items"]))}

    def __call__(self, args, data):
        if "--method" in args and args[args.index("--method") + 1] == "POST":
            return self.rest(args, json.loads(data))
        if "graphql" not in args:
            return super().__call__(args, data)
        request = json.loads(data)
        query, values = request["query"], request["variables"]
        own = r"\s*mutation|.*(projectV2|projectsV2|planningStatuses|labels\(first:100,|issue\()"
        if not re.match(own, query, re.S):
            return super().__call__(args, data)
        self.calls.append((args, data))
        if "projectV2" in query or "projectsV2" in query or "ProjectV2" in query or "projectItems" in query:
            if not self.scope:
                return self.fail("Your token has not been granted the required scopes", "INSUFFICIENT_SCOPES")
        if query.lstrip().startswith("mutation"):
            return self.mutate(re.search(r"\{\s*(\w+)\(", query)[1], values["input"])
        if "planningStatuses" in query and "statuses" in self.broken:
            return self.fail("Something went wrong", "INTERNAL")
        if ("planningStatuses" in query or "viewerCanSetStatus" in query) and not self.statuses:
            return self.fail("Field 'planningStatuses' doesn't exist on type 'Repository'", "undefinedField")
        answer = {}
        if "labels(first:100," in query:
            answer["repository"] = {"id": "repo-1", "labels": nodes(*({"name": n} for n in self.labels))}
        if "issue(" in query:
            item = self.issue(values["number"])
            if item["number"] in self.deleted:
                return self.reply(json.dumps({"data": {"repository": {"issue": None, "planningStatuses": nodes()}}}))
            answer["repository"] = {
                "issue": {"id": f"issue-{item['number']}", "state": item["state"],
                          "status": {"name": self.status[item["number"]]} if item["number"] in self.status else None,
                          "projectItems": nodes(*({
                              "id": f"item-{n}-{item['number']}", "project": {"id": p["id"]},
                              "fieldValueByName": {"name": p["items"][item["number"]]}}
                              for n, p in self.projects.items() if item["number"] in p["items"]))},
                "planningStatuses": nodes(*({"id": f"status-{n}", "name": n} for n in PLANNING))}
        if "repositoryOwner" in query:
            owner = {"id": "owner-1", "databaseId": 77, "__typename": "Organization" if self.organization else "User"}
            if "projectsV2" in query:
                every, start = list(self.projects.values()), int(values.get("after") or 0)
                owner["projectsV2"] = {**nodes(*map(self.shown, every[start:start + 2])), "pageInfo": {
                    "hasNextPage": start + 2 < len(every), "endCursor": str(start + 2)}}
            elif values["project"] in self.projects:
                owner["projectV2"] = self.shown(self.projects[values["project"]])
            else:
                return self.reply(json.dumps({"data": {"repositoryOwner": {**owner, "projectV2": None}}, "errors": [
                    {"type": "NOT_FOUND", "message": "Could not resolve to a ProjectV2 with the number"}]}), 1)
            answer["repositoryOwner"] = owner
        return self.reply(json.dumps({"data": answer}))

    def rest(self, args, value):
        path = args[args.index("--method") + 2]
        self.calls.append((args, json.dumps(value)))
        self.writes.append(path)
        if path in self.broken:
            return self.reply("", 1, "gh: Server Error (HTTP 502)")
        if path == "repos/example/service/labels":
            self.labels.append(value["name"])
            return self.reply("{}")
        match = re.fullmatch(r"(users|orgs)/example/projectsV2/(\d+)/views", path)
        if not match or match[1] != ("orgs" if self.organization else "users"):
            return self.reply('{"message":"Not Found"}', 1, "gh: Not Found (HTTP 404)")
        self.projects[int(match[2])]["views"].append({
            "id": f"view-{value['name']}", "name": value["name"], "layout": value["layout"].upper() + "_LAYOUT",
            "filter": value["filter"], "group": value.get("group_by"), "columns": value.get("vertical_group_by")})
        return self.reply("{}")

    def mutate(self, name, value):
        self.writes.append(name)
        if name in self.broken:
            return self.fail("Something went wrong", self.fault)
        if name == "linkProjectV2ToRepository" and self.before_columns:
            self.before_columns()
        if name == "createProjectV2":
            found = self.add_project(max([8, *self.projects]) + 1, value["title"])
            return self.reply(json.dumps({"data": {name: {"projectV2": {k: found[k] for k in ("id", "number")}}}}))
        if name == "setIssueStatus":
            number, status = int(value["issueId"][6:]), value["statusId"][7:]
            if self.status.get(number) != status:  # GitHub does not sync a status that stays the same.
                self.status[number] = status
                self.follow(number, status)
            return self.reply(json.dumps({"data": {name: {"issue": {"id": "x"}}}}))
        found = next(p for p in self.projects.values()
                     if p["id"] in (value.get("projectId"), value.get("fieldId", "")[6:], value.get("viewId", "")[7:]))
        result = {}
        if name == "updateProjectV2":
            found["readme"] = value["readme"]
        elif name == "linkProjectV2ToRepository":
            found["repositories"].append("example/service")
        elif name == "updateProjectV2Field":
            known = {o["id"] for o in found["options"]}
            assert {o["id"] for o in value["singleSelectOptions"] if "id" in o} <= known
            found["options"] = [{"id": f"new-{o['name']}", **o} for o in value["singleSelectOptions"]]
        elif name == "updateProjectV2View":
            next(v for v in found["views"] if v["id"] == value["viewId"]).update(
                name=value["name"], layout=value["layout"], filter=value["filter"])
        elif name == "addProjectV2ItemById":
            number = int(value["contentId"][6:])
            found["items"].setdefault(number, "Todo")  # The default workflow does this.
            result = {"item": {"id": f"item-8-{number}"}}
        elif name == "updateProjectV2ItemFieldValue":
            number = int(value["itemId"].rsplit("-", 1)[1])
            found["items"][number] = next(
                o["name"] for o in found["options"] if o["id"] == value["value"]["singleSelectOptionId"])
            if self.sync:
                self.status[number] = found["items"][number].capitalize()
        else:
            raise AssertionError(name)
        return self.reply(json.dumps({"data": {name: result}}))

    def follow(self, number, status):
        for found in self.projects.values() if self.sync else ():
            for o in found["options"]:
                if number in found["items"] and o["name"].casefold() == status.casefold():
                    found["items"][number] = o["name"]


class ProjectFixture(ClaimFixture):
    def setUp(self):
        super().setUp()
        self.hub = FakeHub(*(raw_issue(n, body=body([f"src/m{n}/"])) for n in (4, 5)))
        self.file = self.one / ".sim-factory" / "config.json"

    def configure(self, **changes):
        """Put the config on the base branch."""
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text(json.dumps({**CONFIG, **changes}))
        self.git(self.one, "add", "-A")
        self.git(self.one, "commit", "-q", "--allow-empty", "-m", "Config")
        self.git(self.one, "push", "-q", "origin", "HEAD:refs/heads/main")

    def run_tool(self, *args, now=NOW, code=0):
        """Use the local remote as if it were on a network. GitHub answers are synthetic."""
        real, output, errors = github.GitHub, io.StringIO(), io.StringIO()
        with mock.patch.object(github, "check_remote", return_value=None), \
                mock.patch.object(factory_git, "is_local_remote", return_value=False), \
                mock.patch.object(github, "GitHub", lambda config: real(config, self.hub)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            found = sim_factory.main(["--repo-dir", str(self.one), *map(str, args)], clock=lambda: now)
        self.assertEqual(found, code, output.getvalue() + errors.getvalue())
        return json.loads(output.getvalue()) if output.getvalue() else errors.getvalue()

    def saved(self):
        return json.loads(self.file.read_text()).get("project")


class SetupTests(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.configure()

    def test_plan_writes_nothing(self):
        before = self.file.read_text()
        result = self.run_tool("setup")
        self.assertEqual((result["applied"], self.hub.writes, self.file.read_text()), (False, [], before))
        self.assertIn("status:approved", result["steps"].pop("create labels"))
        self.assertEqual(result["steps"], {"create project": ["service"], "add columns": COLUMNS, "add views": VIEWS})

    def test_setup_makes_labels_project_columns_and_views(self):
        result = self.run_tool("setup", "--apply")
        self.assertEqual(self.saved(), {"number": 9})
        self.assertEqual((self.hub.columns(9), result["project"]["number"]), (COLUMNS, 9))
        made = {v["name"]: v for v in self.hub.projects[9]["views"]}
        self.assertEqual(list(made), VIEWS, "the empty default view became the board")
        self.assertEqual(made["Board"]["layout"], "BOARD_LAYOUT")
        self.assertEqual(made["Milestones"]["group"], [12])
        self.assertIn('status:Backlog,"In Review"', made["Needs you"]["filter"])
        self.assertTrue(all("is:open" in made[n]["filter"] for n in VIEWS[:3]), made)
        labels = {"status:approved", "status:proposed", "status:blocked", "status:verifying", "tracking-only",
                  "sim-factory:pause", "priority:P0", "priority:P3", "requires:human"}
        self.assertLessEqual(labels, set(self.hub.labels))
        self.assertIn("not an approval", self.hub.projects[9]["readme"])
        self.assertTrue(any("Sync with issue status" in step for step in result["browser"]))

    def test_second_run_changes_nothing(self):
        self.run_tool("setup", "--apply")
        before, self.hub.writes = copy.deepcopy(self.hub.projects), []
        self.assertEqual(self.run_tool("setup", "--apply")["steps"], {})
        self.assertEqual((self.hub.projects, self.hub.writes), (before, []))

    def test_run_that_stopped_continues_with_the_same_project(self):
        for step in ("updateProjectV2View", "updateProjectV2Field", "users/example/projectsV2/9/views"):
            with self.subTest(step=step):
                self.hub = FakeHub()
                self.configure()
                self.hub.broken = (step,)
                self.run_tool("setup", "--apply", code=1)
                self.assertEqual(self.saved(), {"number": 9})
                self.hub.broken = ()
                self.configure()  # Also continue from a clone that does not have the number.
                self.run_tool("setup", "--apply")
                self.assertEqual((list(self.hub.projects), self.saved()), ([9], {"number": 9}))
                self.assertEqual(self.hub.columns(9), COLUMNS)
                self.assertLessEqual(set(VIEWS), {v["name"] for v in self.hub.projects[9]["views"]})

    def test_project_with_the_same_name_is_shown_and_not_used(self):
        self.hub.add_project(5, "Service")
        for apply in ((), ("--apply",)):
            result = self.run_tool("setup", *apply, code=3)
            self.assertEqual((result["refused"], self.hub.writes), ("project_exists", []))
            self.assertIn("--project 5", result["message"])
        self.assertIsNone(self.saved())
        self.run_tool("setup", "--apply", "--title", "Other")
        self.assertEqual(self.hub.projects[9]["title"], "Other")

    def test_adopted_project_keeps_all_its_content(self):
        old = self.hub.add_project(5, "Team", columns=("Todo", "Blocked", "in progress", "Done"),
                                   views=("View 1", "Board"), linked=False, readme="Ours")
        before = copy.deepcopy(old)
        self.run_tool("setup", "--apply", "--project", "5")
        self.assertEqual(self.hub.columns(5), ["Backlog", "Todo", "Blocked", "in progress", "In Review", "Done"])
        self.assertEqual([o for o in old["options"] if not o["id"].startswith("new-")], before["options"])
        self.assertEqual(old["views"][:2], before["views"])
        self.assertEqual([v["name"] for v in old["views"][2:]], ["Milestones", "Needs you", "Done"])
        self.assertEqual((old["readme"], old["repositories"]), ("Ours", ["example/service"]))
        self.assertEqual(self.saved(), {"number": 5})

    def test_other_title_for_a_configured_project_is_an_error(self):
        self.run_tool("setup", "--apply", "--title", "Team work")
        self.run_tool("setup", "--apply", "--title", "team  work")
        message = self.run_tool("setup", "--apply", "--title", "Other", code=1)
        self.assertIn("Team work", message)
        self.assertEqual(list(self.hub.projects), [9])

    def test_column_that_a_person_adds_during_setup_stays(self):
        """GitHub replaces the complete list, so setup must read it again directly before the change."""
        old = self.hub.add_project(5, linked=False)
        self.hub.before_columns = lambda: old["options"].append(option("Blocked", 99))
        self.run_tool("setup", "--apply", "--project", "5")
        self.assertIn("Blocked", self.hub.columns(5))

    def test_closed_or_late_project_with_the_same_name_is_also_shown(self):
        for number in (1, 2, 3):
            self.hub.add_project(number, f"service {number}")
        self.hub.add_project(4, "service", closed=True)
        result = self.run_tool("setup", "--apply", code=3)
        self.assertEqual((result["refused"], self.hub.writes), ("project_exists", []))
        self.assertIn("closed", result["message"])

    def test_mark_of_another_repository_is_not_enough(self):
        """The name of one repository can be the start of another name."""
        mark = project.README.partition("\n")[0]
        self.hub.add_project(5, "service", readme=mark.format(repo="example/service.tools"), linked=False)
        self.assertEqual(self.run_tool("setup", "--apply", code=3)["refused"], "project_exists")
        self.hub.projects[5]["readme"] = mark.format(repo="example/service") + "\r\nMore"
        self.run_tool("setup", "--apply")
        self.assertEqual(self.saved(), {"number": 5})

    def test_config_stays_complete_if_it_cannot_be_saved(self):
        before = self.file.read_text()
        other = self.file.with_name(".config.json.new")
        other.write_text("mine")
        with mock.patch.object(sim_factory.os, "replace", side_effect=OSError("disk full")):
            message = self.run_tool("setup", "--apply", code=1)
        self.assertEqual(self.file.read_text(), before)
        self.assertEqual(sorted(p.name for p in self.file.parent.iterdir()), [".config.json.new", "config.json"])
        self.assertIn("number 9", message)
        self.run_tool("setup", "--apply")
        self.assertEqual((other.read_text(), self.saved()), ("mine", {"number": 9}))

    def test_names_come_from_the_config(self):
        statuses = {"ready": "Next", "inReview": "Check"}
        self.configure(project={"owner": "example", "statuses": statuses},
                       labels={"approved": "ready", "stop": ["on hold"], "priority": ["urgent"], "humanGates": []})
        self.run_tool("setup", "--apply")
        self.assertEqual(self.hub.columns(9), ["Todo", "Backlog", "Next", "In Progress", "Check", "Done"])
        self.assertLessEqual({"ready", "on hold", "urgent"}, set(self.hub.labels))
        self.assertNotIn("status:approved", self.hub.labels)
        self.assertEqual(self.saved(), {"owner": "example", "statuses": statuses, "number": 9})

    def test_organization_project_uses_the_organization_address(self):
        self.hub.organization = True
        self.run_tool("setup", "--apply")
        self.assertEqual(len(self.hub.projects[9]["views"]), 4)

    def test_absent_scope_gives_the_command_that_adds_it(self):
        self.hub.scope = False
        message = self.run_tool("setup", "--apply", code=1)
        self.assertIn("gh auth refresh --hostname github.example.com --scopes project", message)
        self.assertEqual(self.hub.writes, [])

    def test_project_that_cannot_be_used_is_refused(self):
        self.hub.add_project(5, update=False)
        self.hub.add_project(6, closed=True)
        for number, word in ((5, "cannot change"), (6, "closed"), (7, "not exist")):
            self.assertIn(word, self.run_tool("setup", "--apply", "--project", number, code=1))
        self.assertEqual(self.hub.writes, [])


class WorkFixture(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.hub.add_project(8, columns=COLUMNS)
        self.configure(project={"number": 8})

    def claimed(self, *extra, **options):
        return self.run_tool("claim", 4, "--owner", "a", "--apply", *extra, **options)

    def released(self, held, outcome):
        return self.run_tool("release", 4, "--owner", "a", "--token", held["claim"]["token"], "--outcome", outcome,
                             "--apply")

    def submitted(self):
        held = self.claimed()
        commit = self.commit(self.one, {"src/m4/a.ts": "1\n"})
        self.run_tool("checkpoint", 4, "--owner", "a", "--token", held["claim"]["token"], "--commit", commit, "--apply")
        return held, self.released(held, "review")


class StatusTests(WorkFixture):
    def test_claim_and_release_move_the_card(self):
        held, result = self.submitted()
        self.assertEqual((held["project"]["status"], held["project"]["card"]), ("In Progress", "moved"))
        self.assertEqual((result["project"]["card"], self.hub.card(4)), ("moved", "In Review"))
        self.assertEqual(self.hub.status[4], "In review")

    def test_command_without_apply_moves_nothing(self):
        result = self.run_tool("claim", 4, "--owner", "a")
        self.assertEqual((result["project"], self.hub.writes), ({"planned": "In Progress"}, []))

    def test_repository_without_a_project_works_as_before(self):
        self.configure()
        held = self.claimed()
        self.assertNotIn("project", held)
        self.assertEqual(self.hub.writes, [])

    def test_failed_update_does_not_fail_or_undo_the_claim(self):
        failures = [{"broken": ("addProjectV2ItemById", "setIssueStatus")}, {"projects": {}}]
        for number, failure in enumerate(failures):
            with self.subTest(failure=failure):
                for name, value in failure.items():
                    setattr(self.hub, name, value)
                held = self.run_tool("claim", 4 + number, "--owner", "a", "--apply")
                self.assertTrue(held["claim"]["token"])
                self.assertIn("not changed", held["project"]["card"])
                self.assertIn("sync", held["project"]["next"])
                self.assertIn(str(4 + number), self.store().read().data["claims"])

    def test_answer_with_an_unknown_shape_does_not_hide_the_token(self):
        with mock.patch.object(project.Project, "_issue", side_effect=KeyError("shape")):
            held = self.claimed()
        self.assertTrue(held["claim"]["token"])
        self.assertIn("not changed", held["project"]["card"])

    def test_login_without_the_project_scope_changes_the_issue_status(self):
        self.hub.scope, self.hub.sync = False, True
        self.hub.projects[8]["items"][4] = "Backlog"
        held = self.claimed()
        self.assertEqual((held["project"]["issueStatus"], self.hub.card(4)), ("moved", "In Progress"))
        self.assertIn("Sync with issue status", held["project"]["note"])

    def test_host_without_issue_statuses_moves_the_card(self):
        self.hub.statuses = False
        held = self.claimed()
        self.assertEqual((held["project"]["card"], self.hub.card(4)), ("moved", "In Progress"))

    def test_abandoned_work_goes_back_only_from_the_work_columns(self):
        self.released(self.claimed(), "abandon")
        self.assertEqual(self.hub.card(4), "Todo")
        held = self.claimed()
        self.hub.projects[8]["items"][4] = "Blocked"
        self.assertIn("same", self.released(held, "abandon")["project"]["card"] + "same")
        self.assertEqual(self.hub.card(4), "Blocked")

    def test_fault_of_the_card_does_not_move_planned_work_through_the_issue_status(self):
        for card, status in (("Backlog", "Backlog"), ("Blocked", "In progress")):
            held = self.claimed()
            self.hub.sync, self.hub.projects[8]["items"][4], self.hub.status[4] = True, card, status
            with mock.patch.object(project.Project, "_card", side_effect=queue.FactoryError("HTTP 502")):
                result = self.released(held, "abandon")
            self.assertIn("502", result["project"]["card"])
            self.assertEqual((self.hub.card(4), self.hub.status[4]), (card, status))

    def test_refused_change_of_a_known_card_still_changes_the_issue_status(self):
        held = self.claimed()
        self.hub.broken, self.hub.fault = ("updateProjectV2ItemFieldValue",), "INSUFFICIENT_SCOPES"
        result = self.released(held, "abandon")
        self.assertIn("not changed", result["project"]["card"])
        self.assertEqual(self.hub.status[4], "Todo")

    def test_fault_of_the_card_does_not_stop_the_issue_status_of_a_claim(self):
        with mock.patch.object(project.Project, "_card", side_effect=queue.FactoryError("HTTP 502")):
            self.assertEqual(self.claimed()["project"]["issueStatus"], "moved")

    def test_closed_issue_is_never_opened_by_a_status(self):
        held = self.claimed()
        self.hub.issue(4)["state"] = "CLOSED"
        self.hub.projects[8]["items"][4], self.hub.status[4], self.hub.writes = "Done", "Done", []
        self.released(held, "abandon")
        self.assertEqual((self.hub.card(4), self.hub.writes), ("Done", []))


class SyncTests(WorkFixture):
    """Git is the record. The cards follow it."""

    def sync(self, *extra, **options):
        return self.run_tool("sync", *extra, **options)

    def test_sync_repairs_a_missed_update_and_shows_it_first(self):
        self.hub.broken = ("addProjectV2ItemById", "setIssueStatus")
        self.claimed()
        self.hub.broken, self.hub.writes = (), []
        planned = self.sync()
        self.assertEqual(([c["issue"] for c in planned["cards"]], self.hub.writes), ([4], []))
        self.assertEqual(planned["cards"][0]["card"], "would move")
        self.sync("--apply")
        self.assertEqual(self.hub.card(4), "In Progress")
        self.hub.writes = []
        self.assertEqual(self.sync("--apply")["cards"][0]["card"], "same")
        self.assertEqual(self.hub.writes, [])

    def test_expired_claim_keeps_its_card_and_is_listed(self):
        self.claimed()
        self.hub.date = later(hours=3)
        for card in ("In Progress", "Todo", None):
            self.hub.projects[8]["items"] = {4: card} if card else {}
            result = self.sync("--apply", now=later(hours=3))
            self.assertEqual((result["expired"], result["cards"], self.hub.card(4)), ([4], [], card))

    def test_merge_in_another_repository_does_not_finish_the_work(self):
        branch = self.claimed()["claim"]["branch"]
        self.hub.projects[8]["items"][4] = "Todo"
        pull = {"number": 9, "state": "MERGED", "headRefName": branch, "baseRefName": "main",
                "mergedAt": "2030-01-01T12:00:00Z", "repository": {"nameWithOwner": "example/fork"}}
        self.hub.issue(4)["closedByPullRequestsReferences"] = nodes(pull)
        self.sync("--apply")
        self.assertEqual(self.hub.card(4), "In Progress")
        self.hub.date = later(hours=3)
        self.assertEqual(self.sync(now=later(hours=3))["expired"], [4])
        pull["repository"]["nameWithOwner"] = "example/service"
        self.assertEqual(self.sync(now=later(hours=3))["expired"], [])

    def test_sync_leaves_the_columns_of_a_person_and_finished_work(self):
        self.submitted()
        self.hub.projects[8]["items"][4] = "Blocked"
        self.sync("--apply")
        self.assertEqual(self.hub.card(4), "Blocked")
        self.hub.issue(4)["state"] = "CLOSED"
        self.assertEqual(self.sync("--apply")["cards"], [])

    def test_sync_does_not_move_a_claim_that_a_person_planned_after_it_ended(self):
        self.released(self.claimed(), "abandon")
        self.hub.projects[8]["items"][4] = "Backlog"
        self.hub.status[4] = "Backlog"
        self.sync("--apply")
        self.assertEqual(self.hub.card(4), "Backlog")

    def test_sync_does_not_add_a_card_for_work_that_ended(self):
        self.released(self.claimed(), "abandon")
        del self.hub.projects[8]["items"][4]
        self.assertIn("left", self.sync("--apply")["cards"][0]["card"])
        self.assertIsNone(self.hub.card(4))

    def test_open_issues_are_added_only_on_request(self):
        self.claimed()
        self.sync("--apply")
        self.assertIsNone(self.hub.card(5))
        self.assertEqual(self.sync("--add-issues")["added"], [{"issue": 5, "status": "Backlog"}])
        self.assertIsNone(self.hub.card(5))
        self.sync("--add-issues", "--apply")
        self.assertEqual((self.hub.card(4), self.hub.card(5)), ("In Progress", "Backlog"))
        self.assertEqual(self.sync("--add-issues")["added"], [])

    def test_added_issue_keeps_its_own_status(self):
        self.hub.status[5] = "Todo"
        self.sync("--add-issues", "--apply")
        self.assertEqual((self.hub.card(4), self.hub.card(5)), ("Backlog", "Todo"))

    def test_issue_with_a_status_that_has_no_column_is_not_added(self):
        self.hub.status[5] = "Draft"
        result = self.sync("--add-issues", "--apply")
        self.assertIn("Draft", next(a for a in result["added"] if a["issue"] == 5)["card"])
        self.assertEqual((self.hub.card(5), self.hub.status[5]), (None, "Draft"))
        self.hub.projects[8]["options"].append(option("Draft", 99))
        self.sync("--add-issues", "--apply")
        self.assertEqual((self.hub.card(5), self.hub.status[5]), ("Draft", "Draft"))

    def test_column_name_can_be_the_same_as_a_role(self):
        self.hub.projects[8]["options"] += [option("ready", 98), option("Queued", 99)]
        self.configure(project={"number": 8, "statuses": {"backlog": "ready", "ready": "Queued"}})
        self.sync("--add-issues", "--apply")
        self.assertEqual(self.hub.card(5), "ready")

    def test_issue_is_not_added_if_its_status_could_not_be_read(self):
        """With the sync on, a card in Backlog would change the real status."""
        self.hub.status[5], self.hub.broken = "Todo", ("statuses",)
        result = self.sync("--add-issues", "--apply", code=1)
        self.assertIn("not changed", result["added"][0]["card"])
        self.assertIsNone(self.hub.card(5))

    def test_failed_addition_does_not_speak_about_a_claim(self):
        self.hub.broken = ("updateProjectV2ItemFieldValue",)
        row = self.sync("--add-issues", "--apply", code=1)["added"][0]
        self.assertIn("not changed", row["card"])
        self.assertNotIn("claim is correct", row["next"])
        self.assertIn("yourself", row["next"])

    def test_issue_that_disappears_does_not_stop_the_other_cards(self):
        self.run_tool("claim", 5, "--owner", "b", "--apply")
        self.claimed()
        self.hub.projects[8]["items"], self.hub.deleted = {}, (4,)
        result = self.sync("--apply", code=1)
        self.assertIn("not changed", result["cards"][0]["card"])
        self.assertEqual(self.hub.card(5), "In Progress")

    def test_failed_card_of_a_claim_is_not_added_in_another_column(self):
        self.claimed()
        self.hub.projects[8]["items"], self.hub.statuses = {}, False
        real, calls = project.Project._card, []

        def fails_one_time(cards, number, *rest):
            calls.append(number)
            if calls == [4]:
                raise queue.FactoryError("HTTP 502")
            return real(cards, number, *rest)

        with mock.patch.object(project.Project, "_card", fails_one_time):
            result = self.sync("--add-issues", "--apply", code=1)
        self.assertEqual([a["issue"] for a in result["added"]], [5])
        self.assertIsNone(self.hub.card(4))
        self.sync("--apply")
        self.assertEqual(self.hub.card(4), "In Progress")

    def test_failed_sync_has_an_error_code(self):
        self.claimed()
        self.hub.projects[8]["items"][4] = "Todo"
        self.hub.broken = ("updateProjectV2ItemFieldValue",)
        self.assertIn("not changed", self.sync("--apply", code=1)["cards"][0]["card"])

    def test_refused_change_is_a_fault_and_not_a_missing_check(self):
        self.claimed()
        self.hub.statuses, self.hub.broken = False, ("updateProjectV2ItemFieldValue",)
        for fault in ("FORBIDDEN", "INSUFFICIENT_SCOPES"):
            self.hub.projects[8]["items"][4], self.hub.fault = "Todo", fault
            self.assertIn("not changed", self.sync("--apply", code=1)["cards"][0]["card"])

    def test_sync_needs_the_project_and_cannot_guess_a_column(self):
        self.claimed()
        self.hub.projects[8]["items"][4], self.hub.status[4] = "Blocked", "Todo"
        self.hub.scope, self.hub.sync, self.hub.writes = False, True, []
        self.assertIn("gh auth refresh", self.sync("--apply", code=1))
        self.assertEqual((self.hub.card(4), self.hub.writes), ("Blocked", []))

    def test_sync_without_a_project_is_a_clear_error(self):
        self.configure()
        self.assertIn("setup", self.sync(code=1))


class DoctorTests(ProjectFixture):
    def states(self, code=0):
        return {c["name"]: c for c in self.run_tool("doctor", code=code)["checks"]}

    def test_complete_project_passes_and_sync_is_not_guessed(self):
        self.hub.add_project(8, columns=COLUMNS, views=VIEWS)
        self.configure(project={"number": 8})
        states = self.states()
        self.assertEqual([states[n]["ok"] for n in ("project", "project columns", "project views", "project sync")],
                         [True, True, True, None])
        self.assertIn("/projects/8/workflows", states["project sync"]["detail"])

    def test_each_absent_part_is_named(self):
        self.hub.add_project(8, columns=COLUMNS[1:], views=VIEWS[:3], linked=False)
        self.configure(project={"number": 8})
        states = self.states(code=3)
        for name, word in (("project", "linked"), ("project columns", "Backlog"), ("project views", "Done")):
            self.assertEqual(states[name]["ok"], False)
            self.assertIn(word, states[name]["detail"])

    def test_login_without_the_scope_is_not_a_fault_and_not_a_pass(self):
        self.hub.add_project(8, columns=COLUMNS, views=VIEWS)
        self.hub.scope = False
        self.configure(project={"number": 8})
        states = self.states()
        self.assertEqual([states[n]["ok"] for n in ("project", "project columns", "project views")], [None] * 3)
        self.assertIn("gh auth refresh", states["project"]["detail"])

    def test_absent_or_read_only_project_is_a_fault(self):
        self.hub.add_project(8, columns=COLUMNS, views=VIEWS, update=False)
        for number in (7, 8, None):
            self.configure(project={"number": number})
            self.assertEqual(self.states(code=3)["project"]["ok"], False, number)

    def test_doctor_without_a_project_has_no_project_check(self):
        self.configure()
        self.assertFalse([n for n in self.states() if n.startswith("project")])


class LimitTests(unittest.TestCase):
    def test_only_named_changes_exist_and_only_in_one_module(self):
        """A new write needs a decision of a person."""
        for path in SCRIPTS.glob("*.py"):
            source = path.read_text()
            if path.name == "factory_project.py":
                verbs = "create|update|delete|add|set|link|close|merge|unlink|clear|archive"
                names = set(re.findall(rf'"((?:{verbs})[A-Z]\w+)"', source))
                self.assertEqual(names, {
                    "createProjectV2", "updateProjectV2", "linkProjectV2ToRepository", "updateProjectV2Field",
                    "updateProjectV2View", "addProjectV2ItemById", "updateProjectV2ItemFieldValue", "setIssueStatus"})
                self.assertNotRegex(source, r"\"(PUT|PATCH|DELETE)\"")
            else:
                self.assertNotRegex(source, r"mutation\s*[({]|\"(POST|PUT|PATCH|DELETE)\"", path.name)

    def test_config_is_checked(self):
        self.assertIsNone(queue.check_config(CONFIG)["project"])
        found = queue.check_config({**CONFIG, "project": {}})["project"]
        self.assertEqual((found["number"], found["owner"], list(found["statuses"].values())), (None, None, COLUMNS))
        for bad in ({"number": 0}, {"number": "8"}, {"color": 1}, {"owner": ""}, {"statuses": {"other": "x"}}, 8,
                    {"statuses": {"ready": "backlog"}}, {"statuses": {"ready": ""}},
                    # These names close an issue.
                    {"statuses": {"inProgress": "Done", "done": "Ready"}}, {"statuses": {"ready": "not  planned"}}):
            with self.assertRaises(queue.FactoryError, msg=bad):
                queue.check_config({**CONFIG, "project": bad})


if __name__ == "__main__":
    unittest.main()
