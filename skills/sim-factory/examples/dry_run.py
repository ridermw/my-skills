#!/usr/bin/env python3
"""Run sim-factory on a synthetic project. All writes go to a temporary local Git remote."""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import sim_factory  # noqa: E402

HASH = {"web-service": "sha1", "docs-site": "sha256"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


class Demo:
    def __init__(self, root: Path, name: str):
        self.root, self.config_path = root, HERE / name / "config.json"
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.base = self.config["base"]
        self.queue = json.loads((HERE / name / "queue.json").read_text(encoding="utf-8"))
        self.save()
        self.remote = root / "remote.git"
        git(root, "init", "-q", "--bare", "-b", self.base, f"--object-format={HASH[name]}", str(self.remote))
        alpha = self.clone("alpha")
        shutil.copytree(HERE / name / "project", alpha, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.commit(alpha, "Start")
        git(alpha, "push", "-q", "origin", f"HEAD:refs/heads/{self.base}")
        self.clones = {"alpha": alpha, "beta": self.clone("beta")}

    def save(self) -> None:
        (self.root / "queue.json").write_text(json.dumps(self.queue), encoding="utf-8")

    def clone(self, name: str) -> Path:
        path = self.root / name
        git(self.root, "clone", "-q", str(self.remote), str(path))
        git(path, "symbolic-ref", "HEAD", f"refs/heads/{self.base}")
        return path

    @staticmethod
    def commit(repo: Path, message: str) -> str:
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", message)
        return git(repo, "rev-parse", "HEAD")

    def arguments(self, worker: str, *args: str) -> list[str]:
        source = [] if args[0] in ("release", "record-review") else ["--queue", str(self.root / "queue.json")]
        return ["--config", str(self.config_path), "--repo-dir", str(self.clones[worker]), *args, *source]

    def run(self, worker: str, *args: str, hours: float = 0) -> dict:
        """Run one command. `hours` moves the clock of this command only."""
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = sim_factory.main(self.arguments(worker, *args),
                                    clock=lambda: datetime.now(timezone.utc) + timedelta(hours=hours))
        if code == 1:
            raise SystemExit(errors.getvalue())
        return {"exit": code, **json.loads(output.getvalue())}

    def race(self, issue: int) -> dict[str, dict]:
        """Start one operating-system process for each worker at the same time."""
        started = {name: subprocess.Popen(
            [sys.executable, "-B", str(SCRIPTS / "sim_factory.py"),
             *self.arguments(name, "claim", str(issue), "--owner", name, "--apply")],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for name in self.clones}
        results = {}
        for name, process in started.items():
            out, err = process.communicate(timeout=120)
            if process.returncode not in (0, 3):
                raise SystemExit(err)
            results[name] = {"exit": process.returncode, **json.loads(out)}
        return results


def isolate() -> None:
    """Use no Git settings of the user, so that the result is the same on each computer."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        del os.environ[key]
    os.environ.update({
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Demo", "GIT_AUTHOR_EMAIL": "demo@example.invalid",
        "GIT_COMMITTER_NAME": "Demo", "GIT_COMMITTER_EMAIL": "demo@example.invalid",
    })


def describe(name: str, result: dict) -> str:
    if "refused" in result:
        return f"  {name}: refused, {result['refused']}: {result['message']}"
    if "claim" in result:
        held = result["claim"]
        return f"  {name}: #{held['issue']} is {held['state']}, token {held['token']}"
    if "receipt" in result:
        receipt = result["receipt"]
        lines = [f"  {name}: receipt for {receipt['commit'][:12]} on {receipt['bases'][0]['ref']}, "
                 f"passed={str(receipt['passed']).lower()}"]
        lines += [f"    {c['name']}: {' '.join(c['command'])} -> exit {c['exitCode']}" for c in receipt["checks"]]
        return "\n".join(lines)
    if "ready" in result:
        blockers = "".join(f"\n    {b['code']}: {b['message']}" for b in result["blockers"])
        return f"  {name}: ready={str(result['ready']).lower()}{blockers}\n    {result['nextStep']}"
    return f"  {name}: {json.dumps(result)}"


def describe_queue(result: dict) -> str:
    return "\n".join(f"  #{row['issue']} {row['decision']:<9} "
                     + "; ".join(f"{r['code']}: {r['message']}" for r in row["reasons"]) for row in result["issues"])


def play(demo: Demo, say) -> dict:
    steps = {}
    say("1. Select. This command writes nothing.")
    steps["select"] = demo.run("alpha", "select")
    say(describe_queue(steps["select"]))
    chosen = steps["select"]["selected"]
    issue = str(chosen["issue"])

    say(f"\n2. Two workers race for #{issue} from separate clones.")
    steps["race"] = demo.race(chosen["issue"])
    for name, result in steps["race"].items():
        say(describe(name, result))
    first = next(name for name, result in steps["race"].items() if result["exit"] == 0)
    second = "beta" if first == "alpha" else "alpha"
    old = steps["race"][first]["claim"]

    say(f"\n3. {first} records work and then stops. {second} takes over two hours later.")
    path = chosen["paths"][0]
    target = demo.clones[first] / (path + "notes.txt" if path.endswith("/") else path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as output:
        output.write("\nSynthetic work.\n")
    demo.commit(demo.clones[first], "Synthetic work")
    identity = ["--owner", first, "--token", old["token"]]
    demo.run(first, "checkpoint", issue, *identity, "--commit", "HEAD", "--note", "First part is complete",
             "--next", "Run the checks", "--apply")
    steps["takeOver"] = demo.run(second, "claim", issue, "--owner", second, "--take-over", old["token"],
                                 "--apply", hours=2)
    say(describe(second, steps["takeOver"]))
    held = steps["takeOver"]["claim"]
    say(f"  {second} continues at commit {held['head'][:12]}: {held['checkpoint']['next']}")
    steps["lateWrite"] = demo.run(first, "checkpoint", issue, *identity, "--note", "Late", "--apply")
    say(describe(f"{first} (late write)", steps["lateWrite"]))

    say("\n4. Review before the checks. Then run the checks and review again.")
    pull = {"number": 101, "state": "OPEN", "isDraft": False, "author": demo.config["account"],
            "headCommit": held["head"], "headBranch": held["branch"], "crossRepo": False,
            "baseBranch": demo.base, "mergeable": "MERGEABLE", "unresolvedThreads": 0, "reviews": [],
            "checks": None, "closes": [chosen["issue"]]}
    demo.queue["pulls"] = [pull]
    demo.save()
    review = ("review", issue, "--pr", "101")
    steps["earlyReview"] = demo.run(second, *review, hours=2)
    say(describe("review", steps["earlyReview"]))
    identity = ["--owner", second, "--token", held["token"]]
    steps["receipt"] = demo.run(second, "receipt", issue, *identity, "--apply", hours=2)
    say(describe(second, steps["receipt"]))
    report = demo.root / "report.txt"
    report.write_text("I read the synthetic change and found no fault.\n", encoding="utf-8")
    demo.run(second, "record-review", issue, "--commit", held["head"], "--reviewer", "gamma",
             "--verdict", "approve", "--report", str(report), "--apply", hours=2)
    demo.run(second, "release", issue, *identity, "--outcome", "review", "--apply", hours=2)
    steps["review"] = demo.run(second, *review, hours=2)
    say(describe("review", steps["review"]))

    say("\n5. Another change moves the base. The receipt is now stale.")
    other = demo.clone("other")
    git(other, "checkout", "-q", "--detach", f"origin/{demo.base}")
    (other / "CHANGES.txt").write_text("Other work\n", encoding="utf-8")
    demo.commit(other, "Other work")
    git(other, "push", "-q", "origin", f"HEAD:refs/heads/{demo.base}")
    steps["afterBaseMoved"] = demo.run(second, *review, hours=2)
    say(describe("review", steps["afterBaseMoved"]))

    say(f"\n6. After a person merges #{issue}, the next issue opens.")
    item = next(i for i in demo.queue["issues"] if i["number"] == chosen["issue"])
    item.update(state="CLOSED", stateReason="COMPLETED", pullRequests=[
        {"number": 101, "state": "MERGED", "base": demo.base, "head": held["branch"],
         "mergedAt": "2026-01-06T09:00:00Z"}])
    demo.save()
    steps["selectAfterMerge"] = demo.run(second, "select")
    say(describe_queue(steps["selectAfterMerge"]))
    return steps


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("example", nargs="?", default="web-service", choices=sorted(HASH))
    parser.add_argument("--json", action="store_true", help="Print the full results as JSON")
    args = parser.parse_args()
    isolate()
    with tempfile.TemporaryDirectory(prefix="sim-factory-demo-") as folder:
        steps = play(Demo(Path(folder).resolve(), args.example), (lambda text: None) if args.json else print)
    if args.json:
        print(json.dumps(steps, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
