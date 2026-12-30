#!/usr/bin/env python3
"""Find installed skills that cost context without earning it, and archive them reversibly."""

import argparse
import collections
import ctypes
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

DESCRIPTION_BUDGET = 15_000  # Copilot CLI's default SKILL_CHAR_BUDGET
HEAVY_SESSIONS = 10
CLI, SCOUT = "Copilot CLI", "Scout"
TRUSTED = ("keep", "active", "new")  # verdicts that also protect the skills they refer to
MALFORMED = (ValueError, KeyError, TypeError, AttributeError, RecursionError)
# A skill described in a logged system prompt: Copilot CLI's form, then Scout's. Skills the CLI
# lists by name only, or hides, do not match: the agent never learned what they do.
DESCRIBED = re.compile(r"<skill>\s*<name>([^<\n]+)</name>\s*<description>\s*[^<\s]|^- \*\*/([^*\n]+)\*\*: *\S", re.M)
# A possible skill name, with what marks it as one: a leading ` or / or skills/ or skill:, or a trailing "skill" or path.
MENTION = re.compile(
    r"(?<![\w-])(`|/|skills/|skill:\s*)?([a-z0-9][\w-]*(?:[.:][a-z0-9][\w-]*)*)(?=(`?\s+skills?\b|/SKILL\.md)?)", re.I)
DECORATION = re.compile(r"""[*"'\[\]]|\b_+|_+\b""")  # Markdown emphasis, quotes and link brackets around a name
TIMESTAMP = re.compile(r'"timestamp"\s*:\s*"(\d{4}-\d\d-\d\d)')


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    # COPILOT_HOME is ignored on purpose: hosts such as Scout point it at their own state.
    parser.add_argument("--home", type=Path, default=Path.home() / ".copilot")
    parser.add_argument("--agents-skills", type=Path, default=Path.home() / ".agents/skills")
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("audit", help="report what to keep, archive or test (read-only)")
    audit.add_argument("--days", type=int, default=60, help="a use this recent keeps a skill")
    audit.add_argument("--grace", type=int, default=30, help="ignore unused skills newer than this")
    audit.add_argument("--min-described", type=int, default=14,
                       help="separate days on which an idle skill must have been described before it is suggested")
    audit.add_argument("--inventory", type=Path, help="saved `copilot skill list --json` output")
    audit.add_argument("--scout-sessions", type=Path, help="Scout's session logs, or `none` to leave them out",
                       default=Path.home() / ".scout/copilot/session-state")
    audit.add_argument("--json", type=Path, dest="output", help="also write the full result here")
    for name in ("archive", "keep"):
        commands.add_parser(name).add_argument("names", nargs="+")
    restore = commands.add_parser("restore")
    restore.add_argument("names", nargs="*")
    restore.add_argument("--all", action="store_true")
    commands.add_parser("archived")
    return parser.parse_args(argv)


def bare(name):
    return (name or "").split(":")[-1].lower()


def load_inventory(home, saved):
    """Return (skills, load problems) as the CLI itself resolves them."""
    if saved:
        return json.loads(saved.read_text()), []
    try:
        result = subprocess.run(  # from a neutral folder: run elsewhere, it lists personal skills as project ones
            ["copilot", "skill", "list", "--json"], cwd=tempfile.gettempdir(), text=True, check=True,
            env={**os.environ, "COPILOT_HOME": str(home.absolute())}, capture_output=True, timeout=120)
        skills = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        sys.exit(f"`copilot skill list --json` gave no usable answer: {error}")
    problems = [line.strip(" •") for line in result.stderr.splitlines() if "SKILL.md:" in line]
    return skills, problems


def session_repository(log):
    workspace = log.parent / "workspace.yaml"
    try:
        text = workspace.read_text(errors="replace")
    except OSError:  # only a detail of the report
        return None
    for key in ("repository", "git_root", "cwd"):
        match = re.search(rf"^{key}:[ \t]*(.+)$", text, re.M)
        if match:
            value = match.group(1).strip().strip("\"'")
            if value and value.lower() not in {"null", "none", "~"}:
                return value
    return None


def installed_names(skills):
    """Full names in lower case, by bare name: two plugins may each have a skill called `plan`."""
    known = collections.defaultdict(list)
    for skill in skills:
        known[bare(skill["name"])].append(skill["name"].lower())
    return known


def scout_names(skills):
    """Scout's names for plugin skills, agency-<plugin>-<skill>, each with the installed skills it fits."""
    aliases = collections.defaultdict(set)
    for skill in skills:
        if skill.get("source") == "plugin":
            plugin = skill_directory(skill).parent.parent.name
            aliases[f"agency-{plugin}-{bare(skill['name'])}".lower()].add(skill["name"].lower())
    return aliases


def exact_names(name, known, aliases):
    """The installed skills with this name, whether their own or Scout's for them."""
    return {full for full in known.get(bare(name), []) if full == name} | aliases.get(name, set())


def described_name(name, known, aliases):
    """The one installed skill that a description is about, or None: a wrong guess could offer a skill."""
    exact = exact_names(name.strip().lower(), known, aliases)
    return exact.pop() if len(exact) == 1 else None


def loaded_names(name, known, aliases):
    """The installed skills that a load may refer to. A wrong guess only protects a skill, so guess freely."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("skill load without a name")
    name = name.strip().lower()
    found = exact_names(name, known, aliases) | set(known.get(name, []))  # without its plugin, it may be any of these
    if found:
        return found
    if name.startswith("agency-"):
        name = max((k for k in known if name.endswith("-" + k)), key=len, default=name)
    return set(known.get(bare(name), []))


def read_event(line, known, aliases, unknown):
    """Return (day, skills described, skills loaded) for one log line; raise MALFORMED if unreadable."""
    event = json.loads(line)
    kind, data = event["type"], event["data"]
    described, load = set(), None
    if kind == "system.message":
        described = {described_name(cli or scout, known, aliases) for cli, scout in DESCRIBED.findall(data["content"])}
    elif kind in ("skill.invoked", "skill.invoked_ref"):
        size, content = data.get("contentLength"), data.get("content")
        if not isinstance(size, int):  # a load with an odd size is still a use
            size = len(content) if isinstance(content, str) else 0
        load = {"names": loaded_names(data["name"], known, aliases), "chars": size, "trigger": str(data.get("trigger"))}
    elif kind == "tool.execution_start" and data["toolName"] == "m_get_skill":
        arguments = data["arguments"]
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        names = loaded_names(arguments["name"], known, aliases)
        load = {"names": names, "chars": 0, "trigger": None}  # Scout logs neither size nor trigger
    else:
        if kind.startswith("skill.") and kind != "skill.context_delivered_ref":
            unknown.add(kind)
        return None
    return dt.date.fromisoformat(event["timestamp"][:10]).isoformat(), described - {None}, load


def load_usage(args, known, aliases):
    """Collect, per skill, the days on which it was described and the sessions that loaded it."""
    usage = collections.defaultdict(lambda: {
        "sessions": collections.defaultdict(set), "chars": 0, "last": "", "repos": collections.Counter(),
        "described": set()})
    evidence = {"bad_events": 0, "bad_logs": 0, "unknown": set(), "hosts": {}}
    scout_logs = () if str(args.scout_sessions).lower() == "none" else args.scout_sessions.glob("*/events.jsonl")
    for host, logs in ((CLI, args.home.glob("session-state/*/events.jsonl")),
                       (SCOUT, scout_logs)):
        evidence["hosts"][host] = {"sessions": 0, "days": set(), "listings": 0, "loads": []}
        for log in logs:
            read_log(log, host, known, aliases, usage, evidence)
    return usage, evidence


def event_days(line):
    """The day of one event. A line cut short may only yield candidates; too many is the safe mistake."""
    days = set(TIMESTAMP.findall(line))
    if len(days) > 1:  # the event also quotes other dates
        try:
            days = {json.loads(line)["timestamp"][:10]}
        except MALFORMED:
            pass
    return days


def read_log(log, host, known, aliases, usage, evidence):
    """Add one session, which may have been resumed on many days, to the evidence."""
    seen, repository, days, listed = evidence["hosts"][host], None, set(), False
    try:
        lines = log.open(errors="replace")
    except OSError:
        evidence["bad_logs"] += 1
        return
    with lines:
        for line in lines:
            days |= event_days(line)  # any event shows that the app was in use
            if not ('"skill.' in line or "m_get_skill" in line or '"system.message"' in line):
                continue
            try:
                found = read_event(line, known, aliases, evidence["unknown"])
            except MALFORMED:
                evidence["bad_events"] += 1
                continue
            if not found:
                continue
            day, described, load = found
            listed = listed or bool(described)
            for name in described:
                usage[name]["described"].add((day, host))
            if load:
                seen["loads"].append(day)
                repository = repository or session_repository(log) or "?"
                for name in load["names"]:
                    entry = usage[name]
                    entry["sessions"][load["trigger"]].add(log.parent.name)
                    entry["chars"] += load["chars"]
                    entry["last"] = max(entry["last"], day)
                    entry["repos"][repository] += 1
    seen["sessions"] += bool(days)
    seen["days"] |= days
    seen["listings"] += listed


def silent_hosts(evidence, args, cutoff):
    """Apps used regularly of late whose logs show no skill load: use there cannot be judged."""
    return [host for host, seen in evidence["hosts"].items()
            if len([day for day in seen["days"] if day >= cutoff]) >= args.min_described
            and not any(day >= cutoff for day in seen["loads"])]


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


def documents(directory, unreadable):
    """Yield the text of a skill's Markdown files, following links; add to `unreadable` what is there but closed."""
    def note(error):
        if not isinstance(error, FileNotFoundError):  # what is missing tells an agent nothing either
            unreadable.append(f"{error.filename} ({error.strerror})")

    seen = set()
    for folder, folders, files in os.walk(directory, followlinks=True, onerror=note):
        real = os.path.realpath(folder)
        if real in seen:  # links can form a loop
            folders.clear()
            continue
        seen.add(real)
        for name in files:
            path = Path(folder, name)
            if name.lower().endswith(".md"):
                try:
                    yield path.read_text(errors="replace")
                except OSError as error:
                    note(error)
            elif path.is_symlink():
                try:
                    path.stat()
                except OSError as error:
                    note(error)


def references(skill, names, aliases):
    """Bare names of the skills that this skill's documents mention, itself included, erring towards too many.

    Also returns the documents that could not be read."""
    mentioned, unreadable = set(), []
    for text in documents(skill_directory(skill), unreadable):
        # "loop" counts only when marked as a skill; a name like "test-driven-development" always does.
        mentioned |= {bare(name) for before, name, after in MENTION.findall(DECORATION.sub(" ", text))
                      if before or after or re.search("[:.-]", name)}
    return {bare(full) for name in mentioned for full in (name, *aliases.get(name, ()))} & names, unreadable


def classify(skills, usage, silent, kept, args, today):
    cutoff = (today - dt.timedelta(days=args.days)).isoformat()
    rows = []
    for skill in skills:
        name = bare(skill["name"])
        used = usage[skill["name"].lower()]
        age = installed_days(skill_directory(skill), today)
        if used["described"]:  # an update can recreate the folder, which makes an old skill look new
            age = max(age or 0, (today - dt.date.fromisoformat(min(used["described"])[0])).days)
        described = {(day, host) for day, host in used["described"] if day > used["last"]}
        if not skill.get("enabled", True):
            verdict = "disabled"
        elif skill.get("source") == "builtin" or name in kept:
            verdict = "keep"
        elif used["last"] >= cutoff:
            verdict = "active"
        elif not used["last"] and (age is None or age < args.grace):
            verdict = "new"
        elif silent or len({day for day, _ in described}) < args.min_described:
            verdict = "unproven"
        else:
            verdict = "stale" if used["last"] else "unused"
        rows.append({
            "name": skill["name"], "source": skill.get("source"), "path": skill["path"],
            "enabled": skill.get("enabled", True), "verdict": verdict, "installed_days": age,
            "description_chars": len(skill.get("description") or ""),
            # Days on which each app described it since its last use.
            "described": collections.Counter(host for _, host in described),
            "sessions": len(set().union(*used["sessions"].values())),
            "asked": len(used["sessions"]["user-invoked"]), "unasked": len(used["sessions"]["agent-invoked"]),
            "chars_loaded": used["chars"], "last_used": used["last"] or None,
            "repos": [repo for repo, _ in used["repos"].most_common(3)],
            "needed_by": [], "named_by": [],  # mentioned by skills worth keeping, and by others
            "unreadable": [], "notes": [],
        })
    mark_references(skills, rows)
    mark_copies(rows, args)
    return rows


def mark_references(skills, rows):
    """Protect what every skill worth keeping leads to; note mentions that only other skills make."""
    pairs = [(skill, row) for skill, row in zip(skills, rows) if row["verdict"] != "disabled"]
    by_name = collections.defaultdict(list)
    for _, row in pairs:
        by_name[bare(row["name"])].append(row)
    aliases = scout_names(skills)
    # Compare rows, not names: another plugin's skill of the same name is not this skill.
    refers_to = {}
    for skill, row in pairs:
        found, row["unreadable"] = references(skill, by_name.keys(), aliases)
        refers_to[id(row)] = [other for name in sorted(found) for other in by_name[name] if other is not row]
    queue = [row for _, row in pairs if row["verdict"] in TRUSTED]
    for row in queue:  # grows as each needed skill brings in its own references
        for other in refers_to[id(row)]:
            if other["verdict"] not in TRUSTED:
                if other["verdict"] != "protected":
                    other["verdict"] = "protected"
                    queue.append(other)
                other["needed_by"].append(row["name"])
    unclear = bool(half_read(rows))
    for _, row in pairs:
        if row["verdict"] not in (*TRUSTED, "protected"):
            if unclear:  # any of these may be needed
                row["verdict"] = "unproven"
            for other in refers_to[id(row)]:
                other["named_by"].append(row["name"])


def half_read(rows):
    """Skills worth keeping, or needed by one, whose documents could not all be read."""
    return [row for row in rows if row["unreadable"] and row["verdict"] in (*TRUSTED, "protected")]


def personal_folders(args):
    return list(dict.fromkeys(root.resolve() for root in (args.home / "skills", args.agents_skills)))


def mark_copies(rows, args):
    """Note what `archive` would do to each skill, and copies the CLI hides: it lists one per name."""
    in_plugins = {path.parent.name.lower() for path in args.home.glob("installed-plugins/**/skills/*/SKILL.md")}
    roots = personal_folders(args)
    for row in rows:
        name = row["name"].split(":")[-1]
        if row["source"] in ("plugin", "builtin"):
            continue
        if skill_directory(row).parent.resolve() not in roots:
            row["notes"].append(f"outside the personal folders, in {skill_directory(row).parent}")
        elif sum(os.path.lexists(root / name) for root in roots) > 1:
            row["notes"].append("in both personal folders")
        if name.lower() in in_plugins:
            row["notes"].append("a plugin has it too")


def heavy(rows):
    """Skills agents load often that people almost never ask for: test whether they help."""
    found = [row for row in rows if row["verdict"] == "active"
             and row["unasked"] >= HEAVY_SESSIONS and row["asked"] * 20 < row["unasked"]]
    return sorted(found, key=lambda row: -row["chars_loaded"])


def report(rows, problems, evidence, silent, kept, args, cutoff):
    total = sum(row["description_chars"] for row in rows if row["enabled"])
    print(f"{len(rows)} skills, {total:,} characters of descriptions. Scout sends them all in every session. "
          f"Copilot CLI\nsends about {DESCRIPTION_BUDGET:,}, so there a removed skill only makes room for another.\n")
    for host, seen in evidence["hosts"].items():
        if seen["days"]:
            print(f"{host}: {seen['sessions']} session logs, {min(seen['days'])} to {max(seen['days'])}. "
                  f"{seen['listings']} show what the agent was told about skills. "
                  f"{sum(day >= cutoff for day in seen['loads'])} skill loads in {args.days} days.")
    if evidence["bad_events"] or evidence["bad_logs"] or evidence["unknown"]:
        print(f"Incomplete: {evidence['bad_events']} unreadable events, {evidence['bad_logs']} logs not opened, "
              f"new kinds of skill event: {', '.join(sorted(evidence['unknown'])) or 'none'}. Some use may be missing.")
    for host in silent:
        print(f"STOP: {host} was in use but logged no skill load in {args.days} days. Either skills are not used "
              "there or its log\nformat has changed. The logs suggest nothing until you know which."
              + (" If they are not used, add --scout-sessions none." if host == SCOUT else ""))
    for row in half_read(rows):
        print(f"STOP: {row['name']} is worth keeping, but part of it cannot be read: {', '.join(row['unreadable'])}.\n"
              "It may need any idle skill, so nothing is suggested for archiving until that is fixed.")
    missing = sorted(kept - {bare(row["name"]) for row in rows} - {""})
    if missing:
        print(f"On the keep list but not installed: {', '.join(missing)}")

    def section(title, chosen, detail):
        if chosen:
            print(f"\n{title} ({len(chosen)}, {sum(r['description_chars'] for r in chosen):,} characters)")
            for row in chosen:
                print(f"  {row['name']:44} {detail(row)}")

    def pick(verdict):
        return sorted((r for r in rows if r["verdict"] == verdict), key=lambda r: r["path"])

    def notes(row):
        named = sorted(row["named_by"])
        return "; ".join([
            "described on " + ", ".join(f"{days} days in {host}" for host, days in row["described"].most_common()),
            row["source"] or "?", *row["notes"],
            *([f"named by {len(named)}: {', '.join(named[:3])}{', ...' if len(named) > 3 else ''}"] if named else [])])

    section(f"ARCHIVE: no use logged, though described on {args.min_described}+ days", pick("unused"), notes)
    section(f"REVIEW: not used in {args.days} days, though described on {args.min_described}+ days since",
            pick("stale"), lambda r: f"last {r['last_used']} in {', '.join(r['repos'])}; {notes(r)}")
    section("TEST: agents load these often, people almost never ask for them", [] if silent else heavy(rows),
            lambda r: f"{r['unasked']} sessions, asked for in {r['asked']}, {r['chars_loaded']:,} characters loaded")
    if problems:
        print(f"\nBROKEN: the CLI cannot load these ({len(problems)})")
        for problem in problems:
            print(f"  {problem}")
    print("\nLeave alone (see verdict in --json):")
    print(f"  {len(pick('protected'))} protected: idle, but a skill worth keeping mentions them")
    print(f"  {len(pick('unproven'))} unproven: idle, but described on fewer than {args.min_described} days since last use"
          + (", or not judged because of STOP" if silent or half_read(rows) else ""))
    counts = collections.Counter(row["verdict"] for row in rows)
    print("\n" + ", ".join(f"{count} {verdict}" for verdict, count in counts.most_common()))


def places(args):
    """Each personal skills folder with the archive beside it: one disk, so a move is one rename."""
    roots = personal_folders(args)
    found = [(root, root.with_name(root.name + "-sync-archive")) for root in roots]
    for _, archive in found:
        if archive.is_symlink() or any(archive in (root, *root.parents) for root in roots):
            sys.exit(f"{archive} is a link or holds a skills folder, so it is not this tool's archive; move it first")
    return found


def entries(folder):
    """Folders and links directly inside `folder`, by exact name, so a path is never taken for a name."""
    if not folder.is_dir():
        return {}
    with os.scandir(folder) as found:
        return {entry.name: folder / entry.name for entry in found if entry.is_symlink() or entry.is_dir()}


def rename_new(source, target):
    """Rename in one step that fails if `target` exists; a plain rename would replace a link there."""
    if sys.platform == "win32":
        os.rename(source, target)  # never replaces anything on Windows
        return
    libc, paths = ctypes.CDLL(None, use_errno=True), (os.fsencode(source), os.fsencode(target))
    if sys.platform == "darwin":
        failed = libc.renamex_np(*paths, 4)  # RENAME_EXCL
    else:
        failed = libc.renameat2(-100, paths[0], -100, paths[1], 1)  # AT_FDCWD, RENAME_NOREPLACE
    if failed:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(target))


def move(args, restoring):
    """Archive or restore. The folders are the only record, so an interrupted run needs no repair."""
    pairs = [(archive, root) if restoring else (root, archive) for root, archive in places(args)]
    contents = [(entries(source), target) for source, target in pairs]
    names = args.names
    if restoring and args.all:
        names = sorted({name for found, _ in contents for name in found})
    if not names:
        print("nothing to restore: the archive is empty, or no name was given")
    failed = False
    for name in names:
        chosen = [(found[name], target / name) for found, target in contents if name in found]
        if not chosen:
            print(f"skipped {name}: " + ("not in the archive" if restoring else
                  "no personal folder has that name; for a plugin skill run "
                  f"`COPILOT_HOME={args.home} copilot skill disable <name>`"))
            failed = True
        for source, target in chosen:
            try:
                # Broken links may be archived; a folder of other skills may not.
                if not restoring and source.exists() and not (source / "SKILL.md").is_file():
                    raise FileNotFoundError(f"{source} has no SKILL.md")
                target.parent.mkdir(parents=True, exist_ok=True)
                rename_new(source, target)
            except OSError as error:
                print(f"skipped {name}: {error}")
                failed = True
            else:
                print(f"{'restored' if restoring else 'archived'} {name} to {target}")
    return failed


def keep(keep_file, names):
    keep_file.parent.mkdir(parents=True, exist_ok=True)
    with keep_file.open("a") as file:  # appending cannot lose names already saved
        file.write("\n" + "".join(f"{bare(name)}\n" for name in names))
    print(f"never suggesting {', '.join(names)}")


def main(argv=None):
    args = parse_args(argv)
    keep_file = args.home / "skills-keep.txt"
    if args.command in ("archive", "restore"):
        return move(args, restoring=args.command == "restore")
    if args.command == "archived":
        for _, archive in places(args):
            for path in sorted(entries(archive).values()):
                print(path)
        return 0
    if args.command == "keep":
        keep(keep_file, args.names)
        return 0
    kept = {bare(line.strip()) for line in keep_file.read_text().splitlines()} if keep_file.exists() else set()
    skills, problems = load_inventory(args.home, args.inventory)
    known = installed_names(skills)
    usage, evidence = load_usage(args, known, scout_names(skills))
    today = dt.date.today()
    cutoff = (today - dt.timedelta(days=args.days)).isoformat()
    silent = silent_hosts(evidence, args, cutoff)
    rows = classify(skills, usage, silent, kept, args, today)
    report(rows, problems, evidence, silent, kept, args, cutoff)
    if args.output:
        args.output.write_text(json.dumps(rows, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
