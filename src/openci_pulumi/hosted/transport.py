"""Eight-field engine request. Acknowledgement and evidence are separate boundaries."""

import base64
import io
import json
import math
import os
import re
import time
import zipfile
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from ..results import MARKER, require
from .engine import (
    FINALIZER_ERRORS,
    ResourceRefused,
    seal,
    validate_ack,
    validate_result,
    validate_timeout,
)
from .evidence import ERRORS, MUTATIONS, validate


def inspection_session(job, targets=()):
    """Intersect role grants with AWS inspection plus this backend's native locks."""
    identity = job["identity"]
    bucket = "arn:aws:s3:::" + identity.split("/")[0]
    backend = f"arn:aws:s3:::{identity}/.pulumi"
    locks = backend + "/locks/*"
    via = {"kms:ViaService": f"s3.{job['region']}.amazonaws.com"}
    # S3 Bucket Keys use the bucket ARN instead of the lock object's ARN.
    context = {"kms:EncryptionContext:aws:s3:arn": [locks, bucket]}
    generate = {"Action": "kms:GenerateDataKey", "Resource": "*"}
    statements = [
        {"Effect": "Allow", "Action": "kms:Decrypt", "Resource": "*"},
        {"Effect": "Allow", "Action": ["s3:PutObject", "s3:DeleteObject"], "Resource": locks},
        {"Effect": "Deny", "Action": ["s3:Put*", "s3:Delete*"], "NotResource": locks},
        # ReadOnlyAccess includes receiving messages, which changes queue visibility.
        {"Effect": "Deny", "Action": "sqs:ReceiveMessage", "Resource": "*"},
        {
            **generate,
            "Effect": "Allow",
            "Resource": f"arn:aws:kms:{job['region']}:{job['account']}:key/*",
            "Condition": {"StringEquals": via, "StringLike": context},
        },
        # Separate denies so either missing or mismatched condition blocks key generation.
        {**generate, "Effect": "Deny", "Condition": {"StringNotEquals": via}},
        {**generate, "Effect": "Deny", "Condition": {"StringNotLike": context}},
    ]
    # HeadObject needs GetObject. Keep the deny inside the dedicated bucket.
    # Group siblings by the first character differing from our prefix, including
    # its trailing slash so that e.g. "app" and "app2" stay separate.
    siblings = set()
    for target in targets:
        if target["identity"] != identity:
            other = target["identity"] + "/"
            common = os.path.commonprefix([identity + "/", other])
            siblings.add("arn:aws:s3:::" + other[: len(common) + 1] + "*")
    managed = "arn:aws:iam::aws:policy/ReadOnlyAccess"

    def policy():
        return json.dumps({"Version": "2012-10-17", "Statement": statements}, separators=(",", ":"))

    if siblings:
        reads = {"Effect": "Deny", "Action": ["s3:GetObject", "s3:GetObjectVersion"]}
        statements.append({**reads, "Resource": sorted(siblings)})
        if len(policy()) + len(managed) > 2048:
            # Never truncate the deny list. Retain the narrower backend-only scope.
            statements[-1] = {**reads, "NotResource": backend + "/*"}
    return {"PolicyArns": [{"arn": managed}], "Policy": policy()}


def target_session(settings, job):
    lane = "execute" if job["action"] in MUTATIONS else "preview"
    role = settings["roles"][lane]
    arn = f"arn:aws:sts::{job['account']}:assumed-role/{role.split('/')[-1]}/{job['execution_id']}"
    return role, arn


def credentials(settings, job, timeout):
    account = job["account"]
    read, write = (settings["roles"][lane] for lane in ("preview", "execute"))
    require(
        (read, write) == (os.environ["PREVIEW_ROLE_ARN"], os.environ["EXECUTE_ROLE_ARN"]),
        "Deployment role mismatch",
    )
    for arn in (read, write):
        require(re.fullmatch(f"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]+", arn), "Role mismatch")
    external = settings["external_id"]
    require(
        read != write
        and re.fullmatch("[A-Za-z0-9_+=,.@:/-]{2,1224}", external)
        and 61 <= timeout <= 3000,
        "Invalid session",
    )
    role, expected = target_session(settings, job)
    policy = {} if job["action"] in MUTATIONS else inspection_session(job, settings["targets"].values())
    session = boto3.client("sts").assume_role(
        RoleArn=role,
        RoleSessionName=job["execution_id"],
        ExternalId=external,
        Tags=[{"Key": "PulumiPrefix", "Value": job["identity"].split("/")[1]}],
        DurationSeconds=max(900, timeout + 600),
        **policy,
    )["Credentials"]
    target = {
        "aws_access_key_id": session["AccessKeyId"],
        "aws_secret_access_key": session["SecretAccessKey"],
        "aws_session_token": session["SessionToken"],
    }
    caller = boto3.client("sts", **target).get_caller_identity()
    require(
        caller["Account"] == account and caller["Arn"] == expected, "Wrong target account or session"
    )
    job["session_arn"] = expected
    return {key.upper(): value for key, value in target.items()}


def serialize_job(job):
    data = json.dumps(job, separators=(",", ":"))
    require(len(data) < 120000, "Job too large")
    return data


def package(job, env):
    data = serialize_job(job)
    encrypted = seal(dict(env, OPENCI_PULUMI_JOB=data), os.environ["OPENCI_PULUMI_KMS_KEY"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        root = Path(os.environ["LAMBDA_TASK_ROOT"])
        with zipfile.ZipFile(root / "source.zip") as trusted:
            (wheel,) = [f for f in trusted.namelist() if f.endswith(".whl")]
            for name in (wheel, "bootstrap.py", "requirements.txt"):
                archive.writestr(name, trusted.read(name))
        archive.write(Path(__file__).with_name("job.sh"), "job.sh")
        archive.writestr("secrets.enc.json", encrypted)
    return buf.getvalue()


def send(before_send, call, **kwargs):
    # Only explicit, first-attempt service refusals prove no invocation.
    before_send()
    try:
        return call(**kwargs)
    except ClientError as exc:
        metadata = exc.response.get("ResponseMetadata", {})
        code = exc.response["Error"]["Code"]
        if (
            metadata.get("RetryAttempts") == 0
            and 400 <= metadata.get("HTTPStatusCode", 0) < 500
            and code
            in {
                "AccessDenied",
                "AccessDeniedException",
                "ResourceNotFoundException",
                "TooManyRequestsException",
                "InvalidArn",
                "InvalidExecutionInput",
                "StateMachineDoesNotExist",
                "ExecutionLimitExceeded",
            }
        ):
            raise ResourceRefused("Submission rejected") from None
        raise


def dispatch(settings, job, timeout, before_send):
    trigger = job["execution_id"]
    bucket = os.environ["PACKAGE_BUCKET"]
    key = f"{trigger}.zip"
    validate_timeout(timeout)
    env = credentials(settings, job, timeout)
    encrypted = package(job, env)
    boto3.client("s3").put_object(Bucket=bucket, Key=key, Body=encrypted, IfNoneMatch="*")
    mutation = job["action"] in MUTATIONS
    payload = {
        "trigger_id": trigger,
        "s3_package_uri": f"s3://{bucket}/{key}",
        "sops_type": "kms",
        "sops_path": "",
        "commands_b64": base64.b64encode(b'["sh job.sh"]').decode(),
        "done_endpoint": f"s3://{os.environ['DONE_BUCKET']}/{trigger}/done",
        "execution_target": "codebuild",
        "timeout_seconds": timeout,
    }
    if mutation:
        fields = dict(
            payload,
            timeout_seconds=str(timeout),
            callback_url="",
            callback_token="",
            execution_mode="",
            build_timeout_minutes=math.ceil(timeout / 60) + 3,
            sfn_timeout_seconds=timeout + 600,
        )
        client = boto3.client("stepfunctions", config=Config(retries={"total_max_attempts": 1}))
        response = send(
            before_send,
            client.start_execution,
            stateMachineArn=os.environ["ENGINE_CODEBUILD_STATE_MACHINE_ARN"],
            name=trigger,
            input=json.dumps(fields),
        )
        expected = os.environ["ENGINE_CODEBUILD_STATE_MACHINE_ARN"].replace(
            ":stateMachine:", ":execution:"
        )
        require(response.get("executionArn") == f"{expected}:{trigger}", "Missing acknowledgement")
        return {"engine_execution_arn": response["executionArn"]}
    client = boto3.client("lambda", config=Config(retries={"total_max_attempts": 1}))
    response = send(
        before_send,
        client.invoke,
        FunctionName=os.environ["ENGINE_INIT"],
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode(),
    )
    validate_ack(response, trigger)
    return {}


def poll_deadline(row):
    return row["deadline"] + 600


def collect(row):
    try:
        response = boto3.client("s3").get_object(
            Bucket=os.environ["DONE_BUCKET"], Key=f"{row['execution_id']}/done"
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404") and time.time() < poll_deadline(row):
            return None
        raise
    require(
        response["LastModified"].timestamp() >= row["submitted_at"]
        and response["ContentLength"] <= 1000000,
        "Stale or oversized marker",
    )
    return proof(row, json.loads(response["Body"].read()))


def proof(row, raw):
    validate_result(raw, row["execution_id"])
    if raw["status"] == "failed":
        reason = "Engine job failed"
        if not raw["steps"]:
            label = raw["error"].partition(":")[0]
            if label in FINALIZER_ERRORS:
                reason = label
        # A finalizer fallback or timeout alone cannot prove a running
        # mutation has actually stopped. Leave its owner in place.
        require(
            row["action"] not in MUTATIONS or (raw["steps"] and "error" not in raw),
            f"Uncertain mutation result ({reason})",
        )
        if raw["steps"]:
            output = raw["steps"][0]["output"].strip()
            if output == "Bootstrap failed":
                reason = output
            for label in ERRORS:
                if output == MARKER + json.dumps({"error": label}):
                    reason = label
        return {"status": "failed", "reason": reason}
    (line,) = raw["steps"][0]["output"].strip().splitlines()
    require(line.startswith(MARKER), "Missing result")
    evidence = validate(row, json.loads(line[len(MARKER) :]))
    if row["action"] == "drift":
        evidence.update(drift_detected=evidence["outcome"] == "drift_detected")
    return evidence
