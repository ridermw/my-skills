"""Render the compact session record into the existing offline showcase."""

from __future__ import annotations

from html import escape
from pathlib import Path

from lab_policy import category_losses, compare, constraints, evidence_kinds, instant


def reviewer_label(name):
    role, _, model = name.rpartition(" (")
    if not role or not model.endswith(")") or not model[:-1].strip():
        return escape(name)
    return f'<strong>{escape(role)}</strong> <span class="muted">({escape(model[:-1])})</span>'


def table(headers, rows, *, reviewer_column=None):
    def row(tag, cells):
        content = []
        for index, value in enumerate(cells):
            text = str(value if value is not None else "-")
            label = reviewer_label(text) if tag == "td" and index == reviewer_column else escape(text)
            content.append(f"<{tag}>{label}</{tag}>")
        return "<tr>" + "".join(content) + "</tr>"

    return ('<div style="overflow:auto"><table><thead>' + row("th", headers) +
            "</thead><tbody>" + "".join(row("td", cells) for cells in rows) + "</tbody></table></div>")


def render(report):
    limits = report["constraints"]
    completed = report["completed"]
    abandoned = report["abandoned"]
    counts = f'{len(report["campaigns"])} attempted, {completed} completed, {abandoned} abandoned'
    rows = [
        ("Started / finished (UTC)", report["started"], report.get("finished", "in progress")),
        ("Deadline / seconds early", report["deadline"], report["earlySeconds"]),
        ("Elapsed / finalization (seconds)", report["elapsedSeconds"], report["finalizationSeconds"]),
        ("Termination / evidence", report.get("reason"), report.get("finishEvidence")),
        ("Remaining regressions", report.get("regressions") or "not reported", None),
        ("Next opportunities", report.get("opportunities") or "see campaigns", None),
        ("Authorized / remaining " + limits["unit"], limits["budget"], limits["remaining"]),
        ("Observed / estimated (" + limits["usage"] + ")", limits["observed"], limits["estimated"]),
        ("Baseline / integrated", report["baseline"], report["integrated"]),
        ("Final verification", report.get("verification", {}).get("passed"), report.get("verification", {}).get("round")),
    ]
    html = "<section><h2>Morning report</h2>" + table(["Session", "Value", "Detail"], rows)
    html += "<h2>Campaigns</h2><p>" + counts + "</p>" + table(
        ["Objective", "Outcome", "Why", "Integrated", "Opportunity"],
        ((c["objective"], c.get("outcome", "active"), c.get("reason"), c.get("integrated"),
          c.get("opportunities")) for c in report["campaigns"]))
    html += "<h2>Category change</h2><p>Median change from original to integrated. Unmatched or disputed: " + escape(
        ", ".join(report["uncertain"]) or "none") + "</p>" + table(
            ["Category", "Delta"], report["categoryDelta"].items())
    if report["categoryRegressions"]:
        html += "<h2>Category regressions</h2><p>Against each candidate's base, including rejected attempts.</p>" + table(
            ["Round", "Base", "Category", "Delta"],
            ((name, report["candidates"][name]["base"], key, delta)
             for name, losses in report["categoryRegressions"].items() for key, delta in losses.items()))
    for name, record in report["candidates"].items():
        uncertain = record.get("comparison", {}).get("uncertain")
        if uncertain:
            html += f"<p>{escape(name)}: Unmatched or disputed: {escape(', '.join(uncertain))}</p>"
    html += "<h2>Reviewer evidence</h2>" + table(
        ["Round", "Reviewer", "Reported observations"],
        ((name, reviewer, ", ".join(sorted(evidence_kinds(refs))))
         for name, record in report["candidates"].items()
         for reviewer, refs in record.get("review", {}).get("evidence", {}).items()), reviewer_column=1)
    html += "<h2>Builds and performance</h2>" + table(
        ["Round", "Disposition", "Reason", "Median / p95 ms", "Lab evidence", "Artifact"],
        ((name, r["status"], r["reason"], f'{r["timing"]["medianMs"]} / {r["timing"]["p95Ms"]}',
          r.get("location", r["evidenceStatus"]), r.get("artifactStatus")) for name, r in report["candidates"].items()))
    html += "<h2>Timeline</h2>" + table(
        ["UTC", "Event", "Campaign", "Round", "Decision", "Why"],
        ((e["at"], e["event"], e["campaign"], e["round"], e["decision"], e["reason"]) for e in report["timeline"]))
    return html + '<p>Detailed measurements and reviewer references: <a href="morning.json">morning.json</a></p></section>'


def pack(gl, lab, state, args):
    from lab_session import matches_artifact, verified_dir

    out = Path(args.out) if args.out else lab / "showcase"
    destination = out.resolve()
    for record in state["candidates"].values():
        for key in ("target", "artifact"):
            if key in record:
                source = Path(record[key]).resolve()
                if source in (destination, *destination.parents) or destination in source.parents:
                    raise ValueError("Showcase must not overlap a build or recovery artifact")
    if out.resolve() == lab.resolve() or (lab / "rounds").resolve() in (out.resolve(), *out.resolve().parents):
        raise ValueError("Choose a showcase directory outside round evidence")
    if out.is_symlink():
        raise ValueError("Unsafe showcase symlink")
    if out.exists():
        for child in out.iterdir():
            if child.is_symlink():
                raise ValueError("Unsafe showcase symlink")
            if child.is_file() and child.stat().st_nlink > 1:
                raise ValueError("Unsafe showcase hard link")
    as_of = state.get("finished") or state["updated"]
    end = instant(as_of)
    limits = constraints(state, end)
    records = state["candidates"]
    for name, record in records.items():
        try:
            verified_dir(gl, lab, state, name)
            record.update(location="rounds/" + name, evidenceStatus="available")
        except (ValueError, OSError):
            record["evidenceStatus"] = "unavailable"
        if "artifact" in record:
            artifact = Path(record["artifact"])
            try:
                matches = matches_artifact(gl, record, artifact)
            except (OSError, ValueError):
                matches = False
            record["artifactStatus"] = "matches gated build" if matches else "unavailable or changed"

    change = {"categoryDelta": {}, "uncertain": state["rubric"]}
    if state["integrated"]:
        change = compare(records[state["baseline"]], records[state["integrated"]],
                         state["rubric"], state["plateauDelta"])
    losses = {}
    for name, record in records.items():
        dropped = category_losses(record.get("comparison", {}).get("categoryDelta", {}))
        if dropped:
            losses[name] = dropped
    report = dict(state, asOf=as_of, constraints=limits, categoryRegressions=losses,
                  categoryDelta=change["categoryDelta"], uncertain=change["uncertain"],
                  elapsedSeconds=(end - instant(state["started"])).total_seconds(),
                  earlySeconds=max(0, limits["remainingSeconds"]) if state.get("finished") and state["deadline"] else None,
                  finalizationSeconds=(end - instant(state["finalizing"])).total_seconds() if state.get("finalizing") else 0,
                  completed=sum(c.get("outcome") == "completed" for c in state["campaigns"]),
                  abandoned=sum(c.get("outcome") == "abandoned" for c in state["campaigns"]))
    return gl.pack_showcase(lab, out, args.title, report=report, report_html=render(report))
