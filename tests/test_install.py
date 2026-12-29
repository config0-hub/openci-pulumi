"""Exercise the operator commands with a recording AWS CLI, without cloud access."""

import base64
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ACCOUNT = "123456789012"
ARN = f"arn:aws:cloudformation:eu-west-1:{ACCOUNT}:stack/demo/id"
DIGEST = base64.b64encode(hashlib.sha256(b"fresh").digest()).decode()
ABSENT = (
    "An error occurred (ValidationError) when calling the DescribeStacks operation: "
    "Stack with id demo does not exist"
)
PREFIXED_ABSENT = f"aws: [ERROR]: {ABSENT}"
AWS = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
os.chdir(Path(__file__).parent)
assert os.environ["AWS_PROFILE"] == "operator"
with open("calls", "a") as log:
    print(json.dumps(args), file=log)
path = Path("responses")
data = json.loads(path.read_text())
result = data[args[1]].pop(0)
path.write_text(json.dumps(data))
if isinstance(result, str):
    sys.exit(result)
if args[1] == "put-object":
    assert Path(args[args.index("--body") + 1]).read_bytes() == b"fresh"
print(json.dumps(result))
"""


@pytest.fixture
def operator(tmp_path):
    command = ["just"] if shutil.which("just") else [sys.executable, "scripts/controller.py"]
    template = yaml.load(Path("infra/hosted.yaml").read_text(), Loader=yaml.BaseLoader)
    params = {key: "example-" + key for key in template["Parameters"]}
    url = "https://Api-id.execute-api.eu-west-1.amazonaws.com"
    outputs = {
        "ApiUrl": url,
        "WebhookUrl": url + "/webhook",
        "RegistryTable": "Registry-id",
        "ControllerRoleArn": f"arn:aws:iam::{ACCOUNT}:role/ControllerRole-id",
        "InvokeRunsArn": f"arn:aws:execute-api:eu-west-1:{ACCOUNT}:Api-id/$default/POST/runs",
    }
    stack = {
        "StackName": "demo",
        "StackId": ARN,
        "Description": template["Description"],
        "StackStatus": "CREATE_COMPLETE",
        "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()],
        "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()],
    }
    resources = [
        {"LogicalResourceId": k, "PhysicalResourceId": k + "-id", "ResourceType": v["Type"]}
        for k, v in template["Resources"].items()
    ]
    function = {"CodeSha256": DIGEST, "State": "Active", "LastUpdateStatus": "Successful"}
    replies = {
        "get-caller-identity": [{"Account": ACCOUNT}],
        "describe-stacks": [{"Stacks": [stack]}],
        "get-template": [{"TemplateBody": Path("infra/hosted.yaml").read_text()}],
        "put-object": [{}],
        "create-stack": [{"StackId": ARN}],
        "update-stack": [{"StackId": ARN}],
        "wait": [{}],
        "delete-stack": [{}],
        "head-object": [{"ChecksumSHA256": DIGEST}],
        "list-stack-resources": [{"StackResourceSummaries": resources}],
        "get-function-configuration": [
            {**function, "Handler": template["Resources"][name]["Properties"]["Handler"]}
            for name in ("Controller", "Finalizer", "Ingress")
        ],
    }
    for name, body in {
        "aws": AWS,
        "git": '#!/bin/sh\ntest "$*" = \'archive HEAD\' && tar -cf - -C "$FIXTURE" .\n',
    }.items():
        path = tmp_path / name
        path.write_text(body)
        path.chmod(0o755)
    fixture = tmp_path / "source"
    fixture.mkdir()
    (fixture / "infra").mkdir()
    shutil.copy("infra/hosted.yaml", fixture / "infra")
    (fixture / "Makefile").write_text("hosted:\n\tmkdir dist && printf fresh > dist/hosted.zip\n")
    config = tmp_path / "params"
    config.write_text(json.dumps(params))
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "AWS_REGION": "eu-west-1",
        "AWS_PROFILE": "operator",
        "OPENCI_STACK": "demo",
        "INSTALL_ACCOUNT": ACCOUNT,
        "OPENCI_PARAMETERS": str(config),
        "FIXTURE": str(fixture),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }

    def run(action, ok=False, **extra):
        (tmp_path / "responses").write_text(json.dumps(replies))
        (tmp_path / "calls").write_text("")
        result = subprocess.run(
            [*command, action], env={**env, **extra}, check=False, capture_output=True, text=True
        )
        assert (result.returncode == 0) == ok, result
        assert "private" not in result.stderr + result.stdout
        calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
        assert all(a[a.index("--region") + 1] == "eu-west-1" for a in calls)
        return calls

    return run, replies, stack


def previous_stack(stack):
    old = copy.deepcopy(stack)
    next(p for p in old["Parameters"] if p["ParameterKey"] == "CodeKey")["ParameterValue"] = "old"
    return old


@pytest.mark.parametrize("absence", [ABSENT, PREFIXED_ABSENT, None])
def test_install(operator, absence):
    run, replies, stack = operator
    upgrade = absence is None
    replies["describe-stacks"].insert(0, {"Stacks": [previous_stack(stack)]} if upgrade else absence)
    calls = run("install", ok=True)
    replies["describe-stacks"].pop(0)
    run("verify", ok=True, AWS_REGION="", AWS_DEFAULT_REGION="eu-west-1")
    (put,) = [a for a in calls if a[1] == "put-object"]
    assert put[put.index("--if-none-match") + 1] == "*" and DIGEST in put
    op = "update-stack" if upgrade else "create-stack"
    (deploy,) = [a for a in calls if a[1] == op]
    assert deploy[deploy.index("--stack-name") + 1] == (ARN if upgrade else "demo")
    assert (
        "CAPABILITY_IAM" in deploy
        and json.loads(deploy[deploy.index("--parameters") + 1]) == stack["Parameters"]
    )
    assert any(a[1] == "wait" for a in calls)
    assert {a[a.index("--function-name") + 1] for a in calls if a[0] == "lambda"} == {
        "Controller-id",
        "Finalizer-id",
        "Ingress-id",
    }


@pytest.mark.parametrize("action", ["verify", "install", "uninstall"])
@pytest.mark.parametrize("other_product", [False, True])
def test_controller_identity(operator, action, other_product):
    run, replies, current = operator
    deployed = previous_stack(current) if action == "install" else current.copy()
    template = replies["get-template"][0]
    if other_product:
        # Even the same description and resource types cannot authorize the other product.
        template["TemplateBody"] = template["TemplateBody"].replace(
            "openci_pulumi.hosted.", "openci_cf.hosted."
        )
        for fn in replies["get-function-configuration"]:
            fn["Handler"] = fn["Handler"].replace("openci_pulumi.hosted.", "openci_cf.hosted.")
    else:
        # The original hosted template shipped with a capitalized product name.
        deployed["Description"] = current["Description"].replace("openci-pulumi", "OpenCI-Pulumi")
        template["TemplateBody"] = template["TemplateBody"].replace(
            current["Description"], deployed["Description"]
        )
    replies["describe-stacks"] = [{"Stacks": [deployed]}]
    if action == "install":
        replies["describe-stacks"].append({"Stacks": [current]})
    elif action == "uninstall":
        replies["describe-stacks"].append(ABSENT)
    calls = run(action, ok=not other_product, OPENCI_DELETE_STACK_ID=ARN)
    if other_product:
        assert not {"put-object", "create-stack", "update-stack", "delete-stack"}.intersection(
            call[1] for call in calls
        )


@pytest.mark.parametrize("failure", ["account", "reused", "upload", "deploy", "wait"])
def test_install_failure(operator, failure):
    run, replies, _ = operator
    if failure == "account":
        replies["get-caller-identity"] = [{"Account": "000000000000"}]
    elif failure != "reused":
        replies["describe-stacks"].insert(0, ABSENT)
        replies[{"upload": "put-object", "deploy": "create-stack", "wait": "wait"}[failure]] = [
            "private"
        ]
    calls = run("install")
    operations = [a[1] for a in calls]
    assert operations[-1] == {
        "account": "get-caller-identity",
        "upload": "put-object",
        "deploy": "create-stack",
        "wait": "wait",
    }.get(failure, "describe-stacks")


@pytest.mark.parametrize(
    "failure", ["status", "output", "table", "parameter", "checksum", "function", "inactive", "denied"]
)
def test_verify(operator, failure):
    run, replies, stack = operator
    if failure == "status":
        stack["StackStatus"] = "UPDATE_ROLLBACK_COMPLETE"
    elif failure == "output":
        stack["Outputs"].pop()
    elif failure == "table":
        stack["Outputs"][2]["OutputValue"] = "other"
    elif failure == "parameter":
        stack["Parameters"][0]["ParameterValue"] = "other"
    elif failure == "checksum":
        replies["head-object"] = [{}]
    elif failure == "function":
        replies["get-function-configuration"][-1]["CodeSha256"] = "other"
    elif failure == "inactive":
        replies["get-function-configuration"][0]["State"] = "Failed"
    else:
        replies["describe-stacks"] = ["private"]
    run("verify")


def test_uninstall(operator):
    run, replies, stack = operator
    replies["describe-stacks"].append(PREFIXED_ABSENT)
    for confirmation in ("", ARN + "-other"):
        assert run("uninstall", OPENCI_DELETE_STACK_ID=confirmation)[-1][1] == "describe-stacks"
    calls = run("uninstall", ok=True, OPENCI_DELETE_STACK_ID=ARN)
    assert [a[1] for a in calls] == [
        "get-caller-identity",
        "describe-stacks",
        "get-template",
        "delete-stack",
        "wait",
        "describe-stacks",
    ]
    for a in calls[3:5]:
        assert a[a.index("--stack-name") + 1] == ARN
    replies["describe-stacks"][1] = {"Stacks": [stack]}
    assert run("uninstall", OPENCI_DELETE_STACK_ID=ARN)[-1][1] == "describe-stacks"
    replies["delete-stack"] = ["private"]
    assert run("uninstall", OPENCI_DELETE_STACK_ID=ARN)[-1][1] == "delete-stack"
    replies["delete-stack"] = [{}]
    replies["wait"] = ["private"]
    assert run("uninstall", OPENCI_DELETE_STACK_ID=ARN)[-1][1] == "wait"
    replies["get-template"][0]["TemplateBody"] = replies["get-template"][0]["TemplateBody"].replace(
        "DeletionPolicy: Retain", "DeletionPolicy: Delete"
    )
    assert run("uninstall", OPENCI_DELETE_STACK_ID=ARN)[-1][1] == "get-template"


@pytest.mark.parametrize("absence", [ABSENT, PREFIXED_ABSENT])
def test_clean_requires_exact_absence(operator, absence):
    run, replies, _ = operator
    run("verify-clean")
    for error in (
        "private",
        absence.replace("demo", "other"),
        absence.replace("ValidationError", "AccessDenied"),
        absence.replace("DescribeStacks", "DeleteStack"),
        f"warning: {absence}",
        f"{absence}\nprivate",
        {"Stacks": []},
    ):
        replies["describe-stacks"] = [error]
        run("verify-clean")
    replies["describe-stacks"] = [absence]
    run("verify-clean", ok=True)


def test_failed_build_or_missing_inputs_stop_before_upload(operator, tmp_path):
    run, replies, _ = operator
    replies["describe-stacks"] = [ABSENT]
    assert not run("install", OPENCI_STACK="")
    assert run("install", FIXTURE=str(tmp_path / "missing"))[-1][1] == "describe-stacks"
    (tmp_path / "params").write_text("{}")
    assert run("install")[-1][1] == "describe-stacks"
