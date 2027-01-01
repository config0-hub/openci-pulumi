"""Hosted safety checks across signed requests, terminal results and PR replies."""

import json

import pytest

from openci_pulumi.hosted.registry import folder_key
from openci_pulumi.results import MARKER
from tests.hosted_harness import ACCOUNT, FOLDER, IDENTITY, OTHER, REGION


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("selection", [FOLDER, "pipeline demo"])
@pytest.mark.parametrize("key", ["repo", "trigger_id"])
def test_skipped_review_cannot_authorize_after_restore(host, action, selection, key):
    plan = "plan" if action == "apply" else "plan --destroy"
    host.run_id = host.accept(host.hook(f"pulumi {plan} {selection}"))["run_id"]
    for folder in host.step("prepare")["folders"]:
        assert host.step("submit", folder=folder)["pending"]
        host.engine(host.requests[-1])
        assert not host.step("poll", folder=folder)["pending"]
    saved = host.settings[key]
    host.settings[key] += "-new"
    host.step("finish")
    host.settings[key] = saved
    host.step("finish")
    preview = host.db.get("run#" + host.run_id)
    assert len(host.comments) == 1 and "accepted" in host.comments[0]
    host.run(f"pulumi {action} {selection}", "failed")
    assert preview["status"] == "failed" and preview["notification_failed"]
    assert "confirm_token" not in str(host.comments) and not host.mutations


def test_previous_success_without_publication_evidence_cannot_be_confirmed(host):
    preview = host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    preview.pop("review_published", None)
    host.db.put(preview)
    host.run("pulumi apply confirm " + host.token(), "failed")
    assert not host.mutations


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("timeout", [False, True])
def test_skipped_mutation_summary_records_failure_without_resend(host, action, timeout):
    plan = "plan" if action == "apply" else "plan --destroy"
    host.run(f"pulumi {plan} {FOLDER}")
    host.run(f"pulumi {action} {FOLDER}")
    token = host.token()
    host.run_id = host.accept(host.hook(f"pulumi {action} confirm {token}"))["run_id"]
    host.now += host.step("prepare")["wait"]
    assert host.step("submit", folder=FOLDER)["pending"]
    if timeout:
        trigger = host.requests[-1]["trigger_id"]
        raw = dict(
            trigger_id=trigger, status="failed", steps=[], error="codebuild_timed_out_without_result"
        )
        host.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(raw).encode())
    else:
        host.engine(host.requests[-1])
    assert not host.step("poll", folder=FOLDER)["pending"]
    before = len(host.comments)
    trigger_id = host.settings["trigger_id"]
    host.settings["trigger_id"] = "other"
    host.step("finish")
    host.settings["trigger_id"] = trigger_id
    host.step("finish")
    run = host.db.get("run#" + host.run_id)
    assert run["status"] == ("infrastructure_error" if timeout else "succeeded")
    assert (host.db.get("stack#" + IDENTITY).get("owner") == host.run_id) is timeout
    assert host.db.get("intent#" + token)["used"] and len(host.requests) == 2
    assert len(host.comments) == before
    assert run.get("notification_failed") is True


@pytest.mark.parametrize("action,folder", [("apply", FOLDER), ("destroy", OTHER)])
def test_intent_shows_selected_preview_before_single_use_token(host, action, folder):
    execute = host.execute

    def preview(*args):
        code, output = execute(*args)
        result = json.loads(output.removeprefix(MARKER))
        result["changes"] = {"delete": 2, "replace": 3} if result["folder"] == folder else {"same": 1}
        return code, MARKER + json.dumps(result)

    host.execute = preview
    host.settings["require_approval"] = False
    host.approved = False
    if action == "apply":
        host.target["destroy"] = False
    plan = "plan" if action == "apply" else "plan --destroy"
    source = host.run(f"pulumi {plan} pipeline demo")
    host.execute = execute
    intent = host.run(f"pulumi {action} pipeline demo step 1")
    message, block = host.comments[-1].split("```json\n")
    target = host.settings["targets"][folder]
    for value in (
        folder,
        source["run_id"],
        host.head,
        ACCOUNT,
        REGION,
        target["project"],
        target["stack"],
    ):
        assert value in message
    assert "delete 2" in message and "replace 3" in message
    if action == "destroy":
        assert "**WARNING" in message and "DESTROY" in message
    token = host.token()
    assert json.loads(block.splitlines()[0]) == {
        "intent_id": intent["intent_id"],
        "confirm_token": token,
        "expires_at": host.db.get("intent#" + token)["expires_at"],
        "pipeline": "demo",
        "step": 1,
    }
    assert not host.mutations
    host.run(f"pulumi {action} confirm {token}")
    assert host.mutations == [("pulumistate/" + target["prefix"], action)]


@pytest.mark.parametrize("failed", [False, True])
def test_drift_advice_keeps_existing_approval_choice(host, failed):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    token = host.token()
    if failed:
        host.fail.add(IDENTITY)
    host.run("pulumi drift " + FOLDER, "failed" if failed else "succeeded")
    assert "a fresh preview" in host.comments[-1] and not host.mutations
    host.fail.clear()
    host.run("pulumi apply confirm " + token)
    assert host.mutations == [(IDENTITY, "apply")]


@pytest.mark.parametrize(
    "action,label",
    [
        ("plan", "codebuild_timed_out_without_result"),
        ("plan --destroy", "codebuild_stopped_without_result"),
        ("drift", "codebuild_failed_without_result"),
        ("report", "codebuild_succeeded_without_result"),
        ("plan", "codebuild_terminal_result_missing"),
        ("apply", "codebuild_timed_out_without_result"),
        ("destroy", "codebuild_timed_out_without_result"),
    ],
)
@pytest.mark.parametrize("size", [10, 4096, 1000000])
def test_engine_fallback_redacts_context_and_retains_uncertain_owner(host, action, label, size):
    mutation = action in ("apply", "destroy")
    command = f"pulumi {action} {FOLDER}"
    if mutation:
        host.run("pulumi plan " + ("--destroy " if action == "destroy" else "") + FOLDER)
        host.run(f"pulumi {action} {FOLDER}")
        command = f"pulumi {action} confirm " + host.token()
    host.run_id = host.accept(host.hook(command))["run_id"]
    host.now += host.step("prepare")["wait"]
    assert host.step("submit", folder=FOLDER)["pending"]
    trigger = host.requests[-1]["trigger_id"]
    context = {"Error": "States.Timeout", "Cause": "private-data" + "x" * size}
    raw = {
        "trigger_id": trigger,
        "status": "failed",
        "steps": [],
        "error": f"{label}: terminal_context="
        + json.dumps(context, sort_keys=True, separators=(",", ":")),
    }
    host.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(raw).encode())
    assert not host.step("poll", folder=FOLDER)["pending"]
    host.step("finish")
    row = host.db.get("run#" + host.run_id, folder_key(FOLDER))
    uncertain = mutation or size == 1000000
    assert row["status"] == ("infrastructure_error" if uncertain else "failed")
    assert ("oversized" if size == 1000000 else label) in row["reason"]
    assert (host.db.get("stack#" + IDENTITY).get("owner") == host.run_id) is uncertain
    assert "private-data" not in str([host.db.table.scan(), host.comments, host.edits, host.statuses])
    if uncertain:
        assert "Do not resubmit" in (host.shown() if mutation else host.comments[-1])
    else:
        assert label in host.comments[-1]
        assert (
            "Check the engine job, pinned dependencies and stack setup privately." in host.comments[-1]
        )
        if action == "drift":
            assert "a fresh preview" in host.comments[-1]
