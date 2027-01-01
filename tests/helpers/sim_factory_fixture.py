"""Synthetic issues and local Git remotes for the sim-factory tests."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "sim-factory" / "scripts"
CLI = SCRIPTS / "sim_factory.py"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)

CONFIG = {
    "schema": 1,
    "host": "github.example.com",
    "repo": "example/service",
    "account": "factory-bot",
    "base": "main",
    "approvers": ["owner"],
    "requiredKinds": ["test", "build", "acceptance"],
    "checks": [
        {"name": "tests", "kind": "test", "command": ["{python}", "check.py", "test"]},
        {"name": "build", "kind": "build", "command": ["{python}", "check.py", "build"]},
        {"name": "acceptance", "kind": "acceptance", "command": ["{python}", "check.py", "acceptance"]},
    ],
}


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def later(**delta):
    return NOW + timedelta(**delta)


def body(paths=(), depends=(), text="Do the work."):
    lines = [text, "", "```sim-factory"]
    if paths:
        lines.append("paths: " + ", ".join(paths))
    if depends:
        lines.append("depends-on: " + ", ".join(f"#{n}" for n in depends))
    return "\n".join(lines + ["```"])


def issue(number, *, labels=(), approved=True, paths=None, depends=(), priority="P1", **changes):
    names = [f"priority:{priority}", *labels]
    if approved:
        names.append("status:approved")
    value = {
        "number": number,
        "title": f"Issue {number}",
        "body": body(paths if paths is not None else [f"src/m{number}/"], depends),
        "state": "OPEN",
        "stateReason": None,
        "labels": names,
        "assignees": [],
        "editedAt": None,
        "approval": {"actor": "owner", "at": "2029-12-31T12:00:00Z"} if approved else None,
        "approvedRevisions": [],
        "blockedBy": [],
        "pullRequests": [],
    }
    value.update(changes)
    return value


def merged(number, base="main", **changes):
    return issue(number, state="CLOSED", stateReason="COMPLETED",
                 pullRequests=[{"number": number + 100, "state": "MERGED", "base": base}], **changes)


def snapshot(*issues, write=True, **changes):
    value = {"schema": 1, "repo": "example/service", "complete": True,
             "permissions": {"write": write}, "issues": copy.deepcopy(list(issues)), "pulls": []}
    value.update(changes)
    return value


def claim(number, *, owner="worker-a", state="active", expires=None, paths=None, **changes):
    value = {"issue": number, "revision": "0" * 64, "owner": owner, "token": "1-aaaaaaaaaaaa",
             "state": state, "paths": paths or [f"src/m{number}/"],
             "claimedAt": stamp(NOW), "expiresAt": stamp(expires or later(hours=1))}
    value.update(changes)
    return value


class GitFixture(unittest.TestCase):
    """A bare remote and separate clones. The clones stand in for separate machines."""

    object_format = "sha1"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sim-factory-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for key in list(os.environ):
            if key.startswith("GIT_"):
                del os.environ[key]
        os.environ.update({
            "HOME": str(self.root), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        })
        self.remote = self.root / "remote.git"
        self.git(self.root, "init", "-q", "--bare", "-b", "main",
                 f"--object-format={self.object_format}", str(self.remote))
        self.one = self.clone("one")
        self.commit(self.one, {"README.md": "service\n", "check.py": CHECK}, "Start")
        self.git(self.one, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.two = self.clone("two")

    def git(self, cwd, *args, check=True):
        result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, timeout=30)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def clone(self, name):
        path = self.root / name
        self.git(self.root, "clone", "-q", str(self.remote), str(path))
        self.git(path, "symbolic-ref", "HEAD", "refs/heads/main")
        return path

    def commit(self, repo, files, message="Change"):
        for name, text in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        return self.git(repo, "rev-parse", "HEAD")

    def remote_tip(self, ref):
        out = self.git(self.root, "ls-remote", str(self.remote), ref)
        return out.split()[0] if out else None

    def write_json(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def cli(self, *args, cwd=None, code=0):
        result = subprocess.run([sys.executable, "-B", str(CLI), *map(str, args)], cwd=cwd or self.one,
                                text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else result.stderr


# The build fails only when both halves of a rename are present, as in the manual run.
CHECK = '''import pathlib, sys
kind = sys.argv[1]
print("ran", kind)
if pathlib.Path("fail-" + kind).exists():
    sys.exit(7)
if kind == "build" and pathlib.Path("renamed").exists() and pathlib.Path("uses-old-name").exists():
    sys.exit("old name is missing")
'''
