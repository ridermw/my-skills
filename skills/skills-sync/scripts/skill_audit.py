#!/usr/bin/env python3
"""Find installed skills that cost context without earning it, and archive them reversibly."""

import argparse
import collections
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys

DESCRIPTION_BUDGET = 15_000  # Copilot CLI's default SKILL_CHAR_BUDGET
HEAVY_SESSIONS = 10


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    # COPILOT_HOME is ignored on purpose: hosts such as Scout point it at their own state.
    parser.add_argument("--home", type=Path, default=Path.home() / ".copilot")
    parser.add_argument("--agents-skills", type=Path, default=Path.home() / ".agents/skills")
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("audit", help="report what to keep, archive or test (read-only)")
    audit.add_argument("--days", type=int, default=60, help="a use this recent keeps a skill")
    audit.add_argument("--grace", type=int, default=30, help="ignore unused skills newer than this")
    audit.add_argument("--inventory", type=Path, help="saved `copilot skill list --json` output")
    audit.add_argument("--scout-sessions", type=Path,
                       default=Path.home() / ".scout/copilot/session-state")
    audit.add_argument("--json", type=Path, dest="output", help="also write the full result here")
    for name in ("archive", "restore", "keep"):
        commands.add_parser(name).add_argument("names", nargs="+")
    commands.add_parser("archived")
    return parser.parse_args(argv)


def bare(name):
    return (name or "").split(":")[-1].lower()


def load_inventory(home, saved):
    """Return (skills, load problems) as the CLI itself resolves them."""
    if saved:
        return json.loads(saved.read_text()), []
    result = subprocess.run(
        ["copilot", "skill", "list", "--json"], cwd=Path.home(), text=True,
        env={**os.environ, "COPILOT_HOME": str(home)}, capture_output=True, timeout=120,
    )
    if result.returncode:
        sys.exit(f"copilot skill list failed: {result.stderr.strip()}")
    problems = [line.strip(" •") for line in result.stderr.splitlines() if "SKILL.md:" in line]
    return json.loads(result.stdout), problems


def session_repository(log):
    workspace = log.parent / "workspace.yaml"
    if not workspace.exists():
        return None
    text = workspace.read_text(errors="replace")
    for key in ("repository", "git_root", "cwd"):
        match = re.search(rf"^{key}:\s*(.+)$", text, re.M)
        if match:
            return match.group(1).strip().rstrip("/").split("/")[-1]
    return None


def load_usage(home, scout_sessions, known):
    """Count skill loads per session from Copilot logs and Scout's m_get_skill calls."""
    usage = collections.defaultdict(lambda: {
        "sessions": set(), "asked": 0, "chars": 0, "last": "", "repos": collections.Counter()})
    dates = []
    logs = [*home.glob("session-state/*/events.jsonl"), *scout_sessions.glob("*/events.jsonl")]
    for log in logs:
        repository = None
        with log.open(errors="replace") as lines:
            for line in lines:
                if '"skill.invoked' not in line and "m_get_skill" not in line:
                    continue
                try:
                    event = json.loads(line)
                    data, day = event["data"], event["timestamp"][:10]
                except (ValueError, KeyError, TypeError):
                    continue
                kind = event.get("type", "")
                if kind in ("skill.invoked", "skill.invoked_ref"):
                    name = bare(data.get("name"))
                    chars = data.get("contentLength") or len(data.get("content") or "")
                    asked = data.get("trigger") == "user-invoked"
                elif kind == "tool.execution_start" and data.get("toolName") == "m_get_skill":
                    arguments = data.get("arguments") or {}
                    if isinstance(arguments, str):
                        arguments = json.loads(arguments)
                    name, chars, asked = bare(arguments.get("name")), 0, False
                    # Scout lists plugin skills as agency-<plugin>-<skill>.
                    if name.startswith("agency-") and name not in known:
                        name = max((k for k in known if name.endswith("-" + k)), key=len, default=name)
                else:
                    continue
                repository = repository or session_repository(log) or "?"
                entry = usage[name]
                entry["sessions"].add(log.parent.name)
                entry["asked"] += asked
                entry["chars"] += chars
                entry["last"] = max(entry["last"], day)
                entry["repos"][repository] += 1
                dates.append(day)
    return usage, len(logs), (min(dates), max(dates)) if dates else None


def skill_directory(skill):
    path = Path(skill["path"])
    return path.parent if path.name == "SKILL.md" else path


def installed_days(directory, today):
    try:
        info = directory.lstat()
    except OSError:
        return None
    created = getattr(info, "st_birthtime", None) or min(info.st_ctime, info.st_mtime)
    return (today - dt.date.fromtimestamp(created)).days


def references(skill, names):
    """Names of other skills that this skill's entry point tells the agent to use."""
    try:
        text = (skill_directory(skill) / "SKILL.md").read_text(errors="replace")
    except OSError:
        return set()
    mentioned = re.findall(r"[`/]([a-z0-9][\w.-]+)(?=[`\s,.;:)/]|$)", text, re.I | re.M)
    return ({bare(name).rstrip(".") for name in mentioned} & names) - {bare(skill["name"])}


def classify(skills, usage, kept, days, grace, today):
    cutoff = (today - dt.timedelta(days=days)).isoformat()
    names = {bare(skill["name"]) for skill in skills}
    rows = []
    for skill in skills:
        name = bare(skill["name"])
        used = usage.get(name)
        age = installed_days(skill_directory(skill), today)
        if skill.get("source") == "builtin" or name in kept:
            verdict = "keep"
        elif used and used["last"] >= cutoff:
            verdict = "active"
        elif used:
            verdict = "stale"
        elif age is None or age < grace:
            verdict = "new"
        else:
            verdict = "unused"
        rows.append({
            "name": skill["name"], "source": skill.get("source"), "path": skill["path"],
            "enabled": skill.get("enabled", True), "verdict": verdict, "installed_days": age,
            "description_chars": len(skill.get("description") or ""),
            "sessions": len(used["sessions"]) if used else 0,
            "asked": used["asked"] if used else 0,
            "chars_loaded": used["chars"] if used else 0,
            "last_used": used["last"] if used else None,
            "repos": [repo for repo, _ in used["repos"].most_common(3)] if used else [],
            "needed_by": [],
        })
    by_name = {bare(row["name"]): row for row in rows}
    for skill, row in zip(skills, rows):
        if row["verdict"] in ("keep", "active"):
            for other in references(skill, names):
                if by_name[other]["verdict"] in ("stale", "unused"):
                    by_name[other]["needed_by"].append(row["name"])
    return rows


def heavy(rows):
    """Skills agents load often that people almost never ask for: test whether they help."""
    found = [row for row in rows if row["verdict"] == "active"
             and row["sessions"] >= HEAVY_SESSIONS and row["asked"] * 20 < row["sessions"]]
    return sorted(found, key=lambda row: -row["chars_loaded"])


def report(rows, problems, logs, dates, days, grace):
    total = sum(row["description_chars"] for row in rows if row["enabled"])
    print(f"{len(rows)} skills, {total:,} description characters "
          f"(Copilot CLI describes about {DESCRIPTION_BUDGET:,}, then lists names, then hides the rest)")
    print(f"Evidence: {logs} session logs"
          + (f", skill use from {dates[0]} to {dates[1]}" if dates else ", no skill use recorded"))

    def section(title, chosen, detail):
        if chosen:
            print(f"\n{title} ({len(chosen)}, {sum(r['description_chars'] for r in chosen):,} characters)")
            for row in chosen:
                print(f"  {row['name']:44} {detail(row)}")

    def pick(verdict):
        return sorted((r for r in rows if r["verdict"] == verdict and not r["needed_by"]),
                      key=lambda r: r["path"])

    section(f"ARCHIVE: never used, installed {grace}+ days", pick("unused"), lambda r: r["source"])
    section(f"REVIEW: not used in {days} days; move to the project if it has only one", pick("stale"),
            lambda r: f"last {r['last_used']}  {', '.join(r['repos'])}")
    section("KEEP FOR NOW: idle, but an active skill refers to it",
            [r for r in rows if r["needed_by"]], lambda r: "used by " + ", ".join(sorted(r["needed_by"])[:3]))
    section("TEST: loaded often, almost never asked for", heavy(rows),
            lambda r: f"{r['sessions']} sessions, asked {r['asked']}, {r['chars_loaded']:,} characters loaded")
    if problems:
        print(f"\nBROKEN: the CLI cannot load these ({len(problems)})")
        for problem in problems:
            print(f"  {problem}")
    counts = collections.Counter(row["verdict"] for row in rows)
    print("\n" + ", ".join(f"{count} {verdict}" for verdict, count in counts.most_common()))


def read_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def archive(args):
    store = args.home / "skills-archive"
    manifest = read_json(store / "manifest.json", [])
    failed = False
    for name in args.names:
        found = [(root, root / name) for root in (args.home / "skills", args.agents_skills)
                 if os.path.lexists(root / name)]
        if not found:
            print(f"skipped {name}: not a personal skill; for a plugin skill run "
                  f"`copilot skill disable <plugin>:{name}`")
            failed = True
        for root, source in found:
            target = store / ("agents" if root == args.agents_skills else "copilot") / name
            if os.path.lexists(target):
                print(f"skipped {name}: already archived at {target}")
                failed = True
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)  # moves a symlink itself, never the folder it points to
            manifest.append({"name": name, "from": str(source), "to": str(target),
                             "date": dt.date.today().isoformat()})
            (store / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
            print(f"archived {name}")
    return failed


def restore(args):
    path = args.home / "skills-archive/manifest.json"
    manifest = read_json(path, [])
    wanted = {entry["name"] for entry in manifest} if args.names == ["all"] else set(args.names)
    remaining, failed = [], bool(wanted - {entry["name"] for entry in manifest})
    for entry in manifest:
        if entry["name"] not in wanted:
            remaining.append(entry)
        elif os.path.lexists(entry["from"]):
            print(f"skipped {entry['name']}: {entry['from']} already exists")
            remaining.append(entry)
            failed = True
        else:
            Path(entry["to"]).rename(entry["from"])
            print(f"restored {entry['name']}")
    if manifest:
        path.write_text(json.dumps(remaining, indent=2) + "\n")
    return failed


def main(argv=None):
    args = parse_args(argv)
    keep_file = args.home / "skills-keep.txt"
    kept = {bare(line.strip()) for line in keep_file.read_text().splitlines()} if keep_file.exists() else set()
    if args.command == "archive":
        return archive(args)
    if args.command == "restore":
        return restore(args)
    if args.command == "archived":
        for entry in read_json(args.home / "skills-archive/manifest.json", []):
            print(f"{entry['date']}  {entry['name']}")
        return 0
    if args.command == "keep":
        keep_file.write_text("\n".join(sorted(kept | {bare(name) for name in args.names})) + "\n")
        return 0
    skills, problems = load_inventory(args.home, args.inventory)
    known = {bare(skill["name"]) for skill in skills}
    usage, logs, dates = load_usage(args.home, args.scout_sessions, known)
    rows = classify(skills, usage, kept, args.days, args.grace, dt.date.today())
    report(rows, problems, logs, dates, args.days, args.grace)
    if args.output:
        args.output.write_text(json.dumps(rows, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
