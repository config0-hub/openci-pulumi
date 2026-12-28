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
