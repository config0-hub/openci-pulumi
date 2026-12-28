"""Cold source installs, real CLI + plugin, loopback AWS and a proxy that rejects outbound traffic."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from zipfile import ZipFile

import boto3
import pytest
from moto.server import DomainDispatcherApplication, create_backend_app
from werkzeug.serving import make_server

from openci_pulumi.results import MARKER
from tests.test_authoring import INPUTS, decode, load

pytestmark = pytest.mark.integration
ACCOUNT = "123456789012"
REGION = "us-east-1"
BACKEND = "s3://pulumistate/trial?region=us-east-1&awssdk=v2"
TARGET = ["--stack", "fixture", "--region", REGION, "--backend", BACKEND, "--account", ACCOUNT]


@pytest.fixture
def aws():
    app = DomainDispatcherApplication(create_backend_app)
    denied = set()
    requests = []

    def dispatch(env, respond):
        action = env.get("HTTP_X_AMZ_TARGET", "").split(".")[-1]
        requests.append((env["REQUEST_METHOD"], env["PATH_INFO"], action))
        if action in denied:
            respond("403 Forbidden", [("Content-Type", "application/x-amz-json-1.0")])
            return [b'{"__type":"AccessDenied","message":"fixture denied"}']
        return app(env, respond)

    server = make_server("127.0.0.1", 0, dispatch, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", denied, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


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


def test_installed_lifecycle(tmp_path, aws):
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
    assert "pulumi refresh exited" in run("drift", ok=False)
    denied.clear()
    assert run("destroy-preview")["changes"]["delete"] > 0
    assert sqs.list_queues()["QueueUrls"] == [url]
    assert checkpoint() == state
    removed = run("destroy")
    assert (removed["pre_count"], removed["post_count"], removed["absent"]) == (1, 0, True)
    assert not sqs.list_queues().get("QueueUrls")
    assert run("destroy-preview")["changes"] == {}
    assert any(method == "PUT" and "/locks/" in path for method, path, _ in requests)
    assert any(method == "DELETE" and "/locks/" in path for method, path, _ in requests)
    assert any(action == "Decrypt" for _, _, action in requests)
