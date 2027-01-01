"""Run fixed scenarios against a copy of the tool, and compare two copies.

Each scenario runs the real commands in a temporary local repository. The comparison accepts a change
only if it repairs its target scenario and makes no other scenario worse.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import tempfile
from typing import Any

from factory_queue import FactoryError

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmark"
START = """import datetime, sys
sys.path.insert(0, sys.argv[1])
import sim_factory
hours = float(sys.argv[2])
clock = lambda: datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours)
sys.exit(sim_factory.main(sys.argv[3:], clock=clock))
"""
CHECK = """import pathlib, sys
if pathlib.Path('fail-' + sys.argv[1]).exists():
    sys.exit(7)
if sys.argv[1] == 'build' and pathlib.Path('renamed').exists() and pathlib.Path('uses-old-name').exists():
    sys.exit(8)
"""
FIXED = {"1": 1, "2": 2, "3": 3, "root": "src", "a": "worker-a", "b": "worker-b", "c": "reviewer-c",
         "approver": "owner", "approved": "status:approved", "base": "main", "format": "sha1"}


def values(seed: int) -> dict[str, Any]:
    """Make new numbers and names for the held-out scenarios, so that no change can depend on them."""
    source = random.Random(seed)

    def word() -> str:
        return "".join(source.choice("bcdfghklmnprstvz") + source.choice("aeiou") for _ in range(4))

    first = source.randrange(10, 900)
    return {"1": first, "2": first + source.randrange(1, 9), "3": first + 20, "root": word(), "a": word() + "-a",
            "b": word() + "-b", "c": word() + "-c", "approver": word(), "approved": "ok:" + word(),
            "base": word(), "format": source.choice(("sha1", "sha256"))}


def load(name: str) -> list[dict[str, Any]]:
    return json.loads((BENCHMARK / name).read_text(encoding="utf-8"))


def fill(item: Any, names: dict[str, Any]) -> Any:
    """Replace each @name. A complete string such as "@1" becomes a number."""
    if isinstance(item, dict):
        return {fill(key, names): fill(value, names) for key, value in item.items()}
    if isinstance(item, list):
        return [fill(value, names) for value in item]
    if not isinstance(item, str):
        return item
    if item.startswith("@") and item[1:] in names:
        return names[item[1:]]
    pattern = "@(" + "|".join(sorted(names, key=len, reverse=True)) + r")(?![A-Za-z0-9])"
    return re.sub(pattern, lambda match: str(names[match[1]]), item)


def _descendants(root: int) -> list[int]:
    """List a process and everything below it, including processes that started their own session."""
    try:
        table = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], text=True, capture_output=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return [root]
    children: dict[int, list[int]] = {}
    for line in table.splitlines():
        pid, parent = (int(part) for part in line.split())
        children.setdefault(parent, []).append(pid)
    found = [root]
    for pid in found:
        found += children.get(pid, [])
    return found


def supervise(command: list[str], *, timeout: float, env: dict[str, str] | None = None,
              cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a command. At the time limit, stop it and every process that it started."""
    process = subprocess.Popen(command, env=env, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        for pid in _descendants(process.pid):
            with contextlib.suppress(OSError):
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        process.communicate()
        raise
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def environment(home: Path) -> dict[str, str]:
    """Give a candidate only what it needs. It must not get credentials or the home folder of the user."""
    keep = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "PATHEXT", "COMSPEC")
    return {**{name: os.environ[name] for name in keep if name in os.environ}, "HOME": str(home),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_AUTHOR_NAME": "Benchmark", "GIT_AUTHOR_EMAIL": "benchmark@example.invalid",
            "GIT_COMMITTER_NAME": "Benchmark", "GIT_COMMITTER_EMAIL": "benchmark@example.invalid"}


class World:
    def __init__(self, root: Path, tool: Path, scenario: dict[str, Any], names: dict[str, Any]):
        self.root, self.tool, self.names = root, tool, names
        (root / "home").mkdir()
        self.env = environment(root / "home")
        self.base, self.remote = names["base"], root / "remote.git"
        self.clones: dict[str, Path] = {}
        self.known: dict[str, str] = {"report": str(root / "report.txt")}
        (root / "report.txt").write_text("Synthetic review.\n", encoding="utf-8")
        self.git(root, "init", "-q", "--bare", "-b", self.base, f"--object-format={names['format']}", str(self.remote))
        self.push_base({"check.py": CHECK})
        self.config = {
            "schema": 1, "host": "github.example.com", "repo": "example/project", "account": "bot",
            "base": self.base, "approvers": [names["approver"]], "labels": {"approved": names["approved"]},
            "checks": [{"name": kind, "kind": kind, "command": ["{python}", "check.py", kind]}
                       for kind in ("test", "build")], **scenario.get("config", {})}
        self.queue = {"schema": 1, "repo": "example/project", "complete": True, "permissions": {"write": True},
                      "issues": [self.issue(item) for item in scenario["issues"]], "pulls": []}

    def issue(self, item: dict[str, Any]) -> dict[str, Any]:
        number, approved = item["n"], item.get("approved", True)
        lines = ["Synthetic work.", "", "```sim-factory", "paths: " + ", ".join(item.get("paths", [f"area{number}/"]))]
        if item.get("after"):
            lines.append("depends-on: " + ", ".join(f"#{n}" for n in item["after"]))
        return {"number": number, "title": f"Work {number}", "body": "\n".join([*lines, "```"]), "state": "OPEN",
                "stateReason": None,
                "labels": [*item.get("labels", []), *([self.names["approved"]] if approved else [])],
                "assignees": [], "editedAt": None, "blockedBy": [], "pullRequests": [], "approvedRevisions": [],
                "approval": {"actor": self.names["approver"], "at": "2026-01-05T00:00:00Z"} if approved else None}

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, text=True, capture_output=True,
                              timeout=60).stdout.strip()

    def clone(self, name: str) -> Path:
        if name not in self.clones:
            self.clones[name] = self.root / f"clone-{len(self.clones)}"
            self.git(self.root, "clone", "-q", str(self.remote), str(self.clones[name]))
        return self.clones[name]

    def commit(self, repo: Path, files: dict[str, str]) -> str:
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "Synthetic")
        return self.git(repo, "rev-parse", "HEAD")

    def push_base(self, files: dict[str, str]) -> None:
        repo = self.clone("base")
        self.git(repo, "fetch", "-q", "origin")
        if self.git(repo, "branch", "-r", "--list", f"origin/{self.base}"):
            self.git(repo, "checkout", "-q", "--detach", f"origin/{self.base}")
        self.commit(repo, files)
        self.git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{self.base}")

    def step(self, step: dict[str, Any]) -> bool:
        """Apply one step. Return False if the tool did not give the expected result."""
        if "issue" in step:
            next(i for i in self.queue["issues"] if i["number"] == step["issue"]).update(step["set"])
        elif "queue" in step:
            self.queue.update(step["queue"])
        elif "base" in step:
            self.push_base(step["base"])
        elif "merge" in step:
            source = self.known[f"head:{step['merge']}"]
            self.git(self.remote, "update-ref", f"refs/heads/{self.base}", source)
        elif "rogue" in step:
            repo = self.clone("base")
            commit = self.commit(repo, {"rogue.txt": "x"})
            branch = self.known[f"branch:{step['rogue']}"]
            self.git(repo, "push", "-q", "-f", "origin", f"{commit}:refs/heads/{branch}")
        elif "dropCheck" in step:
            del self.config["checks"][step["dropCheck"]]
        elif "pull" in step:
            number = step["pull"]
            self.known[f"pull:{number}"] = str(number + 1000)
            self.queue["pulls"].append({
                "number": number + 1000, "state": "OPEN", "isDraft": False, "author": "bot",
                "headCommit": self.known[f"head:{number}"], "headBranch": self.known[f"branch:{number}"],
                "crossRepo": False, "baseBranch": self.base, "mergeable": "MERGEABLE", "unresolvedThreads": 0,
                "reviews": [], "checks": None, "closes": [number]})
        elif "commit" in step:
            repo = self.clone(step["as"])
            start = self.known.get(f"branch:{step['on']}") if "on" in step else self.base
            if "on" in step or f"started:{step['as']}" not in self.known:
                self.git(repo, "fetch", "-q", "origin")
                self.git(repo, "checkout", "-q", "--detach", f"origin/{start}")
                self.known[f"started:{step['as']}"] = "yes"
            self.commit(repo, step["commit"])
        else:
            return self.command(step)
        return True

    def resolve(self, text: Any) -> Any:
        return self.known.get(text[1:]) if isinstance(text, str) and text.startswith("$") else text

    def command(self, step: dict[str, Any]) -> bool:
        config, queue = self.root / "config.json", self.root / "queue.json"
        config.write_text(json.dumps(self.config), encoding="utf-8")
        queue.write_text(json.dumps(self.queue), encoding="utf-8")
        words = [self.resolve(word) for word in step["run"].split()]
        if None in words:
            return False
        if words[0] not in ("release", "record-review"):
            words += ["--queue", str(queue)]
        result = supervise(
            [sys.executable, "-B", "-c", START, str(self.tool), str(step.get("hours", 0)),
             "--config", str(config), "--repo-dir", str(self.clone(step["as"])), *words],
            env=self.env, timeout=180, cwd=self.root)  # Python also loads modules from the current folder.
        try:
            answer = json.loads(result.stdout)
        except ValueError:
            return False
        expected = self.expected(step, answer)
        held = answer.get("claim")
        if held and not step.get("keepToken"):
            self.known.update({f"{key}:{held['issue']}": held[key] for key in ("token", "branch", "head") if held[key]})
        return result.returncode == step.get("exit", 0) and expected

    def expected(self, step: dict[str, Any], answer: dict[str, Any]) -> bool:
        blockers = [b["code"] for b in answer.get("blockers", [])]
        tests = [
            "refused" not in step or answer.get("refused") == step["refused"],
            "selected" not in step or (answer.get("selected") or {}).get("issue") == step["selected"],
            "ready" not in step or answer.get("ready") is step["ready"],
            "blockers" not in step or blockers == step["blockers"],
            "includes" not in step or step["includes"] in blockers,
        ]
        reasons = {row["issue"]: [r["code"] for r in row["reasons"]] for row in answer.get("issues", [])}
        tests += [code in reasons.get(number, []) for number, code in step.get("why", {}).items()]
        for path, value in step.get("is", {}).items():
            found: Any = answer
            for part in path.split("."):
                found = found[int(part)] if isinstance(found, list) else (found or {}).get(part)
            tests.append(found == self.resolve(value))
        return all(tests)


def play(tool: Path, scenario: dict[str, Any], names: dict[str, Any]) -> bool:
    """Any failure is a failed scenario. The error is not shown, because it can contain held-out values."""
    with tempfile.TemporaryDirectory(prefix="sim-factory-benchmark-") as folder:
        filled = fill(scenario, names)
        try:
            world = World(Path(folder).resolve(), tool, filled, names)
            return all(world.step(step) for step in filled["steps"])
        except (subprocess.SubprocessError, OSError, LookupError, TypeError, ValueError, AttributeError):
            return False


def results(tool: Path, seed: int) -> tuple[dict[str, bool], dict[str, bool]]:
    """Return the visible and the held-out results."""
    if not (tool / "sim_factory.py").is_file():
        raise FactoryError(f"{tool} does not contain sim_factory.py")
    jobs = [(0, s, FIXED) for s in load("scenarios.json")] + [(1, s, values(seed)) for s in load("held-out.json")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        passed = list(pool.map(lambda job: play(tool, job[1], job[2]), jobs))
    groups: tuple[dict[str, bool], dict[str, bool]] = ({}, {})
    for (group, scenario, _), ok in zip(jobs, passed):
        groups[group][scenario["id"]] = ok
    return groups


def open_scenarios() -> set[str]:
    """List visible scenarios for known faults that no change has repaired yet."""
    return {scenario["id"] for scenario in load("scenarios.json") if scenario.get("open") is True}


def summarize(visible: dict[str, bool], hidden: dict[str, bool], seed: int, known: Any = ()) -> dict[str, Any]:
    """Name the visible scenarios. Give only counts for the held-out scenarios."""
    failed = [name for name, ok in visible.items() if not ok]
    return {"seed": seed,
            "visible": {"passed": sum(visible.values()), "total": len(visible), "results": visible,
                        "open": [name for name in failed if name in known],
                        "unexpectedFailures": [name for name in failed if name not in known],
                        "repaired": [name for name, ok in visible.items() if ok and name in known]},
            "heldOut": {"passed": sum(hidden.values()), "total": len(hidden)}}


def is_good(result: dict[str, Any]) -> bool:
    return not result["visible"]["unexpectedFailures"] and result["heldOut"]["passed"] == result["heldOut"]["total"]


def run(tool: Path, seed: int) -> dict[str, Any]:
    return summarize(*results(Path(tool), seed), seed, open_scenarios())


def compare(before: tuple[dict[str, bool], dict[str, bool]], after: tuple[dict[str, bool], dict[str, bool]],
            target: str) -> dict[str, Any]:
    if target not in before[0]:
        raise FactoryError(f"target {target!r} is not a visible scenario. A person must add it to the benchmark first")
    worse = [name for name, ok in before[0].items() if ok and not after[0].get(name)]
    hidden_worse = sum(ok and not after[1].get(name) for name, ok in before[1].items())
    if worse or hidden_worse:
        verdict = "worse"
        why = f"visible scenarios that became worse: {', '.join(worse) or 'none'}; held-out: {hidden_worse}"
    elif after[0][target] and not before[0][target]:
        verdict, why = "improved", f"{target} passes now, and no scenario became worse"
    else:
        verdict = "no_gain"
        why = f"{target} already passed before the change" if before[0][target] else f"{target} still fails"
    return {"verdict": verdict, "reason": why, "target": target, "worse": worse, "heldOutWorse": hidden_worse}


def compare_tools(baseline: Path, candidate: Path, target: str, seed: int) -> dict[str, Any]:
    before, after = results(Path(baseline), seed), results(Path(candidate), seed)
    return {**compare(before, after, target), "seed": seed, "before": summarize(*before, seed, open_scenarios()),
            "after": summarize(*after, seed, open_scenarios())}
