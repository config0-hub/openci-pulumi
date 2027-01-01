"""Installed console over loopback, backed by the real hosted writer and Moto."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests
from botocore.exceptions import ClientError

from openci_pulumi.console import removed_view, snapshot, unmerged_view
from openci_pulumi.hosted import transport, workflow
from openci_pulumi.hosted.engine import FINALIZER_ERRORS
from openci_pulumi.hosted.registry import folder_key
from openci_pulumi.results import MARKER, Failure
from tests.hosted_harness import FOLDER, OTHER, IDENTITY, REGION


@pytest.fixture
def console(host, aws, tmp_path, request):
    endpoint, denied, _ = aws
    env = {
        "PATH": os.environ["PATH"],
        "AWS_REGION": REGION,
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_ENDPOINT_URL_DYNAMODB": endpoint,
        "OPENCI_REGISTRY_TABLE": "runs",
        "OPENCI_TRIGGER_ID": "demo",
    }
    if getattr(request, "param", None) == "no_credentials":
        del env["AWS_ACCESS_KEY_ID"], env["AWS_SECRET_ACCESS_KEY"]
        env["HOME"] = str(tmp_path)
    with subprocess.Popen(
        [str(Path(sys.executable).with_name("openci-pulumi")), "console", "--port", "0"],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            yield proc.stdout.readline().split()[-1]
        finally:
            proc.terminate()
            denied.discard("Query")


def get(console, **headers):
    return requests.get(console + "api/runs", headers={"X-OpenCI": "console", **headers}, timeout=10)


@pytest.mark.parametrize("console", ["no_credentials"], indirect=True)
def test_missing_credentials(console):
    response = get(console)
    assert response.status_code == 503 and "credentials" in response.text


def test_missing_config(tmp_path):
    proc = subprocess.run(
        [str(Path(sys.executable).with_name("openci-pulumi")), "console"],
        env={},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 2 and "OPENCI_TRIGGER_ID" in proc.stderr


def test_installed_console(console, host, aws):
    assert get(console).json()["runs"] == []
    plan = host.run("pulumi plan pipeline demo")
    assert len(get(console).json()["runs"]) == 1
    host.run("pulumi apply pipeline demo step 1")
    token = host.token()
    host.run("pulumi apply confirm " + token)
    host.run(host.api("report"))
    data = get(console)
    assert data.ok, data.text
    for secret in (
        token,
        "intent_id",
        "caller",
        "state_digest",
        "fingerprint",
        "private",
        "external_id",
    ):
        assert secret not in data.text
    runs = data.json()["runs"]
    assert len(runs) == 4
    assert sum(r["intent"] for r in runs) == 1
    assert "pr" not in next(r for r in runs if r["action"] == "report")
    preview = next(r for r in runs if r["id"] == plan["run_id"])
    assert preview["pr"] == 7
    assert [f["name"] for f in preview["folders"]] == [FOLDER, OTHER]
    assert preview["folders"][0]["changes"] == {"update": 1}
    assert get(console, Origin="https://example.org").status_code == 403
    assert get(console, Host="example.org").status_code == 403
    assert requests.get(console + "api/runs").status_code == 404
    assert requests.get(console + "api/runs?trigger=other").status_code == 404
    assert requests.post(console + "api/runs").status_code == 501
    assert requests.get(console + "icons.json").status_code == 404
    _, denied, requests_seen = aws
    assert {action for _, _, action in requests_seen} <= {"Query", "GetItem"}
    denied.add("Query")
    denied_response = get(console)
    assert denied_response.status_code == 503
    assert "credentials" in denied_response.text and "fixture denied" not in denied_response.text


def test_console_paging_and_scope(host):
    # The projected index is ALL. Cross DynamoDB's 1 MB page without exposing the padding.
    ids = []
    for i in range(5):
        host.now += 1
        row = host.run("pulumi drift " + FOLDER)
        row.update(padding="z" * 300000, reason="Target busy: <secret>")
        host.db.put(row)
        ids.append(row["run_id"])
    host.settings["trigger_id"] = "different"
    host.run("pulumi report " + OTHER)
    reads = []
    host.db.table.meta.client.meta.events.register(
        "before-parameter-build.dynamodb", lambda params, **kw: reads.append(params.copy())
    )
    data = snapshot(host.db.table, "demo")
    assert any("ExclusiveStartKey" in request for request in reads)
    assert all(request.get("ConsistentRead") for request in reads if "Key" in request)
    assert [r["id"] for r in data["runs"]] == ids[::-1]
    assert "padding" not in json.dumps(data) and "<secret>" not in json.dumps(data)
    assert all("reason" not in run for run in data["runs"])


def test_drift_evidence(host):
    run = host.run("pulumi drift pipeline demo")

    def folder():
        return snapshot(host.db.table, "demo")["runs"][0]["folders"][0]

    assert folder()["drift"] is True
    row = host.row
    row.update(drift_detected=False)
    host.db.put(row)
    assert "drift" not in folder()
    row.update(outcome="clean", changes={"same": 1})
    host.db.put(row)
    assert folder()["drift"] is False
    row["review"] = [dict(op="same", type="<private>", count=1)]
    host.db.put(row)
    assert "drift" not in folder() and "<private>" not in json.dumps(folder())
    row.update(status="failed", reason="secret")
    host.db.put(row)
    assert "drift" not in folder() and "reason" not in folder()
    host.db.table.delete_item(Key={"pk": run["pk"], "sk": folder_key(FOLDER)})
    assert folder() == {"name": FOLDER}
    run.update(expire_ttl=1)
    host.db.put(run)
    assert snapshot(host.db.table, "demo")["runs"] == []


@pytest.mark.skipif(not os.getenv("PLAYWRIGHT_PATH"), reason="Optional Chrome interaction checks")
def test_browser(console, host, monkeypatch):
    monkeypatch.setattr(transport, "time", workflow.time)
    host.now = -4500
    expired = host.run("pulumi plan pipeline demo")
    for folder, op in [(FOLDER, "replace"), (OTHER, "delete")]:
        row = host.db.get(expired["pk"], folder_key(folder))
        row.update(changes={op: 1, "same": 1})
        host.db.put(row)
    host.now = -1200
    for command in [
        "report pipeline demo",
        "drift " + FOLDER,
        "plan pipeline demo",
        "drift pipeline demo",
        "report " + OTHER,
        "drift " + FOLDER,
        "plan --destroy " + OTHER,
        "report " + FOLDER,
    ]:
        host.run("pulumi " + command)
        host.now += 90
    host.row.update(managed=2, review=[dict(op="managed", type="aws:sqs/queue:Queue", count=2)])
    host.db.put(host.row)
    host.run("pulumi drift " + OTHER)
    host.row = host.db.get("run#" + host.run_id, folder_key(OTHER))
    clean = host.db.get("run#" + host.run_id)
    clean["drift_detected"] = False
    host.db.put(clean)
    host.row.update(changes={"same": 1}, outcome="clean", drift_detected=False)
    host.db.put(host.row)
    before_drift = get(console).text
    host.now += 1
    host.fail.add(IDENTITY)
    host.run("pulumi drift " + FOLDER, "failed")
    host.fail.clear()
    host.now += 1
    host.accept(host.api())
    host.now += 1
    host.run("pulumi plan " + FOLDER)
    host.row.update(
        changes={"delete": 1}, review=[dict(op="delete", type="aws:sqs/queue:Queue", count=1)]
    )
    host.db.put(host.row)
    subprocess.run(
        ["node", "tests/console.cjs", console], input=before_drift, text=True, check=True, timeout=90
    )


def submit_change(host, action):
    plan = "plan --destroy" if action == "destroy" else "plan"
    host.run(f"pulumi {plan} {FOLDER}")
    host.now += 1
    host.run(f"pulumi {action} {FOLDER}")
    host.now += 1
    host.run_id = host.accept(host.hook(f"pulumi {action} confirm {host.token()}"))["run_id"]
    host.now += host.step("prepare")["wait"]


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("end", ["abort", "refused", "failed", "finalizer"])
def test_dispatch_outcome(host, action, end, monkeypatch):
    submit_change(host, action)

    def folder():
        run = next(r for r in snapshot(host.db.table, "demo")["runs"] if r["id"] == host.run_id)
        return run["folders"][0]

    if end == "refused":

        def denied(**kwargs):
            raise ClientError(
                {
                    "Error": {"Code": "AccessDeniedException", "Message": "private"},
                    "ResponseMetadata": {"HTTPStatusCode": 403, "RetryAttempts": 0},
                },
                "StartExecution",
            )

        monkeypatch.setattr(host, "start", denied)
        assert not host.step("submit", folder=FOLDER)["pending"]
        host.step("finish")
        assert folder()["reason"] == "Submission rejected"
    else:
        assert host.step("submit", folder=FOLDER)["pending"]
        assert not folder().get("uncertain")
        if end == "abort":
            host.step("abort")
        else:
            if end == "failed":
                host.fail.add(IDENTITY)
                host.engine(host.requests[-1])
            else:
                missing_result(host, "codebuild_stopped_without_result")
            assert not host.step("poll", folder=FOLDER)["pending"]
            host.step("finish")
    unsettled = end in ("abort", "finalizer")
    assert ("owner" in host.db.get("stack#" + IDENTITY)) == unsettled
    assert folder().get("uncertain", False) is unsettled
    if end == "finalizer":
        assert folder()["reason"] == "Uncertain mutation result (codebuild_stopped_without_result)"


def missing_result(host, label):
    trigger = host.requests[-1]["trigger_id"]
    raw = dict(trigger_id=trigger, status="failed", steps=[], error=label + ": private context")
    host.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(raw).encode())


@pytest.mark.parametrize("label", sorted(FINALIZER_ERRORS))
def test_finalizer_label(host, label):
    host.run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.step("prepare")
    host.step("submit", folder=FOLDER)
    missing_result(host, label)
    host.step("poll", folder=FOLDER)
    host.step("finish")
    data = snapshot(host.db.table, "demo")
    assert data["runs"][0]["folders"][0]["reason"] == label
    assert "private context" not in json.dumps(data)


@pytest.mark.skipif(not os.getenv("PLAYWRIGHT_PATH"), reason="Optional Chrome interaction checks")
def test_browser_transitions(console, host, monkeypatch):
    host.now = -600
    host.run("pulumi drift " + FOLDER)
    host.now += 10
    host.target["stack"] = "inbox-v2"
    execute = host.execute

    def mixed(*args):
        code, output = execute(*args)
        result = json.loads(output.removeprefix(MARKER))
        if result["folder"] == OTHER:
            return 1, "Bootstrap failed"
        result.update(changes={"same": 1}, outcome="clean")
        return code, MARKER + json.dumps(result)

    with monkeypatch.context() as patch:
        patch.setattr(host, "execute", mixed)
        host.run("pulumi drift pipeline demo", "failed")
    host.now += 10
    host.run_id = host.accept(host.hook(f"pulumi plan --destroy {FOLDER},{OTHER}"))["run_id"]
    accepted = get(console).json()
    assert [f["name"] for f in accepted["runs"][0]["folders"]] == [FOLDER, OTHER]
    assert host.step("prepare")["folders"] == [OTHER, FOLDER]
    host.step("abort")
    host.now += 10
    submit_change(host, "apply")
    assert host.step("submit", folder=FOLDER)["pending"]
    host.step("abort")
    subprocess.run(
        ["node", "tests/console.cjs", console, "transitions"],
        input=json.dumps(accepted),
        text=True,
        check=True,
        timeout=90,
    )


@pytest.mark.skipif(not os.getenv("PLAYWRIGHT_PATH"), reason="Optional Chrome interaction checks")
def test_browser_partial_and_busy(console, host):
    host.fail.add("pulumistate/settings")
    partial = []
    for action in ("plan", "plan --destroy", "report"):
        run = host.run(f"pulumi {action} pipeline demo", "failed")
        partial.append(run["run_id"])
        host.now += 1
    host.fail.clear()
    submit_change(host, "apply")
    assert host.step("submit", folder=FOLDER)["pending"]
    host.step("abort")
    owner = host.run_id
    host.now += 1
    busy = host.run("pulumi plan " + FOLDER, "failed")
    assert busy["reason"] == "Target busy"
    assert host.db.get("stack#" + IDENTITY)["owner"] == owner != busy["run_id"]
    subprocess.run(
        ["node", "tests/console.cjs", console, "failures", busy["run_id"], *partial],
        check=True,
        timeout=90,
    )


def busy_checkpoint(host, action, locked):
    plan = "plan --destroy" if action == "destroy" else "plan"
    host.run(f"pulumi {plan} pipeline demo")
    host.now += 1
    host.run(f"pulumi {action} pipeline demo step 1")
    token = host.token()
    host.now += 1
    host.run_id = owner = host.accept(host.hook("pulumi report " + locked))["run_id"]
    host.step("prepare")
    assert host.step("submit", folder=locked)["pending"]
    host.now += 1
    run = host.run(f"pulumi {action} confirm {token}", "failed")
    assert run["reason"] == "Target busy"
    for name, identity in run["identities"].items():
        assert host.db.get("stack#" + identity).get("owner") == (owner if name == locked else None)
    return run["run_id"]


@pytest.mark.parametrize(
    "action,requested,locked", [("apply", FOLDER, OTHER), ("destroy", OTHER, FOLDER)]
)
def test_busy_checkpoint(console, host, action, requested, locked):
    run_id = busy_checkpoint(host, action, locked)
    run = get(console).json()["runs"][0]
    assert run["id"] == run_id and run["pipeline"] == "demo" and run["step"] == 1
    assert run["folders"] == [{"name": requested}]
    assert run["selection"] == [requested, locked]


@pytest.mark.skipif(not os.getenv("PLAYWRIGHT_PATH"), reason="Optional Chrome interaction checks")
def test_browser_recovery(console, host):
    host.now = -300
    host.fail.add(IDENTITY)
    failed = host.run("pulumi drift " + FOLDER, "failed")
    host.fail.clear()
    host.now += 1
    apply = busy_checkpoint(host, "apply", OTHER)
    host.now += 1
    pipeline = host.run("pulumi drift pipeline demo", "failed")
    host.now += 1
    busy = host.run("pulumi drift " + OTHER, "failed")
    host.now += 1
    host.run_id = host.accept(host.hook("pulumi drift " + FOLDER))["run_id"]
    host.step("prepare")
    assert host.step("submit", folder=FOLDER)["pending"]
    host.step("abort")
    ids = [apply, pipeline["run_id"], busy["run_id"], host.run_id, failed["run_id"]]
    subprocess.run(["node", "tests/console.cjs", console, "recovery", *ids], check=True, timeout=90)


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_head_moved_before_confirmation_check(console, host, action):
    plan = "plan --destroy" if action == "destroy" else "plan"
    host.run(f"pulumi {plan} {FOLDER}")
    host.run(f"pulumi {action} {FOLDER}")
    token = host.token()
    commands = [f"{action} confirm {token}", f"{action} {FOLDER}", f"{plan} {FOLDER}"]
    ids = [host.accept(host.hook("pulumi " + command))["run_id"] for command in commands]
    host.head = "b" * 40
    for run_id in ids:
        host.run_id = run_id
        host.step("prepare")
        assert "Head moved" in host.comments[-1]
    advice = "Check the previous run. Do not resubmit while its outcome is uncertain."
    assert advice in host.comments[-3]
    data = get(console)
    assert token not in data.text
    views = {r["id"]: r for r in data.json()["runs"]}
    assert views[ids[0]]["reason"] == "Head moved" and views[ids[0]]["folders"] == []
    assert all("reason" not in views[key] for key in ids[1:])
    if os.getenv("PLAYWRIGHT_PATH"):
        subprocess.run(
            ["node", "tests/console.cjs", console, "moved", advice, *ids], check=True, timeout=90
        )


@pytest.mark.skipif(not os.getenv("PLAYWRIGHT_PATH"), reason="Optional Chrome interaction checks")
def test_browser_history_and_confirmations(console, host):
    host.now = -600
    host.target["stack"] = "notification-delivery-production-us-east-1"
    for _ in range(13):
        host.run("pulumi drift " + FOLDER)
        host.now += 10
    plan = host.run("pulumi plan --destroy pipeline demo")
    request = host.run("pulumi destroy pipeline demo step 1")
    destroy = host.run("pulumi destroy confirm " + host.token())
    host.now += 10
    submit_change(host, "apply")
    token = host.db.get("run#" + host.run_id)["confirm"]
    assert host.step("submit", folder=FOLDER)["pending"]
    host.step("abort")
    host.head = host.source_sha = "b" * 40
    duplicate = host.run("pulumi apply confirm " + token, "failed")
    assert token not in get(console).text
    ids = [run["run_id"] for run in (duplicate, plan, request, destroy)]
    subprocess.run(["node", "tests/console.cjs", console, "history", *ids], check=True, timeout=90)


def automatic(host, *names, status="modified"):
    host.settings["auto_plan"] = True
    host.files = [dict(filename=name, status=status) for name in names]
    host.pushed = f"2026-12-01T10:{len(host.pushes):02}:00Z"
    host.pushes.append(host.pushed)
    return host.run(host.push())


@pytest.fixture
def result_runs(host):
    """Real runs of every new result: automatic, skipped, older, unmerged, risky and drifted."""
    host.pushes = []
    host.now = -900
    drift = host.run("pulumi drift pipeline demo")
    host.now += 10
    host.pulls[5] = dict(state="open", merged=False, user={"login": "sam"})
    target = host.db.get("stack#" + IDENTITY)
    target["last_apply"] = dict(
        pr_number=5, repo_name="my-org/infra", applied_at=1796000000, complete=False
    )
    target["last_apply"]["earlier"] = [dict(target["last_apply"], pr_number=4, complete=True)]
    host.pulls[4] = dict(host.pulls[5], state="closed")
    host.db.put(target)
    plan = automatic(host, FOLDER + "/__main__.py", OTHER + "/__main__.py")
    row = host.db.get(plan["pk"], folder_key(FOLDER))
    review = [dict(op="create", type=f"aws:sns/topic{n}:Topic{n}", count=1) for n in range(6)]
    review += [dict(op="delete", type="aws:sqs/queue:Queue", count=2)]
    review += [dict(op="replace", type="aws:sns/topic:Topic", count=1)]
    row.update(changes={"create": 6, "delete": 2, "replace": 1, "same": 1}, review=review)
    row.update(review_types=sorted({item["type"] for item in review}))
    host.db.put(row)
    row = host.db.get(plan["pk"], folder_key(OTHER))
    row["apply_history_unknown"] = True
    host.db.put(row)
    host.now += 10
    skipped = automatic(host, "README.md", OTHER + "/Pulumi.yaml", status="removed")
    host.now += 10
    host.fail.add("pulumistate/settings")
    failed = host.run("pulumi plan pipeline demo", "failed")
    host.fail.clear()
    host.now += 10
    clean = host.run("pulumi drift " + OTHER)
    row = host.db.get(clean["pk"], folder_key(OTHER))
    row.update(changes={"same": 1}, outcome="clean", drift_detected=False)
    host.db.put(row)
    clean["drift_detected"] = False
    host.db.put(clean)
    return dict(drift=drift, plan=plan, skipped=skipped, failed=failed, clean=clean)


def test_result_fields(host, result_runs):
    data = snapshot(host.db.table, "demo")
    runs = {run["id"]: run for run in data["runs"]}
    plan, skipped = (runs[result_runs[name]["run_id"]] for name in ("plan", "skipped"))
    assert plan["automatic"] == "synchronize" and plan["pr"] == 7
    earlier = plan["folders"][0]["unmerged_apply"]
    (older,) = earlier.pop("earlier")
    assert earlier.pop("checked_at") > 0
    assert older["pr_number"] == 4 and older["state"] == "closed" and older["complete"] is True
    assert earlier == dict(
        pr_number=5, state="open", complete=False, applied_at=1796000000, author="sam"
    )
    assert "unmerged_apply" not in plan["folders"][1]
    assert [folder.get("apply_history_unknown") for folder in plan["folders"]] == [None, True]
    assert skipped["skipped"] is True and skipped["removed_folders"] == [OTHER]
    assert skipped["folders"] == [] and skipped["removed_count"] == 1
    assert "automatic" not in runs[result_runs["failed"]["run_id"]]


@pytest.mark.parametrize("count", [20, 21, 45])
def test_many_removed_projects_keep_every_run_readable(console, host, count):
    before = host.run("pulumi drift " + FOLDER)
    names = [f"examples/p{n:02}" for n in range(count)]
    for name in names:
        host.settings["targets"][name] = dict(host.target, prefix=name.split("/")[1])
    host.pushes = []
    host.now += 1
    run = automatic(host, *(name + "/Pulumi.yaml" for name in names[:20]), status="removed")
    # Rows from before the limit covered removals can hold more.
    run["removed_folders"] = names
    host.db.put(run)
    host.now += 1
    after = host.run("pulumi plan " + FOLDER)
    response = get(console)
    assert response.ok, response.text
    runs = response.json()["runs"]
    assert [r["id"] for r in runs] == [r["run_id"] for r in (after, run, before)]
    assert runs[1]["removed_folders"] == names[:20] and runs[1]["removed_count"] == count
    assert runs[1]["skipped"] and runs[0]["folders"][0]["outcome"] == "previewed"
    if os.getenv("PLAYWRIGHT_PATH"):
        subprocess.run(
            ["node", "tests/console.cjs", console, "removed", run["run_id"], str(count)],
            check=True,
            timeout=90,
        )


@pytest.mark.parametrize(
    "names", ["examples", [OTHER, OTHER], ["../private"], [OTHER] * 21, ["a"] * 20 + ["<b>"], [7]]
)
def test_invalid_removed_names_are_refused(names):
    with pytest.raises(Failure):
        removed_view(names)


def test_rejected_confirmation_is_only_an_attempt(console, host):
    host.settings["operators"].append("second-operator")
    host.run("pulumi plan " + FOLDER)
    request = host.run("pulumi apply " + FOLDER)
    token = host.token()
    good = host.run("pulumi apply confirm " + token)
    replay = host.run(host.hook("pulumi apply confirm " + token, "second-operator"), "failed")
    data = get(console)
    assert token not in data.text
    runs = {r["id"]: r for r in data.json()["runs"]}
    assert "confirmed" not in runs[request["run_id"]]
    assert runs[good["run_id"]]["confirmed"] is True
    assert runs[good["run_id"]]["requested_by"] == "ci-service"
    view = runs[replay["run_id"]]
    assert view["confirmed"] is False and view["actor"] == "second-operator"
    assert "requested_by" not in view
    if os.getenv("PLAYWRIGHT_PATH"):
        ids = [run["run_id"] for run in (request, good, replay)]
        subprocess.run(["node", "tests/console.cjs", console, "people", *ids], check=True, timeout=90)


def test_unchanged_preview_keeps_the_unmerged_notice(host):
    run = host.run("pulumi plan " + FOLDER)
    row = host.db.get(run["pk"], folder_key(FOLDER))
    earlier = dict(pr_number=5, state="open", complete=True, applied_at=1, checked_at=1)
    row.update(changes={"same": 1}, review=[], unmerged_apply=earlier)
    host.db.put(row)
    assert snapshot(host.db.table, "demo")["runs"][0]["folders"][0]["unmerged_apply"] == earlier


def test_interrupted_preview_shows_the_finished_sibling(host):
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    host.step("prepare")
    for name in (FOLDER, OTHER):
        host.step("submit", folder=name)
    host.engine(host.requests[0])
    host.step("poll", folder=FOLDER)
    host.step("abort")
    good, unknown = snapshot(host.db.table, "demo")["runs"][0]["folders"]
    assert good["outcome"] == "previewed" and "uncertain" not in good
    assert unknown["uncertain"] is True and "outcome" not in unknown


def test_requester_confirmer_and_newer_head(host):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    run = host.run("pulumi apply confirm " + host.token())

    def confirmed():
        return next(r for r in snapshot(host.db.table, "demo")["runs"] if r["id"] == run["run_id"])

    run.update(requested_by="<script>", newer_head="<script>", removed_folders=[OTHER], skipped=True)
    host.db.put(run)
    view = confirmed()
    assert not {"requested_by", "newer_head", "removed_folders", "skipped"} & set(view)
    run.update(requested_by="sam", newer_head="b" * 40)
    host.db.put(run)
    view = confirmed()
    assert view["requested_by"] == "sam" and view["newer_head"] == "b" * 40


@pytest.mark.parametrize(
    "change",
    [
        dict(pr_number="5"),
        dict(pr_number=0),
        dict(pr_number=True),
        dict(state="merged"),
        dict(complete="no"),
        dict(applied_at=-1),
        dict(checked_at=None),
    ],
)
def test_malformed_unmerged_apply_is_dropped(change):
    found = dict(pr_number=5, state="open", complete=True, applied_at=1, checked_at=1)
    assert unmerged_view(dict(found, title="private", author="<b>")) == found
    assert unmerged_view(dict(found, **change)) is None
    assert unmerged_view("private") is None
    assert unmerged_view(dict(found, earlier=[dict(found, title="private"), dict(found, **change)])) == (
        dict(found, earlier=[found])
    )


@pytest.mark.skipif(not os.getenv("PLAYWRIGHT_PATH"), reason="Optional Chrome interaction checks")
def test_browser_results(console, result_runs):
    ids = [result_runs[name]["run_id"] for name in ("drift", "plan", "skipped", "failed", "clean")]
    subprocess.run(["node", "tests/console.cjs", console, "results", *ids], check=True, timeout=90)


def test_busy_holder_and_lost_commit_status(host):
    host.run("pulumi plan " + FOLDER)
    run = host.run("pulumi plan " + FOLDER)
    run.update(reason="Target busy", busy_folder=FOLDER, commit_status_failed=True)
    run.update(busy_run=dict(action="apply", pr_number=5, ended=False, private="value"))
    host.db.put(run)
    view = next(r for r in snapshot(host.db.table, "demo")["runs"] if r["id"] == run["run_id"])
    assert view["busy_run"] == {"action": "apply", "pr": 5} and view["commit_status_failed"] is True
    for bad in ("private", dict(action="private"), None):
        run["busy_run"] = bad
        host.db.put(run)
        views = {r["id"]: r for r in snapshot(host.db.table, "demo")["runs"]}
        assert "busy_run" not in views[run["run_id"]]
