"""Shared source inlined into both authored run.py files by scripts/package.py."""

import hashlib
import json
import os


def configure(stack):
    stack.parse.add_required(key="pulumi_account", types="str")
    stack.parse.add_required(key="pulumi_backend", types="str")
    stack.parse.add_required(key="pulumi_stack", types="str")
    stack.parse.add_required(key="aws_default_region", types="str")
    stack.parse.add_optional(key="share_dir", default="/var/tmp/share", types="str")
    stack.parse.add_optional(key="build_timeout", default=1200, types="int")
    stack.add_execgroup("config0-hub:::aws::openci-pulumi", "pulumi_worker")
    stack.init_variables()
    stack.init_execgroups()
    stack.verify_variables()
    if not stack.pulumi_backend.startswith("s3://"):
        raise ValueError("Use the persistent tenant S3 backend")


def submit(stack, operation):
    # A new order needs its own staging and completion slot. The Pulumi stack stays fixed.
    seed = f"pulumi:{stack.run_id}:{stack.pulumi_backend}:{stack.pulumi_stack}:{operation}"
    stateful_id = hashlib.sha256(seed.encode()).hexdigest()[:16]
    work = os.path.join(stack.share_dir, stateful_id)
    app_dir = "var/tmp/openci-pulumi"
    build = {
        "METHOD": "destroy" if operation == "destroy" else "create",
        "PULUMI_OPERATION": operation,
        "PULUMI_PROJECT_DIR": "sqs",
        "PULUMI_BACKEND_URL": stack.pulumi_backend,
        "PULUMI_STACK": stack.pulumi_stack,
        "PULUMI_ACCOUNT": stack.pulumi_account,
        "AWS_DEFAULT_REGION": stack.aws_default_region,
        "STATEFUL_ID": stateful_id,
        "SHARE_DIR": stack.share_dir,
        "TMP_BUCKET": stack.tmp_bucket,
        "WORKING_SUBDIR": app_dir,
        "RUN_SHARE_DIR": work,
        "CHROOTFILES_DEST_DIR": work,
        "WORKING_DIR": work,
        "SCRIPT_NAME": "run.sh",
        "BUILD_TIMEOUT": stack.build_timeout,
    }
    outer = {
        "APP_NAME": "openci-pulumi",
        "APP_DIR": app_dir,
        "WORKING_DIR": work,
        "CHROOTFILES_DEST_DIR": work,
        "AWS_DEFAULT_REGION": stack.aws_default_region,
        "CODEBUILD_PARAMS_HASH": stack.serialize(
            {"env_vars": build, "build_env_vars": build}, json=False
        ),
    }
    stack.pulumi_worker.insert(
        name=f"pulumi-{stack.pulumi_stack}-{operation}",
        env_vars=json.dumps(outer),
        timeout=int(stack.build_timeout) + 600,
        retries=1,
        display=True,
        human_description=f"Pulumi {operation} for {stack.pulumi_stack} in {stack.aws_default_region}",
    )
