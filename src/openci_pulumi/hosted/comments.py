"""The words of every PR reply. Only validated counts, public types and fixed reasons reach them."""

import json
from collections import Counter
from datetime import datetime, timezone

from .engine import FINALIZER_ERRORS
from .evidence import COMMAND_ERRORS, UNCHANGED_FAILURES
from .github import COMMENT_LIMIT

PREVIEW = {"apply": "plan", "destroy": "plan_destroy"}
GRACE = {"apply": 15, "destroy": 60}
PREVIEW_LIMIT = {
    "apply": "Apply runs Python again with no saved plan. Changes can differ.",
    "destroy": "Destroy checks state and runs with no saved plan. Retained resources can remain.",
}
INPUTS = ("Pulumi.yaml", "__main__.py", ".openci_pulumi/config.yaml")
NAMES = {
    "plan": "preview",
    "plan_destroy": "destroy preview",
    "drift": "drift check",
    "report": "report",
    "apply": "apply",
    "destroy": "destroy",
}
# Pulumi reports these as parts of one replacement. Never add them to the resource count.
PHASES = ("create-replacement", "delete-replaced", "import-replacement", "read-replacement")
# Steps that leave every resource as it is.
NEUTRAL = ("same", "read", "refresh")
OPEN_LINES = 25
DESTRUCTIVE_LIMIT = 20000
REMOVED_LIMIT = 20
# Room for the headings and omission counts around the optional entries of a compact result.
COMPACT_MARGIN = 2000
FAILED, DESTRUCTIVE, CHANGED, UNCHANGED = range(4)
# What to check for each published failure category or refusal, by how its reason starts.
CAUSES = {
    "access denied": "Check the permissions, resource policies and key grants of the registered role.",
    "stack not found": "Check that the stack is initialized in the registered backend prefix and that "
    "the registered project and stack names match it.",
    "incomplete state": "Check the stack for pending operations, failed initialization and unfinished "
    "deletions. An operator must reconcile them first.",
    "wrong session": "Check the registered roles and the account they belong to.",
    "Unregistered folder": "Check the spelling. Only an operator can add a folder to the registration.",
    "Registration changed": "An operator changed the registration while this run was starting.",
    "Target changed": "An operator changed the registration while this run was starting.",
    "Repeated target": "Two selected folders share one target. Ask an operator to check the registration.",
    "Write access required": "Ask a repository admin for write access.",
    "Unauthorized operator": "Ask an operator to register this account.",
    "Closed PR": "Reopen the pull request first.",
    "Invalid checkpoint": "Use a step number from the current pipeline preview.",
    "Bootstrap failed": "Check that the job can download the pinned packages and has enough disk space.",
}
CATEGORY_ONLY = (
    "Only the kind of failure is published, because Pulumi's own text can contain secrets. "
    "Pulumi can have reported more than one error."
)
INTERRUPTED = "Workflow interrupted. An engine job may still be running"
# The job reports this one for the export after an update too. So it does not prove an early end.
LOCKED = "stack locked"
USED = "This confirmation was used."
UNFOLLOWED = (
    "**This notice will not change.** Too many skipped previews of this pull request still wait for a "
    "result. A later result gets its own comment here."
)
USED_TOKEN = "Token already used. Do not resubmit. Check the previous run"
DOING = {
    "plan": "Planning",
    "plan_destroy": "Planning a destroy of",
    "drift": "Checking drift of",
    "report": "Reporting on",
}
STILL_BUSY = "If the folder stays busy, check that run and its engine job with an operator. Do not clear its lock."
PR_STATES = {
    "open": "Open, not merged.",
    "closed": "Closed without merging.",
    "unknown": "Its merge status could not be checked, so it may be merged by now.",
}


# What the comment of a request keeps when it shows progress or a result.
RECORDED = (
    "intent_id",
    "token",
    "expires_at",
    "pipeline",
    "step_index",
    "action",
    "folders",
    "source_run_id",
    "commit_hash",
)


def read_command(verb, selection):
    pipeline = selection.get("pipeline")
    target = f"pipeline {pipeline}" if pipeline else ",".join(selection["folders"])
    return f"pulumi {verb} {target}"


def plan_command(action, selection):
    verb = "plan --destroy" if action in ("destroy", "plan_destroy") else "plan"
    return read_command(verb, selection)


def request_command(action, selection):
    if selection.get("pipeline"):
        return f"pulumi {action} pipeline {selection['pipeline']} step {selection['step_index']}"
    return f"pulumi {action} {selection['folders'][0]}"


def destructive(op):
    return "delete" in op or "replace" in op


def totals(changes):
    return ", ".join(f"{op} {n}" for op, n in changes.items())


def planned(row):
    """Count resources per operation in a preview, and name those only the native totals show.

    The grouped steps leave out the stack and the AWS provider. The native totals include them.
    """
    listed = Counter()
    for item in row["review"]:
        listed[item["op"]] += item["count"]
    native = {op: n for op, n in row["changes"].items() if n}
    counts = {op: listed[op] or native[op] for op in {**native, **listed} if op not in NEUTRAL}
    unlisted = sorted(op for op in counts if not listed[op])
    if "replace" in counts:
        counts = {op: n for op, n in counts.items() if op not in PHASES}
    return counts, [op for op in unlisted if op in counts]


def phrase(counts):
    """Put deletions first, then replacements, then other changes."""
    first = ["delete", "replace", *PHASES, "create", "update"]
    words = []
    for op in [*first, *sorted(set(counts) - set(first))]:
        if n := counts.get(op):
            words.append(
                f"{n} {op} steps (number of replaced resources unknown)"
                if op in PHASES
                else f"{n} to {op}"
            )
    return ", ".join(words) or "no changes"


def drifted(row):
    """Only a validated drift result counts. Refresh steps alone say nothing."""
    return {op: n for op, n in row["changes"].items() if n and op != "same"}


def state(row):
    """Return the severity, symbol and plain result of one folder."""
    status, reason = row["status"], row.get("reason")
    if status not in ("succeeded", "failed"):
        known = row.get("dispatch_possible", bool(row.get("execution_id")))
        text = "result unknown" if known else "not started"
        return FAILED, "❔" if known else "❌", f"{text}: {reason}" if reason else text
    if status == "failed" or "outcome" not in row:
        return FAILED, "❌", f"failed: {reason}" if reason else "failed"
    outcome = row["outcome"]
    if outcome == "previewed":
        counts, _ = planned(row)
        if any(destructive(op) for op in counts):
            return DESTRUCTIVE, "⚠️", phrase(counts)
        return (CHANGED, "📝", phrase(counts)) if counts else (UNCHANGED, "✅", "no changes")
    if outcome == "drift_detected":
        return DESTRUCTIVE, "⚠️", f"drift found: {totals(drifted(row))}"
    if outcome == "clean":
        return UNCHANGED, "✅", "no drift"
    if outcome == "reported":
        return UNCHANGED, "📋", f"{row['managed']} managed resource{'s' * (row['managed'] != 1)}"
    native = totals({op: n for op, n in row["changes"].items() if n}) or "nothing"
    if outcome == "destroyed":
        return (
            UNCHANGED,
            "✅",
            f"destroyed. Pulumi reported {native}. No managed resource remains in state",
        )
    return UNCHANGED, "✅", f"applied. Pulumi reported {native}"


def groups(row):
    """One line per operation and public type, destructive first."""
    review = row.get("review") or []
    if row["action"] not in PREVIEW.values():
        return [f"  {item['op']} {item['count']} × {item['type']}" for item in review]
    lines = []
    for item in sorted(review, key=lambda i: (not destructive(i["op"]), i["op"] in NEUTRAL)):
        op = item["op"]
        mark = "-" if destructive(op) else " " if op in NEUTRAL else "+" if op == "create" else "!"
        lines.append(f"{mark} {op} {item['count']} × {item['type']}")
    return lines


def block(lines, summary):
    text = "```diff\n" + "\n".join(lines) + "\n```"
    if len(lines) > OPEN_LINES:
        return f"<details><summary>{summary}</summary>\n\n{text}\n\n</details>"
    return text


def target_name(run, rows):
    pipeline = run.get("pipeline") or (run.get("checkpoint") or {}).get("pipeline")
    names = [row["folder"] for row in rows] or run.get("jobs") or run.get("folders") or []
    if pipeline and run["action"] in GRACE and len(names) == 1:
        return f"`{names[0]}`"
    if pipeline:
        return f"pipeline `{pipeline}`"
    return f"`{names[0]}`" if len(names) == 1 else f"{len(names)} folders" if names else ""


def fit(entries, room):
    """Keep whole entries, in order, up to this many characters."""
    kept = []
    for entry in entries:
        room -= len(entry) + 1
        if room < 0:
            break
        kept.append(entry)
    return kept


def plural(count, word):
    return f"{count} {word}{'s' * (count != 1)}"


def removed(names):
    """Warn about projects that this PR removes. Name a limited number and count all of them.

    A later commit can bring a project back. So speak of this commit, and never ask for a destroy.
    """
    if not names:
        return ""
    if len(names) == 1:
        return (
            f"⚠️ `{names[0]}` was not previewed because this pull request removes its project files as of "
            "this commit. Nothing was destroyed. Any stack and resources it has still exist, and the removal does not require a "
            "destroy. Only if you no longer want them, destroy them from a commit that still has the project."
        )
    lines = [
        f"⚠️ **{len(names)} projects were not previewed** because this pull request removes their "
        "project files as of this commit. Nothing was destroyed. Any stacks and resources they have still exist, and the removal does "
        "not require a destroy. Only if you no longer want them, destroy them from a commit that still has "
        "the projects.",
        "",
        *(f"- `{name}` was not previewed" for name in names[:REMOVED_LIMIT]),
    ]
    if len(names) > REMOVED_LIMIT:
        lines.append(f"- {len(names) - REMOVED_LIMIT} more removed projects are not listed here")
    return "\n".join(lines)


def title(run, rows, states):
    action, status = run["action"], run["status"]
    gone = plural(len(run.get("removed_folders", [])), "registered project") + " removed"
    name = target_name(run, rows)
    head = f"Pulumi {NAMES[action]}" + (f" of {name}" if name else "")
    if run.get("skipped"):
        if run.get("removed_folders"):
            return f"## ⚠️ Pulumi preview skipped: {gone}"
        return "## ⏭️ Pulumi preview skipped: no registered project changed"
    unknown = [s for s in states if s[1] == "❔"]
    failed = [s for s in states if s[0] == FAILED]
    counts = Counter()
    for row in rows:
        if row.get("outcome") == "previewed":
            counts.update(planned(row)[0])
    found = sum(row.get("outcome") == "drift_detected" for row in rows)
    partial = [phrase(counts)] if counts else []
    if found:
        partial.append(f"drift found in {found} of {len(rows)} folders")
    if run.get("removed_folders"):
        partial.append(gone)
    if status != "succeeded":
        if unknown or (not rows and run.get("failure_stage") != "prepare"):
            result = f"result unknown for {len(unknown)} of {len(rows)} folders" if len(rows) > 1 else ""
            return f"## ❔ {head}: " + "; ".join([result or "result unknown", *partial])
        if not rows and not run.get("incomplete"):
            return f"## ❌ {head} not started"
        if failed:
            result = f"{len(failed)} of {len(rows)} folders failed" if len(rows) > 1 else states[0][2]
        else:
            # Every folder finished. Only the run itself was interrupted or its review was too large.
            result = "review incomplete" if action in PREVIEW.values() else "run interrupted"
        return f"## ❌ {head}: " + "; ".join([result, *partial])
    if action in PREVIEW.values():
        symbol = min(states)[1] if states else "✅"
        if run.get("removed_folders"):
            return f"## ⚠️ {head}: {phrase(counts)}; {gone}"
        return f"## {symbol} {head}: {phrase(counts)}"
    if action == "drift":
        if found:
            result = partial[0] if len(rows) > 1 else "drift found"
            return f"## ⚠️ {head}: {result}"
        return f"## ✅ {head}: no drift"
    return f"## ✅ {head} finished"


def confirmed(run):
    """Prepare records the source preview only after it consumed the token."""
    return "confirm" in run and ("source_run_id" in run or run["status"] == "succeeded")


def people(run):
    if run.get("request_source") == "pull_request":
        event = "opening the pull request" if run["event"] == "opened" else "a push"
        return f"**Automatic preview** of changed projects, started by {event} from {run['actor']}."
    if not run.get("actor"):
        return ""
    if "confirm" not in run:
        return f"Requested by {run['actor']}."
    # A rejected or repeated confirmation names who tried it. The requester can be unknown then.
    requested = f"Requested by {run['requested_by']}. " if run.get("requested_by") else ""
    return f"{requested}{'Confirmed' if confirmed(run) else 'Confirmation attempted'} by {run['actor']}."


def unmerged(repo, action, rows, room=None):
    """Warn where other, unmerged PRs applied or may have. Count only the folders listed here."""
    found = [row for row in rows if row.get("unmerged_apply")]
    if not found:
        return ""
    entries, records = [], []
    for row in found:
        latest = row["unmerged_apply"]
        for age, earlier in enumerate([latest, *latest.get("earlier", [])]):
            records.append(earlier)
            number = earlier["pr_number"]
            when = datetime.fromtimestamp(earlier["applied_at"], timezone.utc)
            author = f" opened by {earlier['author']}" if earlier.get("author") else ""
            text = (
                f"- `{row['folder']}`: [PR #{number}](https://github.com/{repo}/pull/{number}){author}, "
                f"{'applied' if earlier['complete'] else 'tried to apply'} {when:%Y-%m-%d %H:%M} UTC. "
                f"{PR_STATES[earlier['state']]}"
            )
            if not earlier["complete"]:
                text += " That apply did not report success and may have changed some resources."
            if age == 0 and row.get("outcome") == "previewed":
                risky = {op: n for op, n in planned(row)[0].items() if destructive(op)}
                if risky:
                    text += f" This folder's preview has {phrase(risky)}."
            entries.append((age, text))
    # The heading speaks about proven applies if there are any. Their merge status must match it.
    proven = [record for record in records if record["complete"]]
    certain = any(record["state"] != "unknown" for record in proven or records)
    lines = [
        "[!WARNING]",
        f"**Another pull request {'last applied' if proven else 'may have changed resources'} here and "
        + ("is not merged**" if certain else "may not be merged**"),
        "",
    ]
    if room is None:
        kept = [text for _, text in entries]
    else:
        # Name the latest pull request of every folder before any older one.
        kept = fit([text for _, text in sorted(entries, key=lambda entry: entry[0])], room)
    lines += kept
    if len(kept) < len(entries):
        lines.append(
            f"- {len(entries) - len(kept)} of {len(entries)} earlier applies are not listed here."
        )
    lines.append("")
    if action in ("destroy", "plan_destroy"):
        lines.append(
            "A destroy can remove resources from the earlier pull request, even after it is merged. "
            "Do not confirm if they should stay."
        )
    elif all(row.get("outcome") == "previewed" and not planned(row)[0] for row in found):
        lines.append(
            "These previews show no changes now. A later update from this branch can still remove or "
            "revert what the other pull request applied."
        )
    else:
        lines.append(
            "If this branch lacks those changes, an update can remove or revert them. "
            "Merge what should stay, update this branch and preview again."
        )
    lines.append("This notice blocks nothing. Who opened a pull request is not proof of who applied.")
    return "\n".join(f"> {line}".rstrip() for line in lines)


def unread(rows):
    """Say where the history is missing, so that a missing warning does not look like a clean answer."""
    names = [f"`{row['folder']}`" for row in rows if row.get("apply_history_unknown")]
    if not names:
        return ""
    return (
        f"⚠️ The earlier applies to {', '.join(names)} could not be read. Another pull request that is "
        "not merged may have applied here. A new preview checks again. This notice blocks nothing."
    )


def guidance(run, rows, settings=None):
    """Return what to do after a failed run. Say so if it used up its confirmation."""
    text = advice_for(run, rows, settings)
    if run["action"] in GRACE and confirmed(run) and USED not in text:
        return f"{USED} {text}".strip()
    return text


def renew(run, selection, settings, lead="Run", *, planned=False):
    """Say how to get a new confirmation, or which closed gate refuses one."""
    if closed := gates_closed(run, run.get("selection", []), settings)[1]:
        return closed
    request = f"`{request_command(run['action'], selection)}` gives you a new confirmation."
    if planned:
        return f"Then {request}"
    return f"{lead} `{plan_command(run['action'], selection)}` and review it. Then {request}"


def advice_for(run, rows, settings):
    action = run["action"]
    reasons = {run.get("reason"), *(row.get("reason") for row in rows)}
    checkpoint = run.get("checkpoint") or {}
    selection = checkpoint or run
    if "confirm" in run and not checkpoint:
        selection = {"folders": run.get("selection")}
    busy = run.get("busy_run") or {}
    if "Target busy" in reasons and action not in GRACE:
        # Automatic and manual reads share one rule. Nothing waits for the lock.
        return f"Skipped, not queued. {holder(run)} comment `{again(run, selection)}`. " + (
            STILL_BUSY
            if busy.get("releasing")
            else "Do not resubmit or clear locks while its outcome is uncertain. "
            "Check the owning run and engine job with an operator."
        )
    if "Target busy" in reasons and busy.get("same_confirmation"):
        return (
            f"Another comment with this same confirmation came first. Its run holds "
            f"`{run['busy_folder']}`. Do not confirm again. Check that run and wait for its result on "
            "this pull request."
        )
    if "Target busy" in reasons:
        text = f"{holder(run)} run `{plan_command(action, selection)}` and review it. "
        text += gates_closed(run, run.get("selection", []), settings)[1] or (
            f"Then `{request_command(action, selection)}` gives you a new confirmation."
        )
        if run.get("confirm_unused"):
            text += " This confirmation was not used, but it can expire or be replaced while you wait."
        elif "confirm" in run:
            text += (
                " This run did not use the confirmation, but another one can have. "
                "Check the earlier runs before you confirm again."
            )
        if busy.get("releasing"):
            return f"{text} {STILL_BUSY}"
        return f"{text} Do not resubmit or clear locks while the outcome of that run is uncertain."
    if run.get("incomplete") and not reasons - {None}:
        plan = f"pulumi plan{' --destroy' if action == 'plan_destroy' else ''}"
        if run.get("pipeline"):
            return (
                "Read the full review in the console. A step needs a complete pipeline preview, "
                f"so split the pipeline or its changes, then run `{plan_command(action, run)}`."
            )
        if len(rows) > 1:
            return f"Preview fewer folders in one command, such as `{plan} {rows[0]['folder']}`."
        return f"Split this change into smaller ones, then run `{plan_command(action, run)}`."
    if advice := file_advice(run):
        return f"{advice} Then run `{again(run, selection)}`."
    lock_issue = reasons & {LOCKED, "Lock lost"}
    if run["status"] == "infrastructure_error" and not lock_issue:
        errors = [row for row in rows if row["status"] == "infrastructure_error"]
        # Match release's fallback for older rows. Abort omits rows even after dispatch.
        possible = any(row.get("dispatch_possible", bool(row.get("execution_id"))) for row in errors)
        if (not rows and run.get("failure_stage") == "prepare") or (errors and not possible):
            return (
                "Jobs with infrastructure errors were not dispatched. "
                "Check the controller run and correct the cause before making a new request."
            )
    if run["status"] == "infrastructure_error" or lock_issue:
        text = (
            "Check the owning run and engine job with an operator. "
            "Do not resubmit or clear locks while the outcome is uncertain."
        )
        if run["status"] == "failed" and LOCKED in reasons and action in GRACE and confirmed(run):
            text += " " + renew(run, selection, settings, "After the operator has settled it, run")
        return text
    if "Head moved" in reasons and run.get("request_source") == "pull_request":
        return (
            "This result does not cover the new commit, which gets its own automatic preview. "
            "If none appears, comment `pulumi plan FOLDER`."
        )
    if reasons & {
        "Missing plan",
        "No current PR plan",
        "Expired plan",
        "Partial plan",
        "Plan superseded",
        "Head moved",
        "Replan after current checkpoints",
        "Predecessor changed",
        "Predecessor state changed",
        "Changed pipeline",
        "state changed",
    }:
        if not selection.get("pipeline") and not selection.get("folders"):
            if "confirm" in run and "Head moved" in reasons:
                # Prepare rejected the head before verifying the token or its consumer.
                return "Check the previous run. Do not resubmit while its outcome is uncertain."
            return "Preview the current head and request a new confirmation."
        if action in ("drift", "report"):
            return f"Run `{read_command(action, selection)}` on this PR at the new head."
        plan = plan_command(action, selection)
        advice = f"Run `{plan}` on this PR and review the fresh preview."
        if confirmed(run):
            advice += f" {renew(run, selection, settings, planned=True)}"
        if "Replan after current checkpoints" in reasons:
            return advice
        if checkpoint.get("step_index", 1) > 1:
            # Any closed gate of the pipeline also refuses its first step.
            if closed_gates := gates_closed(run, run.get("selection", []), settings)[1]:
                return advice if confirmed(run) else f"{advice} {closed_gates}"
            first = request_command(action, dict(checkpoint, step_index=1))
            advice += f" If earlier checkpoints are missing or invalid, restart with `{first}`."
        return advice
    if any("Current approval required" in str(reason) for reason in reasons):
        if not confirmed(run):
            return "Get that approval, then repeat this comment while the preview is current."
        closed = gates_closed(run, run.get("selection", []), settings)[1]
        request = f"Get that approval, then run `{request_command(action, selection)}`."
        return f"{USED} {closed or request}"
    causes = {}
    if not rows and (advice := known(run.get("reason"))):
        causes[advice] = []
    for row in rows:
        if advice := cause(run, row):
            causes.setdefault(advice, []).append(f"`{row['folder']}`")
    if not causes:
        text = ""
    elif len(causes) == 1:
        text = next(iter(causes)) + " "
    else:
        text = "".join(f"\n- {', '.join(names)}: {advice}" for advice, names in causes.items()) + "\n\n"
    if action not in GRACE:
        return f"{text}Then run `{again(run, selection)}`." if causes else ""
    if confirmed(run) and untouched(run, rows):
        return f"{text}{USED} {renew(run, selection, settings)}"
    if not rows or untouched(run, rows):
        return f"{text}Then repeat the command." if text else ""
    return f"{text}Check for partial changes and reconcile state before a new preview."


def cause(run, row):
    """Return what to check after one failed folder, from its published category."""
    reason = row.get("reason")
    if reason in COMMAND_ERRORS.values():
        url = f"https://github.com/{run['repo_name']}/blob/{run['commit_hash']}/{row['folder']}/__main__.py"
        return (
            f"Check [`__main__.py`]({url}) at this commit for syntax, imports and provider errors. "
            "Reproduce privately in an isolated preview."
        )
    if reason in ("Engine job failed", "Pulumi job failed", *FINALIZER_ERRORS):
        return "Check the engine job, pinned dependencies and stack setup privately."
    return known(reason)


def known(reason):
    """Return the advice for a fixed reason. Some reasons end with the names they apply to."""
    return next((text for start, text in CAUSES.items() if str(reason).startswith(start)), "")


def file_advice(run):
    """Tell apart what a push corrects, what GitHub did not return and what an operator changed."""
    reasons = run.get("reasons") or [run.get("reason") or ""]
    if "reasons" not in run and not reasons[0].startswith(
        ("Cannot read pipeline `", "Pipeline `", "Invalid YAML in `")
    ):
        return ""
    unread = [text for text in reasons if "Cannot read " in text]
    changed = [text for text in reasons if text.endswith("Target changed")]
    parts = []
    if len(unread) + len(changed) < len(reasons):
        parts.append("Correct the named files and push.")
    if unread:
        parts.append(
            "Push a file that is missing at this commit. If it exists, GitHub did not return it this time."
        )
    if changed:
        parts.append(CAUSES["Target changed"])
    if any("Invalid YAML in " in text for text in reasons):
        parts.append("A file with invalid YAML shows only its first error, so more can follow.")
    return " ".join(parts)


def holder(run):
    """Name the run that holds the folder, as far as its record says, and what to wait for."""
    held = f"`{run['busy_folder']}`" if run.get("busy_folder") else "a selected folder"
    found = run.get("busy_run") or {}
    who = "Another run"
    if found.get("action") in NAMES:
        who += f", the {NAMES[found['action']]}"
        if number := found.get("pr_number"):
            who += f" of [PR #{number}](https://github.com/{run['repo_name']}/pull/{number})"
        who += ","
    if found.get("releasing"):
        return f"{who} held {held}. It has ended and is releasing that folder now. After that,"
    if found.get("ended"):
        return (
            f"{who} holds {held}. It ended without a certain result, so an operator must reconcile it "
            "first. After that,"
        )
    return f"{who} holds {held}. After that run posts its final result,"


def unsure(run):
    """Tell whether an earlier run can have used the same token. Then say nothing that sounds final."""
    return (
        run.get("reason") == USED_TOKEN
        or (run.get("busy_run") or {}).get("same_confirmation") is True
        or ("confirm" in run and run.get("reason") == "Head moved" and not run.get("selection"))
    )


def untouched(run, rows):
    """Tell whether it is proven that this apply or destroy changed nothing."""
    if run["action"] not in GRACE or run["status"] == "succeeded":
        return False
    if not rows:
        return run.get("failure_stage") == "prepare"
    return all(
        row["status"] not in ("succeeded", "running")
        and (
            not row.get("dispatch_possible", bool(row.get("execution_id")))
            or (
                row["status"] == "failed"
                and row.get("reason") in UNCHANGED_FAILURES
                and row["reason"] != LOCKED
            )
        )
        for row in rows
    )


def again(run, selection):
    """The read command that repeats this request, or its form if nothing was selected yet."""
    if not selection.get("pipeline") and not selection.get("folders"):
        selection = {"folders": ["FOLDER"]}
    if run["action"] in ("drift", "report"):
        return read_command(run["action"], selection)
    return plan_command(run["action"], selection)


def gates_closed(run, folders, settings):
    """Return the folders that no apply or destroy can follow, and one reason per closed gate."""
    verb = "apply" if run["action"] in ("plan", "apply") else "destroy"
    account = settings is not None and settings.get("enable_apply") is not True
    refused = [
        name
        for name in folders
        if settings is not None and (account or settings["targets"].get(name, {}).get(verb) is not True)
    ]
    # Prepare read this gate from the repository at the commit of this run.
    blocked = [name for name in folders if name in run.get("blocked_folders", [])]
    reasons = []
    if refused and account:
        reasons.append(
            f"The registration does not allow {verb} for any folder. Its account gate `enable_apply` is off."
        )
    elif refused:
        names = ", ".join(f"`{name}`" for name in refused)
        reasons.append(f"The registration does not allow {verb} for {names}.")
    if blocked:
        names = ", ".join(f"`{name}`" for name in blocked)
        reasons.append(
            f"The repository blocks {verb} for {names}. "
            f"Review `{verb}.allow` in `.openci_pulumi/config.yaml`."
        )
    return {*refused, *blocked}, " ".join(reasons)


def review_only(run, rows, settings):
    """Say before the review that no change can follow it, and which gate decides that."""
    if run["action"] not in PREVIEW.values() or not rows:
        return ""
    stopped, reasons = gates_closed(run, [row["folder"] for row in rows], settings)
    if not stopped:
        return ""
    if len(stopped) == len(rows):
        return f"**Review only.** {reasons}"
    if run.get("pipeline"):
        return f"**Review only.** {reasons} Each pipeline step needs these gates, so no step can run."
    return f"**Review only for {', '.join(f'`{r["folder"]}`' for r in rows if r['folder'] in stopped)}.** {reasons}"


def next_step(run, rows, settings):
    """Return the next valid command after a completed run."""
    action = run["action"]
    pipeline = run.get("pipeline")
    if action in PREVIEW.values():
        verb = "apply" if action == "plan" else "destroy"
        if run.get("newer_head"):
            return f"Run `{plan_command(action, run)}` to review the new commit."
        text = "Review the pinned Python and this preview against recorded state."
        stopped, _ = gates_closed(run, [row["folder"] for row in rows], settings)
        if stopped and (pipeline or len(stopped) == len(rows)):
            return text
        text += f" {PREVIEW_LIMIT[verb]}"
        if pipeline:
            text += " Request only the next step. Replan the full pipeline between steps."
            for position, row in enumerate(rows, 1):
                text += f"\n- `{row['folder']}` · `pulumi {verb} pipeline {pipeline} step {position}`"
            return text
        changed = [
            row["folder"]
            for row in rows
            if row["folder"] not in stopped and row.get("outcome") and planned(row)[0]
        ]
        if not changed:
            return text if stopped else ""
        return f"{text} Request one folder with " + " or ".join(
            f"`pulumi {verb} {name}`" for name in changed
        )
    if action in GRACE and pipeline:
        step = run["step_index"]
        text = f"Checkpoint {step}/{run['step_count']} complete."
        if closed := gates_closed(run, run.get("selection", [])[step:], settings)[1]:
            return f"{text} {closed}"
        if step < run["step_count"]:
            text += (
                f" Wait until the next second. Run `{plan_command(action, run)}` and review all folders "
                f"before `pulumi {action} pipeline {pipeline} step {step + 1}`."
            )
        return text
    if action == "drift" and run.get("drift_detected"):
        return (
            "Refresh preview only. No drift was repaired. Find out who or what changed these "
            "resources. Then update the code or review a fresh preview."
        )
    return ""


def files(run, folder):
    root = f"https://github.com/{run['repo_name']}/blob/{run['commit_hash']}/{folder}"
    return " · ".join(f"[`{name}`]({root}/{name})" for name in INPUTS)


def details(run, rows, room=None):
    lines = [
        "<details><summary>Run details and files</summary>",
        "",
        # Keep the original status line whole. It is what people and scripts search for.
        f"openci-pulumi **{run['action']} {run['status']}** · `{run['run_id']}` at `{run['commit_hash']}`",
    ]
    if rows:
        lines.append("")
    entries = []
    for row in rows:
        text = f"- **`{row['folder']}`** {row.get('outcome', row['status'])}"
        if "managed" in row:
            text += f" · {row['managed']} managed in `{row['project']}/{row['stack']}`"
            if row["changes"]:
                text += f" · native totals {totals(row['changes'])}"
        entries.append(f"{text} · {files(run, row['folder'])}")
    kept = entries if room is None else fit(entries, room)
    lines += kept
    if len(kept) < len(entries):
        lines.append(f"- Details and file links of {len(entries) - len(kept)} folders are not shown.")
    if any(row.get("changes") for row in rows):
        lines += ["", "Native totals can include stack and provider operations."]
    return "\n".join([*lines, "", "</details>"])


def folder_list(run, rows, states):
    """Worst result first. The step number keeps the execution order."""
    lines = []
    for position, (row, (_, symbol, text)) in sorted(
        enumerate(zip(rows, states), 1), key=lambda entry: entry[1][1][0]
    ):
        step = f"Step {position} · " if run.get("pipeline") and run["action"] not in GRACE else ""
        lines.append(f"- {symbol} {step}**`{row['folder']}`** {text}")
    return "\n".join(lines)


def omitted(rows, room):
    """Keep whole destructive entries that fit, and say how many entries are missing."""
    total = sum(len(row.get("review") or []) for row in rows)
    entries = [
        f"{line} in {row['folder']}"
        for row in rows
        if row.get("outcome") == "previewed"
        for line in groups(row)
        if line.startswith("-")
    ]
    kept = fit(entries, min(room, DESTRUCTIVE_LIMIT))
    text = (
        "Review too large for a PR comment. "
        f"{total - len(kept)} of {total} change groups are not shown. "
        "Check the folder records in the registry or the console."
    )
    return [text, block(kept, f"Show {len(kept)} deletions and replacements")] if kept else [text]


def summary(run, rows, settings=None, *, compact=False, reserve=0):
    """Describe one finished run. A compact result and its reserved room fit in one PR comment."""
    if not compact:
        return report(run, rows, settings)
    # First measure what must stay. Then spend the rest on whole optional entries, risk first.
    room = COMMENT_LIMIT - COMPACT_MARGIN - reserve - len(report(run, rows, settings, (0, 0, 0)))
    spent = []
    for position in range(3):
        before = len(report(run, rows, settings, (*spent, *[0] * (3 - position))))
        spent.append(max(room, 0))
        room -= len(report(run, rows, settings, (*spent, *[0] * (2 - position)))) - before
    return report(run, rows, settings, tuple(spent))


def report(run, rows, settings=None, rooms=None):
    """Build the whole result. Rooms limit the notices, deletions and details of a compact one."""
    compact = rooms is not None
    notices, deletions, links = rooms or (None, None, None)
    action, status = run["action"], run["status"]
    states = [state(row) for row in rows]
    parts = [title(run, rows, states)]
    parts.append(f"Commit `{run['commit_hash'][:7]}`. {people(run)}".rstrip())
    if run.get("newer_head"):
        parts.append(
            f"**Older commit.** The pull request now points to `{run['newer_head'][:7]}`. "
            "This result does not apply to it."
        )
    if limit := review_only(run, rows, settings):
        parts.append(limit)
    if run.get("reason"):
        several = run.get("reasons", []) if len(run.get("reasons", [])) > 1 else []
        parts.append("\n".join([f"{run['reason']}.", *(f"- {text}." for text in several)]))
    if untouched(run, rows) and not unsure(run):
        parts.append("**Nothing was changed by this run.**")
    if action in GRACE and any(row.get("reason") == LOCKED for row in rows):
        parts.append(
            "The job met a locked stack but does not report at which step. "
            "This result does not prove that nothing changed."
        )
    # The title of one preview or clean check already says everything.
    told = status == "succeeded" and (action in PREVIEW.values() or run.get("drift_detected") is False)
    if len(rows) > 1 or (rows and not told):
        parts.append(folder_list(run, rows, states))
    if gone := removed(run.get("removed_folders", [])):
        parts.append(gone)
        if run.get("skipped"):
            parts.append("Nothing ran. No other registered project changed.")
    elif run.get("skipped"):
        parts.append(
            "A folder is previewed when its `Pulumi.yaml`, `__main__.py` or "
            "`.openci_pulumi/config.yaml` changes. Nothing ran. To preview a folder anyway, comment "
            "`pulumi plan FOLDER`."
        )
    if warning := unmerged(run["repo_name"], action, rows, notices):
        parts.append(warning)
    if warning := unread(rows):
        parts.append(warning)
    if compact:
        parts.extend(omitted(rows, deletions))
    else:
        for row in rows:
            lines = groups(row) if "outcome" in row else []
            if row.get("outcome") == "drift_detected":
                lines = []  # Refresh steps name what was read, not what differs.
            if row.get("outcome") == "previewed" and not planned(row)[0]:
                lines = []
            if lines:
                name = f"**`{row['folder']}`**\n\n" if len(rows) > 1 else ""
                parts.append(name + block(lines, f"Show {len(lines)} change groups"))
        unlisted = {op for row in rows if row.get("outcome") == "previewed" for op in planned(row)[1]}
        if unlisted:
            parts.append(
                f"The {' and '.join(sorted(unlisted))} count comes from Pulumi's native totals. "
                "No resource type was listed for it, so it can be the stack or a provider."
            )
    if action == "drift" and (run.get("drift_detected") or status != "succeeded"):
        if not any(item.get("reason") == "Head moved" for item in [run, *rows]):
            parts.append(
                "Before confirming a change, investigate drift or failed checks, "
                "reconcile state and review a fresh preview. Earlier tokens may still be valid."
            )
    if status != "succeeded":
        if action == "drift":
            parts.append("Drift is unknown for failed or unfinished folders.")
        if action in PREVIEW.values() and any(row.get("outcome") for row in rows):
            parts.append(
                "Completed folders keep their results above, but an incomplete review cannot "
                "authorize a change. Every selected folder must succeed."
            )
        if any(
            row.get("reason") in (*COMMAND_ERRORS.values(), "Pulumi job failed", "Engine job failed")
            for row in rows
        ):
            parts.append(CATEGORY_ONLY)
        advice = guidance(run, rows, settings)
    else:
        advice = next_step(run, rows, settings) if not run.get("skipped") else ""
    if advice:
        parts.append(f"**Next:** {advice}")
    parts.append(details(run, rows, links))
    return "\n\n".join(parts)


def machine(run, label):
    """Keep the line that scripts and operators search for, without showing IDs to every reader."""
    return (
        "<details><summary>Run details</summary>\n\n"
        f"openci-pulumi **{label}** · run `{run['run_id']}` at `{run['commit_hash']}`.\n\n</details>"
    )


def accepted(run, ready_at=None):
    """Describe a run that is not over. A confirmed change first shows until when it waits.

    Nobody may be able to edit the waiting text later. So it names a time and claims nothing after it.
    """
    action = run["action"]
    names = ", ".join(f"`{name}`" for name in run["jobs"])
    line = machine(run, f"{'plan --destroy' if action == 'plan_destroy' else action} accepted")
    if "confirm" not in run:
        commit = f"Commit `{run['commit_hash'][:7]}`. {people(run)}"
        return f"⏳ **{DOING[action]} {names}.** {commit}\n\n{line}"
    text = f"## ⏳ Pulumi {action} of {names}: " + ("confirmed" if ready_at else "running")
    text += f"\n\nCommit `{run['commit_hash'][:7]}`. {people(run)}\n\n"
    if ready_at:
        until = datetime.fromtimestamp(ready_at, timezone.utc)
        text += (
            f"Confirmation received. Pulumi does not start before **{until:%Y-%m-%d %H:%M:%S} UTC**, "
            f"at least {GRACE[action]} seconds after the confirmation. "
            "An operator can stop this Step Functions run until then. After that time Pulumi can be "
            "running, even if this comment still says confirmed. "
        )
    text += (
        "This comment changes when the run ends. If it does not, check the run in the registry or the "
        "console. Do not confirm again."
    )
    return f"{text}\n\n{line}"


def settled(run, url, rows=(), settings=None, posted=True):
    """Replace the progress text once the run is over. Never call an uncertain run finished.

    Nobody knows whether the result is on the PR if posted is None.
    """
    action, status = run["action"], run["status"]
    advice, result = "", "ended"
    if status == "infrastructure_error":
        advice = guidance(run, rows, settings)
        result = "result unknown" if "Do not resubmit" in advice else "failed"
    elif status == "failed" and not url:
        result = "failed"
        if action in GRACE and confirmed(run):
            partial = "Check for partial changes and reconcile state before a new preview."
            advice = guidance(run, rows, settings) if rows else partial
        elif action in PREVIEW.values():
            advice = f"This preview cannot authorize a change. To repeat it, run `{again(run, run)}`."
    name = target_name(run, rows)
    text = f"**Pulumi {NAMES[action]}{f' of {name}' if name else ''}: {result}.**"
    if url:
        text += f" [See the result]({url})."
    elif posted is None:
        text += (
            " It is not confirmed that its result was posted here. Look on this pull request, then check "
            "the registry or the console."
        )
    elif run.get("notification_failed"):
        text += " Its result could not be posted here. Check the registry or the console."
    else:
        text += " See the result below."
    if advice:
        text += f"\n\n**Next:** {advice}"
    label = "plan --destroy" if action == "plan_destroy" else action
    return f"{text}\n\n{machine(run, f'{label} {result}')}"


def see_result(url):
    return f"[See its result]({url})." if url else "See its result on this pull request."


def unchanged(commit, url):
    """Replace the notice that a push changed no project, after a later preview posted its result."""
    return (
        f"⏭️ The push of `{commit[:7]}` changed no registered project. A later preview of this pull "
        f"request has run. {see_result(url)}"
    )


def answered(entry, link):
    """Replace a skip notice once every folder has a result. Never say that a skipped pipeline ran.

    The link only needs the number of a result's comment at its end.
    """

    def see(result):
        return see_result(f"{link}{result['comment']}" if "comment" in result else None)

    def source(result):
        return result.get("comment"), result.get("run")

    results = {folder["name"]: folder["result"] for folder in entry["folders"]}
    pipeline = entry.get("pipeline")
    what = ", ".join(f"`{name}`" for name in results)
    if pipeline:
        what = f"pipeline `{pipeline}` ({what})"
    text = f"⏭️ The preview of {what} at `{entry['commit_hash'][:7]}` was skipped. "
    result = next(iter(results.values()))
    separate = any(source(other) != source(result) for other in results.values())
    if separate:
        text += "Each folder now has a result from another preview.\n\n"
        text += "\n".join(f"- `{name}` {see(r)}" for name, r in results.items())
    else:
        text += (
            "The preview of the same commit that was running then has now ended. "
            if result.get("held")
            else "A later preview has run. "
        )
        text += see(result)
    if pipeline and (separate or not result.get("pipeline")):
        text += (
            "\n\nThe pipeline itself was not previewed, so these results cannot authorize its steps."
            f"\n\n**Next:** If you still need the pipeline, comment `{plan_command(entry['action'], entry)}`."
        )
    return f"{text}\n\n{machine(entry, f'{entry["action"]} {entry["status"]}')}"


def record(intent, used=False):
    """Keep what was asked and the JSON that scripts read. It stays when the comment shows a result."""
    machine_data = {
        "intent_id": intent["intent_id"],
        "confirm_token": intent["token"],
        "expires_at": intent["expires_at"],
        "pipeline": intent.get("pipeline"),
        "step": intent.get("step_index"),
    }
    lines = [
        f"openci-pulumi {intent['action']} `{intent['folders'][0]}` from plan "
        f"`{intent['source_run_id']}` at `{intent['commit_hash']}`."
    ]
    if intent.get("reviewed"):
        lines.append(f"The reviewed preview had {intent['reviewed']}.")
    if used:
        lines.append("This token was used once and cannot start anything again.")
    return f"{' '.join(lines)}\n\n```json\n{json.dumps(machine_data)}\n```"


def with_record(text, intent):
    """Show progress or a result in the comment that asked for the confirmation."""
    return f"{text}\n\n<details><summary>Confirmation record</summary>\n\n{record(intent, True)}\n\n</details>"


def changes(selected):
    """Show whole change groups, deletions and replacements first and always open."""
    lines = groups(selected)
    kept = fit(lines, DESTRUCTIVE_LIMIT)
    parts = [block(kept[:OPEN_LINES], "")] if kept else []
    if rest := kept[OPEN_LINES:]:
        more = "```diff\n" + "\n".join(rest) + "\n```"
        parts.append(
            f"<details><summary>Show {len(rest)} more change groups</summary>\n\n{more}\n\n</details>"
        )
    if len(kept) < len(lines):
        parts.append(
            f"{len(lines) - len(kept)} of {len(lines)} change groups are too long to repeat here. "
            "Read them in the source preview."
        )
    return parts


def prompt(run, intent, selected):
    """Ask for one confirmation. Counts come from the pinned preview of this folder only."""
    action, folder = intent["action"], intent["folders"][0]
    counts, _ = planned(selected)
    risky = any(destructive(op) for op in counts)
    native = selected["changes"]
    ops = ["delete", "replace"] + sorted(op for op in native if "replace" in op and op != "replace")
    until = datetime.fromtimestamp(intent["expires_at"], timezone.utc)
    ask = f"**Confirm this {action}** of `{folder}` in AWS account `{selected['account']}`"
    if intent.get("pipeline"):
        ask += (
            f", step {intent['step_index']} of {intent['step_count']} of pipeline `{intent['pipeline']}`"
        )
    parts = [
        f"## {'⚠️' if risky or action == 'destroy' else '📝'} Confirm Pulumi {action} of `{folder}`: "
        f"{phrase(counts)}",
        f"{ask}.",
    ]
    if action == "destroy":
        parts.append("**WARNING — DESTROY removes managed resources from this stack.**")
    elif risky:
        parts.append("**WARNING — Apply can delete or replace resources.**")
    parts += changes(selected)
    if warning := unmerged(run["repo_name"], action, [selected], DESTRUCTIVE_LIMIT):
        parts.append(warning)
    if warning := unread([selected]):
        parts.append(warning)
    parts += [
        PREVIEW_LIMIT[action],
        f"To start it, post this command as a new comment before **{until:%Y-%m-%d %H:%M:%S} UTC**.",
        f"```text\npulumi {action} confirm {intent['token']}\n```",
        f"Commit `{intent['commit_hash'][:7]}`. {people(run)}".rstrip(),
        "<details><summary>Target and confirmation record</summary>",
        f"Region `{selected['region']}` · stack `{selected['project']}/{selected['stack']}` · "
        f"backend `{selected['identity']}`",
        "Native preview totals including bookkeeping · "
        + ", ".join(f"{op} {native.get(op, 0)}" for op in ops)
        + ".",
        record(intent),
        "</details>",
    ]
    return "\n\n".join(parts)
