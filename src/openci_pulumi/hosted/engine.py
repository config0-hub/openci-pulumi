"""Wire contract of the existing execution engine, including first-attempt refusals."""

import json
import math
import os
import subprocess

from ..results import Failure, require

FINALIZER_ERRORS = {
    "codebuild_succeeded_without_result",
    "codebuild_failed_without_result",
    "codebuild_timed_out_without_result",
    "codebuild_stopped_without_result",
    "codebuild_terminal_result_missing",
}


class ResourceRefused(Failure):
    """The init job rejected package resources before dispatch."""


def validate_timeout(seconds):
    # XE dispatcher rounds up and adds three minutes to StartBuild's override.
    minutes = (seconds + 59) // 60 + 3
    require(5 <= minutes <= 2160, "CodeBuild timeout override must be 5 to 2160 minutes")


def seal(env, key):
    # Explicit key, no repository .sops.yaml, no plaintext temporary files.
    process = subprocess.run(
        [
            os.path.join(os.environ["LAMBDA_TASK_ROOT"], "sops")
            if "LAMBDA_TASK_ROOT" in os.environ
            else "sops",
            "--encrypt",
            "--kms",
            key,
            "--input-type",
            "json",
            "--output-type",
            "json",
            "/dev/stdin",
        ],
        input=json.dumps(env).encode(),
        capture_output=True,
        check=False,
        cwd="/",
        timeout=60,
        env={k: v for k, v in os.environ.items() if not k.startswith(("CONFIG0_TARGET_", "SOPS_"))},
    )
    require(process.returncode == 0, "SOPS encryption failed")
    encrypted = json.loads(process.stdout)
    require(
        encrypted["sops"]["kms"][0]["arn"] == key and all(encrypted[k].startswith("ENC[") for k in env),
        "Unexpected SOPS output",
    )
    return process.stdout


def validate_ack(response, trigger):
    require(
        response["StatusCode"] == 200 and not response.get("FunctionError"), "Engine invocation failed"
    )
    ack = json.loads(response["Payload"].read())
    # Only this exact plural-errors response precedes dispatch. A singular
    # error can also result from losing the response after dispatch.
    if (
        isinstance(ack, dict)
        and set(ack) == {"status", "errors"}
        and ack["status"] == "error"
        and isinstance(ack["errors"], list)
        and ack["errors"]
        and all(isinstance(item, str) and item.strip() for item in ack["errors"])
    ):
        raise ResourceRefused("Engine refused package resources before dispatch")
    require(ack["status"] == "ok" and ack["trigger_id"] == trigger, "Invalid engine acknowledgement")


def validate_result(raw, trigger):
    """Validate the engine's single-command contract for a hosted job."""
    invalid = "Malformed engine result"
    require(isinstance(raw, dict) and set(raw) <= {"trigger_id", "status", "steps", "error"}, invalid)
    require(raw.get("trigger_id") == trigger, "Engine result trigger mismatch")
    status, steps = raw.get("status"), raw.get("steps")
    require(status in ("succeeded", "failed") and isinstance(steps, list), invalid)
    if "error" in raw:
        error = raw["error"]
        # The bounded done object can include a full CodeBuild terminal context.
        require(status == "failed" and isinstance(error, str) and error, invalid)
        if not steps:
            return  # CodeBuild finalizer or failure before the first command.
    require(len(steps) == 1, invalid)
    step = steps[0]
    require(
        isinstance(step, dict)
        and set(step) == {"step_name", "status", "exit_code", "duration_seconds", "output"},
        invalid,
    )
    code, duration = step["exit_code"], step["duration_seconds"]
    require(
        step["step_name"] == "step-0"
        and step["status"] == status
        and type(code) is int
        and -128 <= code <= 255
        and (code == 0) == (status == "succeeded")
        and type(duration) in (int, float)
        and duration >= 0
        and math.isfinite(duration)
        and isinstance(step["output"], str),
        invalid,
    )
