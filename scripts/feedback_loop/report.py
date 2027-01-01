"""Read report format v1 and inspect untrusted issue text. Pure functions, no network."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Any

FORMAT = "my-skills-report/v1"
KINDS = ("bug", "improvement", "feedback")
SEVERITIES = {"Blocks the work": 3, "Wrong result": 2, "Small problem": 1}
SECTIONS = (
    "Report format", "Skill", "Skill version or commit", "Severity", "What happened", "What you expected",
    "Steps to reproduce", "Evidence", "Environment", "Related report", "Source ID", "Safety check",
)
OPTIONAL = {"Related report", "Source ID"}
OPTIONAL_FOR_IMPROVEMENT = {"Steps to reproduce", "Evidence", "Environment"}
MAX_TEXT = 65_536  # GitHub does not accept a longer issue body.

FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
WORD_RE = re.compile(r"[^\W_]{3,40}")
STOP_WORDS = frozenset(
    "and are but can did does for from has have how its not our that the then this use was were what when with you "
    "your skill reports report".split())

SECRETS = (
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{40,255})")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,200}")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]{1,12} ){0,3}PRIVATE KEY")),
    ("API key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{32,200}|AIza[A-Za-z0-9_-]{35})")),
    ("JSON web token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,2000}\.eyJ[A-Za-z0-9_-]{8,4000}\.[A-Za-z0-9_-]{8,}")),
    ("Azure key or signature", re.compile(r"\b(?:AccountKey|SharedAccessKey|sig)=[A-Za-z0-9+/%]{40,200}")),
)
ASSIGNMENT_RE = re.compile(
    r"(?i)(?:password|passwd|secret|token|api[_-]?key)[\"']?[ \t]{0,3}[:=][ \t]{0,3}[\"']?([^\s\"'<>$`{}]{8,200})")
PRIVATE = (
    ("home folder path", re.compile(r"(?i)(?:/Users/|/home/|\b[A-Z]:\\Users\\)[A-Za-z0-9._-]{1,64}")),
    ("email address", re.compile(
        r"(?i)(?<![A-Z0-9._%+-])[A-Z0-9._%+-]{1,64}@(?!example\.|users\.noreply\.)[A-Z0-9-]{1,63}\.[A-Z][A-Z0-9.-]{1,60}")),
)
HIDDEN_RE = re.compile(
    "<!--|[\u00ad\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
    "|^[ \t]{0,3}\\[[^\\]\n]{1,200}\\]:", re.M)


@dataclass
class Report:
    kind: str | None = None
    skill: str | None = None
    severity: int = 0
    related: int | None = None
    source_id: str | None = None
    problems: list[str] = field(default_factory=list)
    sections: dict[str, str] = field(default_factory=dict)


def normal(value: Any) -> str:
    return (value or "").replace("\r\n", "\n").replace("\r", "\n")


def revision(number: int, title: Any, body: Any) -> str:
    """Identify the exact text that an owner approves. sim-factory uses the same calculation."""
    scope = [number, normal(title), normal(body)]
    return hashlib.sha256(json.dumps(scope, ensure_ascii=True).encode()).hexdigest()


def _sections(body: str) -> tuple[dict[str, str], set[str]]:
    """Split the text at known headings outside code fences. A repeated heading is not trusted."""
    found: dict[str, list[str]] = {}
    repeated: set[str] = set()
    current: str | None = None
    fence = ""
    for line in body.split("\n"):
        mark = FENCE_RE.fullmatch(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
        elif mark:
            fence = mark[1]
        elif line.startswith("### ") and line[4:].strip() in SECTIONS:
            name = line[4:].strip()
            if current is None and name != SECTIONS[0]:
                continue
            if name in found:
                repeated.add(name)
            current = name
            found.setdefault(name, [])
            continue
        if current:
            found[current].append(line)
    text = {name: "\n".join(lines).strip() for name, lines in found.items()}
    return {name: "" if value == "_No response_" else value for name, value in text.items()}, repeated


def parse(body: Any, skills: set[str]) -> Report | None:
    """Return None when the text is not a report. The result names problems but never quotes the text."""
    sections, repeated = _sections(normal(body)[:MAX_TEXT])
    if not sections:
        return None
    result = Report(sections=sections)

    def value(name: str) -> str:
        return "" if name in repeated else sections.get(name, "")

    name, _, kind = value("Report format").partition(" ")
    result.kind = kind if name == FORMAT and kind in KINDS else None
    result.skill = value("Skill") if value("Skill") in skills else None
    result.severity = SEVERITIES.get(value("Severity"), 0)
    related = re.fullmatch(r"#?([1-9][0-9]{0,8})", value("Related report"))
    result.related = int(related[1]) if related else None
    if re.fullmatch(r"[0-9a-f]{8,64}", value("Source ID")):
        result.source_id = value("Source ID")

    valid = {
        "Report format": result.kind, "Skill": result.skill, "Severity": result.severity,
        "Safety check": re.match(r"- \[[xX]\] ", value("Safety check")),
    }
    optional = OPTIONAL | (OPTIONAL_FOR_IMPROVEMENT if result.kind == "improvement" else set())
    result.problems = [name for name in SECTIONS
                       if name in repeated or (name not in optional and not valid.get(name, value(name)))]
    return result


def secret_kinds(text: str) -> list[str]:
    """Name the kinds of secret that the text appears to contain. Never return the value."""
    found = [kind for kind, pattern in SECRETS if pattern.search(text)]
    if not found and any(re.search(r"[0-9]", m[1]) and re.search(r"[A-Za-z]", m[1])
                         for m in ASSIGNMENT_RE.finditer(text)):
        found.append("password or token value")
    return found


def private_kinds(text: str) -> list[str]:
    return [kind for kind, pattern in PRIVATE if pattern.search(text)]


def hidden_text(text: str) -> bool:
    """Find text that GitHub does not show, because an agent can still read it."""
    return bool(HIDDEN_RE.search(text))


def words(text: str) -> frozenset[str]:
    """Return at most 400 different words for the similarity check."""
    found: set[str] = set()
    for match in WORD_RE.finditer(text[:MAX_TEXT].casefold()):
        if match[0] not in STOP_WORDS:
            found.add(match[0])
            if len(found) == 400:
                break
    return frozenset(found)


def similar(left: frozenset[str], right: frozenset[str]) -> float:
    """Return 0 to 1. Fewer than four shared words are not evidence."""
    shared = len(left & right)
    return 2 * shared / (len(left) + len(right)) if shared >= 4 else 0.0
