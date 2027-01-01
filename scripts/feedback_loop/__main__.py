"""Commands: triage, weekly, check FILE. Run from the repository root with python3 -m scripts.feedback_loop."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any

from . import loop, report, review
from .github_api import Api, ApiError, http_send

ROOT = Path(__file__).resolve().parents[2]


def known_skills() -> set[str]:
    return ({path.parent.name for path in ROOT.glob("skills/*/SKILL.md")}
            | {path.name for path in ROOT.glob("extensions/*") if path.is_dir()} | {"repository"})


def known_tests() -> set[str]:
    """List test modules only. A fixture or a helper does not test anything."""
    return {path.relative_to(ROOT).as_posix() for pattern in ("test_*.py", "*.test.mjs")
            for path in ROOT.glob(f"tests/**/{pattern}")}


def event_issue() -> tuple[int, bool] | None:
    """Return the issue number and whether the run can change an approval. Return None for a closed issue.

    The workflow admits comments only from collaborators. Visitors cannot set labels.
    """
    event: Any = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    issue = event.get("issue") if isinstance(event, dict) else None
    number = issue.get("number") if isinstance(issue, dict) else None
    if type(number) is not int or number < 1:
        raise loop.LoopError("the event has no issue number")
    if issue.get("state") == "closed":
        return None
    return number, "comment" in event or loop.APPROVED in {label["name"] for label in issue.get("labels", [])}


def check(name: str) -> int:
    """Check a report before a person sends it. This command does not use the network or repeat the text."""
    try:
        text = sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"The command could not read the report: {type(exc).__name__}", file=sys.stderr)
        return 1
    found = report.parse(text, known_skills())
    problems = [f"correct this section: {name}" for name in (found.problems if found else ["Report format"])]
    problems += [f"remove this possible secret: {kind}" for kind in report.secret_kinds(text)]
    problems += [f"remove this private detail: {kind}" for kind in report.private_kinds(text)]
    print("\n".join(problems) or "The report is complete. Read it again before you make it public.")
    return 1 if problems else 0


def main(args: list[str]) -> int:
    if len(args) == 2 and args[0] == "check":
        return check(args[1])
    if args not in (["triage"], ["weekly"]):
        print("Use: triage, weekly, or check FILE", file=sys.stderr)
        return 2
    try:
        config = loop.check_config(json.loads((ROOT / ".github/feedback.json").read_text(encoding="utf-8")),
                                   os.environ["GITHUB_REPOSITORY_OWNER"])
        send = http_send(os.environ["GITHUB_TOKEN"], os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                         pause=1 if args == ["weekly"] else 0)
        api = Api(os.environ["GITHUB_REPOSITORY"], send)
        if args == ["triage"]:
            issue = event_issue()
            if issue:
                loop.triage(api, config, known_skills(), issue[0], urgent=issue[1])
            return 0
        failed = review.weekly(api, config, known_skills(), known_tests(), datetime.now(timezone.utc))
        if failed:
            print(f"The review could not check {failed} issues", file=sys.stderr)
        return 1 if failed else 0
    except (ApiError, loop.LoopError) as exc:
        print(f"Feedback loop stopped: {exc}", file=sys.stderr)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Feedback loop stopped: {type(exc).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
