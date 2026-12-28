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
from .engine import ResourceRefused
from .evidence import BINDING
from .github import GitHub
from .registry import Registry, folder_key, registration

TERMINAL = ("succeeded", "failed", "infrastructure_error")


def verify(git, run):
    require(
        git.repo == run["repo_name"] and git.settings["trigger_id"] == run["trigger_id"],
        "Registration changed",
    )
    if run["ingress_source"] == "github":
        sha = git.head(
            run["notification_target"]["pr_number"], run["actor"], approval=run["action"] in gates.GRACE
        )
        require(sha == run["commit_hash"], "Head moved")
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
    checked = gates.checked_plan(db, git, run, configs, targets)
    folder = checked["folders"][0]
    verify(git, run)
    if intent:
        gates.authorize(db, run, intent, checked, targets[folder], consume)
    else:
        gates.issue(db, git, run, checked, targets[folder])
    return folder, configs[folder], targets[folder]


def prepare(db, git, run):
    require(run["status"] == "accepted", "Already started")
    verify(git, run)
    intent = gates.token_record(db, run) if "confirm" in run else None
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
        folder, _, _ = check_mutation(db, git, run, intent, True, configs)
        names = [folder] if intent else []
        if intent:
            wait = gates.GRACE[run["action"]] + 1
            run.update(source_run_id=intent["source_run_id"])
    run.update(jobs=names)
    db.put(run)
    return {"run_id": run["run_id"], "folders": names, "wait": wait}


def submit(db, git, run, folder):
    action = run["action"]
    expected_state = None
    if action in gates.GRACE:
        intent = gates.token_record(db, run)
        expected, cfg, target = check_mutation(db, git, run, intent, False)
        require(expected == folder, "Wrong checkpoint")
        source = db.get("run#" + intent["source_run_id"], folder_key(folder))
        expected_state = source["state_digest"]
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


def summary(run, rows):
    action = run["action"]
    text = f"OpenCI-Pulumi **{action} {run['status']}** · `{run['run_id']}` at `{run['commit_hash']}`"
    for position, row in enumerate(rows, 1):
        label = row.get("reason", row.get("outcome", row["status"]))
        prefix = (
            f"Step {position} · " if run.get("pipeline") and action in gates.PREVIEW.values() else ""
        )
        text += f"\n\n{prefix}**`{row['folder']}`** {label}"
        if "managed" in row:
            text += f" · {row['managed']} managed in `{row['project']}/{row['stack']}`"
            if row["changes"]:
                text += " · " + ", ".join(f"{op} {n}" for op, n in row["changes"].items())
            for item in row["review"]:
                text += f"\n- {item['op']} {item['count']} × `{item['type']}`"
    if run["status"] != "succeeded":
        reason = run.get("reason", "Check the run and engine result")
        return text + f"\n\n{reason}. Inspect state and locks before a fresh preview."
    pipeline = run.get("pipeline")
    if action in ("plan", "plan_destroy"):
        verb = "apply" if action == "plan" else "destroy"
        text += "\n\nReview the pinned Python and preview before requesting a change."
        if pipeline:
            text += f" Use `pulumi {verb} pipeline {pipeline} step N` for the next checkpoint."
        else:
            text += " Request one folder with " + " or ".join(
                f"`pulumi {verb} {row['folder']}`" for row in rows
            )
    elif action in gates.GRACE and pipeline:
        step = run["step_index"]
        text += f"\n\nCheckpoint {step}/{run['step_count']} complete."
        if step < run["step_count"]:
            plan = "plan" if action == "apply" else "plan --destroy"
            text += (
                f" Refresh with `pulumi {plan} pipeline {pipeline}`, then review before "
                f"`pulumi {action} pipeline {pipeline} step {step + 1}`."
            )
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
    if (
        git
        and git.repo == run["repo_name"]
        and run["ingress_source"] == "github"
        and (not run.get("intent_id") or run["status"] != "succeeded")
    ):
        try:
            require(db.claim_reply(run["pk"], "summary"), "Summary already claimed")
            git.comment(run["notification_target"]["pr_number"], summary(run, rows))
        except (Failure, HTTPException, OSError, ValueError, RuntimeError, BotoCoreError, ClientError):
            run["notification_failed"] = True
            if run["action"] in ("plan", "plan_destroy"):
                run["status"] = "failed"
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
        raise RuntimeError("OpenCI-Pulumi workflow task failed") from None
