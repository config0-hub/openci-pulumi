"""PR workflow tests with signed comments, Moto and a fake engine."""

import base64
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event

import pytest
import yaml
from botocore.exceptions import ClientError

from openci_pulumi.hosted import github, ingress, transport, worker, workflow
from openci_pulumi.hosted.registry import Registry, folder_key, run_id_for
from openci_pulumi.results import Failure
from tests.hosted_harness import ACCOUNT, FOLDER, IDENTITY, OTHER, REGION, ROLE


def test_api_and_pr_lifecycle(host):
    h = host
    first = h.run(h.api())
    assert first["status_rank"] == 2 and first["expire_ttl"] - first["created_at"] == 90 * 86400
    assert not h.comments
    assert h.accept(h.api()) == {"created": False, "run_id": first["run_id"]}
    assert ingress.handler(h.api(commit_hash="f" * 40), None)["statusCode"] == 409
    h.run("pulumi apply " + FOLDER, "failed")
    assert "pulumi plan " + FOLDER in h.comments[-1]
    plan = h.run("pulumi plan pipeline demo")
    assert "update 1" in h.comments[-1] and OTHER in h.comments[-1]
    assert "recorded state" in h.comments[-1] and "no saved plan" in h.comments[-1]
    intent = h.run("pulumi apply pipeline demo step 1")
    assert "no saved plan" in h.comments[-1]
    token = h.token()
    record = h.db.get("intent#" + token)
    assert record["source_run_id"] == plan["run_id"] and record["used"] is False
    assert record["pipeline_sha256"] == github.digest([[FOLDER], [OTHER]])
    assert intent["pipeline_step"] == 1 and intent["command_comment_id"] == 3
    confirmed = h.run("pulumi apply confirm " + token)
    assert h.now >= 15 and "step 2" in h.shown()
    assert confirmed["step_index"] == 1 and "pipeline_step" not in confirmed
    assert h.db.get("intent#" + token)["used"] is True
    h.run("pulumi apply confirm " + token, "failed")
    assert "already used" in h.comments[-1] and "resubmit" in h.comments[-1]
    h.run(h.api("report"))
    drift = h.run(h.api("drift"))
    assert h.row["drift_detected"] and drift["drift_detected"]
    assert h.assumes.count(h.settings["roles"]["execute"]) == 1
    listed = h.db.table.query(
        IndexName="repo_created",
        KeyConditionExpression="gsi1pk = :pk",
        ExpressionAttributeValues={":pk": "repo#demo"},
    )["Items"]
    assert any(r["run_id"] == confirmed["run_id"] for r in listed)
    exposed = str([h.db.table.scan(), h.comments, h.edits, h.statuses, h.requests, h.result])
    for secret in ("sensitive-output", "private", h.settings["webhook_secret"]):
        assert secret not in exposed


@pytest.mark.parametrize("delete_meta", [True, False])
def test_expired_api_key_never_reuses_folder_evidence(host, delete_meta):
    first = host.run(host.api("drift"))
    old_folder = host.row
    host.now += 93 * 86400
    if delete_meta:
        host.db.table.delete_item(Key={"pk": first["pk"], "sk": "meta"})
    host.source_sha = "c" * 40
    request = host.api("drift", commit_hash=host.source_sha)
    second = host.run(request)
    assert second["run_id"] != first["run_id"]
    assert host.row["execution_id"] != old_folder["execution_id"]
    assert host.row["commit_hash"] == second["commit_hash"] == host.source_sha
    assert host.db.get(first["pk"], folder_key(FOLDER)) == old_folder
    assert host.accept(request) == {"created": False, "run_id": second["run_id"]}
    assert ingress.handler(host.api("drift"), None)["statusCode"] == 409
    assert len(host.requests) == 2


def test_legacy_api_meta_is_idempotent_until_expiry(host):
    event = host.api("plan")
    key, request = ingress.api(event, host.settings, event["body"])
    run_id = run_id_for(host.settings, "api", key)
    host.db.put(
        dict(
            pk="run#" + run_id,
            sk="meta",
            run_id=run_id,
            fingerprint=github.digest(request),
            status="accepted",
        )
    )
    assert host.accept(event) == {"created": False, "run_id": run_id}
    assert ingress.handler(host.api(commit_hash="c" * 40), None)["statusCode"] == 409
    host.now += 93 * 86400
    fresh = host.accept(event)
    assert fresh["created"] and fresh["run_id"] != run_id


def test_ingress_refusals(host):
    def status(event):
        return ingress.handler(event, None)["statusCode"]

    assert status(host.api("apply")) == 400
    assert status(host.api(trigger_id="other")) == 403
    assert status(host.api(folders=["../bad"])) == 400
    assert status(host.api(folders=["unregistered"])) == 403
    assert status(host.api(role_arn=ROLE)) == 400
    assert status(dict(host.api(), requestContext={})) == 403
    event = host.hook("pulumi plan " + FOLDER)
    assert status(dict(event, body=base64.b64encode(b"{}").decode())) == 403
    assert status(host.hook("pulumi plan x\npulumi apply x")) == 200
    assert status(host.hook("pulumi apply confirm arbitrary")) == 200
    host.settings["operators"] = []
    assert status(event) == 403
    assert not host.outer


@pytest.mark.parametrize(
    "body",
    [
        "pulumi",
        "pulumi ",
        "pulumi aply x",
        "pulumi plan",
        "pulumi apply a,b",
        "pulumi plan examples/messages\n",
        "pulumi destroy confirm private-value",
    ],
)
def test_invalid_command_replies_once_without_starting(host, body):
    event = host.hook(body)
    for _ in range(2):
        result = ingress.handler(event, None)
        assert result["statusCode"] == 200
        assert json.loads(result["body"])["reason"] == "invalid_command"
    (reply,) = host.comments
    assert "pulumi plan" in reply and "pipeline" in reply and "confirm" in reply
    assert "private-value" not in reply and "newline" in reply
    assert not host.outer and not host.assumes and not host.requests
    assert not any("run_id" in row for row in host.db.table.scan()["Items"])


def test_closed_pr_replay_never_consumes_confirmation(host):
    two_targets(host)
    token = host.token()
    event = host.hook("pulumi apply confirm " + token)
    host.pr_state = "closed"
    for _ in range(2):
        result = ingress.handler(event, None)
        assert result["statusCode"] == 200
        assert json.loads(result["body"])["reason"] == "pull_request_not_open"
    assert len(host.comments) == 4 and "closed" in host.comments[-1]
    host.pr_state = "open"
    assert ingress.handler(event, None)["statusCode"] == 409
    assert not host.db.get("intent#" + token)["used"]
    assert len(host.outer) == 2 and not host.mutations


def test_no_rejection_after_accepted_delivery(host):
    event = host.hook("pulumi plan " + FOLDER)
    host.run(event)
    host.pr_state = "closed"
    ingress.handler(event, None)
    assert len(host.comments) == 2


def test_comment_created_while_closed_is_ignored_after_reopen(host):
    event = host.hook("pulumi plan " + FOLDER)
    data = json.loads(base64.b64decode(event["body"]))
    data["issue"]["state"] = "closed"
    result = ingress.handler(resign(event, data), None)
    assert json.loads(result["body"])["reason"] == "pull_request_not_open"
    assert len(host.comments) == 1 and not host.outer


def resign(event, data):
    raw = json.dumps(data).encode()
    signature = "sha256=" + hmac.digest(b"s" * 32, raw, "sha256").hex()
    headers = {**event["headers"], "X-Hub-Signature-256": signature}
    return dict(event, headers=headers, body=base64.b64encode(raw).decode())


def test_feedback_requires_trusted_delivery(host):
    for state in ("open", "closed"):
        host.pr_state = state
        event = host.hook("pulumi aply x")
        assert ingress.handler(dict(event, headers={}), None)["statusCode"] == 403
        for field, change in (
            ("sender", {"login": "other"}),
            ("repository", {"full_name": "other/repo"}),
            ("comment", {"created_at": "2000-01-01T00:00:00Z"}),
        ):
            data = json.loads(base64.b64decode(event["body"]))
            data[field].update(change)
            changed = resign(event, data)
            assert ingress.handler(changed, None)["statusCode"] in (400, 403)
        host.permission = "read"
        assert ingress.handler(event, None)["statusCode"] == 400
        host.permission = "write"
        host.fork = True
        assert ingress.handler(event, None)["statusCode"] == 400
        host.fork = False
        host.settings["operators"] = []
        assert ingress.handler(event, None)["statusCode"] == 403
        host.settings["operators"] = ["ci-service"]
    assert not host.comments and not host.outer and not host.db.table.scan()["Items"]


def test_ambiguous_help_post_is_not_repeated(host, monkeypatch):
    def lost_response(self, pr, text):
        host.comments.append(text)
        raise OSError("private-value")

    monkeypatch.setattr(github.GitHub, "comment", lost_response)
    event = host.hook("pulumi plan")
    assert ingress.handler(event, None)["statusCode"] == 502
    ingress.handler(event, None)
    assert len(host.comments) == 1 and not host.outer


def test_confirmation_examples_never_consume_a_token(host):
    host.run("pulumi plan --destroy pipeline demo")
    host.run("pulumi destroy pipeline demo")
    token = host.token()
    command = "pulumi destroy confirm " + token
    before = host.comments.copy()
    for sample in (
        "    " + command,
        " " + command,
        "\t" + command,
        "\n" + command,
        "> " + command,
        f"```\n{command}\n```",
        f"`{command}`",
        "example: " + command,
        "pulumiverse",
    ):
        assert ingress.handler(host.hook(sample), None)["statusCode"] == 200
        with pytest.raises(Failure):
            github.command(sample)
    assert host.comments == before
    for suffix in ("\n", "\r\n\r\n", "\nmore text"):
        assert ingress.handler(host.hook(command + suffix), None)["statusCode"] == 200
        assert "newline" in host.comments[-1] and token not in host.comments[-1]
        with pytest.raises(Failure):
            github.command(command + suffix)
    assert not host.db.get("intent#" + token)["used"]
    assert len(host.outer) == 2
    host.run(command)
    assert host.mutations == [("pulumistate/settings", "destroy")]


@pytest.mark.parametrize("action", ["plan", "plan --destroy", "drift", "report"])
def test_read_accepted_before_submission(host, action):
    event = host.hook(f"pulumi {action} {FOLDER}")
    host.run_id = host.accept(event)["run_id"]
    host.step("prepare")
    assert not host.accept(event)["created"]
    run = host.db.get("run#" + host.run_id)
    workflow.acknowledge(host.db, github.GitHub(host.settings), run)
    (notice,) = host.comments
    assert host.run_id in notice and "accepted" in notice and action in notice
    assert not host.requests


@pytest.mark.parametrize(
    "error,label",
    [
        (Failure("pulumi up exited 1"), "Pulumi update failed"),
        (Failure("pulumi preview exited 1 (access denied)"), "access denied"),
        (Failure("private-output"), "Pulumi job failed"),
        (RuntimeError("private-output"), "Pulumi job failed"),
    ],
)
def test_worker_publishes_only_fixed_reasons(monkeypatch, capsys, error, label):
    from openci_pulumi.results import MARKER

    def fail():
        raise error

    monkeypatch.setattr(worker, "run", fail)
    assert worker.main() == 1
    captured = capsys.readouterr()
    assert captured.out == MARKER + json.dumps({"error": label}) + "\n"
    assert not captured.err


@pytest.mark.parametrize("action,seconds,folder", [("apply", 15, FOLDER), ("destroy", 60, OTHER)])
def test_confirmation_notice_once_even_if_response_lost(host, monkeypatch, action, seconds, folder):
    h = host
    h.run("pulumi plan " + ("--destroy " if action == "destroy" else "") + "pipeline demo")
    h.run(f"pulumi {action} pipeline demo step 1")
    token = h.token()
    event = h.hook(f"pulumi {action} confirm {token}")
    h.run_id = h.accept(event)["run_id"]

    def lost_response(self, pr, text):
        h.comments.append(text)
        raise OSError("sensitive-output")

    def refused(self, number, text):
        raise Failure("GitHub request failed")

    before = len(h.comments)
    with monkeypatch.context() as patch:
        patch.setattr(github.GitHub, "comment", lost_response)
        patch.setattr(github.GitHub, "edit", refused)
        assert h.step("prepare")["wait"] == seconds + 1
    assert h.db.get("intent#" + token)["consumer"] == h.run_id
    assert not h.accept(event)["created"] and len(h.requests) == 2
    (notice,) = h.comments[before:]
    assert h.run_id in notice and token not in notice and folder in notice
    assert f"{seconds} seconds" in notice and "stop" in notice and "accepted" in notice
    h.now += seconds + 1
    assert h.step("submit", folder=folder)["pending"]
    h.engine(h.requests[-1])
    for _ in range(2):
        assert not h.step("poll", folder=folder)["pending"]
    h.step("finish")
    h.step("finish")
    assert len(h.comments) == before + 1 and "succeeded" in h.shown(before)
    assert len(h.mutations) == 1 and "sensitive-output" not in str(h.db.table.scan())


@pytest.mark.parametrize(
    "command,phase",
    [
        ("pulumi drift pipeline demo", "prepare"),
        (f"pulumi report {FOLDER}", "prepare"),
        (f"pulumi drift {OTHER},{FOLDER}", "submit"),
        ("pulumi report pipeline demo", "submit"),
        (f"pulumi plan {FOLDER},{OTHER}", "prepare"),
        ("pulumi plan --destroy pipeline demo", "submit"),
    ],
)
def test_moved_head_preserves_read_command(host, command, phase):
    host.run_id = host.accept(host.hook(command))["run_id"]
    if phase == "prepare":
        host.head = "b" * 40
    prepared = host.step("prepare")
    if phase == "submit":
        host.head = "b" * 40
        for folder in prepared["folders"]:
            assert not host.step("submit", folder=folder)["pending"]
    host.step("finish")
    reply = host.comments[-1]
    assert "Head moved" in reply and f"`{command}`" in reply
    if not command.startswith("pulumi plan"):
        assert "pulumi plan" not in reply and "preview" not in reply
    assert not host.requests


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_unresolved_confirmation_after_push_never_suggests_restarting(host, action):
    h = host
    plan = "plan --destroy" if action == "destroy" else "plan"
    h.run(f"pulumi {plan} {FOLDER}")
    h.run(f"pulumi {action} {FOLDER}")
    token = h.token()
    confirm = f"pulumi {action} confirm {token}"
    h.run_id = owner = h.accept(h.hook(confirm))["run_id"]
    h.now += h.step("prepare")["wait"]
    assert h.step("submit", folder=FOLDER)["pending"]
    h.step("abort")

    h.head = h.source_sha = "b" * 40
    other = "apply" if action == "destroy" else "destroy"
    h.run(f"pulumi {other} confirm {token}", "failed")
    assert "Wrong token" in h.comments[-1] and "used" not in h.comments[-1]
    h.run(confirm, "failed")
    assert "already used" in h.comments[-1]

    # The head can also move before Prepare can validate the token.
    h.run_id = h.accept(h.hook(confirm))["run_id"]
    h.head = "c" * 40
    h.step("prepare")
    assert "Head moved" in h.comments[-1] and "used" not in h.comments[-1]
    for reply in h.comments[-2:]:
        assert "Do not resubmit" in reply and "previous run" in reply
        assert "pulumi plan" not in reply and "new confirmation" not in reply
        assert FOLDER not in reply and token not in reply
    assert h.db.get("intent#" + token)["consumer"] == owner
    assert h.db.get("stack#" + IDENTITY)["owner"] == owner
    assert len(h.requests) == 2


def test_moved_head_identifies_correctly_bound_token_only(host):
    h = host
    two_targets(h)
    token = h.token()
    h.head = h.source_sha = "b" * 40
    h.run("pulumi destroy confirm " + token, "failed")
    assert "Wrong token" in h.comments[-1] and "demo" not in h.comments[-1]
    h.run("pulumi apply confirm " + token, "failed")
    assert "Head moved" in h.comments[-1] and "pulumi plan pipeline demo" in h.comments[-1]
    assert not h.db.get("intent#" + token)["used"] and not h.mutations


def test_after_grace_head_recheck(host):
    h = host
    h.run("pulumi plan " + FOLDER)
    h.run("pulumi apply " + FOLDER)
    token = h.token()
    h.run_id = h.accept(h.hook("pulumi apply confirm " + token))["run_id"]
    prepared = h.step("prepare")
    assert prepared["wait"] >= 15
    h.now += prepared["wait"]
    h.head = "b" * 40
    h.approved = False
    assert not h.step("submit", folder=FOLDER)["pending"]
    h.step("finish")
    assert h.db.get("run#" + h.run_id)["status"] == "failed"
    assert h.db.get("intent#" + token)["used"] is True
    assert "Head moved" in h.shown() and "pulumi plan " + FOLDER in h.shown()
    assert not h.mutations


def test_gates(host):
    h = host
    h.run("pulumi plan pipeline demo")
    h.approved = False
    h.run("pulumi apply pipeline demo", "failed")
    assert "reviewer" in h.comments[-1] and "locks" not in h.comments[-1]
    h.approved = True
    h.settings["enable_apply"] = False
    h.run("pulumi apply pipeline demo", "failed")
    assert "enable_apply" in h.comments[-1] and "locks" not in h.comments[-1]
    h.settings["enable_apply"] = True
    h.run("pulumi apply pipeline demo")
    token = h.token()
    h.run("pulumi destroy confirm " + token, "failed")
    h.overrides[FOLDER + "/__main__.py"] = "raise RuntimeError()"
    h.run("pulumi apply confirm " + token, "failed")
    h.overrides.clear()
    h.now += 610
    h.run("pulumi apply confirm " + token, "failed")
    assert "expired" in h.comments[-1] and "pulumi apply pipeline demo step 1" in h.comments[-1]
    assert not h.db.get("intent#" + token)["used"]


def test_bad_ack(host):
    host.invalid_ack = True
    host.run(host.api(), "infrastructure_error")
    assert host.db.get("stack#" + IDENTITY)["owner"] == host.run_id


def test_corrupt_proof(host):
    h = host
    h.run(h.api())
    step = h.result["steps"][0]
    for bad in [
        {"trigger_id": "other"},
        {"status": "failed"},
        {"error": "leak"},
        {"steps": []},
        {"steps": [dict(step, exit_code=1)]},
        {"steps": [dict(step, output=step["output"] * 2)]},
        {"steps": [dict(step, output=step["output"].replace(ACCOUNT, "111111111111"))]},
    ]:
        with pytest.raises((Failure, ValueError)):
            transport.proof(h.row, dict(h.result, **bad))


def test_two_checkpoint_pipeline_and_reverse_delete(host):
    h = host
    h.pipeline = {"steps": [{"parallel": [{"folder": FOLDER}, {"folder": OTHER}]}]}
    for action, command, expected in [
        ("apply", "pulumi plan pipeline demo", [IDENTITY, "pulumistate/settings"]),
        ("destroy", "pulumi plan --destroy pipeline demo", ["pulumistate/settings", IDENTITY]),
    ]:
        h.run(command)
        first = f"pulumi {action} pipeline demo step 1"
        second = f"pulumi {action} pipeline demo step 2"
        assert first in h.comments[-1]
        folders = [FOLDER, OTHER] if action == "apply" else [OTHER, FOLDER]
        assert h.comments[-1].index(folders[0]) < h.comments[-1].index(folders[1])
        h.run(second, "failed")
        assert first in h.comments[-1] and command not in h.comments[-1]
        h.run(first)
        h.run(f"pulumi {action} confirm " + h.token())
        assert h.mutations[-1] == (expected[0], action)
        assert h.shown().index(command) < h.shown().index(second)
        h.run(second, "failed")
        assert command in h.comments[-1] and first not in h.comments[-1]
        h.now += 2
        h.run(command)
        assert second in h.comments[-1]
        h.run(second)
        h.run(f"pulumi {action} confirm " + h.token())
        assert h.mutations[-1] == (expected[1], action)
    assert len(h.mutations) == 4 and h.now >= 150


def test_supersession_and_target_lock(host):
    h = host
    h.run("pulumi plan " + FOLDER)
    h.run("pulumi apply " + FOLDER)
    old = h.token()
    h.run("pulumi apply " + FOLDER)
    fresh = h.token()
    h.run("pulumi apply confirm " + old, "failed")
    assert "superseded" in h.comments[-1] and "latest" in h.comments[-1]
    h.run_id = h.accept(h.hook("pulumi apply confirm " + fresh))["run_id"]
    assert h.step("prepare")["wait"] >= 15
    owner = h.run_id
    h.run("pulumi plan " + FOLDER, "failed")
    assert "Do not" in h.comments[-1] and "lock" in h.comments[-1]
    assert h.db.get("stack#" + IDENTITY)["owner"] == owner
    assert not h.mutations


def two_targets(h):
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 1")


def test_no_credit_on_terminal_write_failure(host, monkeypatch):
    h = host
    two_targets(h)
    put = Registry.put

    def fault(db, row, **kwargs):
        if row.get("confirm") and row.get("status") == "succeeded":
            raise RuntimeError("terminal write failed")
        put(db, row, **kwargs)

    monkeypatch.setattr(Registry, "put", fault)
    with pytest.raises(RuntimeError):
        h.run("pulumi apply confirm " + h.token())
    before = h.comments.copy()
    h.step("abort")
    assert h.comments == before
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    h.now += 2
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2", "failed")
    h.run("pulumi apply pipeline demo step 1")


def test_replaced_predecessor_invalidates_suffix(host):
    h = host
    two_targets(h)
    h.run("pulumi apply confirm " + h.token())
    h.run("pulumi plan --destroy " + FOLDER)
    h.run("pulumi destroy " + FOLDER)
    h.run("pulumi destroy confirm " + h.token())
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2", "failed")
    h.run("pulumi apply pipeline demo step 1")
    h.run("pulumi apply confirm " + h.token())
    h.now += 2
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2")
    h.run("pulumi apply confirm " + h.token())
    assert h.mutations[-1] == ("pulumistate/settings", "apply")


def test_expired_predecessor_before_replan_requires_restart(host):
    h = host
    two_targets(h)
    prior = h.run("pulumi apply confirm " + h.token())
    h.now += 90 * 86400 + 120
    for key in ("meta", folder_key(FOLDER)):
        assert h.db.get(prior["pk"], key)["expire_ttl"] < workflow.time.time()

    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2", "failed")
    assert len(h.mutations) == 1
    h.run("pulumi apply pipeline demo step 1")
    replacement = h.run("pulumi apply confirm " + h.token())
    h.now += 2
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2")
    completed = h.run("pulumi apply confirm " + h.token())
    assert completed["predecessors"] == [replacement["run_id"]]
    assert h.mutations[-1] == ("pulumistate/settings", "apply")


@pytest.mark.parametrize("key", ["meta", folder_key(FOLDER)], ids=["run", "folder"])
@pytest.mark.parametrize("during_grace", [False, True], ids=["at-consumption", "after-grace"])
def test_predecessor_expiry_blocks_confirmation(host, key, during_grace):
    h = host
    two_targets(h)
    prior = h.run("pulumi apply confirm " + h.token())
    # Normally the run expires first. Isolate the folder deadline as well.
    deadline = prior["expire_ttl"]
    if key != "meta":
        deadline -= 60
        h.db.table.update_item(
            Key={"pk": prior["pk"], "sk": key},
            UpdateExpression="SET expire_ttl = :deadline",
            ExpressionAttributeValues={":deadline": deadline},
        )
    h.now += deadline - int(workflow.time.time()) - 8
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2")
    token = h.token()
    requests = len(h.requests)
    if not during_grace:
        h.now += 8
    h.run("pulumi apply confirm " + token, "failed")
    assert h.db.get(prior["pk"], key)["expire_ttl"] <= workflow.time.time()
    intent = h.db.get("intent#" + token)
    assert intent["expires_at"] > workflow.time.time()
    assert intent["used"] is during_grace
    assert len(h.requests) == requests
    assert len(h.mutations) == 1


@pytest.mark.parametrize("ttl", [None, "9999999999", Decimal("9999999999.5")])
def test_invalid_predecessor_retention_denies_intent(host, ttl):
    h = host
    two_targets(h)
    prior = h.run("pulumi apply confirm " + h.token())
    if ttl is None:
        del prior["expire_ttl"]
    else:
        prior["expire_ttl"] = ttl
    h.db.table.put_item(Item=prior)
    h.now += 2
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2", "failed")


@pytest.mark.parametrize("stage", ["prepare", "submit"])
def test_config_read_timeout_before_dispatch(host, monkeypatch, stage):
    def timeout(*args):
        raise TimeoutError("private-value")

    host.run_id = host.accept(host.hook("pulumi drift " + FOLDER))["run_id"]
    if stage == "submit":
        host.step("prepare")
    monkeypatch.setattr(github.GitHub, "file", timeout)
    if stage == "prepare":
        host.step("prepare")
    else:
        host.step("submit", folder=FOLDER)
    host.step("finish")
    run = host.db.get("run#" + host.run_id)
    assert run["status"] == "infrastructure_error" and not host.requests
    assert "owner" not in (host.db.get("stack#" + IDENTITY) or {})
    reply = host.comments[-1]
    assert "not dispatched" in reply and "Drift is unknown" in reply
    assert "owning run" not in reply and "private-value" not in reply


@pytest.mark.parametrize("error", ["sts", "refusal", "denied"])
def test_known_undispatched_releases(host, error, monkeypatch):
    h = host
    with monkeypatch.context() as patch:
        if error == "sts":
            patch.setattr(h, "account", "999999999999")
        elif error == "refusal":
            patch.setattr(h, "ack", {"status": "error", "errors": ["bucket not allowed"]})
        else:

            def denied(**kwargs):
                raise ClientError(
                    {
                        "Error": {"Code": "AccessDeniedException", "Message": "denied"},
                        "ResponseMetadata": {"HTTPStatusCode": 403, "RetryAttempts": 0},
                    },
                    "Invoke",
                )

            patch.setattr(h, "invoke", denied)
        h.run(h.api(), "infrastructure_error")
        h.run("pulumi plan " + FOLDER, "infrastructure_error")
    assert h.row["dispatch_possible"] is False
    assert "not dispatched" in h.comments[-1] and "owning run" not in h.comments[-1]
    assert "owner" not in h.db.get("stack#" + IDENTITY)
    h.run("pulumi plan " + FOLDER)


@pytest.mark.parametrize(
    "ack",
    [
        {"status": "error", "error": "dispatch failed"},
        {"status": "error", "errors": []},
        {"status": "error", "errors": ["bad"], "extra": 1},
    ],
)
def test_uncertain_ack_locks(host, ack):
    host.ack = ack
    host.run(host.api(), "infrastructure_error")
    assert host.db.get("stack#" + IDENTITY)["owner"] == host.run_id


def test_uncertain_submission_takes_priority_over_definite_refusal(host):
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    host.step("prepare")
    host.ack = {"status": "error", "errors": ["private-value"]}
    host.step("submit", folder=FOLDER)
    host.ack = {"status": "error", "error": "private-value"}
    host.step("submit", folder=OTHER)
    host.step("finish")
    assert "owner" not in host.db.get("stack#" + IDENTITY)
    assert host.db.get("stack#pulumistate/settings")["owner"] == host.run_id
    assert "Do not resubmit" in host.comments[-1] and "private-value" not in host.comments[-1]


def terminal_event(run_id, status="ABORTED"):
    prefix = f"arn:aws:states:{REGION}:{ACCOUNT}"
    return {
        "source": "aws.states",
        "detail-type": "Step Functions Execution Status Change",
        "detail": {
            "stateMachineArn": prefix + ":stateMachine:outer",
            "executionArn": prefix + ":execution:outer:" + run_id,
            "name": run_id,
            "status": status,
        },
    }


@pytest.mark.parametrize("status", ["ABORTED", "TIMED_OUT", "FAILED"])
def test_terminal_during_grace(host, status, monkeypatch):
    h = host
    two_targets(h)
    h.run_id = h.accept(h.hook("pulumi apply confirm " + h.token()))["run_id"]
    assert h.step("prepare")["wait"] >= 15
    event = terminal_event(h.run_id, status)
    before = h.comments.copy()
    monkeypatch.setenv("WORKFLOW", event["detail"]["stateMachineArn"])
    for _ in range(2):
        workflow.finalize_event(event, None)
    monkeypatch.setenv("WORKFLOW", "outer")
    assert h.comments == before
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    h.run("pulumi plan pipeline demo")


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_expiry_at_consumption(host, action):
    h = host
    if action == "apply":
        h.run("pulumi plan " + FOLDER)
    if action == "destroy":
        h.run("pulumi plan --destroy " + FOLDER)
    h.run(f"pulumi {action} " + FOLDER)
    h.now += 590
    h.run(f"pulumi {action} confirm " + h.token())
    assert h.mutations


def test_lane_swap(host):
    h = host
    roles = h.settings["roles"]
    roles["preview"], roles["execute"] = roles["execute"], roles["preview"]
    h.run(h.api("report"), "infrastructure_error")
    assert not h.assumes


def test_late_submit_cannot_cross_abort(host, monkeypatch):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")

    def interrupted(job, env):
        h.step("abort")
        return b"sealed"

    monkeypatch.setattr(transport, "package", interrupted)
    assert not h.step("submit", folder=FOLDER)["pending"]
    assert not h.requests
    assert "owner" not in h.db.get("stack#" + IDENTITY)


def test_no_late_locks_after_abort(host):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")
    stale = h.db.get("run#" + h.run_id)
    h.step("abort")
    with pytest.raises(ClientError, match="TransactionCanceledException"):
        h.db.lock(stale, IDENTITY)


def test_terminal_event_rejects_other_workflows_and_preserves_pending(host, monkeypatch):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")
    assert h.step("submit", folder=FOLDER)["pending"]
    event = terminal_event(h.run_id)
    monkeypatch.setenv("WORKFLOW", event["detail"]["stateMachineArn"])
    wrong = {**event, "detail": {**event["detail"], "name": "1" * 64}}
    with pytest.raises(Failure):
        workflow.finalize_event(wrong, None)
    workflow.finalize_event(event, None)
    assert h.db.get("stack#" + IDENTITY)["owner"] == h.run_id
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"


@pytest.mark.parametrize(
    "code,attempts,locked",
    [
        ("AccessDeniedException", 0, False),
        ("AccessDeniedException", 1, True),
        ("ExecutionAlreadyExists", 0, True),
        ("StateMachineDoesNotExist", 0, False),
    ],
)
def test_codebuild_rejections(host, monkeypatch, code, attempts, locked):
    h = host
    h.run("pulumi plan " + FOLDER)
    h.run("pulumi apply " + FOLDER)
    h.run_id = h.accept(h.hook("pulumi apply confirm " + h.token()))["run_id"]
    h.now += h.step("prepare")["wait"]

    def denied(**kwargs):
        raise ClientError(
            {
                "Error": {"Code": code, "Message": "private"},
                "ResponseMetadata": {"HTTPStatusCode": 400, "RetryAttempts": attempts},
            },
            "StartExecution",
        )

    monkeypatch.setattr(h, "start", denied)
    h.step("submit", folder=FOLDER)
    h.step("finish")
    assert ("owner" in h.db.get("stack#" + IDENTITY)) is locked
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    assert ("Do not resubmit" in h.shown()) is locked
    assert ("not dispatched" in h.shown()) is not locked


def test_controller_abort_notifies_once_after_cleanup(host, monkeypatch):
    host.run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.step("prepare")

    def observe(self, pr, text):
        assert host.db.get("run#" + host.run_id)["status"] == "infrastructure_error"
        assert "owner" not in host.db.get("stack#" + IDENTITY)
        host.comments.append(text)

    monkeypatch.setattr(github.GitHub, "comment", observe)
    host.step("abort")
    host.step("abort")
    notice, reply = host.comments
    assert "accepted" in notice
    assert "infrastructure_error" in reply and host.run_id in reply
    assert not host.requests


def test_abort_with_unavailable_registration_keeps_pending_lock(host):
    host.run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.step("prepare")
    host.step("submit", folder=FOLDER)
    host.settings.clear()
    host.step("abort")
    assert host.db.get("run#" + host.run_id)["status"] == "infrastructure_error"
    assert host.db.get("stack#" + IDENTITY)["owner"] == host.run_id
    assert len(host.comments) == 1 and "accepted" in host.comments[0]


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_repeated_poll_after_engine_success(host, action):
    command = "pulumi plan " + FOLDER
    if action == "apply":
        two_targets(host)
        command = "pulumi apply confirm " + host.token()
    host.run_id = host.accept(host.hook(command))["run_id"]
    host.now += host.step("prepare")["wait"]
    assert host.step("submit", folder=FOLDER)["pending"]
    count = len(host.requests)
    host.engine(host.requests[-1])
    for _ in range(3):
        assert host.step("poll", folder=FOLDER) == {"pending": False}
    host.step("finish")
    assert host.db.get("run#" + host.run_id)["status"] == "succeeded"
    assert "owner" not in host.db.get("stack#" + IDENTITY)
    assert len(host.requests) == count and len(host.mutations) == (action == "apply")


def test_overlapping_mutation_polls_commit_one_checkpoint(host, monkeypatch):
    two_targets(host)
    host.run_id = host.accept(host.hook("pulumi apply confirm " + host.token()))["run_id"]
    host.now += host.step("prepare")["wait"]
    host.step("submit", folder=FOLDER)
    host.engine(host.requests[-1])
    first, second, written, done = Event(), Event(), Event(), Event()
    collect, put = transport.collect, Registry.put

    def overlap(row):
        evidence = collect(row)
        # Both invocations hold the same target and folder revisions.
        if not first.is_set():
            first.set()
            assert second.wait(5)
        else:
            second.set()
            assert written.wait(5)
        return evidence

    def pause_split_write(db, row, **kwargs):
        put(db, row, **kwargs)
        if row["pk"] == "stack#" + IDENTITY:
            # Reproduce the former gap between two independent writes.
            written.set()
            assert done.wait(5)

    def first_poll():
        try:
            return host.step("poll", folder=FOLDER)
        finally:
            written.set()

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(transport, "collect", overlap)
        patch.setattr(Registry, "put", pause_split_write)
        pending = pool.submit(first_poll)
        assert first.wait(5)
        try:
            assert host.step("poll", folder=FOLDER) == {"pending": False}
        finally:
            done.set()
        assert pending.result() == {"pending": False}
    host.step("finish")
    run = host.db.get("run#" + host.run_id)
    target = host.db.get("stack#" + IDENTITY)
    row = host.db.get(run["pk"], folder_key(FOLDER))
    assert run["status"] == row["status"] == "succeeded"
    assert run["step_index"] == 1 and target["mutation_run_id"] == host.run_id
    assert target["state_digest"] == row["state_digest"] and "owner" not in target
    assert len(host.requests) == 3 and host.mutations == [(IDENTITY, "apply")]
    host.now += 2
    host.run("pulumi plan pipeline demo")
    host.run("pulumi apply pipeline demo step 2")


@pytest.mark.parametrize(
    "action,error,expired,retry",
    [
        ("destroy", ("TransactionConflict", "None"), False, True),
        ("apply", ("ThrottlingError", "None"), False, True),
        ("destroy", ("None", "ProvisionedThroughputExceeded"), False, True),
        ("apply", ("ThrottlingError", "ConditionalCheckFailed"), False, False),
        ("apply", ("ConditionalCheckFailed", "None"), False, False),
        ("apply", ("ThrottlingError", "None"), True, False),
        ("apply", "ThrottlingException", False, True),
        ("apply", "RequestLimitExceeded", False, True),
        ("destroy", "ProvisionedThroughputExceededException", False, True),
        ("apply", "ThrottlingException", True, False),
        ("apply", "ConditionalCheckFailedException", False, False),
    ],
)
def test_checkpoint_transaction_error(host, monkeypatch, action, error, expired, retry):
    plan = "plan --destroy" if action == "destroy" else "plan"
    host.run(f"pulumi {plan} " + FOLDER)
    host.run(f"pulumi {action} " + FOLDER)
    host.run_id = host.accept(host.hook(f"pulumi {action} confirm " + host.token()))["run_id"]
    host.now += host.step("prepare")["wait"]
    host.step("submit", folder=FOLDER)
    host.engine(host.requests[-1])
    key = ("run#" + host.run_id, folder_key(FOLDER))
    original = host.db.get(*key)
    if expired:
        host.now += original["deadline"] + 600 - int(workflow.time.time())

    def busy(*args):
        if isinstance(error, str):
            response = {"Error": {"Code": error}}
        else:
            response = {
                "Error": {"Code": "TransactionCanceledException"},
                "CancellationReasons": [{"Code": code} for code in error],
            }
        raise ClientError(response, "TransactWriteItems")

    with monkeypatch.context() as patch:
        patch.setattr(Registry, "_put_pair", busy)
        assert host.step("poll", folder=FOLDER) == {"pending": retry}
    if retry:
        assert host.db.get(*key) == original
        assert host.db.get("stack#" + IDENTITY)["owner"] == host.run_id
        host.now += 60
        assert host.step("poll", folder=FOLDER) == {"pending": False}
    host.step("finish")
    target = host.db.get("stack#" + IDENTITY)
    if retry:
        assert host.db.get(*key)["status"] == "succeeded"
        assert target["deleted"] == (action == "destroy") and "owner" not in target
    else:
        assert host.db.get(*key)["status"] == "infrastructure_error"
        assert target["owner"] == host.run_id
    assert len(host.requests) == 2 and host.mutations == [(IDENTITY, action)]


class TemplateLoader(yaml.SafeLoader):
    pass


TemplateLoader.add_multi_constructor("!", lambda loader, tag, node: {tag: loader.construct_scalar(node)})
TemplateLoader.add_constructor(
    "tag:yaml.org,2002:null", lambda loader, node: pytest.fail(f"CloudFormation null {node.start_mark}")
)


@pytest.mark.parametrize("template", sorted(Path("infra").glob("*.yaml")))
def test_cloudformation_has_no_nulls(template):
    yaml.load(template.read_text(), TemplateLoader)


def session_policy(session):
    from moto.iam.aws_managed_policies import aws_managed_policies_data

    policy = json.loads(session["Policy"])
    arns = session.get("PolicyArns", [])
    assert len(session["Policy"]) + sum(len(entry["arn"]) for entry in arns) <= 2048
    for entry in arns:
        assert entry == {"arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}
        managed = json.loads(aws_managed_policies_data)["ReadOnlyAccess"]["Document"]
        policy["Statement"].extend(managed["Statement"])
    return policy


def matches_context(conditions, context):
    for operator, fields in conditions.items():
        assert operator in ("StringEquals", "StringLike", "StringNotEquals", "StringNotLike")
        for field, patterns in fields.items():
            value = context.get(field, "")
            if isinstance(patterns, str):
                patterns = [patterns]
            match = (
                any(fnmatchcase(value, p) for p in patterns) if "Like" in operator else value in patterns
            )
            if match == ("Not" in operator):
                return False
    return True


def session_allows(policy, action, resource, context=None):
    """Check the session side of an existing role grant, including explicit denies."""
    allowed = False
    for statement in policy["Statement"]:
        if not matches_context(statement.get("Condition", {}), context or {}):
            continue
        for field, value in (("Action", action), ("Resource", resource)):
            negative = "Not" + field
            patterns = statement[negative] if negative in statement else statement[field]
            if isinstance(patterns, str):
                patterns = [patterns]
            if any(fnmatchcase(value, p) for p in patterns) == (negative in statement):
                break
        else:
            if statement["Effect"] == "Deny":
                return False
            allowed = True
    return allowed


def state_denies(bucket, prefixes=None):
    """Render both roles' shared denies, optionally adapting the example to custom targets."""
    demo = yaml.load(Path("infra/demo-roles.yaml").read_text(), TemplateLoader)["Resources"]
    shared = demo["Shared"]["Properties"]
    assert shared["Roles"] == [{"Ref": "Preview"}, {"Ref": "Execute"}]
    statements = shared["PolicyDocument"]["Statement"]
    denies = [stmt for stmt in statements if stmt["Effect"] == "Deny"]
    if prefixes:
        example = json.dumps(denies[0])
        denies = [json.loads(example.replace("messages", prefix)) for prefix in prefixes]
    for stmt in denies:
        stmt["Resource"] = stmt["Resource"]["Sub"].replace("${StateBucket}", bucket)
    return denies


@pytest.mark.parametrize("action", ["plan", "plan --destroy", "drift", "report"])
def test_swapped_roles_limit_actual_execute_grants(host, monkeypatch, action):
    roles = host.settings["roles"]
    roles["preview"], roles["execute"] = roles["execute"], roles["preview"]
    monkeypatch.setenv("PREVIEW_ROLE_ARN", roles["preview"])
    monkeypatch.setenv("EXECUTE_ROLE_ARN", roles["execute"])
    assume = host.assume
    sessions = {}

    def capture(**kwargs):
        sessions[kwargs["Tags"][0]["Value"]] = kwargs
        return assume(**kwargs)

    host.assume = capture
    host.run(f"pulumi {action} pipeline demo")
    demo = yaml.load(Path("infra/demo-roles.yaml").read_text(), TemplateLoader)["Resources"]
    shared = demo["Shared"]["Properties"]["PolicyDocument"]["Statement"]
    execute = demo["Execute"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    for prefix in ("messages", "settings"):
        session = sessions[prefix]
        assert session["RoleArn"] == roles["preview"]
        policy = session_policy(session)
        bucket = "arn:aws:s3:::pulumistate"
        backend = f"{bucket}/{prefix}/.pulumi"
        state_grants = []
        for stmt in shared + execute:
            if stmt["Effect"] == "Deny":
                continue
            condition = stmt.get("Condition", {}).get("StringEquals", {})
            if condition.get("aws:PrincipalTag/PulumiPrefix", prefix) != prefix:
                continue
            resource = stmt["Resource"]
            if isinstance(resource, dict):
                resource = resource.get("Sub", f"arn:aws:kms:{REGION}:{ACCOUNT}:key/test")
                resource = resource.replace("${AWS::AccountId}", ACCOUNT).replace(
                    "${AWS::Region}", REGION
                )
                resource = resource.replace("${StateBucket}", "pulumistate")
                resource = resource.replace("${!aws:PrincipalTag/PulumiPrefix}", prefix)
                resource = resource.replace("*", "stacks/project/stack.json")
            actions = stmt["Action"]
            if actions == "s3:GetObject":
                state_grants.append(stmt["Resource"]["Sub"])
            for api in [actions] if isinstance(actions, str) else actions:
                assert session_allows(policy, api, resource) is (stmt in shared), api
        assert state_grants == [
            "arn:aws:s3:::${StateBucket}/${!aws:PrincipalTag/PulumiPrefix}/.pulumi/*"
        ]
        for api in ("s3:PutObject", "s3:DeleteObject"):
            assert session_allows(policy, api, backend + "/locks/organization/project/file.json")
            assert not session_allows(policy, api, bucket + "/other/.pulumi/locks/file.json")
            assert not session_allows(policy, api, "arn:aws:s3:::workload/file")
        for api in ("ec2:RunInstances", "iam:PassRole", "sts:AssumeRole", "kms:ScheduleKeyDeletion"):
            assert not session_allows(policy, api, "*")
        for api in ("ec2:DescribeInstances", "dynamodb:DescribeTable", "rds:DescribeDBInstances"):
            assert session_allows(policy, api, "*")
        # A custom role can permit SecretVersion refresh and get_secret_version lookups.
        secret = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:app-db-ABC123"
        assert session_allows(policy, "secretsmanager:GetSecretValue", secret)
        for api in ("PutSecretValue", "UpdateSecret", "DeleteSecret", "RotateSecret"):
            assert not session_allows(policy, "secretsmanager:" + api, secret)
        assert not session_allows(policy, "sqs:ReceiveMessage", "*")
        policy["Statement"].extend(state_denies("pulumistate"))
        tag = {"aws:PrincipalTag/PulumiPrefix": session["Tags"][0]["Value"]}
        for api in ("s3:GetObject", "s3:GetObjectVersion"):
            assert session_allows(policy, api, "arn:aws:s3:::app-workload/index.html", tag)
            assert session_allows(policy, api, backend + "/stacks/project/stack.json", tag)
        # Even a broad grant cannot override the attached role's sibling denies.
        policy["Statement"].append({"Effect": "Allow", "Action": "*", "Resource": "*"})
        sibling = "settings" if prefix == "messages" else "messages"
        for api in ("s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObjectVersion"):
            assert not session_allows(policy, api, f"{bucket}/{sibling}/.pulumi/stacks/private", tag)


@pytest.mark.parametrize("count", [10, 11, 20])
def test_workload_reads_survive_adding_siblings(host, count):
    bucket = "acme-pulumi-state-123456789012-us-east-1"
    names = (
        "website api billing catalog data events frontend gateway iam jobs logs "
        "metrics network orders payments queues reports storage tasks users"
    ).split()
    host.settings["state_bucket"] = bucket
    host.target["prefix"] = "production-website"
    host.settings["targets"] = {FOLDER: host.target}
    for name in names[1:count]:
        host.settings["targets"]["examples/" + name] = dict(host.target, prefix="production-" + name)
    assume = host.assume
    sessions = []

    def capture(**kwargs):
        sessions.append(kwargs)
        return assume(**kwargs)

    host.assume = capture
    host.run("pulumi drift " + FOLDER)
    host.run("pulumi plan " + FOLDER)
    assert len(sessions) == 2
    prefixes = [target["prefix"] for target in host.settings["targets"].values()]
    denies = state_denies(bucket, prefixes)
    job = dict(identity=bucket + "/" + prefixes[0], region=REGION, account=ACCOUNT)
    for session in sessions:
        assert session["Policy"] == transport.inspection_session(job)["Policy"]
        policy = session_policy(session)
        policy["Statement"].extend(denies)
        tag = {"aws:PrincipalTag/PulumiPrefix": session["Tags"][0]["Value"]}
        for api in ("s3:GetObject", "s3:GetObjectVersion"):
            assert session_allows(policy, api, "arn:aws:s3:::app-workload/index.html", tag)
            for prefix in prefixes:
                state = f"arn:aws:s3:::{bucket}/{prefix}/.pulumi/stacks/index"
                assert session_allows(policy, api, state, tag) is (prefix == prefixes[0])
        for api in ("s3:PutObject", "s3:DeleteObject"):
            assert not session_allows(policy, api, "arn:aws:s3:::app-workload/index.html")
    host.run("pulumi apply " + FOLDER)
    assert host.token() and not host.mutations


def test_attached_denies_isolate_overlapping_custom_prefixes():
    bucket = "b" * 63
    prefixes = ["ap", "app", "apps", "app2", "App_2"]
    prefixes.extend(f"project-{n:02}-" + "a" * 53 for n in range(15))
    policy = {"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}
    policy["Statement"].extend(state_denies(bucket, prefixes))
    for selected in prefixes:
        tag = {"aws:PrincipalTag/PulumiPrefix": selected}
        for prefix in prefixes:
            for api in ("s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject"):
                lock = f"arn:aws:s3:::{bucket}/{prefix}/.pulumi/locks/file"
                assert session_allows(policy, api, lock, tag) is (selected == prefix)
                assert session_allows(policy, api, lock.replace(bucket, "app-workload"), tag)


def test_inspection_session_size_bound():
    job = dict(identity="b" * 63 + "/" + "p" * 64, region="ap-southeast-2", account=ACCOUNT)
    session_policy(transport.inspection_session(job))
    with pytest.raises(Failure, match="Inspection session policy too large"):
        transport.inspection_session(dict(job, region="aa-" + "a" * 150 + "-1"))


@pytest.mark.parametrize("action", ["drift", "plan --destroy"])
def test_sse_kms_lock_session(host, action):
    sessions = []
    assume = host.assume

    def capture(**kwargs):
        sessions.append(kwargs)
        return assume(**kwargs)

    host.assume = capture
    host.run(f"pulumi {action} {FOLDER}")
    policy = session_policy(sessions[0])
    bucket = "arn:aws:s3:::pulumistate"
    lock = bucket + "/messages/.pulumi/locks/organization/project/stack/id.json"
    checkpoint = bucket + "/messages/.pulumi/stacks/project/stack.json"
    key = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/bucket-encryption"
    generate = "kms:GenerateDataKey"
    via = {"kms:ViaService": f"s3.{REGION}.amazonaws.com"}
    field = "kms:EncryptionContext:aws:s3:arn"
    assert session_allows(policy, "s3:PutObject", lock)
    assert session_allows(policy, "kms:Decrypt", key)
    for arn in (lock, bucket):  # SSE-KMS without and with S3 Bucket Keys
        assert session_allows(policy, generate, key, {**via, field: arn})
        assert not session_allows(
            policy, generate, key.replace(ACCOUNT, "999999999999"), {**via, field: arn}
        )
    # Even a direct grant to the session cannot override these explicit denies.
    policy["Statement"].append({"Effect": "Allow", "Action": "*", "Resource": "*"})
    for context in [
        {},
        via,
        {field: lock},
        {**via, field: checkpoint},
        {**via, field: lock.replace("/messages/", "/settings/")},
        {**via, field: "arn:aws:s3:::other"},
        {"kms:ViaService": "s3.us-west-2.amazonaws.com", field: lock},
    ]:
        assert not session_allows(policy, generate, key, context)
    for api in ("s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"):
        assert not session_allows(policy, api, checkpoint)
        assert not session_allows(policy, api, "arn:aws:s3:::workload/file")


def test_custom_roles_and_prefix_keep_inspection_locks_and_authorized_update(host, monkeypatch):
    for lane, name in [("preview", "read"), ("execute", "write")]:
        role = f"arn:aws:iam::{ACCOUNT}:role/team/{name}"
        host.settings["roles"][lane] = role
        monkeypatch.setenv(lane.upper() + "_ROLE_ARN", role)
    # Exercise the STS policy size limit at maximum registered path lengths.
    host.settings["state_bucket"] = "b" * 63
    host.target["prefix"] = "p" * 64
    identity = host.settings["state_bucket"] + "/" + host.target["prefix"]
    assume = host.assume
    sessions = []

    def capture(**kwargs):
        sessions.append(kwargs)
        return assume(**kwargs)

    host.assume = capture
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    host.run("pulumi apply confirm " + host.token())
    read, write = sessions
    policy = session_policy(read)
    assert session_allows(policy, "s3:PutObject", f"arn:aws:s3:::{identity}/.pulumi/locks/test")
    assert not {"Policy", "PolicyArns"}.intersection(write)
    assert host.mutations == [(identity, "apply")]


def test_template_routes_workflow_failures_and_roles():
    resources = yaml.load(Path("infra/hosted.yaml").read_text(), TemplateLoader)["Resources"]
    controller = resources["Controller"]["Properties"]["Environment"]["Variables"]
    for role in ("ControllerRole", "IngressRole"):
        (policy,) = resources[role]["Properties"]["Policies"]
        (grant,) = [
            s
            for s in policy["PolicyDocument"]["Statement"]
            if s["Resource"] == {"GetAtt": "Registry.Arn"}
        ]
        assert grant["Effect"] == "Allow"
        assert {"dynamodb:GetItem", "dynamodb:PutItem"} <= set(grant["Action"])
        if role == "IngressRole":
            assert grant["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["run#*"]
        else:
            assert "dynamodb:ConditionCheckItem" in grant["Action"]
    assert controller["PREVIEW_ROLE_ARN"] == {"Ref": "PreviewRoleArn"}
    assert controller["EXECUTE_ROLE_ARN"] == {"Ref": "ExecuteRoleArn"}
    rule = resources["TerminalEvents"]["Properties"]
    assert rule["EventPattern"]["detail"] == {
        "status": ["ABORTED", "TIMED_OUT", "FAILED"],
        "stateMachineArn": [{"Ref": "Workflow"}],
    }
    assert rule["Targets"][0]["Arn"] == {"GetAtt": "Finalizer.Arn"}
    finalizer = resources["Finalizer"]["Properties"]
    assert finalizer["Handler"] == "openci_pulumi.hosted.workflow.finalize_event"
    assert finalizer["Environment"]["Variables"]["WORKFLOW"] == {"Ref": "Workflow"}
    permission = resources["FinalizerPermission"]["Properties"]
    assert permission["Principal"] == "events.amazonaws.com"
    assert permission["SourceArn"] == {"GetAtt": "TerminalEvents.Arn"}
    states = resources["Workflow"]["Properties"]["Definition"]["States"]
    assert states["Grace"]["SecondsPath"] == "$.wait"
    fan = states["Folders"]
    assert fan["MaxConcurrency"] == 20
    tasks = fan["ItemProcessor"]["States"]
    assert [name for name, state in (states | tasks).items() if "Retry" in state] == ["Poll"]
    assert tasks["Poll"]["Retry"] == [
        {
            "ErrorEquals": [
                "Lambda.ServiceException",
                "Lambda.AWSLambdaException",
                "Lambda.SdkClientException",
                "Lambda.TooManyRequestsException",
            ],
            "IntervalSeconds": 1,
            "MaxAttempts": 3,
            "BackoffRate": 2.0,
        }
    ]
    for task in ("Submit", "Poll"):
        assert tasks[task]["Catch"] == [
            {"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": "Done"}
        ]
    assert tasks["Done"] == {"Type": "Pass", "Result": {}, "End": True}
    assert resources["Runs"]["Properties"]["AuthorizationType"] == "AWS_IAM"
    assert resources["Webhook"]["Properties"]["RouteKey"] == "POST /webhook"
    demo = yaml.load(Path("infra/demo-roles.yaml").read_text(), TemplateLoader)["Resources"]
    assert "secretsmanager:GetSecretValue" not in str(demo)
    (preview,) = demo["Preview"]["Properties"]["Policies"]
    (lock,) = preview["PolicyDocument"]["Statement"]
    assert lock["Action"] == ["s3:PutObject", "s3:DeleteObject"]
    assert lock["Resource"]["Sub"].endswith("/${!aws:PrincipalTag/PulumiPrefix}/.pulumi/locks/*")
    shared = demo["Shared"]["Properties"]
    assert shared["Roles"] == [{"Ref": "Preview"}, {"Ref": "Execute"}]
    (describe,) = [
        stmt
        for stmt in shared["PolicyDocument"]["Statement"]
        if stmt["Action"] == "ssm:DescribeParameters"
    ]
    assert describe["Effect"] == "Allow" and describe["Resource"] == "*"
    assert describe["Condition"]["StringEquals"] == {
        "aws:PrincipalTag/PulumiPrefix": "settings",
        "aws:RequestedRegion": {"Ref": "AWS::Region"},
    }
    assert "PutObject" not in str(demo["Shared"]) and "DeleteQueue" not in str(demo["Shared"])
    assert "PrincipalTag/PulumiPrefix" in str(demo["Execute"])
    assert "TagSession" in str(resources["ControllerRole"])


@pytest.mark.parametrize(
    "source",
    [
        None,
        "",
        "steps: [private-value",
        "[]",
        "steps: [null]",
        "steps: [{parallel: [3]}]",
        "steps: [{folder: [private-value]}]",
        "!!merge []: 1",
    ],
)
def test_pipeline_errors_are_named_and_safe(host, source, monkeypatch):
    if source is None:

        def missing(*args):
            raise Failure("GitHub request failed")

        monkeypatch.setattr(github.GitHub, "file", missing)
    else:
        host.overrides[".openci_pulumi/pipelines/demo.yaml"] = source
    run = host.run("pulumi plan pipeline demo", "failed")
    assert ".openci_pulumi/pipelines/demo.yaml" in run["reason"]
    assert "!!" not in run["reason"] and "bad" not in run["reason"]
    assert run["reason"] in host.comments[-1]
    assert "owning run" not in host.comments[-1]
    assert "private-value" not in str([host.comments, run])
    assert not host.assumes and not host.requests and not host.db.get("stack#" + IDENTITY)


@pytest.mark.parametrize(
    "filename,template",
    [
        (".openci_pulumi/pipelines/demo.yaml", "steps: [{folder: %s}]"),
        (OTHER + "/.openci_pulumi/config.yaml", "apply: %s"),
        (OTHER + "/Pulumi.yaml", "name: %s"),
    ],
)
@pytest.mark.parametrize(
    "tag",
    [
        "!!bool bad",
        "!!int ''",
        "!!timestamp bad",
        "!!timestamp {=: private-value}",
        pytest.param("!!float '" + ":".join(["1"] * 180) + "'", id="float-overflow"),
    ],
)
def test_invalid_yaml_tag_names_pinned_file_only(host, filename, template, tag):
    host.overrides[filename] = template % tag
    run = host.run("pulumi plan pipeline demo", "failed")
    assert run["failure_stage"] == "prepare"
    assert filename in run["reason"] and run["reason"] in host.comments[-1]
    assert "bad" not in run["reason"]
    for value in ("!!", "private-value", "1:1:1"):
        assert value not in str([host.comments, run])
    assert not host.assumes and not host.requests and not host.db.get("stack#" + IDENTITY)


def test_webhook_replay_and_live_permissions(host):
    event = host.hook("pulumi plan " + FOLDER)
    run = host.run(event)
    assert host.accept(event) == {"created": False, "run_id": run["run_id"]}
    host.head = "f" * 40
    assert ingress.handler(event, None)["statusCode"] == 409
    host.fork = True
    assert ingress.handler(event, None)["statusCode"] == 400
    host.fork = False
    host.permission = "read"
    assert ingress.handler(event, None)["statusCode"] == 400
    assert len(host.requests) == 1


def test_explicit_read_batch_failure_and_drift(host):
    host.fail.add(IDENTITY)
    run = host.run(f"pulumi drift {FOLDER},{OTHER}", "failed")
    assert run["drift_detected"] is True
    assert "unknown" in host.comments[-1] and "clean" not in host.comments[-1]
    assert host.row["status"] == "failed" and "drift_detected" not in host.row
    assert host.db.get(run["pk"], folder_key(OTHER))["status"] == "succeeded"
    assert "sensitive-output" not in str([host.comments, host.db.table.scan()])
    host.run("pulumi plan pipeline demo", "failed")
    host.run("pulumi apply pipeline demo", "failed")
    assert len(host.requests) == 4


@pytest.mark.parametrize("action", ["plan", "plan --destroy", "drift", "report"])
@pytest.mark.parametrize(
    "path,invalid",
    [
        ("Pulumi.yaml", "name: wrong\nruntime: python"),
        (".openci_pulumi/config.yaml", "apply: {allow: 1}"),
        (".openci_pulumi/config.yaml", "apply: [private-invalid-yaml"),
    ],
)
def test_pipeline_preflight_rejects_entire_selection(host, action, path, invalid):
    host.overrides[OTHER + "/" + path] = invalid
    run = host.run(f"pulumi {action} pipeline demo", "failed")
    assert not host.assumes and not host.requests
    assert run["failure_stage"] == "prepare"
    assert not host.db.get("stack#" + IDENTITY)
    assert OTHER in host.comments[-1]
    assert "owning run" not in host.comments[-1]
    assert "private-invalid-yaml" not in str([host.comments, run])


@pytest.mark.parametrize(
    "comments",
    [
        {"Pulumi.yaml": "x" * 30000, "__main__.py": "x" * 91000},
        {"__main__.py": "é" * 20500},
    ],
    ids=["combined-files", "escaped-unicode"],
)
def test_oversized_second_job_stops_pipeline_before_locks(host, comments):
    for filename, comment in comments.items():
        path = f"{OTHER}/{filename}"
        host.overrides[path] = f"#{comment}\n" + Path(path).read_text()
        assert len(host.overrides[path].encode()) < 100000
    run = host.run("pulumi plan pipeline demo", "failed")
    assert run["failure_stage"] == "prepare"
    assert OTHER in run["reason"] and "Job too large" in run["reason"]
    assert not host.assumes and not host.requests and not host.keys
    assert not host.db.get("stack#" + IDENTITY)
    assert not host.db.get("stack#pulumistate/settings")


def test_preflight_matches_actual_serialized_boundary(host):
    # Measure the real job handed to SOPS, including the assumed-role ARN.
    command = "pulumi plan " + OTHER
    host.run(command)
    (original,) = host.keys.values()
    padding = 119999 - len(original["OPENCI_PULUMI_JOB"])
    for filename, size in (("Pulumi.yaml", 30000), ("__main__.py", padding - 30000)):
        path = f"{OTHER}/{filename}"
        host.overrides[path] = "#" + "x" * (size - 3) + "\n" + Path(path).read_text()
    host.run(command)
    data = list(host.keys.values())[-1]["OPENCI_PULUMI_JOB"]
    assert len(data) == 119999
    target = host.db.get("stack#pulumistate/settings")

    # An update also carries the expected state digest and uses the execute role.
    intent = host.run("pulumi apply " + OTHER, "failed")
    assert "Job too large" in intent["reason"]
    host.overrides[OTHER + "/__main__.py"] += "x"
    assert "Job too large" in host.run(command, "failed")["reason"]
    assert host.db.get("stack#pulumistate/settings") == target
    assert len(host.assumes) == len(host.requests) == 2

    job = json.loads(data)
    job["files"]["__main__.py"] += "x"
    with pytest.raises(Failure, match="Job too large"):
        transport.package(job, {})


@pytest.mark.parametrize(
    "path,changed",
    [
        ("__main__.py", "print('different source')"),
        (".openci_pulumi/config.yaml", "{}"),
        ("Pulumi.yaml", "name: openci-messages\nruntime: python\ndescription: updated"),
    ],
)
def test_read_submission_rechecks_preflight_pin(host, path, changed):
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    prepared = host.step("prepare")
    assert prepared["folders"] == [FOLDER, OTHER]
    host.overrides[FOLDER + "/" + path] = changed
    assert not host.step("submit", folder=FOLDER)["pending"]
    assert not host.assumes and not host.requests


def test_no_dispatch_for_bad_target_or_manifest(host):
    event = host.api()
    host.settings["targets"][OTHER]["prefix"] = "messages"
    assert ingress.handler(event, None)["statusCode"] == 400
    host.settings["targets"][OTHER]["prefix"] = "settings"
    host.settings["account"] = "999999999999"
    assert ingress.handler(event, None)["statusCode"] == 400
    host.settings["account"] = ACCOUNT
    for text in (
        "runtime: python\nname: openci-messages\nbackend: {url: evil}",
        "name: openci-messages\nruntime: python\nruntime: nodejs",
        "name: &n x\nruntime: *n",
    ):
        host.overrides[FOLDER + "/Pulumi.yaml"] = text
        host.run("pulumi plan " + FOLDER, "failed")
    assert not host.requests


def test_revalidate_permissions_and_gates(host):
    h = host
    h.run("pulumi plan pipeline demo")
    h.target["apply"] = False
    h.run("pulumi apply pipeline demo", "failed")
    assert FOLDER in h.comments[-1] and "target" in h.comments[-1]
    h.target["apply"] = True
    h.overrides[OTHER + "/.openci_pulumi/config.yaml"] = "apply: {allow: false}"
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo", "failed")
    assert OTHER in h.comments[-1] and "apply.allow" in h.comments[-1]
    h.overrides.clear()
    two_targets(h)
    h.run_id = h.accept(h.hook("pulumi apply confirm " + h.token()))["run_id"]
    h.now += h.step("prepare")["wait"]
    h.approved = False
    assert not h.step("submit", folder=FOLDER)["pending"]
    h.step("finish")
    assert "Current approval required" in h.shown()
    assert not h.mutations and len(h.requests) == 6


def test_replaced_native_state_and_old_plan(host):
    h = host
    two_targets(h)
    h.run("pulumi apply confirm " + h.token())
    h.states[IDENTITY] = "c" * 64
    h.now += 2
    h.run("pulumi plan pipeline demo")
    h.run("pulumi apply pipeline demo step 2", "failed")
    assert "Predecessor state changed" in h.comments[-1]
    h.now += 3601
    h.run("pulumi apply pipeline demo", "failed")
    assert len(h.mutations) == 1


def test_unpublished_preview_and_mutation_post_failure(host, monkeypatch):
    def unavailable(*args):
        raise OSError("sensitive-output")

    with monkeypatch.context() as patch:
        patch.setattr(github.GitHub, "comment", unavailable)
        assert host.run("pulumi plan " + FOLDER, "failed")["notification_failed"]
    host.run("pulumi apply " + FOLDER, "failed")
    two_targets(host)
    monkeypatch.setattr(github.GitHub, "comment", unavailable)
    monkeypatch.setattr(github.GitHub, "edit", unavailable)
    assert host.run("pulumi apply confirm " + host.token())["notification_failed"]
    assert len(host.mutations) == 1


def test_failed_mutation_is_never_resubmitted(host):
    h = host
    two_targets(h)
    h.fail.add(IDENTITY)
    event = h.hook("pulumi apply confirm " + h.token())
    run = h.run(event, "failed")
    assert len(h.requests) == 3
    assert h.accept(event)["created"] is False
    assert h.step("submit", folder=FOLDER) == {}
    assert h.db.get(run["pk"])["status"] == "failed"
    h.run("pulumi apply pipeline demo step 2", "failed")
    assert len(h.requests) == 3


def test_missing_marker_locks_until_reconciled(host, monkeypatch):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")
    assert h.step("submit", folder=FOLDER)["pending"]
    monkeypatch.setattr(transport, "time", type("Late", (), {"time": lambda: 10**11}))
    assert not h.step("poll", folder=FOLDER)["pending"]
    h.step("finish")
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    assert h.db.get("stack#" + IDENTITY)["owner"] == h.run_id


def test_secret_smuggling_in_review_is_rejected(host):
    from openci_pulumi.results import MARKER

    h = host
    h.run(h.api())
    step = h.result["steps"][0]
    result = json.loads(step["output"].removeprefix(MARKER))
    for changes in [
        {"changes": {"password": 1}},
        {"output": "sensitive-output"},
        {"review": [{"op": "create", "count": 1, "type": "sensitive-output"}]},
        {"pin": "a" * 64},
        {"state_digest": "bad"},
        {"managed": False},
    ]:
        step["output"] = MARKER + json.dumps(result | changes)
        with pytest.raises(Failure):
            transport.proof(h.row, h.result)


@pytest.mark.parametrize("uncertain", [False, True])
def test_oversized_pr_review_never_authorizes_or_hides_uncertain_jobs(host, uncertain):
    from openci_pulumi.results import MARKER

    h = host
    types = [f"aws:{'a' * 93}{i}:{'B' * 96}" for i in range(100)]
    for target in h.settings["targets"].values():
        target["review_types"] = types
    execute = h.execute

    def large_review(*args):
        code, output = execute(*args)
        result = json.loads(output.removeprefix(MARKER))
        result["changes"] = {"create": 100, "update": 100}
        result["review"] = [
            dict(type=kind, count=1, op=op) for kind in types for op in result["changes"]
        ]
        return code, MARKER + json.dumps(result)

    h.execute = large_review
    third = "examples/third"
    if uncertain:
        h.settings["targets"][third] = dict(h.target, prefix="third")
        h.pipeline["steps"].append({"folder": third})
        request = h.github
        h.github = lambda path, body=None: request(path.replace(third, FOLDER), body)
    h.run_id = h.accept(h.hook("pulumi plan pipeline demo"))["run_id"]
    for folder in h.step("prepare")["folders"]:
        h.invalid_ack = folder == third
        if h.step("submit", folder=folder)["pending"]:
            h.engine(h.requests[-1])
            assert not h.step("poll", folder=folder)["pending"]
    h.step("finish")
    h.step("finish")
    run = h.db.get("run#" + h.run_id)
    assert run["notification_failed"]
    assert run["status"] == ("infrastructure_error" if uncertain else "failed")
    assert "owner" not in h.db.get("stack#" + IDENTITY)
    notice, reply = h.comments
    assert "accepted" in notice and "Review too large" in reply and h.run_id in reply
    assert "pulumi apply" not in reply and types[0] not in reply
    if uncertain:
        assert h.db.get("stack#pulumistate/third")["owner"] == h.run_id
        assert third in reply and "infrastructure_error" in reply
        assert "Do not resubmit" in reply and "lock" in reply and "engine" in reply
    else:
        assert "failed" in reply
        h.run("pulumi apply pipeline demo step 1", "failed")
        assert not h.mutations


def test_interrupted_map_item_keeps_only_ambiguous_lock(host):
    h = host
    h.run_id = h.accept(h.hook("pulumi plan pipeline demo"))["run_id"]
    assert h.step("prepare")["folders"] == [FOLDER, OTHER]
    for folder in (FOLDER, OTHER):
        assert h.step("submit", folder=folder)["pending"]
    h.engine(h.requests[-1])
    assert not h.step("poll", folder=OTHER)["pending"]
    # First polling Lambda timed out. The Map catches it and routes to Finish.
    h.step("finish")
    run = h.db.get("run#" + h.run_id)
    assert run["status"] == "infrastructure_error"
    assert h.db.get(run["pk"], folder_key(OTHER))["status"] == "succeeded"
    assert "owner" not in h.db.get("stack#pulumistate/settings")
    assert h.db.get("stack#" + IDENTITY)["owner"] == h.run_id
    assert "previewed" in h.comments[-1] and "infrastructure_error" in h.comments[-1]
    assert "Do not resubmit" in h.comments[-1]


def test_engine_fallback_keeps_uncertain_mutation_locked(host):
    h = host
    two_targets(h)
    h.run_id = h.accept(h.hook("pulumi apply confirm " + h.token()))["run_id"]
    h.now += h.step("prepare")["wait"]
    assert h.step("submit", folder=FOLDER)["pending"]
    trigger = h.requests[-1]["trigger_id"]
    raw = {"trigger_id": trigger, "status": "failed", "steps": [], "error": "timeout: sensitive-output"}
    h.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(raw).encode())
    assert not h.step("poll", folder=FOLDER)["pending"]
    h.step("finish")
    assert h.db.get("stack#" + IDENTITY)["owner"] == h.run_id
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    assert "sensitive-output" not in str([h.comments, h.edits, h.db.table.scan()])
    assert "Do not" in h.shown() and "resubmit" in h.shown() and "lock" in h.shown()


def test_confirmation_cannot_change_pipeline_or_skip_wait(host):
    h = host
    two_targets(h)
    h.run_id = h.accept(h.hook("pulumi apply confirm " + h.token()))["run_id"]
    assert h.step("prepare")["wait"] >= 15
    assert not h.step("submit", folder=FOLDER)["pending"]
    h.step("finish")
    assert "Confirmation not ready" in h.shown()
    h.run("pulumi apply pipeline demo")
    h.run_id = h.accept(h.hook("pulumi apply confirm " + h.token()))["run_id"]
    h.now += h.step("prepare")["wait"]
    h.pipeline["steps"].reverse()
    assert not h.step("submit", folder=FOLDER)["pending"]
    h.step("finish")
    assert "Changed pipeline" in h.shown()
    assert len(h.requests) == 2
