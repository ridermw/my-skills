"""Report if a pull request is ready for a person to merge (SF-04). This module changes nothing."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

import factory_claims as claims
import factory_queue as queue
import factory_receipt as receipts
from factory_claims import ClaimStore, Refused
from factory_git import remote_tip, remote_tips
from factory_queue import reason


def _pull_problems(pull: dict[str, Any], held: dict[str, Any], config: dict[str, Any],
                   branch_tip: str | None) -> list[dict[str, str]]:
    found = []

    def block(condition: Any, code: str, message: str) -> None:
        if condition:
            found.append(reason(code, message))

    block(pull["state"] != "OPEN", "pull_not_open", f"pull request #{pull['number']} is {pull['state'].lower()}")
    block(pull["isDraft"], "draft", "the pull request is a draft")
    block(pull["crossRepo"] or pull["headBranch"] != held["branch"], "wrong_branch",
          f"the claim uses branch {held['branch']}")
    block(pull["headCommit"] != held["head"] or branch_tip != held["head"], "unrecorded_commit",
          "the branch has a commit that the claim did not record; use checkpoint to push")
    block(pull["baseBranch"] != config["base"], "wrong_base",
          f"the base is {pull['baseBranch']}. Merge the lower pull request, change the base to {config['base']} "
          "and run receipt again")
    block(held["issue"] not in pull["closes"], "issue_not_linked",
          f"the pull request does not link #{held['issue']}. Add a line such as: Closes #{held['issue']}")
    block(pull["mergeable"] == "CONFLICTING", "conflict", "GitHub reports a merge conflict")
    block(pull["mergeable"] not in ("MERGEABLE", "CONFLICTING"), "conflict_unknown",
          "GitHub did not calculate conflicts yet; run review again")
    block(pull["unresolvedThreads"] is None, "threads_unknown", "not all review threads could be read")
    block(pull["unresolvedThreads"], "unresolved_threads", f"{pull['unresolvedThreads']} review threads are open")
    block(pull["checks"] not in (None, "SUCCESS"), "remote_checks", f"the checks on GitHub are {pull['checks']}")
    return found


def _github_review_problems(pull: dict[str, Any], held: dict[str, Any], required: bool) -> list[dict[str, str]]:
    newest = {}
    for entry in pull["reviews"]:
        if entry["author"] and entry["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            newest[entry["author"].casefold()] = entry
    against = [e["author"] for e in newest.values() if e["state"] == "CHANGES_REQUESTED"]
    # A deleted account has no name. Its request stays valid until a person dismisses it.
    against += ["a deleted account" for e in pull["reviews"] if not e["author"] and e["state"] == "CHANGES_REQUESTED"]
    if against:
        return [reason("changes_requested", f"{', '.join(against)} requested changes on GitHub")]
    # The account that opens a pull request can be different from the account that did the work.
    workers = {name.casefold() for name in [pull["author"] or "", *held["accounts"]]}
    if required and not any(e["state"] == "APPROVED" and e["commit"] == held["head"] and name not in workers
                            for name, e in newest.items()):
        return [reason("review_missing", "no other account approved this commit on GitHub")]
    return []


def _combined_problems(store: ClaimStore, held: dict[str, Any], receipt: dict[str, Any] | None,
                       config: dict[str, Any], config_path: str | None,
                       rerun: Callable[[str], list[dict[str, str]]] | None) -> list[dict[str, str]]:
    """Merge the work with the branches that are on the server now."""
    try:
        receipts.ensure_commit(store, held["branch"], held["head"])
        bases = [receipts.base_tip(store, config["base"])]
        combined = receipts.combine(store.repo, held["head"], bases)
    except Refused as exc:
        return [reason(exc.code, str(exc))]
    found = []
    if receipt and receipt["bases"] == bases and receipts.tree_of(store.repo, combined) != receipt["combinedTree"]:
        found.append(reason("receipt_tree", "the receipt is for a different combined result"))
    if config_path and config_path in receipts.changed_files(store.repo, bases[0]["commit"], held["head"]):
        found.append(reason("config_changed", f"the work changes {config_path}, which controls its own checks. "
                            "A person must review and merge that change separately"))
    return found + (rerun(combined) if rerun else [])


def review(store: ClaimStore, read_queue: Callable[[], dict[str, Any]], read_pull: Callable[[], dict[str, Any]],
           config: dict[str, Any], number: int, *, now: Callable[[], datetime], rerun: bool = False,
           config_path: str | None = None, config_commit: str | None = None) -> dict[str, Any]:
    ledger, snapshot, pull = store.read(), read_queue(), read_pull()
    held = ledger.data["claims"].get(str(number))
    item = claims.find_issue(snapshot, number)
    base_before = remote_tip(store.repo, store.remote, receipts.heads(config["base"]))
    blockers = queue.approval_problems(item, config)
    if snapshot.get("complete") is not True:
        blockers.append(reason("snapshot_incomplete", "the queue was not read completely"))
    notes, branch_tip = [], None

    def prerequisites(queue_now: dict[str, Any]) -> list[dict[str, str]]:
        try:
            return queue.dependency_problems(item, queue.index_issues(queue_now)[0], config)
        except queue.FactoryError as exc:
            return [reason("invalid_declaration", str(exc))]

    waiting = prerequisites(snapshot)
    blockers += waiting
    if not held or held["state"] == "released":
        blockers.append(reason("claim_missing", f"no worker claimed #{number} with this tool"))
    else:
        if queue.revision(item) != held["revision"]:
            blockers.append(reason("revision_changed", "the issue changed after the claim"))
        if held["state"] != "in_review":
            blockers.append(reason("not_submitted", f"{held['owner']} did not release this work for review"))
        branch_tip = remote_tip(store.repo, store.remote, receipts.heads(held["branch"]))
        blockers += _pull_problems(pull, held, config, branch_tip)
        receipt = receipts.load(store, ledger, number, held["head"])
        receipt_problems = receipts.problems(store, receipt, held, config)
        blockers += receipt_problems
        if receipt and any(p["code"] == "receipt_invalid" for p in receipt_problems):
            receipt = None
        if receipt and pull["baseBranch"] == config["base"] and \
                [b["ref"] for b in receipt["bases"]] != [config["base"]]:
            blockers.append(reason("receipt_base", "the receipt is for a stacked base. Merge the lower work, "
                                   f"then claim the work again and run receipt on {config['base']}"))
        for run in (receipt or {}).get("combinations", []):
            if not run["passed"]:
                notes.append(reason("combination_failed", f"the checks fail together with {run['with']['ref']}; "
                                    "do not merge both"))

        def run_again(combined: str) -> list[dict[str, str]]:
            folder = receipts.new_evidence_folder(store.repo, number, held["head"])
            results = receipts.run_checks(store.repo, combined, config, folder, now)
            return [reason("rerun_failed", f"second run: {p['message']}")
                    for p in receipts.check_problems(results, config)]

        if held["head"]:
            blockers += _combined_problems(store, held, receipt, config, config_path, run_again if rerun else None)
        recorded = config["reviewSource"] == "recorded"
        if recorded:
            blockers += receipts.review_problems(store, ledger, held)
            notes.append(reason("recorded_review", "the reviewer name is a record in the claim ref; "
                                "GitHub did not verify it"))
        blockers += _github_review_problems(pull, held, required=not recorded)
        if pull["checks"] is None:
            notes.append(reason("no_remote_checks", "GitHub reports no checks; the receipt is the only evidence"))
        if not rerun:
            notes.append(reason("not_rerun", "use --rerun to run the checks again and test the receipt"))
        by_number = queue.index_issues(snapshot)[0]
        others = [f"#{key}" for key, other in ledger.data["claims"].items()
                  if int(key) != number and other["state"] == "in_review"
                  and by_number.get(int(key), {}).get("state") == "OPEN"]
        if others:
            notes.append(reason("merge_one_at_a_time", f"{', '.join(others)} can also be ready. Merge one, then "
                                "run receipt and review again for the others"))
    gates = sorted(set(item["labels"]) & set(config["labels"]["humanGates"]))
    if gates:
        notes.append(reason("human_gate", f"a person must accept: {', '.join(gates)}"))
    # The queue read is slow, so it is first. The Git refs are last, because GitHub can report a push late.
    snapshot_again = read_queue()
    pull_again = read_pull()
    refs = {receipts.heads(config["base"]): base_before, store.ref: ledger.oid}
    if branch_tip:
        refs[receipts.heads(held["branch"])] = branch_tip
    if (pull_again != pull or snapshot_again.get("complete") != snapshot.get("complete")
            or claims.find_issue(snapshot_again, number) != item or prerequisites(snapshot_again) != waiting
            or (config_commit and config_commit != base_before)
            or remote_tips(store.repo, store.remote, list(refs)) != list(refs.values())):
        blockers.append(reason("changed_during_review",
                               "the pull request, issue, base or claim changed; run review again"))
    unique = list({p["code"]: p for p in reversed(blockers)}.values())[::-1]
    return {
        "ready": not unique, "issue": number, "pullRequest": pull["number"], "blockers": unique, "notes": notes,
        "validFor": {"issueRevision": queue.revision(item), "commit": pull["headCommit"], "base": base_before,
                     "claims": ledger.oid},
        "nextStep": "Correct the blockers, then run review again." if unique else
        "A person can merge this pull request. This tool does not merge.",
    }
