"""Operate one hosted openci-pulumi controller. See docs/INSTALL.md."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
ACCOUNT = os.getenv("INSTALL_ACCOUNT")
NAME = os.getenv("OPENCI_STACK")
TEMPLATE = Path("infra/hosted.yaml")


def require(condition, reason):
    if not condition:
        sys.exit(reason)


def aws(service, operation, *args, **options):
    flags = []
    for name, value in options.items():
        flags.extend(["--" + name.replace("_", "-"), value])
    result = subprocess.run(
        ["aws", service, operation, *args, *flags, "--region", REGION, "--output", "json"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        missing = (
            "An error occurred (ValidationError) when calling the DescribeStacks operation: "
            f"Stack with id {NAME} does not exist"
        )
        if operation == "describe-stacks" and result.stderr.strip() in (
            missing,
            f"aws: [ERROR]: {missing}",
        ):
            return None
        sys.exit(f"{service} {operation} failed. Check AWS access and stack events.")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def describe():
    result = aws("cloudformation", "describe-stacks", stack_name=NAME)
    if result is None:
        return None
    (stack,) = result["Stacks"]
    prefix = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/{NAME}/"
    require(
        stack["StackName"] == NAME and stack["StackId"].startswith(prefix), "Unexpected stack identity."
    )
    return stack


def handlers(template):
    # Resource names and types are shared across products. Handler modules are product-specific.
    return {
        name: template["Resources"][name]["Properties"]["Handler"]
        for name in ("Controller", "Finalizer", "Ingress")
    }


def check_template(stack_id, expected):
    body = aws("cloudformation", "get-template", stack_name=stack_id, template_stage="Original")[
        "TemplateBody"
    ]
    deployed = yaml.load(body, Loader=yaml.BaseLoader) if isinstance(body, str) else body
    require(handlers(deployed) == handlers(expected), "Unexpected controller product.")
    resources = deployed["Resources"]
    require(
        {k: v["Type"] for k, v in resources.items()}
        == {k: v["Type"] for k, v in expected["Resources"].items()}
        and resources["Registry"].get("DeletionPolicy") == "Retain"
        and resources["Registry"].get("UpdateReplacePolicy") == "Retain",
        "Unexpected controller resources or registry retention policy.",
    )


def install(params, stack, source):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        archive = subprocess.check_output(["git", "archive", "HEAD"], stderr=subprocess.PIPE)
        subprocess.run(["tar", "-xf", "-"], cwd=root, input=archive, check=True, capture_output=True)
        require((root / TEMPLATE).read_bytes() == source, "Use the committed hosted template.")
        subprocess.run(["make", "hosted"], cwd=root, capture_output=True, check=True)
        bundle = root / "dist/hosted.zip"
        checksum = base64.b64encode(hashlib.sha256(bundle.read_bytes()).digest()).decode()
        aws(
            "s3api",
            "put-object",
            bucket=params["CodeBucket"],
            key=params["CodeKey"],
            body=str(bundle),
            if_none_match="*",
            checksum_sha256=checksum,
        )
    action = "update" if stack else "create"
    values = [{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()]
    result = aws(
        "cloudformation",
        action + "-stack",
        stack_name=stack["StackId"] if stack else NAME,
        template_body=source.decode(),
        capabilities="CAPABILITY_IAM",
        parameters=json.dumps(values),
    )
    stack_id = result["StackId"]
    aws("cloudformation", "wait", f"stack-{action}-complete", stack_name=stack_id)
    current = describe()
    require(current and current["StackId"] == stack_id, "Controller changed during deployment.")
    return current, checksum


def verify(stack, params, template, expected=None):
    require(stack["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), "Controller is not ready.")
    require(
        params == {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]},
        "Controller parameters differ.",
    )
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    resources = aws("cloudformation", "list-stack-resources", stack_name=stack["StackId"])
    ids = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in resources["StackResourceSummaries"]}
    api = ids["Api"]
    url = f"https://{api}.execute-api.{REGION}.amazonaws.com"
    require(
        outputs
        == {
            "ApiUrl": url,
            "WebhookUrl": url + "/webhook",
            "RegistryTable": ids["Registry"],
            "ControllerRoleArn": f"arn:aws:iam::{ACCOUNT}:role/{ids['ControllerRole']}",
            "InvokeRunsArn": f"arn:aws:execute-api:{REGION}:{ACCOUNT}:{api}/$default/POST/runs",
        },
        "Missing or inconsistent controller outputs.",
    )
    checksum = aws(
        "s3api",
        "head-object",
        bucket=params["CodeBucket"],
        key=params["CodeKey"],
        checksum_mode="ENABLED",
    ).get("ChecksumSHA256")
    require(
        checksum and (expected is None or checksum == expected), "Check the deployment ZIP checksum."
    )
    for name, handler in handlers(template).items():
        fn = aws("lambda", "get-function-configuration", function_name=ids[name])
        require(fn.get("Handler") == handler, "Unexpected controller product.")
        require(
            fn["State"] == "Active"
            and fn["LastUpdateStatus"] == "Successful"
            and fn["CodeSha256"] == checksum,
            f"Check {name} status and deployed ZIP.",
        )
    print("Verified", stack["StackId"], "SHA256", checksum)
    for k, v in outputs.items():
        print(k, v)


def uninstall(arn, template):
    require(
        os.getenv("OPENCI_DELETE_STACK_ID") == arn,
        "Drain runs and confirm the stack ARN with OPENCI_DELETE_STACK_ID.",
    )
    check_template(arn, template)
    print("Deleting", arn, "and retaining its registry.", flush=True)
    aws("cloudformation", "delete-stack", stack_name=arn)
    aws("cloudformation", "wait", "stack-delete-complete", stack_name=arn)
    require(describe() is None, "Stack still present.")


def main(action):
    require(
        REGION and ACCOUNT and re.fullmatch("[A-Za-z][A-Za-z0-9-]*", NAME or ""),
        "Set AWS_REGION, INSTALL_ACCOUNT and OPENCI_STACK.",
    )
    require(aws("sts", "get-caller-identity")["Account"] == ACCOUNT, "Wrong installation account.")
    stack = describe()
    if action == "verify-clean":
        require(stack is None, "Controller stack still present.")
        print("Stack absent. Retained tables and external resources are outside this check.")
        return
    require(stack or action == "install", "Controller stack absent.")
    source = TEMPLATE.read_bytes()
    template = yaml.load(source, Loader=yaml.BaseLoader)
    if action == "uninstall":
        return uninstall(stack["StackId"], template)
    params = json.loads(Path(os.environ["OPENCI_PARAMETERS"]).read_text())
    require(
        params.keys() == template["Parameters"].keys()
        and all(isinstance(v, str) and v.strip() for v in params.values()),
        "Supply all hosted template parameters in OPENCI_PARAMETERS.",
    )
    if action == "verify":
        return verify(stack, params, template)
    require(action == "install", "Unknown controller command.")
    if stack:
        current = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
        require(current["CodeKey"] != params["CodeKey"], "Choose a new immutable CodeKey.")
        require(
            stack["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"),
            "Check controller stack status before updating.",
        )
        check_template(stack["StackId"], template)
    stack, checksum = install(params, stack, source)
    verify(stack, params, template, checksum)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except subprocess.CalledProcessError:
        sys.exit("Build failed. Check the checkout and hosted packaging prerequisites.")
    except (KeyError, ValueError, TypeError, AttributeError, OSError, yaml.YAMLError):
        sys.exit("Check operator configuration, required tools and AWS response fields.")
