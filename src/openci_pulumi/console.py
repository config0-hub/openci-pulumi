"""Read-only operator view of one hosted Pulumi trigger."""

import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from .hosted import evidence
from .hosted.comments import NAMES, PR_STATES, REMOVED_LIMIT, confirmed
from .hosted.engine import FINALIZER_ERRORS
from .hosted.gates import USED_TOKEN
from .hosted.github import folders, path
from .hosted.registry import STATUS_RANK, folder_key
from .results import Failure

ENGINE_FAILURES = FINALIZER_ERRORS | {"Engine job failed"}
REVIEW_FAILURES = (
    evidence.ERRORS
    | ENGINE_FAILURES
    | {
        "Bootstrap failed",
        "Submission rejected",
        "Engine refused package resources before dispatch",
        *(f"Uncertain mutation result ({label})" for label in ENGINE_FAILURES),
    }
)

LOGIN = r"[A-Za-z0-9_-]+(\[bot\])?"
WEB = files("openci_pulumi") / "web"
ASSETS = {
    "text/css": ("style.css", "map.css"),
    "text/javascript": ("data.js", "components.js", "map.js", "detail.js", "app.js"),
    "font/woff2": ("inter.woff2", "jetbrains-mono.woff2"),
}
TYPES = {"/" + name: mime for mime, names in ASSETS.items() for name in names}


def page():
    icons = json.loads((WEB / "icons.json").read_text())
    sprite = "".join(
        f'<symbol id="i-{key}" viewBox="0 0 {w} {h}">{body}</symbol>'
        for key, (w, h, body) in icons.items()
    )
    return (
        (WEB / "index.html")
        .read_text()
        .replace("<!-- icons -->", sprite)
        .replace("<!-- mascot -->", (WEB / "hummingbird.svg").read_text())
        .encode()
    )


def number(value):
    return int(value) if value == int(value) else None


def read(table, pk, sk, now):
    item = table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")
    if item and item.get("expire_ttl", 0) > now:
        return json.loads(json.dumps(item, default=number))
    return {}


def matched(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def moment(value):
    return type(value) is int and 0 <= value <= 253402300799


def unmerged_view(found):
    """Copy the earlier pull requests only if every field has the expected shape."""
    if (
        not isinstance(found, dict)
        or type(found.get("pr_number")) is not int
        or found["pr_number"] < 1
        or found.get("state") not in PR_STATES
        or type(found.get("complete")) is not bool
        or not all(moment(found.get(key)) for key in ("applied_at", "checked_at"))
    ):
        return None
    view = {key: found[key] for key in ("pr_number", "state", "complete", "applied_at", "checked_at")}
    if author := matched(found.get("author"), LOGIN):
        view["author"] = author
    # Older rows name one pull request only.
    if isinstance(older := found.get("earlier"), list):
        if earlier := [entry for item in older if (entry := unmerged_view(item))]:
            view["earlier"] = earlier
    return view


def removed_view(names):
    """Check every stored name. The limit of a request does not apply to what a PR removes."""
    if not isinstance(names, list) or len({path(name) for name in names}) != len(names):
        raise Failure("Invalid removed folders")
    return {"removed_folders": names[:REMOVED_LIMIT], "removed_count": len(names)}


def busy_view(found):
    """Name the kind and PR of the run that held the folder. Older rows do not have them."""
    if not isinstance(found, dict) or found.get("action") not in NAMES:
        return None
    view = {"action": found["action"]}
    if type(found.get("pr_number")) is int and found["pr_number"] > 0:
        view["pr"] = found["pr_number"]
    return view


def folder_view(run, name, row):
    result = {"name": name}
    if row.get("folder") != name or any(row.get(k, run[k]) != run[k] for k in ("action", "commit_hash")):
        return result
    if row.get("status") in STATUS_RANK:
        result["status"] = row["status"]
    # Mirror workflow.release, including its fallback for older folder records.
    if (
        run["status"] == "infrastructure_error"
        and row.get("status") not in ("succeeded", "failed")
        and row.get("dispatch_possible", bool(row.get("execution_id")))
    ):
        result["uncertain"] = True
    if row.get("reason") in REVIEW_FAILURES:
        result["reason"] = row["reason"]
    for key, pattern in {
        "account": r"[0-9]{12}",
        "region": r"[a-z]{2}-[a-z]+-[0-9]",
        "project": r"[a-zA-Z0-9_-]{1,64}",
        "stack": r"[a-zA-Z0-9_-]{1,64}",
        "execution_id": r"pulumi-[0-9a-f]{32}",
    }.items():
        if value := matched(row.get(key), pattern):
            result[key] = value
    if row.get("status") != "succeeded" or not all(
        k in result for k in ("project", "stack", "region", "account", "execution_id")
    ):
        return result

    # Reuse the worker's native consistency checks. Never copy its whole binding,
    # state digest, unregistered type strings or arbitrary failure text into HTTP.
    fields = (*evidence.BINDING, "changes", "review", "state_digest", "managed", "outcome")
    if not all(key in row for key in fields) or row["identity"] != run.get("identities", {}).get(name):
        return result
    public = [
        t for t in row.get("review_types", []) if matched(t, r"aws:[a-zA-Z0-9/]{1,96}:[a-zA-Z0-9]{1,96}")
    ]
    try:
        checked = evidence.validate(dict(row, review_types=public), {key: row[key] for key in fields})
    except (Failure, TypeError):
        return result
    for key in ("changes", "review", "managed", "outcome"):
        result[key] = checked[key]
    if run["action"] == "drift":
        changed = checked["outcome"] == "drift_detected"
        if row.get("drift_detected") is changed:
            result["drift"] = changed
    if checked["outcome"] == "previewed" and (found := unmerged_view(row.get("unmerged_apply"))):
        result["unmerged_apply"] = found
    if checked["outcome"] == "previewed" and row.get("apply_history_unknown") is True:
        result["apply_history_unknown"] = True
    return result


def run_view(table, run, now):
    action = run["action"]
    source = run["notification_target"]
    sha = matched(run["commit_hash"], r"[0-9a-fA-F]{40}")
    if not sha or not all(moment(run[k]) for k in ("created_at", "updated_at")):
        raise Failure("Invalid run metadata")
    repo = matched(run["repo_name"], r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
    if not repo or repo.split("/")[1] in (".", ".."):
        raise Failure("Invalid repository")
    intent = action in evidence.MUTATIONS and "confirm" not in run
    names = run.get("jobs") or run.get("selection") or run.get("folders") or []
    checkpoint = run.get("checkpoint") or {}
    step = checkpoint.get("step_index", run.get("pipeline_step"))
    pipeline = checkpoint.get("pipeline", run.get("pipeline"))
    if names:
        folders(names)
        if action in evidence.MUTATIONS and step and len(names) > 1:
            names = names[step - 1 : step]
    result = dict(
        id=run["run_id"],
        repo=repo,
        sha=sha,
        action=action,
        status=run["status"],
        intent=intent,
        github=run["ingress_source"] == "github",
        created=run["created_at"],
        updated=run["updated_at"],
        folders=[
            folder_view(run, name, read(table, run["pk"], folder_key(name), now)) for name in names
        ],
    )
    if run.get("reason") == "Target busy":
        result["reason"] = "Target busy"
        # Prepare locks the whole selection before narrowing jobs to one checkpoint.
        if len(run.get("selection", [])) > 1:
            result["selection"] = folders(run["selection"])
        if run.get("busy_folder"):
            result["busy_folder"] = path(run["busy_folder"])
            if holder := busy_view(run.get("busy_run")):
                result["busy_run"] = holder
    elif run.get("reason") == USED_TOKEN:
        result["reason"] = USED_TOKEN
    elif (
        action in evidence.MUTATIONS
        and "confirm" in run
        and run["status"] == "failed"
        and run.get("failure_stage") == "prepare"
        and run.get("reason") == "Head moved"
        and not run.get("selection")
    ):
        # Prepare checks the head before it can check the token.
        result["reason"] = "Head moved"
    if action == "drift" and type(run.get("drift_detected")) is bool:
        result["drift"] = run["drift_detected"]
    if pipeline:
        result["pipeline"] = path(pipeline)
        if type(step) is int and action in evidence.MUTATIONS:
            result["step"] = step
    if run["ingress_source"] == "github" and source.get("type") == "github_pr":
        pr = source.get("pr_number")
        if type(pr) is int and pr > 0:
            result["pr"] = pr
        result["actor"] = matched(run.get("actor"), LOGIN)
        if requester := matched(run.get("requested_by"), LOGIN):
            result["requested_by"] = requester
        if "confirm" in run:
            result["confirmed"] = confirmed(run)
        if newer := matched(run.get("newer_head"), r"[0-9a-f]{40}"):
            result["newer_head"] = newer
        if run.get("request_source") == "pull_request" and run.get("event") in ("opened", "synchronize"):
            result["automatic"] = run["event"]
            if run.get("removed_folders"):
                result.update(removed_view(run["removed_folders"]))
            if run.get("skipped") is True and not names:
                result["skipped"] = True
    if run.get("notification_failed") is True:
        result["notification_failed"] = True
    if run.get("commit_status_failed") is True:
        result["commit_status_failed"] = True
    if run.get("review_published") is True:
        result["review_published"] = True
    return result


def snapshot(table, trigger):
    """Read the entire index scope before computing latest checks or page counts."""
    now = int(time.time())
    query = dict(
        IndexName="repo_created",
        KeyConditionExpression=Key("gsi1pk").eq("repo#" + trigger),
        ScanIndexForward=False,
        ProjectionExpression="pk, sk, gsi1sk",
    )
    runs = []
    while True:
        batch = table.query(**query)
        for item in batch["Items"]:
            pk = item["pk"]
            if item["sk"] != "meta" or not matched(pk, r"run#[a-f0-9]{64}"):
                continue
            run = read(table, pk, "meta", now)
            if (
                run.get("trigger_id") != trigger
                or run.get("run_id") != pk[4:]
                or run.get("gsi1sk") != item["gsi1sk"]
                or run.get("gsi1pk") != "repo#" + trigger
            ):
                continue
            if (
                run.get("action") not in {*evidence.PREVIEWS, *evidence.MUTATIONS, "report"}
                or run.get("status") not in STATUS_RANK
            ):
                raise Failure("Invalid run")
            runs.append(run_view(table, run, now))
        if "LastEvaluatedKey" not in batch:
            return {"at": now, "runs": runs}
        query["ExclusiveStartKey"] = batch["LastEvaluatedKey"]


class Console(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Request paths and headers do not belong in logs.
        return

    def send(self, code, mime, data):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if (
            self.headers.get_all("Host") != [host]
            or self.headers.get("Origin", "http://" + host) != "http://" + host
            or self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")
        ):
            return self.send(403, "text/plain", b"Forbidden")
        if self.path == "/":
            return self.send(200, "text/html; charset=utf-8", page())
        if self.path in TYPES:
            return self.send(200, TYPES[self.path], (WEB / self.path[1:]).read_bytes())
        if self.path != "/api/runs" or self.headers.get("X-OpenCI") != "console":
            return self.send(404, "text/plain", b"Not found")
        try:
            data = self.server.load()
        except (BotoCoreError, ClientError):
            return self.send(
                503,
                "text/plain",
                b"Cannot read the registry. Check AWS credentials, region, table and read permissions.",
            )
        except (Failure, KeyError, ValueError, TypeError):
            return self.send(502, "text/plain", b"Invalid hosted registry evidence.")
        self.send(200, "application/json", json.dumps(data).encode())


def serve(port):
    table = os.getenv("OPENCI_REGISTRY_TABLE")
    trigger = os.getenv("OPENCI_TRIGGER_ID")
    if not table or not matched(trigger, r"[A-Za-z0-9._=-]{1,128}"):
        print("Set OPENCI_REGISTRY_TABLE and OPENCI_TRIGGER_ID.", file=sys.stderr)
        return 2

    def load():
        db = boto3.Session().resource("dynamodb", region_name=os.getenv("AWS_REGION"))
        return snapshot(db.Table(table), trigger)

    try:
        with ThreadingHTTPServer(("127.0.0.1", port), Console) as server:
            server.load = load
            print(f"OpenCI Pulumi at http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, OverflowError):
        print("Cannot start the console. Check --port.", file=sys.stderr)
        return 1
