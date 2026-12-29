"""CodeBuild only. Run a two-file Python project against an initialized DIY stack."""

import json
import os
import tempfile
from collections import Counter
from pathlib import Path

import boto3

from ..results import MARKER, Failure, drift_outcome, mutation, preview_document, require
from ..runner import Pulumi
from .evidence import BINDING, COMMAND_ERRORS, ERRORS, MUTATIONS, PREVIEWS, validate
from .github import digest


class Project(Pulumi):
    def state(self):
        deployment = self.deployment()
        managed = []
        prefix = f"urn:pulumi:{self.target['stack']}::{self.target['project']}::"
        for resource in deployment.get("resources", []):
            kind = resource["type"]
            require(
                resource["urn"].startswith(prefix)
                and not resource.get("delete")
                and not resource.get("pendingReplacement"),
                "incomplete state",
            )
            if (
                resource.get("custom")
                and not resource.get("external")
                and kind != "pulumi:providers:aws"
            ):
                require(kind.startswith("aws:") and resource.get("id"), "incomplete state")
                managed.append(resource)
        return managed, digest(deployment)


def operate(cli):
    job = cli.target
    action = job["action"]
    managed, snapshot = cli.select(None)
    args = ["--stack", job["stack"], "--json"]
    review = Counter()

    def add(op, kind):
        label = kind if kind in job["review_types"] else "other"
        review[op, label] += 1

    if action == "report":
        outcome, changes = "reported", {}
        for resource in managed:
            add("managed", resource["type"])
    elif action in PREVIEWS:
        raw = cli.command(*PREVIEWS[action], *args)
        changes, steps = preview_document(raw, empty=not managed and action != "plan")
        outcome = drift_outcome(changes) if action == "drift" else "previewed"
        for step in steps:
            kind = step["urn"].split("::")[2].split("$")[-1]
            if kind not in ("pulumi:pulumi:Stack", "pulumi:providers:aws"):
                add(step["op"], kind)
    else:
        require(snapshot == job["expected_state"], "state changed")
        changes = mutation(cli.command(MUTATIONS[action], "--yes", "--skip-preview", *args))
        managed, snapshot = cli.state()
        require(not any(r.get("initErrors") for r in managed), "incomplete state")
        outcome = "applied" if action == "apply" else "destroyed"
    result = dict(
        {k: job[k] for k in BINDING},
        outcome=outcome,
        changes=changes,
        managed=len(managed),
        state_digest=snapshot,
        review=[{"op": op, "type": kind, "count": n} for (op, kind), n in sorted(review.items())],
    )
    validate(job, result)
    return result


def run():
    job = json.loads(os.environ.pop("OPENCI_PULUMI_JOB"))
    require(
        all(
            os.environ.get(k)
            for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
        )
        and job["execution_id"] == os.environ["TRIGGER_ID"],
        "wrong session",
    )
    caller = boto3.client("sts", region_name=job["region"]).get_caller_identity()
    require(caller["Account"] == job["account"] and caller["Arn"] == job["session_arn"], "wrong session")
    files = job.pop("files")
    with tempfile.TemporaryDirectory() as scratch:
        for name in ("Pulumi.yaml", "__main__.py"):
            (Path(scratch) / name).write_text(files[name], encoding="utf-8")
        cli = Project(scratch, dict(job, operation=job["action"]))
        for name in list(cli.env):
            if name.startswith(("AWS_CONTAINER_", "CODEBUILD_", "ENGINE_", "PIP_")):
                del cli.env[name]
        cli.env["AWS_EC2_METADATA_DISABLED"] = "true"
        return operate(cli)


def main():
    try:
        print(MARKER + json.dumps(run()))
        return 0
    except Exception as exc:
        # Never send stdout, stderr, state, arbitrary exception text or resource names.
        reason = "Pulumi job failed"
        if isinstance(exc, Failure):
            for command, label in COMMAND_ERRORS.items():
                if str(exc).startswith(f"pulumi {command} exited "):
                    reason = label
            for label in ERRORS:
                if str(exc) == label or str(exc).endswith(f"({label})"):
                    reason = label
        print(MARKER + json.dumps({"error": reason}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
