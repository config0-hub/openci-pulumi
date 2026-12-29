"""Step Functions tasks. Only run IDs, folder names and wait times enter workflow history."""

import logging
import os
import re
import time
import uuid
from http.client import HTTPException

from botocore.exceptions import BotoCoreError, ClientError

from ..results import Failure, require
from . import gates, transport
from .engine import FINALIZER_ERRORS, ResourceRefused
from .evidence import BINDING, COMMAND_ERRORS
from .github import COMMENT_LIMIT, GitHub
from .registry import Registry, folder_key, registration

TERMINAL = ("succeeded", "failed", "infrastructure_error")


def verify(git, run):
    require(
        git.repo == run["repo_name"] and git.settings["trigger_id"] == run["trigger_id"],
        "Registration changed",
    )
    if run["ingress_source"] == "github":
        git.head(
            run["notification_target"]["pr_number"],
            run["actor"],
            approval=run["action"] in gates.GRACE,
            expected_sha=run["commit_hash"],
        )
    else:
        require(
            run["ingress_source"] == "api"
            and run["action"] in git.settings["callers"].get(run["caller"], []),
            "Unauthorized action",
        )


def resolve(git, run, name):
    try:
        cfg = git.config(run["commit_hash"], name)
    except Failure as exc:
        raise Failure(f"`{name}` {exc}") from None
    require(cfg["identity"] == run["identities"][name], "Target changed")
    return cfg


def build_job(run, folder, cfg, expected_state):
    job = dict(
        action=run["action"],
        commit_hash=run["commit_hash"],
        folder=folder,
        execution_id="pulumi-" + uuid.uuid4().hex,
        files=cfg["files"],
        backend=cfg["backend"],
        **{
            k: cfg[k]
            for k in ("account", "region", "project", "stack", "identity", "pin", "review_types")
        },
    )
    if run["action"] in gates.GRACE:
        job["expected_state"] = expected_state
    return job


def preflight(git, run):
    configs = {}
    for name in run["selection"]:
        cfg = resolve(git, run, name)
        # UUIDs and reviewed SHA-256 state digests are fixed-width hex.
        # Measure the complete job without assuming a role or taking a lock.
        job = build_job(run, name, cfg, expected_state="0" * 64)
        _, job["session_arn"] = transport.target_session(git.settings, job)
        try:
            transport.serialize_job(job)
        except Failure as exc:
            raise Failure(f"`{name}` {exc}") from None
        configs[name] = cfg
    return configs


def check_mutation(db, git, run, intent, consume, configs=None):
    if intent:
        names, checkpoint = gates.selection(git, run, intent)
        require(names == run["selection"] and checkpoint == run["checkpoint"], "Changed pipeline")
    if configs is None:
        configs = {name: resolve(git, run, name) for name in run["selection"]}
    targets = {name: db.owned(run, cfg["identity"]) for name, cfg in configs.items()}
    checked, selected = gates.checked_plan(db, git, run, configs, targets)
    folder = checked["folders"][0]
    verify(git, run)
    if intent:
        gates.authorize(db, run, intent, checked, targets[folder], consume)
    else:
        gates.issue(db, git, run, checked, targets[folder], selected)
    return folder, configs[folder], targets[folder], selected["state_digest"]


def acknowledge(db, git, run):
    action = run["action"]
    label = "plan --destroy" if action == "plan_destroy" else action
    text = f"openci-pulumi **{label} accepted** · run `{run['run_id']}` at `{run['commit_hash']}`."
    if "confirm" in run:
        text += (
            f" Confirmation received for `{run['jobs'][0]}`. Waiting at least {gates.GRACE[action]} seconds "
            "before dispatch. An operator can stop this Step Functions run during grace."
        )
    try:
        if db.claim_reply(run["pk"], "progress"):
            git.comment(run["notification_target"]["pr_number"], text)
    except Exception:
        # A lost progress reply must never cause a second POST or change dispatch.
        logging.warning("Could not acknowledge run %s", run["run_id"])


def prepare(db, git, run):
    require(run["status"] == "accepted", "Already started")
    verify(git, run)
    intent = gates.token_record(db, run) if "confirm" in run else None
    if intent:
        # Dispatch invalidates the plan. Don't tell a second consumer to replan.
        require(intent["used"] is False, gates.USED_TOKEN)
    names, checkpoint = gates.selection(git, run, intent)
    require(all(name in git.settings["targets"] for name in names), "Unregistered folder")
    identities = {name: git.settings["targets"][name]["identity"] for name in names}
    require(len(set(identities.values())) == len(names), "Repeated target")
    run.update(status="running", selection=names, checkpoint=checkpoint, identities=identities)
    configs = preflight(git, run)
    if run["action"] not in gates.GRACE:
        run["read_pins"] = {name: cfg["pin"] for name, cfg in configs.items()}
    db.put(run)
    for identity in sorted(identities.values()):
        target = db.lock(run, identity)
        if run["action"] in ("plan", "plan_destroy"):
            target.update(last_plan=run["run_id"])
            db.put(target)
    wait = 0
    if run["action"] in gates.GRACE:
        folder, _, _, _ = check_mutation(db, git, run, intent, True, configs)
        names = [folder] if intent else []
        if intent:
            wait = gates.GRACE[run["action"]] + 1
            run.update(source_run_id=intent["source_run_id"])
    run.update(jobs=names)
    db.put(run)
    if names and run["ingress_source"] == "github":
        acknowledge(db, git, run)
    return {"run_id": run["run_id"], "folders": names, "wait": wait}


def submit(db, git, run, folder):
    action = run["action"]
    expected_state = None
    if action in gates.GRACE:
        intent = gates.token_record(db, run)
        expected, cfg, target, expected_state = check_mutation(db, git, run, intent, False)
        require(expected == folder, "Wrong checkpoint")
    else:
        verify(git, run)
        cfg = resolve(git, run, folder)
        require(cfg["pin"] == run["read_pins"][folder], "Inputs changed after preflight")
        db.owned(run, cfg["identity"])

    now = int(time.time())
    job = build_job(run, folder, cfg, expected_state)
    row = dict(
        {k: job[k] for k in (*BINDING, "review_types")},
        pk=run["pk"],
        sk=folder_key(folder),
        status="preparing",
        dispatch_possible=False,
        submitted_at=now,
        deadline=now + cfg["timeout"] + 180,
    )
    db.put(row)

    def before_send():
        # Packaging and STS can take time. Fence a stopped run and recheck the
        # operator, head and settings before crossing the dispatch boundary.
        current = registration()
        require(current == git.settings, "Registration changed")
        verify(GitHub(current), run)
        if action in gates.GRACE:
            plan = db.get("run#" + intent["source_run_id"])
            require(plan["created_at"] + 3600 > time.time(), "Expired plan")
            # Invalidate credit even on a partial or ambiguous mutation.
            target.pop("intent_id")
            target.pop("last_plan")
            target.pop("mutation_run_id", None)
            db.put(target)
        row.update(status="submitting", dispatch_possible=True)
        db.put(row, lock_run=run)

    ack = transport.dispatch(git.settings, job, cfg["timeout"], before_send)
    row.update(status="running", **ack)
    db.put(row)
    return {"pending": True}


def poll(db, run, folder):
    row = db.get(run["pk"], folder_key(folder))
    require(row["status"] == "running", "Unacknowledged job")
    target = db.owned(run, row["identity"])
    evidence = transport.collect(row)
    if evidence is None:
        return {"pending": True}
    if evidence.get("status") == "failed":
        row.update(evidence)
    else:
        row.update(status="succeeded", **evidence)
        if row["action"] in gates.GRACE:
            target.update(
                deleted=row["action"] == "destroy",
                mutation_run_id=run["run_id"],
                state_digest=evidence["state_digest"],
            )
            committed = db.commit_mutation(target, row)
            require(
                committed or time.time() < transport.poll_deadline(row), "Checkpoint write timed out"
            )
            return {"pending": not committed}
    db.put(row)
    return {"pending": False}


def guidance(run, rows):
    reasons = {run.get("reason"), *(row.get("reason") for row in rows)}
    lock_issue = reasons & {"Target busy", "stack locked", "Lock lost"}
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
        return (
            "Check the owning run and engine job with an operator. "
            "Do not resubmit or clear locks while the outcome is uncertain."
        )
    action = run["action"]
    checkpoint = run.get("checkpoint") or {}
    selection = checkpoint or run
    if "confirm" in run and not checkpoint:
        selection = {"folders": run.get("selection")}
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
            return f"Run `{gates.read_command(action, selection)}` on this PR at the new head."
        plan = gates.plan_command(action, selection)
        advice = f"Run `{plan}` on this PR and review the fresh preview."
        if "Replan after current checkpoints" in reasons:
            return advice
        if checkpoint.get("step_index", 1) > 1:
            first = gates.request_command(action, dict(checkpoint, step_index=1))
            advice += f" If earlier checkpoints are missing or invalid, restart with `{first}`."
        return advice
    if reasons.intersection(COMMAND_ERRORS.values()):
        advice = "Check `__main__.py` at this commit for syntax, imports and provider errors."
        if action == "apply":
            advice += " Reconcile any partial changes first."
        return advice + " Reproduce privately in an isolated preview."
    if action in gates.GRACE and any(row.get("dispatch_possible") for row in rows):
        return "Check for partial changes and reconcile state before a new preview."
    if reasons & {"Engine job failed", "Pulumi job failed", *FINALIZER_ERRORS}:
        return "Check the engine job, pinned dependencies and stack setup privately."
    return ""


def summary(run, rows, *, compact=False):
    action = run["action"]
    text = f"openci-pulumi **{action} {run['status']}** · `{run['run_id']}` at `{run['commit_hash']}`"
    if compact:
        text += "\n\nReview too large for a PR comment. Check the folder records in the registry."
    for position, row in enumerate(rows, 1):
        label = row.get("reason", row.get("outcome", row["status"]))
        prefix = (
            f"Step {position} · " if run.get("pipeline") and action in gates.PREVIEW.values() else ""
        )
        text += f"\n\n{prefix}**`{row['folder']}`** {label}"
        if not compact and "managed" in row:
            text += f" · {row['managed']} managed in `{row['project']}/{row['stack']}`"
            if row["changes"]:
                text += " · " + ", ".join(f"{op} {n}" for op, n in row["changes"].items())
            for item in row["review"]:
                text += f"\n- {item['op']} {item['count']} × `{item['type']}`"
    if action == "drift" and (run.get("drift_detected") or run["status"] != "succeeded"):
        if not any(item.get("reason") == "Head moved" for item in [run, *rows]):
            text += (
                "\n\nBefore confirming a change, investigate drift or failed checks, "
                "reconcile state and review a fresh preview. Earlier tokens may still be valid."
            )
    if run["status"] != "succeeded":
        if run.get("reason"):
            text += f"\n\n{run['reason']}."
        if action == "drift":
            text += "\n\nDrift is unknown for failed or unfinished folders."
        advice = guidance(run, rows)
        return text + (f"\n\n{advice}" if advice else "")
    pipeline = run.get("pipeline")
    if action in ("plan", "plan_destroy"):
        verb = "apply" if action == "plan" else "destroy"
        text += f"\n\nReview the pinned Python and preview against recorded state. {gates.PREVIEW_LIMIT[verb]}"
        if pipeline:
            text += " Request only the next step. Replan the full pipeline between steps."
            for position, row in enumerate(rows, 1):
                text += f"\n- `{row['folder']}` · `pulumi {verb} pipeline {pipeline} step {position}`"
        else:
            text += " Request one folder with " + " or ".join(
                f"`pulumi {verb} {row['folder']}`" for row in rows
            )
    elif action in gates.GRACE and pipeline:
        step = run["step_index"]
        text += f"\n\nCheckpoint {step}/{run['step_count']} complete."
        if step < run["step_count"]:
            plan = gates.plan_command(action, run)
            text += (
                f" Wait until the next second. Run `{plan}` and review all folders before "
                f"`pulumi {action} pipeline {pipeline} step {step + 1}`."
            )
    elif action == "drift":
        text += "\n\nRefresh preview only. No drift was repaired."
    return text


def finish(db, git, run, failure=None):
    if run["status"] in TERMINAL:
        return release(db, run)
    rows = []
    for folder in run.get("jobs", []):
        row = db.get(run["pk"], folder_key(folder))
        if not row or row["status"] not in TERMINAL:
            row = row or {"pk": run["pk"], "sk": folder_key(folder), "folder": folder}
            row.update(status="infrastructure_error")
            db.put(row)
        rows.append(row)
    statuses = {r["status"] for r in rows}
    run["status"] = failure or next(
        (s for s in ("infrastructure_error", "failed") if s in statuses), "succeeded"
    )
    if run["action"] == "drift":
        if any(r.get("drift_detected") is True for r in rows):
            run["drift_detected"] = True
        elif rows and all(r.get("drift_detected") is False for r in rows):
            run["drift_detected"] = False
    if "confirm" in run and run["status"] == "succeeded" and run["checkpoint"]:
        run.update(run["checkpoint"])
    preview = run["action"] in gates.PREVIEW.values()
    if (
        git
        and git.repo == run["repo_name"]
        and git.settings["trigger_id"] == run["trigger_id"]
        and run["ingress_source"] == "github"
        and (not run.get("intent_id") or run["status"] != "succeeded")
    ):
        try:
            require(db.claim_reply(run["pk"], "summary"), "Summary already claimed")
            text = summary(run, rows)
            if len(text) >= COMMENT_LIMIT:
                # Keep the uncertainty warning. A partial review cannot authorize a change.
                run["notification_failed"] = True
                if run["status"] == "succeeded" and preview:
                    run["status"] = "failed"
                text = summary(run, rows, compact=True)
            git.comment(run["notification_target"]["pr_number"], text)
            if preview and run["status"] == "succeeded":
                run["review_published"] = True
        except (Failure, HTTPException, OSError, ValueError, RuntimeError, BotoCoreError, ClientError):
            run["notification_failed"] = True
    elif git and "confirm" in run and run["ingress_source"] == "github":
        # Finish skipped a mutation reply because registration no longer matches.
        run["notification_failed"] = True
    if preview and run["ingress_source"] == "github" and run["status"] == "succeeded":
        if not run.get("review_published"):
            run.update(status="failed", notification_failed=True)
    db.put(run)
    return release(db, run)


def abort(db, run):
    # Fence late submissions and settle locks before any external notification.
    run["reason"] = "Workflow interrupted. An engine job may still be running"
    result = finish(db, None, run, "infrastructure_error")
    if run["ingress_source"] == "github":
        try:
            git = GitHub(registration())
            if (
                git.repo == run["repo_name"]
                and git.settings["trigger_id"] == run["trigger_id"]
                and db.claim_reply(run["pk"], "summary")
            ):
                git.comment(run["notification_target"]["pr_number"], summary(run, []))
        except Exception:
            # The registry is already terminal. Never redrive for a lost reply.
            logging.warning("Could not publish abort for run %s", run["run_id"])
    return result


def release(db, run):
    # Hold an ambiguous submission until operator reconciliation. Never unlock a different owner.
    for name, identity_value in run.get("identities", {}).items():
        target = db.get("stack#" + identity_value)
        if not target or target.get("owner") != run["run_id"]:
            continue
        row = db.get(run["pk"], folder_key(name))
        if (
            row
            and row.get("dispatch_possible", bool(row.get("execution_id")))
            and row["status"] not in ("succeeded", "failed")
        ):
            continue
        del target["owner"]
        db.put(target)
    return {}


def task(event):
    db = Registry()
    run = db.get("run#" + event["run_id"])
    phase = event["phase"]
    if run["status"] in TERMINAL:
        return release(db, run)
    git = None
    try:
        if phase == "finalize":
            return finish(db, None, run, "infrastructure_error")
        if phase == "abort":
            return abort(db, run)
        if phase in ("poll", "submit"):
            require(run["status"] == "running" and event["folder"] in run["jobs"], "Invalid task")
        if phase == "poll":
            return poll(db, run, event["folder"])
        git = GitHub(registration())
        if phase == "prepare":
            return prepare(db, git, run)
        if phase == "submit":
            return submit(db, git, run, event["folder"])
        if phase == "finish":
            return finish(db, git, run)
        raise ValueError
    except Exception as exc:
        if phase in ("abort", "finalize", "finish"):
            raise
        if phase == "prepare":
            run["failure_stage"] = "prepare"
            if isinstance(exc, Failure):
                run["reason"] = str(exc)
            finish(db, git, run, "failed" if isinstance(exc, Failure) else "infrastructure_error")
            return {"run_id": run["run_id"], "folders": [], "wait": 0}
        row = db.get(run["pk"], folder_key(event["folder"])) or {
            "pk": run["pk"],
            "sk": folder_key(event["folder"]),
            "folder": event["folder"],
        }
        if row.get("status") in TERMINAL:
            return {"pending": False}
        if isinstance(exc, Failure):
            row["reason"] = str(exc)
        if isinstance(exc, ResourceRefused):
            row["dispatch_possible"] = False
        row["failure_stage"] = phase
        row["status"] = (
            "failed"
            if isinstance(exc, Failure) and "execution_id" not in row
            else "infrastructure_error"
        )
        db.put(row)
        return {"pending": False}


def finalize_event(event, context):
    """Handle terminal Standard workflow events even when no Task is active."""
    detail = event["detail"]
    machine = os.environ["WORKFLOW"]
    name = detail["name"]
    expected = machine.replace(":stateMachine:", ":execution:") + ":" + name
    require(
        event["source"] == "aws.states"
        and event["detail-type"] == "Step Functions Execution Status Change"
        and detail["status"] in ("FAILED", "TIMED_OUT", "ABORTED")
        and detail["stateMachineArn"] == machine
        and detail["executionArn"] == expected
        and re.fullmatch("[a-f0-9]{64}", name),
        "Unexpected workflow event",
    )
    return handler({"phase": "finalize", "run_id": name}, context)


def handler(event, context):
    try:
        return task(event)
    except Exception:
        # Avoid Lambda exception rendering of untrusted inputs and AWS messages.
        raise RuntimeError("openci-pulumi workflow task failed") from None
