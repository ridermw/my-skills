"""Git commands for sim-factory. The only remote writes are fenced pushes made by ClaimStore."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Any
import uuid

from factory_queue import FactoryError

NETWORK_TIMEOUT = 120
# An inherited GIT_DIR or index would redirect a command to a different repository.
UNSAFE_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
              "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")


def run_git(repo: Path, *args: str, env: dict[str, str] | None = None, data: str | None = None,
            timeout: int = NETWORK_TIMEOUT) -> subprocess.CompletedProcess:
    full = {key: value for key, value in os.environ.items() if key not in UNSAFE_ENV}
    full.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(env or {})})
    # Use bytes. In text mode, Windows writes \r\n into the shared record, and then no computer can read its size.
    source = None if data is None else data.encode("utf-8", "replace")
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], env=full, input=source, capture_output=True,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"git {args[0]} did not finish in {timeout} seconds")
    except FileNotFoundError as exc:
        raise FactoryError("git is not on PATH") from exc
    out, err = (raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
                for raw in (result.stdout, result.stderr))
    return subprocess.CompletedProcess(result.args, result.returncode, out, err)


def git_exact(repo: Path, *args: str, **options: Any) -> str:
    """Return the output without a change. File names can start or end with a space."""
    result = run_git(repo, *args, **options)
    if result.returncode:
        raise FactoryError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()[-600:]}")
    return result.stdout


def git(repo: Path, *args: str, **options: Any) -> str:
    return git_exact(repo, *args, **options).strip()


def commit_id(repo: Path, name: str) -> str:
    if not name or name.startswith("-"):
        raise FactoryError(f"{name!r} is not a commit")
    result = run_git(repo, "rev-parse", "--verify", "--quiet", name + "^{commit}")
    if result.returncode:
        raise FactoryError(f"{name!r} is not a commit in this clone; fetch it first")
    return result.stdout.strip()


def has_commit(repo: Path, oid: str) -> bool:
    return run_git(repo, "cat-file", "-e", oid + "^{commit}").returncode == 0


def remote_tip(repo: Path, remote: str, ref: str) -> str | None:
    """Read one ref from the server. Return None only when the server confirms that it is absent."""
    result = run_git(repo, "ls-remote", "--exit-code", remote, ref)
    if result.returncode == 2:
        return None
    if result.returncode:
        raise FactoryError(f"Cannot read {ref} from {remote}: {result.stderr.strip()[-600:]}")
    for line in result.stdout.splitlines():
        oid, _, name = line.partition("\t")
        if name == ref:
            return oid
    return None


def remote_tips(repo: Path, remote: str, refs: list[str]) -> list[str | None]:
    """Read several refs in one request, so that the values belong to the same time."""
    found = dict(line.split("\t")[::-1] for line in git(repo, "ls-remote", remote, *refs).splitlines())
    return [found.get(ref) for ref in refs]


def fetch_ref(repo: Path, remote: str, ref: str) -> str:
    """Fetch one ref without a change to branches, tags or FETCH_HEAD in the clone."""
    temporary = f"refs/sim-factory-tmp/{uuid.uuid4().hex}"
    git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
        remote, f"+{ref}:{temporary}")
    try:
        return git(repo, "rev-parse", "--verify", temporary)
    finally:
        run_git(repo, "update-ref", "-d", temporary)


def is_ancestor(repo: Path, old: str, new: str) -> bool:
    result = run_git(repo, "merge-base", "--is-ancestor", old, new)
    if result.returncode not in (0, 1):
        raise FactoryError(f"Cannot compare {old[:12]} with {new[:12]}: {result.stderr.strip()[-300:]}")
    return result.returncode == 0


def remote_url(repo: Path, remote: str, *, push: bool = False) -> str:
    """Return the one address of a remote. Git pushes to all addresses, but shows only the first by default."""
    urls = git(repo, "remote", "get-url", "--all", *(["--push"] if push else []), remote).splitlines()
    if len(urls) != 1:
        raise FactoryError(f"remote {remote} must have one {'push' if push else 'fetch'} address, not {len(urls)}")
    return urls[0]


def default_branch(repo: Path, remote: str) -> str:
    match = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", git(repo, "ls-remote", "--symref", remote, "HEAD"), re.M)
    if not match:
        raise FactoryError(f"Cannot find the default branch of {remote}. Give --base")
    return match[1]


def is_local_remote(repo: Path, remote: str) -> bool:
    def local(url: str) -> bool:
        if url.startswith("file:///"):
            return True
        # Git uses the same rule: a colon before the first slash means SSH or a transport helper.
        drive = os.name == "nt" and re.match(r"[A-Za-z]:[\\/]", url)
        return (bool(drive) or ":" not in url.partition("/")[0]) and (Path(repo) / url).is_dir()
    return local(remote_url(repo, remote)) and local(remote_url(repo, remote, push=True))
