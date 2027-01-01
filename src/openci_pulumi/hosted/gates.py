"""Resolve one checkpoint against a complete, fresh PR plan generation."""

import secrets
import time

from botocore.exceptions import BotoCoreError, ClientError

from ..results import require
from . import advisory, comments
from .comments import GRACE, PREVIEW, plan_command, request_command
from .github import digest
from .registry import Conflict, folder_key

USED_TOKEN = comments.USED_TOKEN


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


def refusal(settings, configs, action, names):
    """Return why a folder gate refuses this change, or nothing if every gate is open."""
    for name in names:
        if settings["targets"][name].get(action) is not True:
            return f"`{name}` blocks {action}. Ask the operator to check the registered target gate"
        if configs[name][action] is not True:
            return f"`{name}` blocks {action}. Review `{action}.allow` in `.openci_pulumi/config.yaml`"
    return None


def predecessors(db, run, source, configs, targets, index, settings):
    """Rebuild credit from each target's latest mutation and its terminal confirmation."""
    prefix = []
    for position, name in enumerate(run["selection"][:index], 1):
        target = targets[name]
        previous_id = target.get("mutation_run_id")
        previous = db.get("run#" + previous_id) if previous_id else None
        expected = {**run["checkpoint"], "step_index": position}
        # A step needs the gates of every folder that remains. Never suggest one they refuse.
        refused = refusal(settings, configs, run["action"], run["selection"][position - 1 :])
        require(
            retained(previous)
            and previous["status"] == "succeeded"
            and "confirm" in previous
            and previous["run_id"] == previous_id
            and binding(previous) == binding(run)
            and previous["checkpoint"] == expected
            and previous["jobs"] == [name]
            and previous["predecessors"] == prefix,
            f"Step {position} needs a successful confirmation, but {refused}"
            if refused
            else f"Step {position} needs a successful confirmation. Check prior runs and review the "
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
        run["predecessors"] = predecessors(db, run, source, configs, targets, index, settings)
    pins = {}
    for name in names:
        target = targets[name]
        cfg = configs[name]
        if name in names[index:]:
            refused = refusal(settings, configs, action, [name])
            require(refused is None, refused)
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


def issue(db, git, run, checked, target, selected):
    found = advisory.findings(db, git, run["notification_target"]["pr_number"], target)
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
    # Check the other PR again here. It can merge after the preview.
    review = {k: v for k, v in selected.items() if k not in advisory.FIELDS} | found
    reply = git.comment(intent["pr_number"], comments.prompt(run, intent, review))
    if number := (reply or {}).get("id"):
        row = {"pk": run["pk"], "sk": "prompt", "comment_id": number}
        row.update(reviewed=comments.phrase(comments.planned(selected)[0]))
        try:
            db.put(row)
        except (BotoCoreError, ClientError, Conflict):
            # Only the place of the result depends on this row. The result is then a new comment.
            pass


def asked(db, run):
    """Return the request and its comment, only for the one run that consumed the token."""
    if "confirm" not in run:
        return None
    if "request" in run:
        return run["request"]  # Saved by this run right after it consumed the token.
    try:
        intent = db.get("intent#" + run["confirm"])
        if not intent or intent.get("consumer") != run["run_id"]:
            return None
        found = db.get("run#" + intent["intent_run_id"], "prompt")
    except (BotoCoreError, ClientError):
        return None  # A lost read only moves the result to a new comment.
    if not found:
        return None
    kept = {k: intent[k] for k in comments.RECORDED if k in intent}
    return kept | {k: found[k] for k in ("comment_id", "reviewed")}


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
