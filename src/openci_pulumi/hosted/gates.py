"""Resolve one checkpoint against a complete, fresh PR plan generation."""

import json
import secrets
import time

from ..results import require
from .github import digest
from .registry import folder_key

PREVIEW = {"apply": "plan", "destroy": "plan_destroy"}
GRACE = {"apply": 15, "destroy": 60}
PREVIEW_LIMIT = {
    "apply": "Apply runs Python again with no saved plan. Changes can differ.",
    "destroy": "Destroy checks state and runs with no saved plan. Retained resources can remain.",
}
USED_TOKEN = "Token already used. Do not resubmit. Check the previous run"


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


def binding(run):
    return {
        "trigger_id": run["trigger_id"],
        "repo_name": run["repo_name"],
        "pr_number": run["notification_target"]["pr_number"],
        "commit_hash": run["commit_hash"],
        "action": run["action"],
    }


def token_record(db, run):
    intent = db.get("intent#" + run["confirm"])
    expected = binding(run)
    sha = expected.pop("commit_hash")
    require(
        intent and all(intent[k] == v for k, v in expected.items()),
        "Wrong token. Check the PR, action and latest confirmation request",
    )
    require(
        intent["commit_hash"] == sha,
        USED_TOKEN
        if intent["used"] is not False
        else f"Head moved since review. Start again with `{plan_command(run['action'], intent)}`",
    )
    issuer = db.get("run#" + intent["intent_run_id"])
    require(
        retained(issuer)
        and issuer["status"] == "succeeded"
        and issuer["intent_id"] == intent["intent_id"],
        "Unpublished intent",
    )
    return intent


def selection(git, run, intent=None):
    command = intent or run
    pipeline = command.get("pipeline")
    if pipeline:
        names, generation = git.pipeline(run["commit_hash"], pipeline)
        step = command.get("step_index", command.get("pipeline_step", 1))
        require(1 <= step <= len(names), "Invalid checkpoint")
        checkpoint = {
            "pipeline": pipeline,
            "pipeline_sha256": generation,
            "step_index": step,
            "step_count": len(names),
        }
    else:
        names = command["folders"]
        checkpoint = {}
    if run["action"] in ("destroy", "plan_destroy"):
        names = names[::-1]
    if intent:
        require(all(intent[k] == v for k, v in checkpoint.items()), "Changed pipeline")
    return names, checkpoint


def retained(item):
    """DynamoDB can still return evidence past its retention deadline."""
    ttl = item.get("expire_ttl") if item else None
    return type(ttl) is int and ttl > time.time()


def predecessors(db, run, source, configs, targets, index):
    """Rebuild credit from each target's latest mutation and its terminal confirmation."""
    prefix = []
    for position, name in enumerate(run["selection"][:index], 1):
        target = targets[name]
        previous_id = target.get("mutation_run_id")
        previous = db.get("run#" + previous_id) if previous_id else None
        expected = {**run["checkpoint"], "step_index": position}
        require(
            retained(previous)
            and previous["status"] == "succeeded"
            and "confirm" in previous
            and previous["run_id"] == previous_id
            and binding(previous) == binding(run)
            and previous["checkpoint"] == expected
            and previous["jobs"] == [name]
            and previous["predecessors"] == prefix,
            f"Step {position} needs a successful confirmation. Check prior runs and review the "
            f"preview before requesting `{request_command(run['action'], expected)}`",
        )
        require(previous["updated_at"] < source["created_at"], "Replan after current checkpoints")
        row = db.get(previous["pk"], folder_key(name))
        require(
            retained(row)
            and row["status"] == "succeeded"
            and row["pin"] == configs[name]["pin"]
            and row["state_digest"] == target["state_digest"]
            and row["identity"] == configs[name]["identity"]
            and target.get("deleted") is (run["action"] == "destroy")
            and row["action"] == run["action"],
            "Predecessor changed",
        )
        prefix.append(previous_id)
    return prefix


def checked_plan(db, git, run, configs, targets):
    action = run["action"]
    settings = git.settings
    require(
        settings.get("enable_apply") is True,
        "Mutations disabled. Ask the operator to check the account gate `enable_apply`",
    )
    names = run["selection"]
    checkpoint = run["checkpoint"]
    index = checkpoint.get("step_index", 1) - 1
    folder = names[index]
    source_id = targets[folder].get("last_plan")
    require(source_id, "Missing plan")
    source = db.get("run#" + source_id)
    require(
        retained(source)
        and source["action"] == PREVIEW[action]
        and source["status"] == "succeeded"
        and source.get("review_published") is True
        and not source.get("notification_failed")
        and source["notification_target"] == run["notification_target"]
        and source["trigger_id"] == run["trigger_id"]
        and source["repo_name"] == run["repo_name"]
        and source["ingress_source"] == "github"
        and source.get("pipeline") == checkpoint.get("pipeline"),
        "No current PR plan",
    )
    require(source["commit_hash"] == run["commit_hash"], "Head moved")
    require(source["created_at"] + 3600 > time.time(), "Expired plan")
    if checkpoint:
        require(
            source["selection"] == names
            and source["checkpoint"]["pipeline_sha256"] == checkpoint["pipeline_sha256"],
            "Partial plan",
        )
        run["predecessors"] = predecessors(db, run, source, configs, targets, index)
    pins = {}
    for name in names:
        target = targets[name]
        cfg = configs[name]
        if name in names[index:]:
            require(
                settings["targets"][name].get(action) is True,
                f"`{name}` blocks {action}. Ask the operator to check the registered target gate",
            )
            require(
                cfg[action] is True,
                f"`{name}` blocks {action}. Review `{action}.allow` in `.openci_pulumi/config.yaml`",
            )
        row = db.get(source["pk"], folder_key(name))
        require(
            retained(row)
            and target.get("last_plan") == source_id
            and row["status"] == "succeeded"
            and row["pin"] == cfg["pin"]
            and row["action"] == PREVIEW[action]
            and row["identity"] == cfg["identity"],
            "Plan superseded",
        )
        if name in names[:index]:
            require(row["state_digest"] == target["state_digest"], "Predecessor state changed")
        if name == folder:
            selected = row
        pins[name] = digest([row["pin"], row["state_digest"], row["changes"], row["review"]])
    checked = dict(
        source_run_id=source_id,
        folders=[folder],
        pins=pins,
        predecessors=run.get("predecessors", []),
        **checkpoint,
    )
    return checked, selected


def intent_review(action, row):
    target = (
        f"AWS account `{row['account']}` · Region `{row['region']}` · "
        f"stack `{row['project']}/{row['stack']}` · backend `{row['identity']}`"
    )
    changes = row["changes"]
    ops = ["delete", "replace"] + sorted(op for op in changes if "replace" in op and op != "replace")
    counts = ", ".join(f"{op} {changes.get(op, 0)}" for op in ops)
    warning = ""
    if action == "destroy":
        warning = "**WARNING — DESTROY removes managed resources from this stack.**\n\n"
    elif any(changes.get(op) for op in ops):
        warning = "**WARNING — Apply can delete or replace resources.**\n\n"
    return f"{warning}{target}\n\nNative preview totals including bookkeeping · {counts}."


def issue(db, git, run, checked, target, selected):
    token = secrets.token_hex(4)
    intent = dict(
        pk="intent#" + token,
        sk="meta",
        token=token,
        intent_run_id=run["run_id"],
        intent_id="intent-" + secrets.token_hex(8),
        expires_at=int(time.time()) + 600,
        used=False,
        **binding(run),
        **checked,
    )
    db.put(intent)
    target.update(intent_id=intent["intent_id"])
    db.put(target)
    run.update(intent_id=intent["intent_id"], source_run_id=checked["source_run_id"])
    db.put(run)
    block = {
        "intent_id": intent["intent_id"],
        "confirm_token": token,
        "expires_at": intent["expires_at"],
        "pipeline": intent.get("pipeline"),
        "step": intent.get("step_index"),
    }
    git.comment(
        intent["pr_number"],
        f"openci-pulumi {intent['action']} `{checked['folders'][0]}` from plan `{checked['source_run_id']}`"
        f" at `{intent['commit_hash']}`.\n\n{intent_review(intent['action'], selected)}\n\n"
        f"{PREVIEW_LIMIT[intent['action']]} Confirm within ten minutes with "
        f"`pulumi {intent['action']} confirm {token}`\n\n```json\n{json.dumps(block)}\n```",
    )


def authorize(db, run, intent, checked, target, consume):
    require(
        all(intent[k] == v for k, v in checked.items())
        and target.get("intent_id") == intent["intent_id"],
        "Intent superseded. Review the latest preview and confirmation request",
    )
    if consume:
        require(intent["used"] is False, USED_TOKEN)
        require(
            intent["expires_at"] > time.time(),
            f"Token expired. Request a new one with `{request_command(run['action'], intent)}`",
        )
        intent.update(
            used=True, consumer=run["run_id"], ready_at=int(time.time()) + GRACE[run["action"]] + 1
        )
        db.put(intent, consume=True)
    else:
        require(
            intent["used"] is True
            and intent["consumer"] == run["run_id"]
            and time.time() >= intent["ready_at"],
            "Confirmation not ready",
        )
