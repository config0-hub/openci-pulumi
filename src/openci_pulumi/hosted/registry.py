"""Config0's registry keys and conditional updates for durable ownership."""

import hashlib
import json
import os
import re
import secrets
import time

import boto3
from botocore.exceptions import ClientError

from ..results import Failure, require
from .github import digest, path

STATUS_RANK = {
    "accepted": 0,
    "preparing": 1,
    "submitting": 1,
    "running": 1,
    "succeeded": 2,
    "failed": 3,
    "infrastructure_error": 3,
}


class Conflict(Exception):
    pass


class Busy(Failure):
    """Another run holds the target. It can release it before anyone can look the owner up again."""

    def __init__(self, owner):
        super().__init__("Target busy")
        self.owner = owner


def folder_key(name):
    return "folder#" + hashlib.sha256(name.encode()).hexdigest()


def run_id_for(settings, source, key):
    return digest([settings["trigger_id"], settings["repo"], source, key])


def _registry_integer(number):
    # Do not turn a fractional DynamoDB deadline into a valid integer TTL.
    value = int(number)
    require(value == number, "Non-integral registry number")
    return value


class Registry:
    def __init__(self):
        self.table = boto3.resource("dynamodb").Table(os.environ["REGISTRY"])

    def get(self, pk, sk="meta"):
        item = self.table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")
        return json.loads(json.dumps(item, default=_registry_integer))

    def _write(self, row, *, consume=False):
        revision = row.get("revision", 0)
        condition = {"ConditionExpression": "attribute_not_exists(pk)"}
        if revision:
            condition = {
                "ConditionExpression": "revision = :expected",
                "ExpressionAttributeValues": {":expected": revision},
            }
        now = int(time.time())
        if consume:
            condition["ConditionExpression"] += " AND #used = :unused AND expires_at > :now"
            condition["ExpressionAttributeNames"] = {"#used": "used"}
            condition["ExpressionAttributeValues"].update({":unused": False, ":now": now})
        if "status" in row:
            row["status_rank"] = STATUS_RANK[row["status"]]
        if row["pk"].startswith(("run#", "intent#")):
            row.setdefault("created_at", now)
            row.setdefault("expire_ttl", row["created_at"] + 90 * 86400)
        return {"Item": dict(row, revision=revision + 1, updated_at=now), **condition}

    def _put_pair(self, first, second):
        self.table.meta.client.transact_write_items(
            TransactItems=[{"Put": {"TableName": self.table.name, **write}} for write in (first, second)]
        )

    def put(self, row, *, consume=False, lock_run=None):
        write = self._write(row, consume=consume)
        try:
            if lock_run:
                # A stopped Prepare invocation may keep running after EventBridge
                # closes the run. Fence every new lock against that terminal write.
                self.table.meta.client.transact_write_items(
                    TransactItems=[
                        {
                            "ConditionCheck": {
                                "TableName": self.table.name,
                                "Key": {"pk": lock_run["pk"], "sk": "meta"},
                                "ConditionExpression": "revision = :revision AND #status = :running",
                                "ExpressionAttributeNames": {"#status": "status"},
                                "ExpressionAttributeValues": {
                                    ":revision": lock_run["revision"],
                                    ":running": "running",
                                },
                            }
                        },
                        {"Put": {"TableName": self.table.name, **write}},
                    ]
                )
            else:
                self.table.put_item(**write)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise Conflict from None
            raise
        row.update(write["Item"])

    def commit_mutation(self, target, folder):
        """Commit both revisions together. Return False for a transient write failure.

        The folder row can hold a success or a definite failure.
        """
        try:
            self._put_pair(self._write(target), self._write(folder))
            return True
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            throttled = code in (
                "ThrottlingException",
                "RequestLimitExceeded",
                "ProvisionedThroughputExceededException",
            )
            if not throttled and code != "TransactionCanceledException":
                raise
            current = self.get(folder["pk"], folder["sk"])
            if not current or current.get("execution_id") != folder["execution_id"]:
                raise
            if all(current.get(key) == folder.get(key) for key in ("status", "state_digest")):
                return True
            # A throttle on one item must never mask a failed condition on the other.
            codes = {reason.get("Code") for reason in exc.response.get("CancellationReasons", [])}
            codes.discard("None")
            transient = {"TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded"}
            if current["status"] == "running" and (throttled or (codes and codes <= transient)):
                return False
            raise

    def change(self, pk, edit):
        """Apply an edit to the newest row, or nothing if it returns None. Two runs can end together."""
        while True:
            row = self.get(pk) or {"pk": pk, "sk": "meta"}
            result = edit(row)
            if result is None:
                return None
            row.update(expire_ttl=int(time.time()) + 90 * 86400)
            try:
                self.put(row)
                return result
            except Conflict:
                continue

    def claim_reply(self, pk, sk):
        """Reserve one POST even if GitHub receives it but the response is lost."""
        row = {"pk": pk, "sk": sk, "reply_claimed": True}
        try:
            self.put(row)
            return row
        except Conflict:
            return None

    def accept(self, settings, source, key, request):
        trigger = settings["trigger_id"]
        repo = settings["repo"]
        request_id = run_id_for(settings, source, key)
        run_id = secrets.token_hex(32) if source == "api" else request_id
        now = int(time.time())
        row = dict(
            request,
            pk="run#" + run_id,
            sk="meta",
            run_id=run_id,
            created_at=now,
            trigger_id=trigger,
            repo_name=repo,
            ingress_source=source,
            fingerprint=digest(request),
            status="accepted",
            gsi1pk="repo#" + trigger,
            gsi1sk=f"{now:020d}#{run_id}",
        )
        if source == "api":
            return self._accept_api(request_id, row)
        try:
            self.put(row)
            return row, True
        except Conflict:
            existing = self.get(row["pk"])
            if existing.get("fingerprint") != row["fingerprint"]:
                raise Conflict from None
            return existing, False

    def _accept_api(self, request_id, row):
        # Reuse the legacy request key for the claim, but give each new run
        # its own folder partition. DynamoDB expires each item independently.
        pk = "run#" + request_id
        write = self._write(row)
        claim = {
            "Item": {
                "pk": pk,
                "sk": "meta",
                "api_run_id": row["run_id"],
                "expire_ttl": row["expire_ttl"],
            },
            "ConditionExpression": "attribute_not_exists(pk) OR expire_ttl <= :now",
            "ExpressionAttributeValues": {":now": row["created_at"]},
        }
        try:
            self._put_pair(claim, write)
            return write["Item"], True
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            existing = self.get(pk)
            if not existing or existing["expire_ttl"] <= row["created_at"]:
                raise
            # Before separate claims, this key held the run itself.
            if "api_run_id" in existing:
                existing = self.get("run#" + existing["api_run_id"])
            if not existing or existing["fingerprint"] != row["fingerprint"]:
                raise Conflict from None
            return existing, False

    def lock(self, run, identity):
        pk = "stack#" + identity
        target = self.get(pk) or {"pk": pk, "sk": "meta"}
        if "owner" in target:
            raise Busy(target["owner"])
        target.update(owner=run["run_id"])
        try:
            self.put(target, lock_run=run)
        except ClientError as exc:
            # Only the target's own condition proves a lost race. A failed fence or a throttle does not.
            reasons = [reason.get("Code") for reason in exc.response.get("CancellationReasons", [])]
            if reasons in (["None", "ConditionalCheckFailed"], ["None", "TransactionConflict"]):
                owner = (self.get(pk) or {}).get("owner")
                if owner != run["run_id"] and (owner or reasons[1] == "ConditionalCheckFailed"):
                    raise Busy(owner) from None
            raise
        return target

    def owned(self, run, identity):
        target = self.get("stack#" + identity)
        require(target["owner"] == run["run_id"], "Lock lost")
        return target


def registration():
    arn = os.environ["REGISTRATION"]
    settings = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"])
    require(
        re.fullmatch("[A-Za-z0-9._=-]{1,128}", settings["trigger_id"])
        and isinstance(settings["callers"], dict)
        and all(
            isinstance(actions, list) and set(actions) <= {"plan", "drift", "report"}
            for actions in settings["callers"].values()
        )
        and isinstance(settings.get("reviewers", []), list)
        and settings["github_token"]
        and len(settings["webhook_secret"]) >= 32
        and isinstance(settings["operators"], list)
        and type(settings.get("auto_plan", False)) is bool,
        "Invalid registration",
    )
    # The repository may narrow permissions, never choose a backend or a role.
    account, region, bucket = (settings[k] for k in ("account", "region", "state_bucket"))
    require(
        re.fullmatch("[0-9]{12}", account)
        and account == os.environ["INSTALL_ACCOUNT"]
        and region == os.environ["AWS_REGION"]
        and re.fullmatch("[a-z]{2}-[a-z]+-[0-9]", region)
        and re.fullmatch("[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket),
        "Invalid installation",
    )
    identities = set()
    for name, target in settings["targets"].items():
        path(name)
        require(
            set(target) <= {"project", "stack", "prefix", "timeout", "apply", "destroy", "review_types"}
            and all(
                re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", target[k])
                for k in ("project", "stack", "prefix")
            )
            and type(target["timeout"]) is int
            and 61 <= target["timeout"] <= 3000,
            "Invalid target",
        )
        types = target.setdefault("review_types", [])
        require(
            isinstance(types, list)
            and len(types) <= 100
            and all(re.fullmatch(r"aws:[a-zA-Z0-9/]{1,96}:[a-zA-Z0-9]{1,96}", t) for t in types),
            "Invalid review types",
        )
        identity = f"{bucket}/{target['prefix']}"
        require(identity not in identities, "Duplicate state prefix")
        identities.add(identity)
        target.update(
            identity=identity,
            account=account,
            region=region,
            backend=f"s3://{identity}?region={region}&awssdk=v2",
        )
    return settings
