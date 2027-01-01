"""HTTP API v2 proxy for AWS_IAM POST /runs and signed issue comments."""

import base64
import hmac
import json
import os
import re
import time
from datetime import datetime
from http.client import HTTPException

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from ..results import Failure, require
from .github import ClosedPullRequest, GitHub, command, folders
from .registry import Conflict, Registry, registration, run_id_for

PULL_EVENTS = ("opened", "synchronize")

READ_HELP = (
    "openci-pulumi ignored this command. Start in column one and use one line with no trailing newline. "
    "Use `pulumi plan FOLDER`, `pulumi plan --destroy FOLDER`, `pulumi drift FOLDER` or "
    "`pulumi report FOLDER`. "
)
CHANGE_HELP = (
    "After review use `pulumi apply FOLDER` or `pulumi destroy FOLDER` "
    "and then `pulumi apply confirm TOKEN` or `pulumi destroy confirm TOKEN`. "
    "For pipelines use `pipeline NAME` in place of FOLDER and add `step N` for a change."
)
REVIEW_ONLY_HELP = (
    "For pipelines use `pipeline NAME` in place of FOLDER. Apply and destroy are off in this "
    "installation, because its account gate `enable_apply` is off."
)


def usage(settings):
    """Offer only commands that the account gate allows."""
    return READ_HELP + (CHANGE_HELP if settings.get("enable_apply") is True else REVIEW_ONLY_HELP)


def api(event, settings, raw):
    iam = event["requestContext"].get("authorizer", {}).get("iam", {})
    arn = iam.get("userArn", "")
    role = re.fullmatch(r"arn:aws:sts::([0-9]{12}):assumed-role/([^/]+)/[^/]+", arn)
    if role:
        arn = f"arn:aws:iam::{role[1]}:role/{role[2]}"
    actions = settings["callers"].get(arn)
    if not arn or not actions:
        raise PermissionError
    body = json.loads(raw)
    require(
        set(body) == {"trigger_id", "commit_hash", "action", "idempotency_key", "folder_mode", "folders"}
        and body["folder_mode"] == "explicit"
        and body["action"] in ("plan", "report", "drift")
        and re.fullmatch("[0-9a-fA-F]{40}", body["commit_hash"])
        and re.fullmatch("[A-Za-z0-9._=-]{8,128}", body["idempotency_key"]),
        "Invalid request",
    )
    names = folders(body["folders"])
    if (
        body["trigger_id"] != settings["trigger_id"]
        or body["action"] not in actions
        or any(name not in settings["targets"] for name in names)
    ):
        raise PermissionError
    return body["idempotency_key"], {
        "caller": arn,
        "action": body["action"],
        "commit_hash": body["commit_hash"].lower(),
        "folders": names,
        "notification_target": {"type": "registry"},
    }


def reject(git, pr, comment_id, reason, message):
    # Compete for the same key as acceptance. A closed PR reopening cannot
    # turn a rejected delivery into a new execution, or vice versa.
    pk = "run#" + run_id_for(git.settings, "github", comment_id)
    if Registry().claim_reply(pk, "meta"):
        try:
            git.comment(pr, message)
        except (Failure, HTTPException, OSError, ValueError, RuntimeError):
            return None, response(502, reason="feedback_failed")
    return None, response(200, ignored=True, reason=reason)


def webhook(event, settings, raw):
    headers = {k.lower(): v for k, v in event["headers"].items()}
    expected = "sha256=" + hmac.digest(settings["webhook_secret"].encode(), raw, "sha256").hex()
    if not hmac.compare_digest(expected, headers.get("x-hub-signature-256", "")):
        raise PermissionError
    if headers.get("x-github-event") == "pull_request":
        return pull_event(settings, raw)
    if headers.get("x-github-event") != "issue_comment":
        return None, response(200, ignored=True)
    data = json.loads(raw)
    if (
        data["action"] != "created"
        or "pull_request" not in data["issue"]
        or not re.match(r"pulumi(?:\s|$)", data["comment"]["body"])
    ):
        return None, response(200, ignored=True)
    pr, comment = data["issue"]["number"], data["comment"]
    actor = comment["user"]["login"]
    if (
        data["repository"]["full_name"] != settings["repo"]
        or actor != data["sender"]["login"]
        or actor not in settings["operators"]
    ):
        raise PermissionError
    require(
        type(pr) is int and pr > 0 and type(comment["id"]) is int and comment["id"] > 0, "Invalid IDs"
    )
    created = datetime.fromisoformat(comment["created_at"].replace("Z", "+00:00"))
    require(created.tzinfo and -60 <= time.time() - created.timestamp() <= 600, "Stale delivery")
    git = GitHub(settings)
    try:
        sha = git.head(pr, actor)
        if data["issue"].get("state") == "closed":
            raise ClosedPullRequest("Closed at comment creation")
    except ClosedPullRequest:
        return reject(
            git,
            pr,
            comment["id"],
            "pull_request_not_open",
            "openci-pulumi ignored this command because the pull request was closed or merged.",
        )
    try:
        parsed = command(comment["body"])
    except Failure:
        return reject(git, pr, comment["id"], "invalid_command", usage(settings))
    return comment["id"], dict(
        parsed,
        commit_hash=sha,
        command_comment_id=comment["id"],
        actor=actor,
        notification_target={"type": "github_pr", "pr_number": pr},
    )


def ignore(reason):
    return None, response(200, ignored=True, reason=reason)


def timestamp(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(moment.tzinfo, "Invalid time")
    return moment.timestamp()


def pull_event(settings, raw):
    """Turn a signed push or a new PR into one read-only preview request.

    The signature covers the body only, so nothing here depends on other delivery headers.
    """
    if settings.get("auto_plan") is not True:
        return ignore("auto_plan_disabled")
    data = json.loads(raw)
    if data["action"] not in PULL_EVENTS:
        return ignore("unsupported_event")
    pr, pull, actor = data["number"], data["pull_request"], data["sender"]["login"]
    if data["repository"]["full_name"] != settings["repo"]:
        raise PermissionError
    # A deleted fork has no repository.
    if (pull["head"]["repo"] or {}).get("full_name") != settings["repo"]:
        return ignore("fork")
    if pull["base"]["ref"] != settings["base"]:
        return ignore("other_base_branch")
    if actor not in settings["operators"]:
        raise PermissionError
    sha, changed = pull["head"]["sha"], pull["updated_at"]
    require(
        type(pr) is int and pr > 0 and pull["number"] == pr and re.fullmatch("[0-9a-f]{40}", sha),
        "Invalid pull request event",
    )
    # Two pushes can share one second, so the signed step between commits names the push.
    before = "opened"
    if data["action"] == "synchronize":
        before = data["before"]
        require(
            re.fullmatch("[0-9a-f]{40}", before) and data["after"] == sha, "Invalid pull request event"
        )
    sent = timestamp(changed)
    try:
        live = GitHub(settings).pull(pr, actor)
    except ClosedPullRequest:
        return ignore("pull_request_not_open")
    # Without proof of a later change GitHub may only be slow to show this push.
    # Prepare checks the head again and fails visibly if it is still different.
    if live["head"]["sha"] != sha and timestamp(live["updated_at"]) > sent:
        return ignore("pull_request_head_changed")
    # A return to an earlier commit differs from a repeated delivery in its time or its start.
    return f"pull_request:{pr}:{before}:{sha}:{changed}", {
        "action": "plan",
        "request_source": "pull_request",
        "event": data["action"],
        "commit_hash": sha,
        "pushed_at": int(sent),
        "before": before,
        "actor": actor,
        "notification_target": {"type": "github_pr", "pr_number": pr},
    }


def response(code, **body):
    return {
        "statusCode": code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body),
    }


def handler(event, context):
    try:
        settings = registration()
        raw = (
            base64.b64decode(event["body"], validate=True)
            if event.get("isBase64Encoded")
            else event["body"].encode()
        )
        require(len(raw) <= 262144, "Payload too large")
        if event["routeKey"] == "POST /runs":
            source = "api"
            key, request = api(event, settings, raw)
        elif event["routeKey"] == "POST /webhook":
            source = "github"
            key, request = webhook(event, settings, raw)
            if key is None:
                return request
        else:
            return response(404)
    except PermissionError:
        return response(403)
    except (Failure, ValueError, TypeError, AttributeError, KeyError):
        return response(400)
    except (BotoCoreError, ClientError, HTTPException, OSError, RuntimeError):
        return response(503)
    try:
        run, created = Registry().accept(settings, source, key, request)
        if run["status"] == "accepted":
            client = boto3.client("stepfunctions")
            try:
                client.start_execution(
                    stateMachineArn=os.environ["WORKFLOW"],
                    name=run["run_id"],
                    input=json.dumps({"run_id": run["run_id"]}),
                )
            except client.exceptions.ExecutionAlreadyExists:
                pass
        return response(202, run_id=run["run_id"], created=created)
    except Conflict:
        return response(409)
    except (BotoCoreError, ClientError, OSError, RuntimeError, KeyError, TypeError, ValueError):
        return response(503)
