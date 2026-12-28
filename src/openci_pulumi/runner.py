"""Run one explicit operation against the dedicated SQS stack."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import yaml
from botocore.exceptions import ClientError

from .bootstrap import AWS, CLI
from .results import QUEUE, Failure, drift_outcome, failure_reason, mutation, preview, require


def _matches_queue(resource, target):
    outputs = resource.get("outputs")
    if not isinstance(outputs, dict):
        return False
    region, account, name = target["region"], target["account"], target["queue"]
    arn = outputs.get("arn")
    if arn is not None:
        parts = arn.split(":") if isinstance(arn, str) else []
        return (
            len(parts) == 6
            and parts[0] == "arn"
            and bool(parts[1])
            and parts[2:] == ["sqs", region, account, name]
        )

    # CreateQueue can succeed before the provider can read the ARN. Only a
    # recorded initialization failure can use the queue URL and region instead.
    errors = resource.get("initErrors")
    if not isinstance(errors, list) or not errors or not isinstance(resource["id"], str):
        return False
    try:
        url = urlsplit(resource["id"])
    except ValueError:
        return False
    host = url.hostname or ""
    if host.startswith("sqs.") and host.endswith((".amazonaws.com", ".amazonaws.com.cn")):
        if host.split(".")[1] != region:
            return False
    return (
        outputs.get("region") == region
        and outputs.get("name") in (None, name)
        and url.scheme in ("https", "http")
        and bool(host)
        and url.username is None
        and url.path == f"/{account}/{name}"
        and not url.query
        and not url.fragment
    )


class Pulumi:
    def __init__(self, cwd, target):
        self.cwd = cwd
        self.target = target
        self.env = dict(
            os.environ,
            AWS_REGION=target["region"],
            AWS_DEFAULT_REGION=target["region"],
            PULUMI_BACKEND_URL=target["backend"],
            PULUMI_SKIP_UPDATE_CHECK="true",
            PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION="true",
            PULUMI_FALLBACK_TO_STATE_SECRETS_MANAGER="true",
            PULUMI_PYTHON_CMD=sys.executable,
            PATH=f"{Path(sys.executable).parent}:{os.environ['PATH']}",
        )
        home = Path(sys.prefix) / "home"
        if home.is_dir():
            self.env["PULUMI_HOME"] = str(home)
        for name in ("PULUMI_ACCESS_TOKEN", "PULUMI_ENABLE_STREAMING_JSON_PREVIEW", "PYTHONPATH"):
            self.env.pop(name, None)

    def command(self, *args):
        proc = subprocess.run(
            ["pulumi", *args, "--non-interactive"],
            check=False,
            cwd=self.cwd,
            env=self.env,
            capture_output=True,
            text=True,
        )
        if proc.returncode:
            reason = failure_reason(proc.stderr, proc.stdout)
            detail = f" ({reason})" if reason else ""
            raise Failure(f"pulumi {args[0]} exited {proc.returncode}{detail}")
        return proc.stdout

    def deployment(self):
        doc = json.loads(self.command("stack", "export", "--stack", self.target["stack"]))
        deployment = doc["deployment"]
        require(
            doc["version"] == 3
            and deployment["manifest"]["version"]
            and not deployment.get("pending_operations"),
            "Incomplete or pending Pulumi state",
        )
        if self.target["backend"].startswith("s3://"):
            provider = deployment["secrets_providers"]
            require(
                provider["type"] == "cloud"
                and provider["state"]["url"].startswith("awskms://")
                and provider["state"]["encryptedkey"],
                "Expected AWS KMS state",
            )
        return deployment

    def state(self):
        deployment = self.deployment()
        managed = []
        for resource in deployment.get("resources", []):
            kind = resource["type"]
            if kind in ("pulumi:pulumi:Stack", "pulumi:providers:aws"):
                continue
            require(
                kind == QUEUE
                and resource["custom"] is True
                and not resource.get("external")
                and not resource.get("delete")
                and resource["id"],
                "Unexpected resource in trial stack",
            )
            require(_matches_queue(resource, self.target), "Queue in state does not match target")
            managed.append(resource)
        require(len(managed) <= 1, "Unexpected queues in trial stack")
        return managed

    def select(self, secrets):
        require(
            version("pulumi") == CLI and version("pulumi-aws") == AWS,
            "Install the pinned Pulumi Python packages with bootstrap.py",
        )
        require(self.command("version").strip() == f"v{CLI}", "Wrong Pulumi CLI version")
        plugins = json.loads(self.command("plugin", "ls", "--json"))
        require(
            any(p["kind"] == "resource" and p["name"] == "aws" and p["version"] == AWS for p in plugins),
            "Pinned Pulumi AWS plugin missing",
        )
        if self.target["operation"] == "init":
            self.command("stack", "init", self.target["stack"], "--secrets-provider", secrets)
        else:
            self.command("stack", "select", self.target["stack"])
        return self.state()


def queue_url(sqs, name):
    try:
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {
            "AWS.SimpleQueueService.NonExistentQueue",
            "QueueDoesNotExist",
        }:
            return None
        raise
    require(url and url.endswith("/" + name), "Unexpected SQS queue URL")
    return url


def operate(cli, sqs, secrets):
    target = cli.target
    op = target["operation"]
    before = cli.select(secrets)
    args = ["--stack", target["stack"], "--json"]
    report = dict(target, execution_id=os.getenv("EXECUTION_ID"), changes={})
    if op == "init":
        return dict(report, outcome="initialized")

    if op in ("preview", "drift", "destroy-preview"):
        verb = {
            "preview": ["preview"],
            "drift": ["refresh", "--preview-only"],
            "destroy-preview": ["destroy", "--preview-only"],
        }[op]
        changes, review = preview(cli.command(*verb, *args), empty=not before and op != "preview")
        outcome = drift_outcome(changes) if op == "drift" else "previewed"
        return dict(report, outcome=outcome, changes=changes, review=review)

    url = queue_url(sqs, target["queue"])
    if before:
        require(not url or url == before[0]["id"], "Live queue differs from recorded queue")
    else:
        require(not url, "Queue already exists outside this stack")
    require(op in ("up", "destroy"), "Unknown mutation")
    # Each mutation follows a separately reviewed preview. No automatic second attempt.
    report["changes"] = mutation(cli.command(op, "--yes", "--skip-preview", *args))
    after = cli.state()
    url = queue_url(sqs, target["queue"])
    if op == "destroy":
        require(not after and not url, "SQS or Pulumi still has the queue")
        return dict(
            report, outcome="destroyed", pre_count=len(before), post_count=len(after), absent=True
        )
    require(url and after and after[0]["id"] == url, "Cannot confirm queue URL")
    purpose = sqs.list_queue_tags(QueueUrl=url)["Tags"].get("Purpose")
    require(purpose == "openci-pulumi-test", "Queue Purpose tag not verified")
    return dict(report, outcome="applied", queue_url=url, Purpose=purpose)


def run(target, project, secrets):
    if target["operation"] == "init":
        require(
            secrets
            and (
                secrets.startswith("awskms://")
                if target["backend"].startswith("s3://")
                else secrets == "passphrase"
            ),
            "Provide the backend's secrets provider for init",
        )
    session = boto3.Session(region_name=target["region"])
    require(
        session.client("sts").get_caller_identity()["Account"] == target["account"],
        "Unexpected AWS account",
    )
    with tempfile.TemporaryDirectory() as scratch:
        # Start each invocation with the program alone. Never carry a stale stack settings file.
        for name in ("Pulumi.yaml", "__main__.py"):
            shutil.copyfile(project / name, Path(scratch) / name)
        settings = yaml.safe_load((Path(scratch) / "Pulumi.yaml").read_text())
        require(
            settings["name"] == target["project"]
            and settings["runtime"] == "python"
            and "backend" not in settings,
            "Expected the standalone SQS project",
        )
        return operate(Pulumi(scratch, target), session.client("sqs"), secrets)
