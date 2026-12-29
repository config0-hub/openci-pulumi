"""Cold source installs, real CLI + plugin, loopback AWS and a proxy that rejects outbound traffic."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import boto3
import pytest

from openci_pulumi.results import MARKER
from tests.test_authoring import INPUTS, decode, load

pytestmark = pytest.mark.integration
ACCOUNT = "123456789012"
REGION = "us-east-1"
BACKEND = "s3://pulumistate/trial?region=us-east-1&awssdk=v2"
TARGET = ["--stack", "fixture", "--region", REGION, "--backend", BACKEND, "--account", ACCOUNT]


def execute(args, cwd, env, ok=True):
    result = subprocess.run(
        args,
        check=False,
        env=env,
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=300,
    )
    assert (result.returncode == 0) == ok, result.stdout
    return result.stdout


def report(output):
    (line,) = [line for line in output.splitlines() if line.startswith(MARKER)]
    return json.loads(line.removeprefix(MARKER))


@pytest.fixture(scope="module")
def trial(tmp_path_factory, aws):
    tmp_path = tmp_path_factory.mktemp("pulumi")

    endpoint, denied, requests = aws
    env = dict(
        PATH=f"{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin",
        HOME=str(tmp_path),
        TMPDIR=str(tmp_path),
        PIP_NO_INDEX="1",
        PIP_FIND_LINKS=str(Path(".local/wheels").resolve()),
        OPENCI_DOWNLOAD_CACHE=os.environ["OPENCI_DOWNLOAD_CACHE"],
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="fixture-secret",
        AWS_SESSION_TOKEN="testing",
        AWS_EC2_METADATA_DISABLED="true",
        AWS_ENDPOINT_URL=endpoint,
        AWS_REGION=REGION,
        AWS_DEFAULT_REGION=REGION,
        AWS_MAX_ATTEMPTS="1",
        HTTP_PROXY="http://127.0.0.1:1",
        HTTPS_PROXY="http://127.0.0.1:1",
        NO_PROXY="127.0.0.1,localhost",
    )
    session = boto3.Session(
        aws_access_key_id="testing", aws_secret_access_key="fixture-secret", region_name=REGION
    )
    s3, kms, sqs = (session.client(name, endpoint_url=endpoint) for name in ("s3", "kms", "sqs"))
    s3.create_bucket(Bucket="pulumistate")
    kms.create_alias(AliasName="alias/trial", TargetKeyId=kms.create_key()["KeyMetadata"]["KeyId"])
    key = f"awskms://alias/trial?region={REGION}&endpoint={endpoint}"
    setup, job = tmp_path / "setup", tmp_path / "build"
    with ZipFile("dist/source.zip") as source:
        for dest in (setup, job):
            source.extractall(dest)
    execute(["python3", "-I", "bootstrap.py"], setup, env)
    return SimpleNamespace(
        env=env, setup=setup, job=job, key=key, s3=s3, sqs=sqs, denied=denied, requests=requests
    )


@pytest.mark.parametrize("verb", ["drift", "plan"])
def test_hosted_s3_workload_reads(trial, tmp_path, verb):
    """Check the real provider's workload requests against the inspection session."""
    from openci_pulumi.hosted.transport import inspection_session
    from tests.test_hosted import session_allows, session_policy

    runtime = trial.setup / ".runtime"
    env = dict(
        trial.env,
        PULUMI_BACKEND_URL=BACKEND,
        PULUMI_HOME=str(runtime / "home"),
        PULUMI_PYTHON_CMD=str(runtime / "bin/python"),
        PULUMI_SKIP_UPDATE_CHECK="true",
        PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION="true",
    )

    def pulumi(*args):
        execute([runtime / "bin/pulumi", *args, "--non-interactive"], tmp_path, env)

    trial.s3.create_bucket(Bucket="app-workload")
    (tmp_path / "Pulumi.yaml").write_text("name: objects\nruntime: python\n")
    program = "import pulumi_aws as aws\n"
    if verb == "drift":
        program += (
            'aws.s3.BucketObjectv2("index", bucket="app-workload", key="index.html", content="hello")'
        )
    else:
        trial.s3.put_object(Bucket="app-workload", Key="index.html", Body=b"hello")
        program += 'aws.s3.get_bucket_object(bucket="app-workload", key="index.html")'
    (tmp_path / "__main__.py").write_text(program)
    pulumi("stack", "init", verb, "--secrets-provider", trial.key)
    if verb == "drift":
        pulumi("up", "--yes", "--skip-preview", "--json")

    job = dict(identity="pulumistate/trial", region=REGION, account=ACCOUNT, action=verb)
    policy = session_policy(inspection_session(job))
    start = len(trial.requests)
    pulumi(*(["refresh", "--preview-only"] if verb == "drift" else ["preview"]), "--json")
    path = "/app-workload/index.html"
    methods = {method for method, key, _ in trial.requests[start:] if key == path}
    assert methods == {"HEAD", "GET"}
    # S3 requires GetObject for both HeadObject and GetObject.
    assert session_allows(policy, "s3:GetObject", "arn:aws:s3:::" + path.lstrip("/"))


def test_installed_lifecycle(trial):
    setup, job, env, key = trial.setup, trial.job, trial.env, trial.key
    denied, requests, s3, sqs = trial.denied, trial.requests, trial.s3, trial.sqs
    cli = ".runtime/bin/openci-pulumi"
    init = [cli, "run", "init", "--project-dir", "sqs", *TARGET, "--secrets-provider", key]
    assert report(execute(init, setup, env))["outcome"] == "initialized"
    assert "failed" in execute(init, setup, env, ok=False)
    assert not (setup / "sqs/Pulumi.fixture.yaml").exists()

    # Three separate shells as in SRCFILE_BUILD_CMDS, with a fresh CLI home and no stack file.
    orders = load("pulumi_sqs")(
        dict(
            INPUTS,
            pulumi_action="update",
            build_timeout=1200,
            aws_default_region=REGION,
            pulumi_backend=BACKEND,
            pulumi_account=ACCOUNT,
            pulumi_stack="fixture",
        )
    )
    build = dict(env, EXECUTION_ID="job-preview", PYTHONPATH="/opt/engine")
    build.update({k: str(v) for k, v in decode(orders[0]).items()})
    denied.update({"CreateQueue", "SetQueueAttributes", "DeleteQueue", "TagQueue", "UntagQueue"})
    steps = []
    for command in ('test -f "$SCRIPT_NAME"', 'chmod 755 "$SCRIPT_NAME"', './"$SCRIPT_NAME"'):
        output = execute(["/bin/sh", "-c", command], job, build)
        steps.append(
            dict(step_name=f"step-{len(steps)}", status="succeeded", exit_code=0, output=output)
        )
    marker = dict(trigger_id="job-preview", status="succeeded", steps=steps)
    (job / "xe_result.json").write_text(json.dumps(marker))
    result = execute(
        [
            cli,
            "collect",
            "preview",
            *TARGET,
            "--trigger-id",
            "job-preview",
            "--result",
            "xe_result.json",
        ],
        job,
        env,
    )
    assert report(result)["review"] == [{"queue": "create", "Purpose": "openci-pulumi-test"}]
    assert not sqs.list_queues().get("QueueUrls")
    assert "fixture-secret" not in result

    def run(op, ok=True):
        args = [cli, "run", op, "--project-dir", "sqs", *TARGET]
        execution = f"job-{op}"
        # Use the other installation for drift and removal.
        workspace = setup if op in ("drift", "destroy-preview", "destroy") else job
        output = execute(args, workspace, dict(env, EXECUTION_ID=execution), ok=ok)
        assert "fixture-secret" not in output
        if not ok:
            assert MARKER not in output
            return output
        # Check real worker output through the installed terminal-result reader.
        marker["trigger_id"] = execution
        marker["steps"][-1]["output"] = output
        (job / "xe_result.json").write_text(json.dumps(marker))
        checked = execute(
            [cli, "collect", op, *TARGET, "--trigger-id", execution, "--result", "xe_result.json"],
            job,
            env,
        )
        assert report(checked) == report(output)
        return report(checked)

    def checkpoint():
        return s3.get_object(Bucket="pulumistate", Key="trial/.pulumi/stacks/openci-sqs/fixture.json")[
            "Body"
        ].read()

    denied.add("Decrypt")
    assert "failed" in run("preview", ok=False)
    denied.remove("Decrypt")
    assert run("drift")["outcome"] == "clean"
    assert run("preview")["changes"]["create"] > 0
    denied.clear()
    url = run(decode(orders[2])["PULUMI_OPERATION"])["queue_url"]
    assert sqs.list_queues()["QueueUrls"] == [url]
    assert sqs.list_queue_tags(QueueUrl=url)["Tags"]["Purpose"] == "openci-pulumi-test"
    assert set(run("preview")["changes"]) == {"same"}
    assert run("up")["queue_url"] == url
    assert sqs.list_queues()["QueueUrls"] == [url]
    state = checkpoint()
    assert run("drift")["outcome"] == "clean"
    sqs.tag_queue(QueueUrl=url, Tags={"Purpose": "edited"})
    assert run("drift")["outcome"] == "drift_detected"
    assert sqs.list_queue_tags(QueueUrl=url)["Tags"]["Purpose"] == "edited"
    denied.add("GetQueueAttributes")
    assert "access denied" in run("drift", ok=False)
    denied.clear()
    assert run("destroy-preview")["changes"]["delete"] > 0
    assert sqs.list_queues()["QueueUrls"] == [url]
    assert checkpoint() == state
    # A normal preview/update uses recorded state. Neither repairs the edited tag.
    assert set(run("preview")["changes"]) == {"same"}
    assert "Queue Purpose tag not verified" in run("up", ok=False)
    assert sqs.list_queue_tags(QueueUrl=url)["Tags"]["Purpose"] == "edited"
    removed = run("destroy")
    assert (removed["pre_count"], removed["post_count"], removed["absent"]) == (1, 0, True)
    assert not sqs.list_queues().get("QueueUrls")
    assert run("destroy-preview")["changes"] == {}
    assert any(method == "PUT" and "/locks/" in path for method, path, _ in requests)
    assert any(method == "DELETE" and "/locks/" in path for method, path, _ in requests)
    assert any(action == "Decrypt" for _, _, action in requests)


def operation(trial, stack, op, *, ok=True, region=REGION):
    args = [
        ".runtime/bin/openci-pulumi",
        "run",
        op,
        "--project-dir",
        "sqs",
        "--stack",
        stack,
        "--region",
        region,
        "--backend",
        BACKEND,
        "--account",
        ACCOUNT,
    ]
    if op == "init":
        args.extend(["--secrets-provider", trial.key])
    output = execute(args, trial.setup, trial.env, ok=ok)
    assert "fixture denied" not in output and "private-host" not in output
    if not ok:
        assert MARKER not in output and "CONFIG0_DESTROY_" not in output
        return output
    return report(output)


def test_lock_and_access_diagnostics(trial):
    stack = "locked"
    assert "stack not found" in operation(trial, stack, "preview", ok=False)
    operation(trial, stack, "init")
    lock = f"trial/.pulumi/locks/organization/openci-sqs/{stack}/busy.json"
    body = json.dumps(
        {
            "pid": 1,
            "username": "private-user",
            "hostname": "private-host",
            "timestamp": "2026-12-28T00:00:00Z",
        }
    ).encode()
    trial.s3.put_object(Bucket="pulumistate", Key=lock, Body=body)
    start = len(trial.requests)
    try:
        assert "stack locked" in operation(trial, stack, "up", ok=False)
        assert trial.s3.get_object(Bucket="pulumistate", Key=lock)["Body"].read() == body
        assert not any(action == "CreateQueue" for _, _, action in trial.requests[start:])
    finally:
        trial.s3.delete_object(Bucket="pulumistate", Key=lock)
    trial.denied.add("CreateQueue")
    try:
        assert "access denied" in operation(trial, stack, "up", ok=False)
    finally:
        trial.denied.remove("CreateQueue")
    assert sum(action == "CreateQueue" for _, _, action in trial.requests[start:]) == 1


@pytest.mark.parametrize("finish_update", [False, True])
def test_partial_queue_recovery(trial, finish_update):
    stack = "partial-update" if finish_update else "partial-remove"
    name = f"openci-pulumi-{stack}"
    operation(trial, stack, "init")
    assert operation(trial, stack, "preview")["changes"]["create"] > 0
    start = len(trial.requests)
    trial.denied.add("GetQueueAttributes")
    try:
        failure = operation(trial, stack, "up", ok=False)
    finally:
        trial.denied.remove("GetQueueAttributes")
    url = trial.sqs.get_queue_url(QueueName=name)["QueueUrl"]

    def checkpoint_queue():
        state = trial.s3.get_object(
            Bucket="pulumistate", Key=f"trial/.pulumi/stacks/openci-sqs/{stack}.json"
        )
        deployment = json.loads(state["Body"].read())["checkpoint"]["latest"]
        (resource,) = [r for r in deployment["resources"] if r["type"] == "aws:sqs/queue:Queue"]
        return resource

    queue = checkpoint_queue()
    assert queue["id"] == url and queue["initErrors"] and queue["outputs"]["arn"] is None
    assert "access denied" in failure
    assert "Queue in state" in operation(trial, stack, "destroy", region="us-west-2", ok=False)
    assert not any(action == "DeleteQueue" for _, _, action in trial.requests[start:])
    assert operation(trial, stack, "preview")["changes"]["update"] > 0
    assert operation(trial, stack, "drift")["outcome"] in ("clean", "drift_detected")
    assert checkpoint_queue() == queue
    if finish_update:
        applied = operation(trial, stack, "up")
        assert applied["queue_url"] == url and applied["Purpose"] == "openci-pulumi-test"
        completed = checkpoint_queue()
        assert not completed.get("initErrors")
        assert completed["outputs"]["arn"] == f"arn:aws:sqs:{REGION}:{ACCOUNT}:{name}"
    assert operation(trial, stack, "destroy-preview")["changes"]["delete"] > 0
    assert trial.sqs.get_queue_url(QueueName=name)["QueueUrl"] == url
    removed = operation(trial, stack, "destroy")
    assert (removed["pre_count"], removed["post_count"], removed["absent"]) == (1, 0, True)
    assert url not in trial.sqs.list_queues().get("QueueUrls", [])
    actions = [action for _, _, action in trial.requests[start:]]
    assert actions.count("CreateQueue") == actions.count("DeleteQueue") == 1
