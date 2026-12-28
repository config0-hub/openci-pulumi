import json
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from openci_pulumi import cli, results, runner
from openci_pulumi.bootstrap import SDK_ARCHIVE, archive
from openci_pulumi.results import Failure

TARGET = {"operation": "destroy", "stack": "trial", "queue": "openci-pulumi-trial"}
URL = "https://sqs.us-east-1.amazonaws.com/123456789012/openci-pulumi-trial"
EVENT = {"summaryEvent": {"isPreview": False, "maybeCorrupt": False, "resourceChanges": {"delete": 2}}}
STREAM = json.dumps(EVENT) + '\n{"cancelEvent":{}}\n'


def marker():
    report = dict(
        TARGET,
        execution_id="id",
        outcome="destroyed",
        pre_count=1,
        post_count=0,
        changes={"delete": 2},
        absent=True,
    )
    output = (
        "CONFIG0_DESTROY_PRE_STATE_COUNT=1\nCONFIG0_DESTROY_POST_STATE_COUNT=0\n"
        + results.MARKER
        + json.dumps(report)
        + "\n"
    )
    steps = [
        {
            "step_name": f"step-{n}",
            "status": "succeeded",
            "exit_code": 0,
            "output": output if n == 2 else "",
        }
        for n in range(3)
    ]
    return {"trigger_id": "id", "status": "succeeded", "steps": steps}


def test_destroy_result():
    assert results.collect(marker(), TARGET, "id")["pre_count"] == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "ok"},
        {"status": "failed", "steps": [], "error": "codebuild_failed_without_result"},
        {"trigger_id": "other"},
        {"steps": []},
        {"status": "submitted"},
    ],
)
def test_missing_authority(patch):
    with pytest.raises(Failure):
        results.collect(marker() | patch, TARGET, "id")


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "failed"},
        {"exit_code": 1},
        {"exit_code": False},
        {"output": ""},
        {"output": "success"},
        {"step_name": "step-3"},
    ],
)
def test_failed_steps(patch):
    result = marker()
    result["steps"][-1].update(patch)
    with pytest.raises(Failure):
        results.collect(result, TARGET, "id")


@pytest.mark.parametrize(
    "old,new",
    [
        ("STATE_COUNT=0", "STATE_COUNT=1"),
        ("POST_STATE", "MISSING"),
        ("trial", "other"),
        ('"absent": true', '"absent": false'),
        ('"execution_id": "id"', '"execution_id": "wrong"'),
        ("destroyed", "pending"),
        ("PRE_STATE_COUNT=1", "PRE_STATE_COUNT=1\nCONFIG0_DESTROY_PRE_STATE_COUNT=1"),
    ],
)
def test_inconsistent_reports(old, new):
    result = marker()
    step = result["steps"][-1]
    step["output"] = step["output"].replace(old, new)
    with pytest.raises(Failure):
        results.collect(result, TARGET, "id")


def test_missing_result_file(tmp_path):
    assert (
        cli.main(
            [
                "collect",
                "up",
                "--region",
                "us-east-1",
                "--account",
                "123456789012",
                "--stack",
                "test",
                "--backend",
                "s3://bucket/test",
                "--trigger-id",
                "id",
                "--result",
                str(tmp_path / "missing.json"),
            ]
        )
        == 1
    )


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '{"cancelEvent":{}}',
        STREAM + STREAM,
        STREAM.replace("false", "true"),
        STREAM + '{"resOpFailedEvent":{}}',
        STREAM + '{"diagnosticEvent":{"severity":"error"}}',
    ],
)
def test_ambiguous_mutations(raw):
    with pytest.raises(Failure):
        results.mutation(raw)


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"duration": 0},
        {"duration": 1, "changeSummary": {"same": 1}},
        {"duration": 1, "diagnostics": [{"severity": "error"}]},
    ],
)
def test_incomplete_preview(result):
    with pytest.raises(Failure):
        results.preview(json.dumps(result))


def test_failed_read_is_not_absence():
    sqs = Mock()
    sqs.get_queue_url.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetQueueUrl")
    with pytest.raises(ClientError):
        runner.queue_url(sqs, TARGET["queue"])


@pytest.mark.parametrize(
    "op,remaining,live",
    [
        ("destroy", True, False),
        ("destroy", False, True),
        ("up", True, True),
        ("up", False, False),
    ],
)
def test_mutation_verification_failure(op, remaining, live, monkeypatch):
    pulumi = Mock(target=dict(TARGET, operation=op))
    pulumi.select.return_value = [{"id": URL}]
    pulumi.command.return_value = STREAM
    pulumi.state.return_value = [{"id": URL}] if remaining else []
    sqs = Mock()
    sqs.list_queue_tags.return_value = {"Tags": {"Purpose": "wrong"}}
    monkeypatch.setattr(runner, "queue_url", Mock(side_effect=[URL, URL if live else None]))
    with pytest.raises(Failure):
        runner.operate(pulumi, sqs, None)
    pulumi.command.assert_called_once()


def test_unmanaged_collision():
    pulumi = Mock(target=dict(TARGET, operation="up"))
    pulumi.select.return_value = []
    sqs = Mock()
    sqs.get_queue_url.return_value = {"QueueUrl": URL}
    with pytest.raises(Failure):
        runner.operate(pulumi, sqs, None)
    pulumi.command.assert_not_called()


def test_archive_digest(tmp_path):
    (tmp_path / SDK_ARCHIVE.split("/")[-1]).write_bytes(b"truncated")
    with pytest.raises(ValueError, match="SHA256"):
        archive(SDK_ARCHIVE, tmp_path)


def test_no_retry_after_ambiguous_update(monkeypatch):
    pulumi = Mock(target=dict(TARGET, operation="up"))
    pulumi.select.return_value = []
    pulumi.command.side_effect = Failure("interrupted")
    monkeypatch.setattr(runner, "queue_url", Mock(return_value=None))
    with pytest.raises(Failure, match="interrupted"):
        runner.operate(pulumi, Mock(), None)
    pulumi.command.assert_called_once_with("up", "--yes", "--skip-preview", "--stack", "trial", "--json")


def test_rejects_cloud_or_wrong_credentials(monkeypatch):
    session = Mock()
    monkeypatch.setattr(runner.boto3, "Session", session)
    args = [
        "run",
        "preview",
        "--project-dir",
        "sqs",
        "--stack",
        "trial",
        "--account",
        "123456789012",
        "--region",
        "us-east-1",
        "--backend",
    ]
    assert cli.main([*args, "https://api.pulumi.com"]) == 1
    session.assert_not_called()
    session.return_value.client.return_value.get_caller_identity.return_value = {
        "Account": "999999999999"
    }
    assert cli.main([*args, "s3://state/pulumi"]) == 1
    session.return_value.client.assert_called_once_with("sts")


def test_state_rejects_foreign_or_pending_resources(tmp_path):
    pulumi = runner.Pulumi(tmp_path, dict(TARGET, backend="file:///fixture", region="us-east-1"))
    deployment = {"manifest": {"version": "v3.225.1"}, "resources": [{"type": "aws:s3/bucket:Bucket"}]}
    pulumi.command = Mock(return_value=json.dumps({"version": 3, "deployment": deployment}))
    with pytest.raises(Failure):
        pulumi.state()
    deployment.update(resources=[], pending_operations=[{"type": "creating"}])
    pulumi.command.return_value = json.dumps({"version": 3, "deployment": deployment})
    with pytest.raises(Failure):
        pulumi.state()


ARN = "arn:aws:sqs:us-east-1:123456789012:openci-pulumi-trial"


def exported_queue(tmp_path, *, url=URL, arn=None, region="us-east-1", errors=("read failed",)):
    target = dict(TARGET, backend="file:///fixture", account="123456789012", region="us-east-1")
    pulumi = runner.Pulumi(tmp_path, target)
    resource = {
        "custom": True,
        "type": results.QUEUE,
        "id": url,
        "initErrors": errors,
        "outputs": {"region": region, "arn": arn},
    }
    deployment = {"manifest": {"version": "v3.225.1"}, "resources": [resource]}
    pulumi.command = Mock(return_value=json.dumps({"version": 3, "deployment": deployment}))
    return pulumi


def test_partial_queue_identity(tmp_path):
    assert exported_queue(tmp_path).state()[0]["id"] == URL
    assert exported_queue(tmp_path, arn=ARN, errors=[]).state()[0]["id"] == URL


@pytest.mark.parametrize(
    "changes",
    [
        {"url": URL.replace("123456789012", "999999999999")},
        {"url": URL.replace("us-east-1", "us-west-2")},
        {"url": URL.replace("sqs.", "user@sqs.")},
        {"url": URL + "-other"},
        {"url": "not-a-url/123456789012/openci-pulumi-trial"},
        {"url": "https://example.invalid/path?queue=/123456789012/openci-pulumi-trial"},
        {"region": "us-west-2"},
        {"region": None},
        {"errors": []},
        {"arn": ARN.replace("123456789012", "999999999999")},
        {"arn": ARN.replace("us-east-1", "us-west-2")},
        {"arn": ARN + "-other"},
        {"arn": ARN.replace("arn:aws:", "arn::")},
        {"arn": ""},
    ],
)
def test_unproven_queue_identity_blocks_mutation(tmp_path, changes):
    pulumi = exported_queue(tmp_path, **changes)
    pulumi.select = Mock(side_effect=lambda _: pulumi.state())
    sqs = Mock()
    with pytest.raises(Failure, match="Queue in state"):
        runner.operate(pulumi, sqs, None)
    pulumi.command.assert_called_once_with("stack", "export", "--stack", "trial")
    sqs.get_queue_url.assert_not_called()


@pytest.mark.parametrize(
    "stderr,stdout,reason",
    [
        ("the stack is currently locked by 1 lock(s). private-user@host", "", "stack locked"),
        ("error: no stack named 'private-name' found", "", "stack not found"),
        ("error: AccessDeniedException: private-key", "", "access denied"),
        (
            "",
            '{"diagnosticEvent":{"severity":"error","message":"AccessDenied: private-role"}}',
            "access denied",
        ),
        (
            "",
            '{"diagnostics":[{"severity":"error","message":"AccessDenied: private-role"}]}',
            "access denied",
        ),
        ("other private-error", '{"old":{"initErrors":["AccessDenied"]}}', None),
    ],
)
def test_safe_pulumi_failure(tmp_path, monkeypatch, stderr, stdout, reason):
    run = Mock(return_value=Mock(returncode=255, stdout=stdout, stderr=stderr))
    monkeypatch.setattr(runner.subprocess, "run", run)
    pulumi = runner.Pulumi(tmp_path, dict(TARGET, backend="file:///fixture", region="us-east-1"))
    with pytest.raises(Failure) as failed:
        pulumi.command("up", "--yes", "--skip-preview", "--json")
    assert str(failed.value) == "pulumi up exited 255" + (f" ({reason})" if reason else "")
    run.assert_called_once()


@pytest.mark.parametrize(
    "code,reason", [("AccessDenied", "access denied"), ("private-code", "ClientError")]
)
def test_safe_aws_failure(monkeypatch, capsys, code, reason):
    error = ClientError({"Error": {"Code": code, "Message": "private-message"}}, "GetQueueUrl")
    run = Mock(side_effect=error)
    monkeypatch.setattr(cli, "run", run)
    assert (
        cli.main(
            [
                "run",
                "preview",
                "--project-dir",
                "sqs",
                "--region",
                "us-east-1",
                "--account",
                "123456789012",
                "--stack",
                "trial",
                "--backend",
                "s3://state/pulumi",
            ]
        )
        == 1
    )
    output = capsys.readouterr()
    assert reason in output.err and "private" not in output.err and not output.out
    run.assert_called_once()
