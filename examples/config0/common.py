"""Shared source inlined into both authored run.py files by scripts/package.py."""

import hashlib
import json
import os


def submit(workflow, operation):
    # A new order needs its own staging and completion slot. The Pulumi stack stays fixed.
    seed = f"pulumi:{workflow.run_id}:{workflow.pulumi_backend}:{workflow.pulumi_stack}:{operation}"
    stateful_id = hashlib.sha256(seed.encode()).hexdigest()[:16]
    work = os.path.join(workflow.share_dir, stateful_id)
    app_dir = "var/tmp/openci-pulumi"
    build = {
        "METHOD": "destroy" if operation == "destroy" else "create",
        "PULUMI_OPERATION": operation,
        "PULUMI_PROJECT_DIR": "sqs",
        "PULUMI_BACKEND_URL": workflow.pulumi_backend,
        "PULUMI_STACK": workflow.pulumi_stack,
        "PULUMI_ACCOUNT": workflow.pulumi_account,
        "AWS_DEFAULT_REGION": workflow.aws_default_region,
        "STATEFUL_ID": stateful_id,
        "SHARE_DIR": workflow.share_dir,
        "TMP_BUCKET": workflow.tmp_bucket,
        "WORKING_SUBDIR": app_dir,
        "RUN_SHARE_DIR": work,
        "CHROOTFILES_DEST_DIR": work,
        "WORKING_DIR": work,
        "SCRIPT_NAME": "run.sh",
        "BUILD_TIMEOUT": workflow.build_timeout,
    }
    outer = {
        "APP_NAME": "openci-pulumi",
        "APP_DIR": app_dir,
        "WORKING_DIR": work,
        "CHROOTFILES_DEST_DIR": work,
        "AWS_DEFAULT_REGION": workflow.aws_default_region,
        "CODEBUILD_PARAMS_HASH": workflow.serialize(
            {"env_vars": build, "build_env_vars": build}, json=False
        ),
    }
    workflow.pulumi_worker.insert(
        name=f"pulumi-{workflow.pulumi_stack}-{operation}",
        env_vars=json.dumps(outer),
        timeout=int(workflow.build_timeout) + 600,
        retries=1,
        display=True,
        human_description=f"Pulumi {operation} for {workflow.pulumi_stack} in {workflow.aws_default_region}",
    )
