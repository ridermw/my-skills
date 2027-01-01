"""Prepare a report for the upstream project. The tool sends it only after a person confirms the exact text."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import re
import secrets
import unicodedata
from typing import Any

from factory_git import git
from factory_github import run_gh
from factory_learn import group, local_cases, local_folder
from factory_queue import FactoryError

KINDS = ("bug", "improvement", "feedback")
SEVERITIES = ("Blocks the work", "Wrong result", "Small problem")
EMPTY = "_No response_"
BOX = "- [ ] I removed private code, names, logs and secrets."
CODE = "[code removed]"
MAX_FIELD = 4000
# Terminal sequences: colors and cursor moves, then titles and links, then short forms.
ESCAPE_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|$)"
                       r"|\x1b[ -/]*[0-~]", re.M)
ENDING = r"(?:[A-Za-z][A-Za-z0-9]{0,7})"
# Each pattern starts only at the start of a word or line. Other starts make the time grow too fast.
# The order is important: a later pattern must not see part of an earlier match.
REMOVE_FIRST = (
    (re.compile(r"(?:\x60{3}|~{3}).*", re.S), CODE),  # A fence can contain other fence marks, so remove all after it.
    (re.compile(r"(?<!\x60)(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)", re.S), CODE),
    (re.compile(r"\x60.*?(?=\n[ \t]*\n|\Z)", re.S), CODE),  # The end is not certain.
    (re.compile(r"<(code|pre|samp|kbd)\b.*?(</\1\s*>|\Z)", re.S | re.I), CODE),
    (re.compile(r"<!--.*?(-->|\Z)", re.S), ""),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY.*?(?:-----END[^\n]*|\Z)", re.S), "[secret removed]"),
    # Quoted lines are copied material. An indent after any list mark is code.
    (re.compile(r"(?m)^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*>.*$"), "[quote removed]"),
    (re.compile(r"(?m)^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*(?<=    )\S.*$"), CODE),
    (re.compile(r"(?m)^(?:[ ]*(?:[-*+]|\d+[.)]))*[ ]*\t.*\S.*$"), CODE),
    # If the end of a secret is not certain, remove the rest of the paragraph or of the text.
    (re.compile(r"[\"']?(?<![\w-])[\w-]*(?:password|passwd|pwd|secret|token|credential|authorization|"
                r"(?:api|access|account|private)[ _-]?key|connection[ _-]?string)[\w-]*[\"']?\s*[:=]\s*"
                r"(?:\"{3}.*?(?:\"{3}|\Z)|'{3}.*?(?:'{3}|\Z)|\"(?:\\.|[^\"\\])*(?:\"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z))?"
                r".*?(?=\n[ \t]*\n|\Z)", re.I | re.S), "[secret removed]"),
)
REMOVE = (
    (re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://\S+", re.I), "[link removed]"),
    (re.compile(r"(?<!\S)[^\s@]+@\S+"), "[address removed]"),
    (re.compile(r"\b(?:(?:gh[a-z]_|github_pat_|sk-|xox[a-z]-|AKIA|AIza|eyJ)[\w.-]+|ASIA[A-Z0-9]{8,}|sig=\S+)"),
     "[secret removed]"),
    (re.compile(r"(?<!\S)[^\s/\\]*[/\\]\S*"), "[path removed]"),
    (re.compile(r"(?<![\w.])\.[A-Za-z][\w.-]*|(?<![\w-])[\w-]+(?:\.[\w-]+)*\." + ENDING + r"\b"), "[file removed]"),
    (re.compile(r"(?<![\w@])@[\w-]+"), "[name removed]"),
    (re.compile(r"#\d+\b"), "[issue removed]"),
    (re.compile(r"\b[0-9a-f]{7,}\b", re.I), "[id removed]"),
)


def _plain(text: str) -> str:
    """Use one form for each character, and remove invisible ones. They can hide a private name from the filters."""
    text = ESCAPE_RE.sub("", text)
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n"))
    return "".join(c if c in "\n\t" or c.isprintable() else " " if c.isspace() else "" for c in text)


def redact(text: str, private: list[str]) -> str:
    """Remove code, links, paths, IDs and the known private names. A person must still read the result."""
    text = _plain(text)
    for pattern, replacement in REMOVE_FIRST:
        text = pattern.sub(replacement, text)
    for pattern, replacement in REMOVE:
        text = pattern.sub(replacement, text)
    for words in sorted({tuple(_plain(v).split()) for v in private if v} - {()}, key=lambda w: -len("".join(w))):
        value = r"\s+".join(re.escape(word) for word in words)
        text = re.sub(rf"(?<![^\W_]){value}(?![^\W_])", "[name removed]", text, flags=re.I)
    # A heading or a check box in the text could change the meaning of the report.
    return re.sub(r"(?m)^[ \t]*(#+[ \t]*|[-*][ \t]*\[.\][ \t]*)", "", text).strip()


def confirmed(text: str) -> str:
    """Return the text that is sent. Only the check box is different from the draft."""
    return text.replace(BOX, BOX.replace("[ ]", "[X]"))


def source_id(repo: Path) -> str:
    """Use one random value for each clone. It lets the upstream project count separate sources."""
    path = local_folder(repo) / "source-id"
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.token_hex(8)
        complete = path.with_name(f"source-id.{value}")
        complete.write_text(value, encoding="ascii")
        try:
            os.link(complete, path)  # This shows the complete file, and it never replaces an earlier one.
        except FileExistsError:
            pass
        finally:
            complete.unlink()
    return path.read_text(encoding="ascii").strip()


def tool_version() -> str:
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
        digest.update(path.read_bytes())
    return f"content-{digest.hexdigest()[:12]}"


def draft(repo: Path, config: dict[str, Any], *, kind: str, severity: str, what: str, expected: str,
          steps: str = "", related: int | None = None, private: list[str] | None = None) -> dict[str, str]:
    """Write the report to a local file and return its exact text and digest."""
    if kind not in KINDS or severity not in SEVERITIES:
        raise FactoryError(f"Use a kind from {KINDS} and a severity from {SEVERITIES}")
    fields = {"what": what, "expected": expected, "steps": steps}
    long = [name for name, value in fields.items() if len(value) > MAX_FIELD]
    if long:
        raise FactoryError(f"{', '.join(long)}: use {MAX_FIELD} characters or fewer. Describe the problem in your own "
                           "words, and do not paste logs")
    needed = {"what": what, "expected": expected, **({} if kind == "improvement" else {"steps": steps})}
    empty = [name for name, value in needed.items() if not redact(value, [])]
    if empty:
        raise FactoryError(f"Give text for {', '.join(empty)}. The upstream format needs it for a {kind} report")
    names = [config["host"], config["repo"], *config["repo"].split("/"), config["account"], *config["approvers"],
             *(private or [])]
    counts = "\n".join(f"- {code}: {len(cases)} separate case{'s' if len(cases) > 1 else ''}"
                       for code, cases in sorted(group(local_cases(repo)).items()))
    version = git(repo, "version").replace("git version", "Git")
    environment = f"{platform.system()} {platform.release()}, Python {platform.python_version()}, {version}"
    sections = (
        ("Report format", f"my-skills-report/v1 {kind}"), ("Skill", "sim-factory"),
        ("Skill version or commit", tool_version()), ("Severity", severity),
        ("What happened", redact(what, names)), ("What you expected", redact(expected, names)),
        ("Steps to reproduce", redact(steps, names)),
        ("Evidence", counts or "No repeated refusal is in the local history."), ("Environment", environment),
        ("Related report", f"#{related}" if related else ""), ("Source ID", source_id(repo)), ("Safety check", BOX))
    text = "\n\n".join(f"### {name}\n\n{value or EMPTY}" for name, value in sections) + "\n"
    digest = hashlib.sha256(confirmed(text).encode()).hexdigest()
    path = local_folder(repo) / "feedback" / f"{digest}.md"
    if path.with_suffix(".sending").exists():
        raise FactoryError("The tool sent or tried to send this exact text before. Look in the upstream project. "
                           f"To try again, remove {path.with_suffix('.sending')}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return {"text": text, "digest": digest, "file": str(path)}


def send(repo: Path, config: dict[str, Any], digest: str, run: Any = run_gh) -> str:
    """Create one public issue. The digest is the hash of the exact text that a person confirmed."""
    settings = config["feedback"]
    if not settings["enabled"] or not settings["repo"]:
        raise FactoryError("Feedback is off. Set feedback.enabled and feedback.repo in the config to use it")
    path = local_folder(repo) / "feedback" / f"{digest}.md"
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not path.is_file():
        raise FactoryError("There is no unsent draft with this digest. Make a draft and read it first")
    text = confirmed(path.read_bytes().decode())
    if hashlib.sha256(text.encode()).hexdigest() != digest:
        raise FactoryError("The draft changed after it was made. Make a new draft and read it")
    try:
        # Only one process can create this file, and nothing removes it. The same text cannot be sent twice.
        path.with_suffix(".sending").open("x").close()
    except FileExistsError as exc:
        raise FactoryError("The tool sent or tried to send this exact text before") from exc
    title = re.search(r"### What happened\n\n(.*)", text)[1][:80]
    result = run(["issue", "create", "--repo", f"{settings['host']}/{settings['repo']}",
                  "--title", f"sim-factory: {title}", "--body-file", "-"], text)
    if result.returncode:
        raise FactoryError(f"The result is not known. Look in {settings['repo']} before you make a new draft: "
                           f"{result.stderr.strip()[-500:]}")
    path.with_suffix(".sent").write_text(result.stdout, encoding="utf-8")
    path.unlink(missing_ok=True)
    return result.stdout.strip()
