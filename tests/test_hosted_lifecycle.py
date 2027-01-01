"""Run both PR projects from actual encrypted CodeBuild ZIPs on loopback."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import boto3
import pytest
import yaml

from openci_pulumi.hosted import engine, transport
from tests.hosted_harness import FOLDER, OTHER, REGION
from tests.test_offline import execute


@pytest.mark.integration
def test_installed_pipeline(host, aws, monkeypatch):
    h = host
    endpoint, denied, requests = aws
    setup, controller = h.tmp / "setup", h.tmp / "controller"
    with ZipFile("dist/hosted.zip") as archive:
        archive.extractall(controller)
    (controller / "sops").chmod(0o755)
    with ZipFile(controller / "source.zip") as archive:
        archive.extractall(setup)
    env = dict(
        PATH=f"{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin",
        HOME=str(h.tmp),
        TMPDIR=str(h.tmp),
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
    for key, value in env.items():
        if key not in ("AWS_ENDPOINT_URL", "PATH"):
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("AWS_ENDPOINT_URL_KMS", endpoint)
    monkeypatch.setenv("LAMBDA_TASK_ROOT", str(controller))
    session = boto3.Session(region_name=REGION)
    s3, kms, sqs, ssm = (session.client(s, endpoint_url=endpoint) for s in ("s3", "kms", "sqs", "ssm"))
    s3.create_bucket(Bucket="pulumistate")
    kms.create_alias(AliasName="alias/hosted", TargetKeyId=kms.create_key()["KeyMetadata"]["KeyId"])
    monkeypatch.setenv("OPENCI_PULUMI_KMS_KEY", kms.create_key()["KeyMetadata"]["Arn"])
    monkeypatch.setattr(transport, "seal", engine.seal)

    def client(service, **kwargs):
        if service == "sts":
            return session.client(service, endpoint_url=endpoint, **kwargs)
        return h.aws(service, **kwargs)

    monkeypatch.setattr(boto3, "client", client)
    execute(["python3", "-I", "bootstrap.py"], setup, env)
    for folder, target in h.settings["targets"].items():
        root = setup / target["prefix"]
        root.mkdir()
        shutil.copyfile(Path(folder) / "Pulumi.yaml", root / "Pulumi.yaml")
        backend = f"s3://pulumistate/{target['prefix']}?region={REGION}&awssdk=v2"
        execute(
            [
                setup / ".runtime/bin/pulumi",
                "stack",
                "init",
                target["stack"],
                "--non-interactive",
                "--secrets-provider",
                f"awskms://alias/hosted?region={REGION}&endpoint={endpoint}",
            ],
            root,
            dict(
                env,
                PULUMI_HOME=str(setup / ".runtime/home"),
                PULUMI_BACKEND_URL=backend,
                PULUMI_SKIP_UPDATE_CHECK="true",
            ),
        )

    def unseal(blob):
        assert b"import pulumi" not in blob
        output = subprocess.run(
            [
                controller / "sops",
                "--decrypt",
                "--input-type",
                "json",
                "--output-type",
                "json",
                "/dev/stdin",
            ],
            input=blob,
            env=env,
            capture_output=True,
            timeout=30,
            check=True,
        )
        return json.loads(output.stdout)

    unexpected = set()

    def run_package(root, session_env, command, trigger):
        job = json.loads(session_env["OPENCI_PULUMI_JOB"])
        read = job["action"] not in ("apply", "destroy")
        role = h.settings["roles"]["preview" if read else "execute"].split("/")[-1]
        assert job["session_arn"].endswith(f"/{role}/{trigger}")
        start = len(requests)
        syntax_error = job["files"]["__main__.py"] == "if canary-private"
        output = execute(
            ["/bin/sh", "-c", command],
            root,
            dict(env, **session_env, TRIGGER_ID=trigger, PYTHONPATH="/opt/engine"),
            ok=not syntax_error,
        )
        assert session_env["AWS_SESSION_TOKEN"] not in output and "canary-private" not in output
        demo = Path("infra/demo-roles.yaml").read_text()
        for method, path, action in requests[start:]:
            if action and ":" + action not in demo:
                unexpected.add((job["action"], action))
            if "/.pulumi/" in path:
                assert job["identity"] + "/.pulumi/" in path
                if read and method not in ("GET", "HEAD") and "/.pulumi/locks/" not in path:
                    unexpected.add((job["action"], method, path))
        shutil.rmtree(root)
        return int(syntax_error), output

    h.unseal = unseal
    h.execute = run_package
    h.pipeline = yaml.safe_load(Path(".openci_pulumi/pipelines/demo.yaml").read_text())
    entry = FOLDER + "/__main__.py"
    h.overrides[entry] = "if canary-private"
    h.run("pulumi plan " + FOLDER, "failed")
    assert "syntax" in h.comments[-1] and "__main__.py" in h.comments[-1]
    assert h.row["reason"] != "Pulumi job failed"
    h.overrides[entry] = (
        Path(entry).read_text() + '\npulumi.export("private",pulumi.Output.secret("canary-private"))\n'
    )
    writes = {
        "CreateQueue",
        "DeleteQueue",
        "PutParameter",
        "DeleteParameter",
        "TagQueue",
        "SetQueueAttributes",
    }
    denied.update(writes)
    h.run("pulumi plan pipeline demo")
    assert "aws:sqs/queue:Queue" in h.comments[-1] and "aws:ssm/parameter:Parameter" in h.comments[-1]
    assert not sqs.list_queues().get("QueueUrls")
    assert not ssm.describe_parameters()["Parameters"]

    def confirm(action, index, folder):
        h.run(f"pulumi {action} pipeline demo step {index}")
        denied.clear()
        completed = h.run(f"pulumi {action} confirm " + h.token())
        denied.update(writes)
        assert completed["jobs"] == [folder]

    confirm("apply", 1, FOLDER)
    url = sqs.list_queues()["QueueUrls"][0]
    assert not ssm.describe_parameters()["Parameters"]
    h.now += 2
    h.run("pulumi plan pipeline demo")
    confirm("apply", 2, OTHER)
    assert ssm.get_parameter(Name="/openci-pulumi/settings")["Parameter"]["Value"] == "demo"
    h.run("pulumi report pipeline demo")
    assert h.comments[-1].count("1 managed in") == 2
    assert h.run("pulumi drift pipeline demo")["drift_detected"] is False
    denied.clear()
    sqs.tag_queue(QueueUrl=url, Tags={"Purpose": "manual"})
    denied.update(writes)
    assert h.run("pulumi drift pipeline demo")["drift_detected"] is True
    h.run("pulumi plan --destroy pipeline demo")
    confirm("destroy", 1, OTHER)
    assert sqs.list_queues()["QueueUrls"] == [url]
    assert not ssm.describe_parameters()["Parameters"]
    h.now += 2
    h.run("pulumi plan --destroy pipeline demo")
    confirm("destroy", 2, FOLDER)
    assert not sqs.list_queues().get("QueueUrls")
    for target in h.settings["targets"].values():
        prefix = target["prefix"] + "/.pulumi/"
        key = prefix + f"stacks/{target['project']}/{target['stack']}.json"
        assert not json.loads(s3.get_object(Bucket="pulumistate", Key=key)["Body"].read())["checkpoint"][
            "latest"
        ].get("resources")
        assert any(method == "PUT" and prefix + "locks/" in path for method, path, _ in requests)
    assert "canary-private" not in str([h.db.table.scan(), h.comments, h.edits, h.statuses, h.requests])
    assert not unexpected, sorted(unexpected)
