"""Opt-in sim-lab CLI and persistent campaign state. Standard labs keep their V1 ledger."""

from __future__ import annotations

import hashlib
import json
import os
from argparse import Namespace
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from lab_policy import (RUBRIC, active, assessment, compare, decide, duration,
                        instant, number, utc)
from lab_report import pack


def add_commands(sub):
    session = sub.add_parser("session", help="Opt into a deadline or cumulative budget in a fresh lab")
    actions = session.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="Overnight needs time; budgeted needs a limit and fresh usage")
    start.add_argument("--mode", choices=["overnight", "budgeted"], required=True)
    time = start.add_mutually_exclusive_group()
    time.add_argument("--duration", help="Original window, e.g. 8h")
    time.add_argument("--deadline", help="ISO 8601 with timezone")
    start.add_argument("--budget", type=float, help="Authorized cumulative session units")
    start.add_argument("--unit", default="credits")
    start.add_argument("--fresh-for", default="30m", help="Maximum observation age (default 30m)")
    start.add_argument("--reserve", type=float, default=.15, help="Fraction of original time and budget (0.15)")
    start.add_argument("--rubric", default=RUBRIC, help="Ordered comma-separated categories: " + RUBRIC)
    actions.add_parser("status", help="Recalculate constraints against current UTC")
    actions.add_parser("resume", help="Recheck constraints and return the current handoff")
    note = actions.add_parser("note", help="Update unresolved regressions or remaining opportunities for handoff")
    note.add_argument("--regressions")
    note.add_argument("--opportunities")
    actions.add_parser("finalize", help="Enter integration and packaging early")
    actions.add_parser("verify", help="Repeat the full gate on the unchanged integrated build during finalization")
    usage = actions.add_parser("usage", help="Supply cumulative usage, not deltas")
    usage.add_argument("--observed", type=float)
    usage.add_argument("--estimated", type=float)
    usage.add_argument("--at", help="Timestamp of observation with timezone (default now)")
    finish = actions.add_parser("finish", help="Record termination; pack remains available")
    finish.add_argument("--reason", required=True, choices=["completed", "blocked", "no_valuable_work",
                                                            "deadline", "budget", "user"])
    finish.add_argument("--evidence", required=True)
    finish.add_argument("--opportunities", default="")
    finish.add_argument("--regressions", default="")
    campaign = sub.add_parser("campaign", help="Bound one objective, not the whole session")
    actions = campaign.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("id")
    for field in ("objective", "hypothesis", "impact", "targets"):
        start.add_argument("--" + field, required=True)
    start.add_argument("--estimate", help="Expected campaign duration (e.g. 30m)")
    start.add_argument("--cost", type=float, help="Estimated additional units")
    end = actions.add_parser("end")
    end.add_argument("--outcome", required=True, choices=["completed", "abandoned"])
    end.add_argument("--reason", required=True)
    end.add_argument("--opportunities", default="")
    candidate = sub.add_parser("candidate", help="Select an experiment for chronology or reject it")
    actions = candidate.add_subparsers(dest="action", required=True)
    for action in ("select", "accept", "reject"):
        cmd = actions.add_parser(action)
        cmd.add_argument("round")
        if action != "select":
            cmd.add_argument("--reason", required=True)


def refuse_old_lab(lab):
    """The skill was named game-lab. Do not start an empty lab while the old folder holds the evidence."""
    def in_use(folder):
        return (any((folder / name).exists() for name in ("config.json", "ledger.json", "session.json"))
                or any((folder / "rounds").glob("*")))

    old = Path(*(".game-lab" if part == ".sim-lab" else part for part in lab.parts))
    if old != lab and in_use(old) and not in_use(lab):
        raise ValueError(f"{old} holds an existing lab and {lab} does not. "
                         f"Rename {old} to {lab}, or use --lab-dir {old}")


@contextmanager
def locked(lab):
    """Nonblocking OS locks release on exit, including after an interrupted write."""
    lab.mkdir(parents=True, exist_ok=True)
    path = lab / ".lock"
    if path.is_symlink():
        raise ValueError("Unsafe lock symlink")
    with path.open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Lab is busy; retry after the current command") from exc
        yield


def required(text, label):
    if not text or not text.strip():
        raise ValueError(f"Missing {label}")
    return text.strip()


def categories(text):
    names = [required(key, "category") for key in text.split(",")]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate categories")
    return names


def config_digest(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def new_session(args, cfg, now):
    if args.mode == "overnight" and not (args.duration or args.deadline):
        raise ValueError("Overnight needs --duration or --deadline")
    if args.mode == "budgeted" and args.budget is None:
        raise ValueError("Budgeted needs --budget")
    if args.budget is not None and not number(args.budget, "budget"):
        raise ValueError("Expected positive budget")
    if number(args.reserve, "reserve") >= 1:
        raise ValueError("Reserve must be less than 1")
    deadline = instant(args.deadline) if args.deadline else None
    if args.duration:
        deadline = now + timedelta(seconds=duration(args.duration))
    if deadline and deadline <= now:
        raise ValueError("Deadline must be in the future")
    window = (deadline - now).total_seconds() if deadline else 0
    state = {"version": 2, "mode": args.mode, "started": utc(now),
             "deadline": utc(deadline) if deadline else None, "reserveSeconds": window * args.reserve,
             "reserveFraction": args.reserve, "budget": args.budget, "unit": required(args.unit, "unit"),
             "freshSeconds": duration(args.fresh_for), "observed": None, "observedAt": None, "estimated": None,
             "rubric": categories(args.rubric), "campaigns": [], "candidates": {}, "timeline": [],
             "baseline": None, "integrated": None, "accepted": None, "current": None,
             "configDigest": config_digest(cfg)}
    for key, default in (("maxRounds", 3), ("plateauWindow", 2)):
        value = cfg.get(key, default)
        if type(value) is not int or value < 1:
            raise ValueError(f"Invalid {key}")
        state[key] = value
    state["plateauDelta"] = number(cfg.get("plateauDelta", .5), "plateauDelta")
    if not state["plateauDelta"]:
        raise ValueError("Expected positive plateauDelta")
    for key in ("maxMedianMs", "maxP95Ms"):
        number(cfg.get(key, 25), key)
    return state


def update_usage(state, args, now):
    if args.observed is None and args.estimated is None:
        raise ValueError("Provide --observed or --estimated")
    at = instant(args.at) if args.at else now
    if at > now or at < instant(state["observedAt"] or state["started"]):
        raise ValueError("Out-of-order observation")
    if args.observed is not None:
        if number(args.observed, "usage") < (state["observed"] or 0):
            raise ValueError("Cumulative usage cannot decrease")
        state.update(observed=args.observed, observedAt=utc(at))
    if args.estimated is not None:
        state["estimated"] = number(args.estimated, "estimate")
    # The active campaign is context, not attribution of a cumulative session counter.
    state.setdefault("usageHistory", []).append({
        "at": utc(at), "campaign": (active(state) or {}).get("id"), "unit": state["unit"],
        "observed": args.observed, "estimated": args.estimated,
    })


def start_campaign(state, args, now, limits):
    if active(state) or not state["integrated"]:
        raise ValueError("Keep baseline and end the previous campaign first")
    for key in ("id", "objective", "hypothesis", "impact"):
        setattr(args, key, required(getattr(args, key), key))
    for old in state["campaigns"]:
        if old["id"] == args.id or old["hypothesis"].casefold() == args.hypothesis.casefold():
            raise ValueError("Use a unique ID and materially new hypothesis")
    targets = categories(args.targets)
    if not set(targets).issubset(state["rubric"]):
        raise ValueError("Targets must belong to the session rubric")
    estimate = duration(args.estimate) if args.estimate else limits["typicalCampaignSeconds"]
    if estimate and limits["developmentSeconds"] is not None and estimate > limits["developmentSeconds"]:
        raise ValueError("Choose a smaller objective and --estimate or finalize")
    if state["budget"] is not None and args.cost is None:
        raise ValueError("Supply campaign --cost estimate")
    if args.cost is not None:
        number(args.cost, "cost")
        if state["budget"] is not None and args.cost > limits["remaining"] - limits["budgetReserve"]:
            raise ValueError("Cost exceeds discretionary budget")
    state["campaigns"].append({"id": args.id, "objective": args.objective, "hypothesis": args.hypothesis,
                               "impact": args.impact, "targets": targets, "started": utc(now),
                               "baseline": state["integrated"], "rounds": [], "estimateSeconds": estimate,
                               "estimatedCost": args.cost})
    state["current"] = None


def close_campaign(state, now, outcome, reason, opportunities):
    campaign = active(state)
    if not campaign:
        raise ValueError("No active campaign")
    campaign.update(outcome=outcome, reason=required(reason, "reason"), opportunities=opportunities,
                    ended=utc(now), seconds=(now - instant(campaign["started"])).total_seconds(),
                    integrated=state["integrated"])
    if opportunities:
        state["opportunities"] = opportunities
    for record in state["candidates"].values():
        if record["campaign"] == campaign["id"] and record["status"] in ("pending", "experiment", "scored", "accepted"):
            record.update(status="rejected", reason="Not integrated: " + reason)
    state["accepted"] = state["integrated"]
    state["current"] = None


def evidence_digest(gl, folder):
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Evidence missing or symlinked")
    files = {}
    for path in folder.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError("Unexpected evidence entry")
        files[path.name] = gl.sha256_file(path)
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def verified_dir(gl, lab, state, name):
    folder = gl.resolve_round_dir(lab, name)
    if evidence_digest(gl, folder) != state["candidates"][name]["digest"]:
        raise ValueError(f"Evidence changed for {name}")
    return folder


def build_digest(gl, path):
    if path.is_symlink():
        raise ValueError("Build must not be a symlink")
    if path.is_file():
        return gl.sha256_file(path)
    if not path.is_dir():
        raise ValueError("Missing local build or artifact")
    entries = {}
    for item in path.rglob("*"):
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise ValueError("Build contains unsupported links or files")
        if item.is_file():
            entries[item.relative_to(path).as_posix()] = gl.sha256_file(item)
    return config_digest(entries)


def build_path(lab, cfg):
    target = Path(cfg["target"])
    root = Path(cfg.get("buildRoot", target))
    if not target.is_file() or target.is_symlink() or root.is_symlink():
        raise ValueError("Session gates need a local, non-symlink target")
    root = root.resolve()
    if root != target.resolve() and root not in target.resolve().parents:
        raise ValueError("Target must be inside buildRoot")
    if root in (lab.resolve(), *lab.resolve().parents) or lab.resolve() in root.parents:
        raise ValueError("Keep builds separate from the lab")
    return root


def matches_build(gl, record, path):
    directory = record.get("directory")
    if directory is None:
        # Earlier V2 records did not store the gated build type.
        directory = Path(record["target"]).is_dir()
    return path.is_dir() == directory and build_digest(gl, path) == record["sha256"]


def matches_artifact(gl, record, artifact):
    target = Path(record["target"])
    if not matches_build(gl, record, artifact):
        return False
    if not target.exists():
        return True
    if artifact.samefile(target):
        return False
    if not artifact.is_dir():
        return True

    # A directory copy can share individual files, even under different names.
    def file_ids(root):
        for path in root.rglob("*"):
            if path.is_file():
                info = path.stat()
                yield info.st_dev, info.st_ino

    return set(file_ids(target)).isdisjoint(file_ids(artifact))


def check_build(gl, record):
    if not matches_build(gl, record, Path(record["target"])):
        raise ValueError("Target changed since gate")
    if not matches_artifact(gl, record, Path(record["artifact"])):
        raise ValueError("Recovery artifact changed since integration")


def configured_build(lab, state, cfg):
    if config_digest(cfg) != state["configDigest"]:
        raise ValueError("Session gate configuration changed")
    record = state["candidates"][state["integrated"]]
    if build_path(lab, cfg) != Path(record["target"]):
        raise ValueError("Target changed since gate")
    return record


def verify(gl, lab, state, cfg, now):
    if not state.get("finalizing") or not state["integrated"]:
        raise ValueError("Finalize with an integrated build first")
    # Invalidate the previous pass before touching a browser or any build files.
    name = "verify-" + uuid4().hex
    state["verification"] = {"passed": False, "round": name, "integrated": state["integrated"],
                             "failures": ["Verification incomplete"]}
    state["updated"] = utc(now)
    gl.save_json(lab / "session.json", state)
    record = configured_build(lab, state, cfg)
    best = verified_dir(gl, lab, state, state["integrated"])
    check_build(gl, record)
    if gl.resolve_round_dir(lab, name).exists():
        raise ValueError("Verification folder exists; prune orphan evidence first")
    args = Namespace(lab_dir=lab, round=name, skip_tests=False, target="")
    summary = gl.run_gate(args, cfg, best)
    check_build(gl, record)
    state["verification"] = dict(summary, integrated=state["integrated"],
                                 digest=evidence_digest(gl, gl.resolve_round_dir(lab, name)))
    return summary


def new_round(gl, lab, state, args, cfg):
    path = gl.resolve_round_dir(lab, args.round)
    if (path.exists() or args.round.casefold() == "best" or args.round.endswith(".") or
            any(key.casefold() == args.round.casefold() for key in state["candidates"])):
        raise ValueError("Round exists or reserved; use a fresh name")
    if args.cmd == "capture":
        return gl.cmd_capture(args)
    if args.skip_tests or not (cfg.get("testCommand") or "").strip():
        raise ValueError("Session gates require configured tests")
    if args.config or args.target or state["configDigest"] != config_digest(cfg):
        raise ValueError("Session gate configuration changed; use a fresh lab")
    campaign = active(state)
    base = state["integrated"]
    if base and not campaign:
        raise ValueError("Start a campaign first")
    if campaign and len(campaign["rounds"]) >= state["maxRounds"]:
        raise ValueError("Campaign boundary reached")
    best = verified_dir(gl, lab, state, base) if base else None
    target = build_path(lab, cfg)
    directory = target.is_dir()
    build = build_digest(gl, target)
    summary = gl.run_gate(args, cfg, best)
    failures = list(summary["failures"])
    if target.is_dir() != directory or build_digest(gl, target) != build:
        failures.append("Target changed during verification")
    timing = summary["timing"]
    for key in ("medianMs", "p95Ms"):
        number(timing.get(key), key)
    state["candidates"][args.round] = {
        "campaign": campaign["id"] if campaign else None, "base": base,
        "approach": args.approach or args.round,
        "target": str(target), "directory": directory, "sha256": build, "digest": evidence_digest(gl, path),
        "timing": {k: timing[k] for k in ("frames", "medianMs", "p95Ms", "p99Ms") if k in timing},
        "failures": failures, "status": "rejected" if failures else "pending",
        "reason": "; ".join(failures)}
    state["current"] = args.round
    return dict(summary, failures=failures, passed=not failures)


def select(state, name, record):
    campaign = active(state)
    if not campaign or record["base"] != state["integrated"]:
        raise ValueError("Not from the current integrated baseline")
    rounds = campaign["rounds"]
    if len(rounds) >= state["maxRounds"]:
        raise ValueError("Campaign boundary reached")
    previous = state["candidates"][rounds[-1] if rounds else campaign["baseline"]]
    trend = compare(previous, record, state["rubric"], state["plateauDelta"], campaign["targets"])
    record["flat"] = trend["flat"] and not (record["failures"] or record["comparison"]["regressions"]
                                             or previous["failures"])
    rounds.append(name)
    if not record["failures"]:
        record["status"] = "scored"


def evaluate(state, args, record):
    if args.max_rounds or args.plateau_window or args.plateau_delta is not None:
        raise ValueError("Campaign limits are fixed at session start")
    review = assessment(state["rubric"], json.loads(args.scores), json.loads(args.evidence or "{}"),
                        json.loads(args.metrics or "{}"), (args.disclosure or "").strip())
    if "review" in record:
        if record["review"] != review:
            raise ValueError("Round already scored; use a new round")
        return
    if record["base"] != state["integrated"]:
        raise ValueError("Stale baseline; run the integrated candidate again")
    record["review"] = review
    record["failures"].extend(review["failures"])
    if record["base"]:
        baseline = state["candidates"][record["base"]]["review"]
        for key, item in baseline["metrics"].items():
            if any(k in item for k in ("min", "max", "step")):
                observed = review["metrics"].get(key, {})
                if any(observed.get(k) != item.get(k) for k in ("kind", "min", "max", "step")):
                    record["failures"].append(f"Missing or changed gameplay gate: {key}")
    if record["failures"]:
        record.update(status="rejected", reason="; ".join(record["failures"]))
    elif record["status"] == "rejected":
        raise ValueError("Already rejected")
    else:
        record["status"] = "experiment" if args.experiment else "scored"
    if record["base"]:
        campaign = active(state)
        record["comparison"] = compare(state["candidates"][record["base"]], record, state["rubric"],
                                       state["plateauDelta"], campaign["targets"])
        if not args.experiment:
            select(state, args.round, record)
    elif args.experiment:
        raise ValueError("Baseline cannot be an experiment")
    state["current"] = args.round


def accept(gl, lab, state, args, record):
    if record["failures"]:
        raise ValueError("Failed engineering or gameplay gate")
    if record["status"] not in ("scored", "accepted") or record["base"] != state["integrated"]:
        raise ValueError("Need a selected, scored round from the current integration")
    if record.get("comparison", {}).get("regressions"):
        raise ValueError("Material regression; investigate before integrating")
    if len(record["review"]["scores"]) != 3 or None in record["review"]["reviewerMeans"].values():
        raise ValueError("Integration requires three independent reviewer assessments")
    verified_dir(gl, lab, state, args.round)
    prior = state["candidates"].get(state["accepted"])
    if prior and prior is not record and prior["status"] == "accepted":
        prior.update(status="rejected", reason="Superseded by " + args.round)
    record.update(status="accepted", reason=required(args.reason, "--reason"))
    state.update(accepted=args.round, current=args.round)


def promote(gl, lab, state, args, record):
    accept(gl, lab, state, args, record)
    target = Path(record["target"])
    if not matches_build(gl, record, target):
        raise ValueError("Target changed since gate")
    artifact = Path(required(args.artifact, "--artifact"))
    if (artifact.is_symlink() or not artifact.exists() or lab.resolve() in artifact.resolve().parents
            or not matches_artifact(gl, record, artifact)):
        raise ValueError("Need a separate matching build artifact outside the lab")
    record.update(status="integrated", reason=required(args.reason, "--reason"), artifact=str(artifact.resolve()))
    state.update(integrated=args.round, accepted=args.round, current=args.round)
    state.pop("verification", None)
    if state["baseline"] is None:
        state["baseline"] = args.round


def candidate_command(gl, lab, state, args):
    record = state["candidates"].get(args.round)
    campaign = active(state)
    if not record or record["campaign"] != (campaign["id"] if campaign else None):
        raise ValueError("No such round in this campaign")
    if args.cmd == "score":
        evaluate(state, args, record)
    elif args.cmd == "keep":
        promote(gl, lab, state, args, record)
    elif args.action == "accept":
        accept(gl, lab, state, args, record)
    elif args.action == "select":
        if record["status"] != "experiment":
            raise ValueError("Select a passing scored experiment")
        select(state, args.round, record)
        state["current"] = args.round
    else:
        if record["status"] in ("integrated", "rejected"):
            raise ValueError("Round already closed")
        record.update(status="rejected", reason=required(args.reason, "reason"))
        if state["accepted"] == args.round:
            state["accepted"] = state["integrated"]
        state["current"] = None


def protected(state):
    names = {state["baseline"], state["integrated"], state["accepted"]}
    if active(state):
        names.add(active(state)["baseline"])
    if state.get("verification"):
        names.add(state["verification"]["round"])
    for name, item in state["candidates"].items():
        if item["status"] in ("pending", "experiment", "scored"):
            names.update([name, item["base"]])
    return names - {None}


def finish(gl, state, args, now, decision, cfg):
    evidence = required(args.evidence, "termination evidence")
    if args.reason in ("budget", "deadline") and decision != "stop_" + args.reason:
        raise ValueError("Limit not reached")
    if decision in ("stop_budget", "stop_deadline") and decision != "stop_" + args.reason:
        raise ValueError("Record actual limit: " + decision)
    if args.reason == "completed":
        if not state.get("verification", {}).get("passed") or decision != "begin_finalization":
            raise ValueError("Passing final verification required")
        verification = state["verification"]
        lab = Path(args.lab_dir)
        verified_dir(gl, lab, state, state["integrated"])
        if evidence_digest(gl, gl.resolve_round_dir(lab, verification["round"])) != verification["digest"]:
            raise ValueError("Final verification evidence changed")
        check_build(gl, configured_build(lab, state, cfg))
    if active(state):
        close_campaign(state, now, "abandoned", evidence, args.opportunities)
    state.update(finished=utc(now), reason=args.reason, finishEvidence=evidence,
                 opportunities=args.opportunities or state.get("opportunities", ""),
                 regressions=args.regressions or state.get("regressions", ""))


def handoff(state, lab):
    campaign = state["campaigns"][-1] if state["campaigns"] else {}
    build = state["candidates"].get(state["integrated"], {})
    experiments = {}
    for name, item in state["candidates"].items():
        if item["campaign"] == campaign.get("id"):
            experiments[name] = {"approach": item.get("approach", name), "status": item["status"],
                                 "reason": item["reason"], "evidence": item.get("review", {}).get("evidence"),
                                 "regressions": item.get("comparison", {}).get("regressions", [])}
    return {"history": str((lab / "session.json").resolve()), "campaign": campaign,
            "build": {k: build[k] for k in ("target", "artifact", "directory", "sha256", "reason") if k in build},
            "experiments": experiments, "regressions": state.get("regressions"),
            "opportunities": state.get("opportunities") or next(
                (c["opportunities"] for c in reversed(state["campaigns"]) if c.get("opportunities")), None)}


def execute(gl, lab, state, args, now, cfg):
    current = decide(state, now)
    decision = current["decision"]
    if decision == "begin_finalization":
        state.setdefault("finalizing", utc(now))
    if args.cmd == "session":
        if args.action == "usage":
            update_usage(state, args, now)
        elif args.action == "note":
            if args.regressions is None and args.opportunities is None:
                raise ValueError("Supply --regressions or --opportunities")
            for key in ("regressions", "opportunities"):
                if getattr(args, key) is not None:
                    state[key] = required(getattr(args, key), key)
        elif args.action == "finish":
            finish(gl, state, args, now, decision, cfg)
        elif args.action == "verify":
            if not current["sessionMayContinue"]:
                raise ValueError(decision)
            return verify(gl, lab, state, cfg, now)
        elif args.action == "finalize":
            if not current["sessionMayContinue"]:
                raise ValueError(decision)
            state.setdefault("finalizing", utc(now))
        return
    if args.cmd == "campaign" and args.action == "end":
        close_campaign(state, now, args.outcome, args.reason, args.opportunities)
        return
    if not current["sessionMayContinue"]:
        raise ValueError(decision + ": " + current["next"])
    if decision == "begin_finalization" and args.cmd in ("campaign", "run", "capture"):
        raise ValueError("begin_finalization: no new development")
    if args.cmd == "campaign":
        start_campaign(state, args, now, current["constraints"])
    elif args.cmd in ("run", "capture"):
        return new_round(gl, lab, state, args, cfg)
    elif args.cmd in ("score", "candidate", "keep"):
        candidate_command(gl, lab, state, args)
    else:
        raise ValueError("Use a fresh lab for configuration changes")


def dispatch(args, gl, clock):
    lab = Path(args.lab_dir)
    path = lab / "session.json"
    if args.cmd in ("audio", "wait-pr"):
        return args.func(args)
    if args.cmd == "diff":
        out = Path(args.out or args.after).resolve()
        for parent in (out, *out.parents):
            if parent.name.casefold() == "rounds" and (parent.parent / "session.json").exists():
                raise ValueError("Write diff output outside session evidence")
        if not lab.exists():
            return args.func(args)
    else:
        refuse_old_lab(lab)
    with locked(lab):
        if any(p.is_symlink() for p in (path, lab / "rounds", lab / "ledger.json")):
            raise ValueError("Unsafe lab symlink")
        state = gl.load_json(path)
        action = getattr(args, "action", "")
        if not path.exists() and args.cmd not in ("session", "campaign", "candidate"):
            if any(getattr(args, key, None) is not None for key in ("evidence", "metrics", "artifact", "reason", "disclosure", "approach")) or getattr(args, "experiment", False):
                raise ValueError("Start a session first")
            return args.func(args)
        now = instant(utc(clock()))
        cfg = gl.load_json(lab / "config.json")
        if args.cmd == "session" and action == "start":
            if path.exists():
                raise ValueError("Session already exists; resume or use another lab")
            if (lab / "ledger.json").exists() or (lab / "rounds").exists():
                raise ValueError("Use a fresh lab with a copy of config.json")
            if not cfg:
                raise ValueError("Run init first")
            state = new_session(args, cfg, now)
        if not state or state.get("version") != 2:
            raise ValueError("Expected a version 2 session; use session start")
        if now < instant(state.get("updated", state["started"])):
            raise ValueError("Clock moved backwards; check system UTC")
        if args.cmd == "diff":
            out = Path(args.out or args.after).resolve()
            if (lab / "rounds").resolve() in (out, *out.parents):
                raise ValueError("Write diff output outside session evidence")
            return args.func(args)
        if args.cmd == "pack":
            result = pack(gl, lab, state, args)
        elif args.cmd == "prune":
            result = gl.prune_lab(lab, args.keep_last, preserve=protected(state))
        elif state.get("finished"):
            if action not in ("resume", "status"):
                raise ValueError("Session finished")
            result = decide(state, now)
        else:
            previous = active(state)
            repeated = args.cmd == "score" and "review" in state["candidates"].get(args.round, {})
            summary = execute(gl, lab, state, args, now, cfg)
            if args.cmd == "capture":
                return summary
            end = max(now, instant(utc(clock())))
            result = decide(state, end)
            if result["decision"] == "begin_finalization":
                state.setdefault("finalizing", utc(end))
            event = {"at": utc(end), "event": (args.cmd + " " + action).strip(),
                     "campaign": result["campaign"] or (previous or {}).get("id"),
                     "round": getattr(args, "round", result["round"]),
                     "decision": result["decision"], "reason": result["reason"]}
            if action == "verify":
                event.update(round=summary["round"], reason="Passed" if summary["passed"] else "; ".join(summary["failures"]))
            if (not repeated and action not in ("status", "resume")) or state["timeline"][-1]["decision"] != result["decision"]:
                state["timeline"].append(event)
            state["updated"] = utc(end)
            gl.save_json(path, state)
            if summary:
                result.update(summary)
        if action == "resume":
            result["handoff"] = handoff(state, lab)
        print(json.dumps(result, indent=2))
        return int(result.get("passed") is False)
