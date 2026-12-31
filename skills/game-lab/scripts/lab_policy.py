"""Pure game-lab session policy. Inputs are persisted observations and a UTC clock."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from statistics import mean, median


RUBRIC = ("style,visual,lighting,materials,environment,vfx,animation,physics,"
          "sound,immersion,fun,direction,performance,wow")
EVIDENCE_KINDS = {"screenshot", "contact_sheet", "frame_sequence", "video_playback",
                  "waveform", "listening", "interactive", "human_playtest", "measurement"}
REQUIRES = {"animation": {"video_playback", "interactive"}, "sound": {"listening"}}


def utc(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("A timezone offset or Z is required")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def instant(text: str) -> datetime:
    value = datetime.fromisoformat(text.removesuffix("Z") + ("+00:00" if text.endswith("Z") else ""))
    if value.utcoffset() is None:
        raise ValueError("A timezone offset or Z is required")
    return value.astimezone(timezone.utc)


def duration(text: str) -> int:
    match = re.fullmatch(r"([1-9]\d*)([smhd])", text)
    if not match:
        raise ValueError("Expected positive duration, e.g. 8h or 30m")
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def number(value, label, minimum=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
        raise ValueError(f"Invalid {label}: expected a finite number >= {minimum}")
    return value


def evidence_kinds(refs):
    if isinstance(refs, str) and refs.strip():
        return {"unspecified"}
    if not isinstance(refs, list) or not refs:
        raise ValueError("Expected a nonempty list of evidence references")
    kinds = set()
    for item in refs:
        if (not isinstance(item, dict) or item.get("kind") not in EVIDENCE_KINDS
                or not isinstance(item.get("ref"), str) or not item["ref"].strip()):
            raise ValueError("Each evidence item needs a known kind and nonempty ref")
        kinds.add(item["kind"])
    return kinds


def assessment(rubric, scores, evidence, metrics, disclosure):
    if not isinstance(scores, dict) or not scores or len(scores) > 3:
        raise ValueError("Provide one to three real reviewer score vectors")
    if len(scores) != 3 and not disclosure:
        raise ValueError("Disclose missing reviewers with --disclosure")
    if not isinstance(evidence, dict) or set(scores) != set(evidence):
        raise ValueError("Provide --evidence as a JSON reference per reviewer")
    values, means = [], {}
    for reviewer, vector in scores.items():
        kinds = evidence_kinds(evidence[reviewer])
        if not reviewer.strip():
            raise ValueError("Reviewer name must not be blank")
        if not isinstance(vector, list) or len(vector) != len(rubric):
            raise ValueError(f"Scores must match the fixed rubric: {rubric}")
        for key, score in zip(rubric, vector):
            required = REQUIRES.get(key.casefold())
            if score is not None and required and kinds.isdisjoint(required):
                raise ValueError(f"{reviewer}: mark {key} null without {' or '.join(sorted(required))} evidence")
        observed = [number(v, "score") for v in vector if v is not None]
        if any(v > 10 for v in observed):
            raise ValueError("Expected scores from 0 to 10 or null")
        means[reviewer] = round(mean(observed), 3) if observed else None
        values.extend(observed)
    categories = {}
    for key, column in zip(rubric, zip(*scores.values())):
        samples = [v for v in column if v is not None]
        if samples:
            categories[key] = {"median": median(samples), "n": len(samples),
                               "spread": round(max(samples) - min(samples), 3)}
    failures = []
    if not isinstance(metrics, dict):
        raise ValueError("Expected a JSON object of scenario metrics")
    for key, item in metrics.items():
        if not isinstance(item, dict) or item.get("kind") not in ("staged", "scripted", "input", "human"):
            raise ValueError(f"{key}: specify staged, scripted, input or human evidence")
        if not isinstance(item.get("evidence"), str) or not item["evidence"].strip():
            raise ValueError(f"{key}: missing measurement evidence")
        value = number(item.get("value"), key, -math.inf)
        for bound in ("min", "max"):
            if bound in item:
                limit = number(item[bound], key, -math.inf)
                if (value < limit if bound == "min" else value > limit):
                    failures.append(f"{key}: {value} violates {bound} {limit}")
        if "step" in item and number(item["step"], key, -math.inf) == 0:
            raise ValueError("step must be a signed nonzero meaningful change")
    return {"scores": scores, "reviewerMeans": means, "evidence": evidence,
            "disclosure": disclosure, "metrics": metrics, "failures": failures,
            "categories": categories, "overallMean": round(mean(values), 3) if values else None,
            "overallMedian": median(values) if values else None}


def category_losses(deltas):
    return {key: deltas[key] for key in sorted(deltas) if deltas[key] <= -2}


def compare(before, after, rubric, threshold, targets=None):
    """Compare like observations only; disagreement or missing targets break a plateau."""
    left, right = before["review"], after["review"]
    if targets is None:
        targets = rubric
    deltas, uncertain, progress, regressions = {}, [], [], []

    def contributors(review, index):
        return {name for name, scores in review["scores"].items() if scores[index] is not None}

    for index, key in enumerate(rubric):
        a, b = left["categories"].get(key), right["categories"].get(key)
        if not a and not b and key not in targets:
            continue
        if (not a or not b or a["n"] < 2 or max(a["spread"], b["spread"]) >= 4
                or contributors(left, index) != contributors(right, index)):
            uncertain.append(key)
            continue
        change = round(b["median"] - a["median"], 4)
        deltas[key] = change
        if key in targets and change >= threshold:
            progress.append(key)
    losses = category_losses(deltas)
    regressions.extend(losses)
    for key in set(left["metrics"]) | set(right["metrics"]):
        a, b = left["metrics"].get(key), right["metrics"].get(key)
        if not a or not b or any(a.get(k) != b.get(k) for k in ("kind", "step", "min", "max")):
            uncertain.append(key)
        elif "step" in a:
            steps = (b["value"] - a["value"]) / a["step"]
            if steps >= 1:
                progress.append(key)
            if steps <= -1:
                regressions.append(key)
    if not uncertain and deltas:
        for field in ("overallMean", "overallMedian"):
            if right[field] - left[field] >= threshold:
                progress.append(field)
    return {"categoryDelta": dict(sorted(deltas.items())), "uncertain": sorted(uncertain),
            "categoryRegressions": losses,
            "progress": sorted(progress), "regressions": sorted(regressions),
            "flat": bool(deltas) and not (uncertain or progress or regressions)}


def constraints(state, now):
    deadline, reserve = state["deadline"], state["reserveSeconds"]
    remaining = (instant(deadline) - now).total_seconds() if deadline else None
    observed, budget = state["observed"], state["budget"]
    age = (now - instant(state["observedAt"])).total_seconds() if observed is not None else None
    usage = "unavailable" if age is None else "stale" if age >= state["freshSeconds"] else "observed"
    allowance = budget - observed if budget is not None and observed is not None else None
    history = [c["seconds"] for c in state["campaigns"] if c.get("seconds", 0) > 0]
    return {"deadline": deadline, "remainingSeconds": remaining, "reserveSeconds": reserve,
            "developmentSeconds": None if remaining is None else max(0, remaining - reserve),
            "typicalCampaignSeconds": median(history) if history else None,
            "unit": state["unit"], "budget": budget, "observed": observed, "usage": usage,
            "observedAt": state["observedAt"], "estimated": state["estimated"], "remaining": allowance,
            "budgetReserve": (budget * state["reserveFraction"] if budget is not None else None)}


def active(state):
    if state["campaigns"] and "outcome" not in state["campaigns"][-1]:
        return state["campaigns"][-1]
    return None


def decide(state, now):
    limits = constraints(state, now)
    campaign = active(state)
    rounds = campaign["rounds"] if campaign else []
    name = state["current"]
    record = state["candidates"].get(name, {})
    review = record.get("review", {})
    result = {"constraints": limits, "mode": state["mode"], "iterationCount": len(rounds),
              "campaign": campaign["id"] if campaign else None, "round": name,
              "integrated": state["integrated"], "accepted": state["accepted"],
              "rubric": state["rubric"], "evidence": record.get("comparison"),
              "overallMean": review.get("overallMean"), "overallMedian": review.get("overallMedian")}

    def answer(code, reason, action):
        return dict(result, decision=code, reason=reason, next=action,
                    sessionMayContinue=not code.startswith("stop_"))

    if state.get("finished"):
        return answer("stop_" + state["reason"], state["finishEvidence"], "Read the morning report.")
    if limits["remainingSeconds"] is not None and limits["remainingSeconds"] <= 0:
        return answer("stop_deadline", "Authorized window expired.", "Stop work and record the outcome.")
    if state["budget"] is not None:
        if limits["remaining"] is not None and limits["remaining"] <= 0:
            return answer("stop_budget", "Observed usage reached budget.", "Stop work and record the outcome.")
        if limits["usage"] != "observed":
            return answer("stop_blocked", "Usage is " + limits["usage"], "Supply fresh cumulative session usage.")
    if (state.get("finalizing") or limits["developmentSeconds"] == 0 or
            (state["budget"] is not None and limits["remaining"] <= limits["budgetReserve"])):
        return answer("begin_finalization", "Finalization reserve reached or requested.",
                      "Verify the integrated build, finish and pack; no speculative work.")
    if campaign and len(rounds) >= state["maxRounds"]:
        problems = record.get("failures") or record.get("comparison", {}).get("regressions")
        if problems:
            return answer("start_next_campaign", "Campaign round limit reached. Blocked: " + "; ".join(problems),
                          "Do not integrate this candidate. End the campaign and reassess from the verified build.")
        return answer("start_next_campaign", "Campaign round limit reached; not a session limit.",
                      "Integrate if justified, end campaign and reassess opportunities.")
    if record.get("failures"):
        return answer("investigate_regression", "; ".join(record["failures"]),
                      "Reject this build; diagnose from the last verified build within campaign limits.")
    if record.get("comparison", {}).get("regressions") and record["status"] != "rejected":
        return answer("recommend_restore_best", "Material regression against the integrated build.",
                      "Reject and inspect the flagged categories; verify recovery before restoring.")
    if not state["integrated"]:
        return answer("establish_baseline", "No verified integration yet.", "Run, score and keep baseline.")
    if not campaign:
        typical = limits["typicalCampaignSeconds"]
        if typical and limits["developmentSeconds"] is not None and limits["developmentSeconds"] < typical:
            return answer("try_smaller_improvement", "Historical campaign duration exceeds development time.",
                          "Start a smaller valuable objective with --estimate or finalize.")
        return answer("start_next_campaign", "No active campaign.", "Select the highest-value feasible objective.")
    window = state["plateauWindow"]
    if len(rounds) >= window and all(state["candidates"][r]["flat"] for r in rounds[-window:]):
        return answer("pivot_objective", f"{window} comparable rounds without meaningful gains.",
                      "End this campaign; try a different hypothesis or opportunity.")
    return answer("continue_campaign", "Campaign has room for another meaningful test.",
                  "Evaluate the candidate or test the next hypothesis within the remaining constraints.")
