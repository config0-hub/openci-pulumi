"""One comment per change, commit statuses, skip notices and advice, through the real handlers."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from openci_pulumi.hosted import comments, github, ingress, notices, status, workflow
from openci_pulumi.hosted.registry import Registry, folder_key
from openci_pulumi.results import MARKER
from tests.hosted_harness import FOLDER, IDENTITY, OTHER, SHA
from tests.test_hosted_results import head, item, results, visible

PLAN = "openci-pulumi/preview/"


def change(host, action="apply"):
    host.run(f"pulumi {'plan --destroy' if action == 'destroy' else 'plan'} {FOLDER}")
    host.run(f"pulumi {action} {FOLDER}")
    return len(host.comments)


def machine_data(text):
    (found,) = re.findall(r"```json\n(.*?)\n```", text, flags=re.S)
    return json.loads(found)


def states(host):
    return {entry["context"]: entry["state"] for entry in host.statuses}


def github_calls(host, monkeypatch, refuse):
    """Let GitHub refuse the matching requests. Everything else works."""
    answer = host.answer

    def limited(path, body=None, method=None, limit=None):
        if refuse(path, method):
            raise github.Failure("GitHub request failed")
        return answer(path, body, method, limit)

    monkeypatch.setattr(host, "answer", limited)


def unread(monkeypatch, lost):
    """Let the registry refuse the matching reads."""
    get = Registry.get

    def limited(self, pk, sk="meta"):
        if lost(pk, sk):
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
        return get(self, pk, sk)

    monkeypatch.setattr(Registry, "get", limited)


def start(host, command):
    """Accept a command and dispatch its first folder. Return the run and its engine request."""
    event = host.hook(command) if isinstance(command, str) else command
    host.run_id = host.accept(event)["run_id"]
    prepared = host.step("prepare")
    host.now += prepared["wait"]
    assert host.step("submit", folder=prepared["folders"][0])["pending"]
    return host.run_id, host.requests[-1]


def end(host, run_id, request, folder=FOLDER):
    host.run_id = run_id
    host.engine(request)
    host.step("poll", folder=folder)
    host.step("finish")


# The confirmation request


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_prompt_leads_with_the_decision(host, monkeypatch, action):
    review = [item("delete", 2), item("replace"), item("create")]
    evidence = dict(changes={"delete": 2, "replace": 1, "create": 1, "same": 1}, review=review)
    results(host, monkeypatch, messages=evidence)
    change(host, action)
    text = host.comments[-1]
    assert head(text) == (
        f"## ⚠️ Confirm Pulumi {action} of `{FOLDER}`: 2 to delete, 1 to replace, 1 to create"
    )
    seen = visible(text)
    assert seen.index(
        f"**Confirm this {action}** of `{FOLDER}` in AWS account `123456789012`"
    ) < seen.index("- delete 2 × aws:sqs/queue:Queue")
    token = host.token()
    assert seen.count("pulumi ") == 1
    assert f"```text\npulumi {action} confirm {token}\n```" in seen
    assert re.search(r"before \*\*\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\*\*", seen)
    assert f"Commit `{SHA[:7]}`. Requested by ci-service." in seen
    assert SHA not in seen and "intent-" not in seen
    data = machine_data(text)
    assert list(data) == ["intent_id", "confirm_token", "expires_at", "pipeline", "step"]
    record = host.db.get("intent#" + token)
    assert data["expires_at"] == record["expires_at"] and data["intent_id"] == record["intent_id"]
    source = record["source_run_id"]
    assert f"openci-pulumi {action} `{FOLDER}` from plan `{source}` at `{SHA}`." in text


def test_prompt_near_the_limit_keeps_what_decides(host, monkeypatch):
    types = [f"aws:{'a' * 92}{i:04}:{'B' * 96}" for i in range(100)]
    run = dict(run_id="1" * 64, commit_hash=SHA, repo_name="o/r", actor="sam", action="apply")
    applied = dict(pr_number=5, state="open", complete=True, applied_at=1, checked_at=1, author="x" * 39)
    row = dict(
        folder=FOLDER,
        action="plan",
        outcome="previewed",
        changes={"delete": 100, "replace": 100},
        review=[item(op, 1, kind) for kind in types for op in ("delete", "replace")],
        unmerged_apply=dict(applied, earlier=[applied] * 400),
        **{k: "x" * 63 for k in ("account", "region", "project", "stack", "identity")},
    )
    intent = dict(action="apply", folders=[FOLDER], expires_at=1, token="a" * 8, intent_id="intent-1")
    intent.update(source_run_id="2" * 64, commit_hash=SHA)
    text = comments.prompt(run, intent, row)
    assert len(text) < github.COMMENT_LIMIT
    assert "100 to delete, 100 to replace" in head(text) and "**WARNING" in text
    shown = len(re.findall("^- (?:delete|replace) ", text, flags=re.M))
    assert 0 < shown < 200 and f"{200 - shown} of 200 change groups are too long" in visible(text)
    assert "last applied here and is not merged" in text
    assert visible(text).count("pulumi apply confirm " + "a" * 8) == 1
    assert machine_data(text)["confirm_token"] == "a" * 8


# One comment per change


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_one_comment_from_request_to_result(host, action):
    prompt = change(host, action)
    token = host.token()
    asked = machine_data(host.comments[-1])
    host.run_id = host.accept(host.hook(f"pulumi {action} confirm {token}"))["run_id"]
    host.now += host.step("prepare")["wait"]
    waiting = host.shown(prompt)
    assert head(waiting).endswith(": confirmed") and "Do not confirm again" in waiting
    assert re.search(r"does not start before \*\*\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\*\*", waiting)
    assert f"openci-pulumi **{action} accepted** · run `{host.run_id}`" in waiting
    assert host.step("submit", folder=FOLDER)["pending"]
    assert head(host.shown(prompt)).endswith(": running")
    host.engine(host.requests[-1])
    host.step("poll", folder=FOLDER)
    host.step("finish")
    text = host.shown(prompt)
    assert head(text) == f"## ✅ Pulumi {action} of `{FOLDER}` finished"
    assert f"openci-pulumi **{action} succeeded** · `{host.run_id}` at `{SHA}`" in text
    assert machine_data(text) == asked and "This token was used once" in text
    assert f"{action} confirm" not in text
    assert len(host.comments) == prompt
    # A later change has its own comment, and this one stays as history.
    host.now += 2
    assert change(host, action) == prompt + 3
    assert host.shown(prompt) == text


def test_failed_change_stays_in_its_comment(host):
    prompt = change(host)
    host.fail.add(IDENTITY)
    host.run("pulumi apply confirm " + host.token(), "failed")
    text = host.shown(prompt)
    assert "failed" in head(text) and "Check for partial changes" in text
    assert "Nothing was changed" not in text and len(host.comments) == prompt


def test_deleted_prompt_gets_one_new_comment(host, monkeypatch):
    prompt = change(host)
    github_calls(host, monkeypatch, lambda path, method: path == f"issues/comments/{prompt}")
    run = host.run("pulumi apply confirm " + host.token())
    assert "notification_failed" not in run and len(host.comments) == prompt + 1
    assert "accepted" in host.comments[prompt]
    assert head(host.shown(prompt + 1)) == f"## ✅ Pulumi apply of `{FOLDER}` finished"


def test_request_from_before_the_upgrade_still_works(host):
    prompt = change(host)
    request = host.run_id
    host.db.table.delete_item(Key={"pk": "run#" + request, "sk": "prompt"})
    host.run("pulumi apply confirm " + host.token())
    assert host.shown(prompt) == host.comments[prompt - 1]
    assert "finished" in head(host.shown(prompt + 1)) and len(host.comments) == prompt + 1


def test_result_is_posted_when_no_earlier_comment_can_change(host, monkeypatch):
    prompt = change(host)
    github_calls(host, monkeypatch, lambda path, method: method == "PATCH")
    run = host.run("pulumi apply confirm " + host.token())
    assert "notification_failed" not in run and len(host.comments) == prompt + 2
    assert head(host.comments[-1]) == f"## ✅ Pulumi apply of `{FOLDER}` finished"


@pytest.mark.parametrize("cause", ["deleted", "older", "lost edit"])
def test_running_shows_in_the_comment_that_follows_the_run(host, monkeypatch, cause):
    prompt = change(host)
    token, asked, lost = host.token(), machine_data(host.comments[-1]), []
    if cause == "deleted":
        github_calls(host, monkeypatch, lambda path, method: path == f"issues/comments/{prompt}")
    elif cause == "older":
        host.db.table.delete_item(Key={"pk": "run#" + host.run_id, "sk": "prompt"})
    else:
        # The first edit shows the wait. Only the next one is lost.
        github_calls(
            host,
            monkeypatch,
            lambda path, method: method == "PATCH" and lost.append(1) or len(lost) == 2,
        )
    run_id, request = start(host, "pulumi apply confirm " + token)
    active = prompt if cause == "lost edit" else prompt + 1
    assert head(host.shown(active)) == f"## ⏳ Pulumi apply of `{FOLDER}`: running"
    assert "can stop" not in host.shown(active) and "does not start" not in host.shown(active)
    end(host, run_id, request)
    assert head(host.shown(active)) == f"## ✅ Pulumi apply of `{FOLDER}` finished"
    assert len(host.comments) == active and len(host.mutations) == 1
    assert machine_data(host.shown(prompt)) == asked


def test_waiting_text_stays_true_when_no_edit_shows_the_start(host, monkeypatch):
    prompt = change(host)
    token, tried = host.token(), []
    answer = host.answer

    def limited(path, body=None, method=None, limit=None):
        if method == "PATCH" and ": running" in body["body"]:
            tried.append(path)
            raise OSError("lost")
        return answer(path, body, method, limit)

    monkeypatch.setattr(host, "answer", limited)
    run_id, request = start(host, "pulumi apply confirm " + token)
    text = host.shown(prompt)
    assert len(tried) == 2 and "not started" not in text
    assert "can stop this Step Functions run until then" in text
    assert "After that time Pulumi can be running" in text
    end(host, run_id, request)
    assert "finished" in head(host.shown(prompt)) and len(host.comments) == prompt


@pytest.mark.parametrize("lost", ["request", "progress", "both"])
def test_lost_registry_read_keeps_the_record_and_the_result(host, monkeypatch, lost):
    prompt = change(host)
    token, asked = host.token(), machine_data(host.comments[-1])
    run_id, request = start(host, "pulumi apply confirm " + token)
    host.engine(request)
    host.step("poll", folder=FOLDER)
    parts = {"request": ("prompt",), "progress": ("progress",), "both": ("prompt", "progress")}[lost]
    unread(
        monkeypatch,
        lambda pk, sk: sk in parts or ("prompt" in parts and pk.startswith("intent#")),
    )
    host.step("finish")
    text = host.shown(prompt)
    assert head(text) == f"## ✅ Pulumi apply of `{FOLDER}` finished"
    assert machine_data(text) == asked and len(host.comments) == prompt


def test_unreadable_request_at_the_start_keeps_the_record(host, monkeypatch):
    prompt = change(host)
    token, asked = host.token(), machine_data(host.comments[-1])
    with monkeypatch.context() as patch:
        unread(patch, lambda pk, sk: sk == "prompt")
        run_id, request = start(host, "pulumi apply confirm " + token)
    assert host.shown(prompt) == host.comments[prompt - 1]
    assert head(host.shown(prompt + 1)).endswith(": running")
    end(host, run_id, request)
    # The result goes to the request again, and the other comment points to it.
    assert "finished" in head(host.shown(prompt)) and machine_data(host.shown(prompt)) == asked
    assert f"[See the result]({host.comment_url(prompt)})" in host.shown(prompt + 1)
    assert len(host.comments) == prompt + 1


def test_refused_confirmations_never_touch_the_comment(host):
    prompt = change(host)
    token = host.token()
    host.run("pulumi apply confirm " + token)
    final = host.shown(prompt)
    host.run("pulumi apply confirm " + token, "failed")
    assert host.shown(prompt) == final and "already used" in host.comments[-1]
    assert "Nothing was changed" not in host.comments[-1]
    host.now += 2
    late = change(host)
    token = host.token()
    host.now += 601
    host.run("pulumi apply confirm " + token, "failed")
    assert host.shown(late) == host.comments[late - 1]
    assert "expired" in host.comments[-1] and "**Nothing was changed by this run.**" in host.comments[-1]


@pytest.mark.parametrize("claimed", [False, True])
def test_interrupted_change_is_never_called_over(host, claimed):
    prompt = change(host)
    host.run_id = host.accept(host.hook("pulumi apply confirm " + host.token()))["run_id"]
    host.now += host.step("prepare")["wait"]
    assert host.step("submit", folder=FOLDER)["pending"]
    if claimed:
        # An earlier attempt stopped between its claim and its post.
        assert host.db.claim_reply("run#" + host.run_id, "summary")
    host.step("abort")
    text = host.shown(prompt)
    assert head(text) == f"## ❔ Pulumi apply of `{FOLDER}`: result unknown"
    assert "Do not resubmit" in text and "Nothing was changed" not in text
    assert len(host.comments) == prompt
    assert host.db.get("stack#" + IDENTITY)["owner"] == host.run_id


# Commit statuses


def test_statuses_tell_each_folder_apart(host, monkeypatch):
    results(host, monkeypatch, messages=dict(changes={"delete": 1}, review=[item("delete")]))
    host.run("pulumi plan pipeline demo")
    assert states(host) == {PLAN + FOLDER: "success", PLAN + OTHER: "success"}
    first = host.statuses[0]
    assert first["sha"] == SHA and first["description"] == "1 to delete"
    assert first["target_url"] == host.comment_url(2)
    host.statuses.clear()
    host.fail.add("pulumistate/settings")
    host.run("pulumi plan pipeline demo", "failed")
    good, bad = host.statuses
    assert (good["state"], bad["state"]) == ("success", "failure")
    assert "run is incomplete" in good["description"] and "1 to delete" in good["description"]
    assert bad["description"] == "Preview failed: Engine job failed"
    assert "sensitive-output" not in str(host.statuses)
    host.fail.clear()
    host.statuses.clear()
    host.run("pulumi plan --destroy " + FOLDER)
    assert states(host) == {"openci-pulumi/destroy-preview/" + FOLDER: "success"}


def test_no_status_without_a_preview_result(host):
    host.run(host.api())
    host.run("pulumi drift " + FOLDER)
    host.run("pulumi report " + FOLDER)
    host.settings["auto_plan"] = True
    host.files = [dict(filename="README.md", status="modified")]
    assert host.run(host.push())["skipped"]
    assert not host.statuses
    change(host)
    host.statuses.clear()
    host.run("pulumi apply confirm " + host.token())
    assert not host.statuses


def test_uncertain_and_unpublished_previews_are_errors(host, monkeypatch):
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    host.step("prepare")
    for name in (FOLDER, OTHER):
        host.step("submit", folder=name)
    host.engine(host.requests[0])
    host.step("poll", folder=FOLDER)
    host.step("abort")
    # The comment says not to resubmit. No folder of an interrupted run can look finished beside it.
    assert states(host) == {PLAN + FOLDER: "error", PLAN + OTHER: "error"}
    assert "Do not resubmit" in host.shown() and "1 to update" in host.statuses[0]["description"]
    host.statuses.clear()
    github_calls(host, monkeypatch, lambda path, method: path == "issues/7/comments")
    host.run("pulumi plan " + FOLDER, "failed")
    assert states(host) == {PLAN + FOLDER: "error"}
    assert "Full review not published" in host.statuses[0]["description"]
    assert "target_url" not in host.statuses[0]


def test_interrupted_preview_is_red_after_its_only_folder_finished(host):
    _, request = start(host, "pulumi plan " + FOLDER)
    host.engine(request)
    host.step("poll", folder=FOLDER)
    host.step("abort")
    (entry,) = host.statuses
    assert entry["state"] == "error" and "1 to update" in entry["description"]
    assert entry["description"].startswith("Run interrupted. Check it before a new preview.")
    assert "Do not resubmit" in host.shown(2) and "not published" not in entry["description"]


def test_uncertain_sibling_takes_nothing_from_a_published_folder(host):
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    host.step("prepare")
    for name in (FOLDER, OTHER):
        host.step("submit", folder=name)
    host.engine(host.requests[0])
    host.step("poll", folder=FOLDER)
    row = host.db.get("run#" + host.run_id, folder_key(OTHER))
    host.db.put(row | {"status": "infrastructure_error"})
    host.step("finish")
    assert states(host) == {PLAN + FOLDER: "success", PLAN + OTHER: "error"}
    text = host.statuses[0]["description"]
    assert "cannot authorize a change" in text and "again" not in text


@pytest.mark.parametrize("lost", ["answer", "end"])
def test_unconfirmed_review_is_not_called_unpublished(host, monkeypatch, lost):
    _, request = start(host, "pulumi plan " + FOLDER)
    host.engine(request)
    host.step("poll", folder=FOLDER)
    put, answer, failed = Registry.put, host.answer, []

    def no_answer(path, body=None, method=None, limit=None):
        reply = answer(path, body, method, limit)
        if path == "issues/7/comments":
            raise OSError("private-answer")
        return reply

    def no_end(self, row, **kwargs):
        if row.get("review_published") and not failed:
            failed.append(1)
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "PutItem")
        return put(self, row, **kwargs)

    if lost == "answer":
        monkeypatch.setattr(host, "answer", no_answer)
        host.step("finish")
    else:
        monkeypatch.setattr(Registry, "put", no_end)
        with pytest.raises(RuntimeError):
            host.step("finish")
        host.step("abort")
        assert "Planning" not in host.shown(1) and "result unknown" in host.shown(1)
    assert "could not be posted" not in host.shown(1) and "Look on this pull request" in host.shown(1)
    # The review is on the PR, but the controller cannot know that.
    assert len(host.comments) == 2 and "1 to update" in head(host.comments[1])
    (entry,) = host.statuses
    assert entry["state"] == "error" and "private" not in str(entry)
    assert "Not confirmed that the full review was published" in entry["description"]


@pytest.mark.parametrize("code,certain", [(403, True), (422, True), (502, False), (504, False)])
def test_only_a_refusal_proves_that_nothing_was_posted(monkeypatch, code, certain):
    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args):
            pass

        def getresponse(self):
            return SimpleNamespace(status=code, read=lambda limit: b'{"message": "private-answer"}')

        def close(self):
            pass

    monkeypatch.setattr(github, "HTTPSConnection", Connection)
    with pytest.raises(github.Failure, match="^GitHub request failed$") as caught:
        github.GitHub({"repo": "my-org/infra", "github_token": "x"}).comment(7, "text")
    assert workflow.refused(caught.value) is certain


def test_registry_trouble_with_a_status_is_recorded(host, monkeypatch, caplog):
    host.overrides[FOLDER + "/Pulumi.yaml"] = "name: ["
    covered = status.covered

    def limited(db, run, identity):
        if identity == IDENTITY:
            raise ClientError({"Error": {"Code": "private-code"}}, "GetItem")
        return covered(db, run, identity)

    monkeypatch.setattr(status, "covered", limited)
    run = host.run(f"pulumi plan {FOLDER},{OTHER}", "failed")
    assert run["commit_status_failed"] is True and "notification_failed" not in run
    assert states(host) == {PLAN + OTHER: "failure"}
    assert f"No commit status for run {run['run_id']}: ClientError" in caplog.text
    assert "private-code" not in caplog.text


def test_folders_that_differ_only_by_case_keep_their_own_status(host):
    upper, lower = "apps/Web", "apps/web"
    target = {k: host.target[k] for k in ("project", "stack", "timeout", "apply", "destroy")}
    host.settings["targets"] = {
        upper: dict(target, prefix="one", review_types=[]),
        lower: dict(target, prefix="two", review_types=[]),
    }
    for folder in (upper, lower):
        for name in comments.INPUTS:
            host.overrides[f"{folder}/{name}"] = Path(FOLDER, name).read_text()
    host.fail.add("pulumistate/one")
    host.run("pulumi plan " + upper, "failed")
    host.run("pulumi plan " + lower)
    # GitHub keeps the last status per context and ignores case.
    kept = {entry["context"].lower(): entry["state"] for entry in host.statuses}
    assert sorted(kept.values()) == ["failure", "success"]
    assert kept[PLAN + lower] == "success"
    # The documented command gives this value: printf %s apps/Web | sha256sum | cut -c1-12
    assert states(host)[PLAN + "apps/Web#f341f0036e08"] == "failure"


def test_refused_preview_fails_its_status(host):
    host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "apply: yes please"
    host.run(f"pulumi plan {FOLDER},{OTHER}", "failed")
    assert states(host) == {PLAN + FOLDER: "failure", PLAN + OTHER: "failure"}
    assert host.statuses[0]["description"].startswith("Not previewed: Invalid folder gate apply in")
    # A folder that is not registered gets no context that nothing could ever turn green.
    host.statuses.clear()
    host.run("pulumi plan examples/unknown," + FOLDER, "failed")
    assert [entry["context"] for entry in host.statuses] == [PLAN + FOLDER]
    text = host.comments[-1]
    assert "Unregistered folder `examples/unknown`." in text and "Check the spelling" in text


def test_late_failure_keeps_the_status_of_a_valid_preview(host):
    host.run("pulumi plan " + FOLDER)
    host.overrides[FOLDER + "/Pulumi.yaml"] = "name: ["
    host.run("pulumi plan " + FOLDER, "failed")
    assert states(host) == {PLAN + FOLDER: "success"} and len(host.statuses) == 1


def during(host, monkeypatch, match, act, lost=False):
    """Run other work while GitHub still handles one request of the present run."""
    answer, seen = host.answer, []

    def slow(path, body=None, method=None, limit=None):
        if not seen and match(path, method):
            seen.append(1)
            current = host.run_id
            act()
            host.run_id = current
            answer(path, body, method, limit)
            if lost:
                raise OSError("private-answer")
        return answer(path, body, method, limit)

    monkeypatch.setattr(host, "answer", slow)
    return seen


def dispatch(host, command):
    """Accept a command and dispatch every folder. Return the run and its engine requests."""
    host.run_id = host.accept(host.hook(command))["run_id"]
    sent = []
    for folder in host.step("prepare")["folders"]:
        assert host.step("submit", folder=folder)["pending"]
        sent.append((folder, host.requests[-1]))
    return host.run_id, sent


def newer(host, outcome):
    """Preview one folder again. It succeeds, or fails in the engine or before its job starts."""

    def act():
        host.now += 2
        failing = host.fail
        host.fail = {IDENTITY} if outcome == "engine" else set()
        if outcome == "access":
            host.run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
            assert host.step("prepare")["folders"] == [FOLDER]
            host.permission = "read"
            assert not host.step("submit", folder=FOLDER)["pending"]
            host.step("finish")
            host.permission = "write"
        else:
            host.run("pulumi plan " + FOLDER, "succeeded" if outcome == "success" else "failed")
        host.fail, act.result = failing, len(host.comments)

    return act


@pytest.mark.parametrize("moment", ["progress edit", "status", "lost status"])
@pytest.mark.parametrize("outcome", ["engine", "access", "success"])
def test_latest_preview_keeps_its_status(host, monkeypatch, outcome, moment):
    run_id, sent = dispatch(host, "pulumi plan pipeline demo")
    if outcome == "success":
        host.fail.add(IDENTITY)
    for folder, request in sent:
        host.engine(request)
        host.step("poll", folder=folder)

    def match(path, method):
        return method == "PATCH" if moment == "progress edit" else path.startswith("statuses/")

    act = newer(host, outcome)
    seen = during(host, monkeypatch, match, act, lost=moment == "lost status")
    host.step("finish")
    assert seen and host.db.get("stack#" + IDENTITY)["last_plan"] != run_id
    assert "owner" not in host.db.get("stack#" + IDENTITY)
    # The older run still reports the folder that nobody previewed again.
    wanted = "success" if outcome == "success" else "failure"
    assert states(host) == {PLAN + FOLDER: wanted, PLAN + OTHER: "success"}
    last = [entry for entry in host.statuses if entry["context"] == PLAN + FOLDER][-1]
    assert last["target_url"] == host.comment_url(act.result)


@pytest.mark.parametrize("outcome", ["engine", "success"])
def test_interrupted_preview_takes_no_status_from_a_later_one(host, monkeypatch, outcome):
    run_id, sent = dispatch(host, "pulumi plan pipeline demo")
    host.engine(sent[0][1])
    host.step("poll", folder=FOLDER)
    seen = during(host, monkeypatch, lambda path, method: method == "PATCH", newer(host, outcome))
    host.step("abort")
    wanted = "success" if outcome == "success" else "failure"
    assert seen and states(host) == {PLAN + FOLDER: wanted, PLAN + OTHER: "error"}
    # The uncertain folder keeps its lock, and the settled one was free before any post.
    assert host.db.get("stack#pulumistate/settings")["owner"] == run_id
    assert "owner" not in host.db.get("stack#" + IDENTITY)


def test_other_reviews_of_a_folder_hide_no_status(host, monkeypatch):
    def others():
        host.now += 2
        host.run("pulumi plan --destroy " + FOLDER)
        host.head = host.source_sha = "b" * 40
        host.run("pulumi plan " + FOLDER)

    run_id, request = start(host, "pulumi plan " + FOLDER)
    seen = during(host, monkeypatch, lambda path, method: method == "PATCH", others)
    end(host, run_id, request)
    found = [(s["sha"][0], s["context"].split("/")[1], s["state"]) for s in host.statuses]
    assert seen and sorted(found) == [
        ("a", "destroy-preview", "success"),
        ("a", "preview", "success"),
        ("b", "preview", "success"),
    ]


def test_moved_state_target_still_reports(host):
    for _ in range(3):
        host.run("pulumi plan " + FOLDER)
    host.target["prefix"] = "moved"
    host.fail.add("pulumistate/moved")
    host.now += 2
    host.run("pulumi plan " + FOLDER, "failed")
    assert states(host) == {PLAN + FOLDER: "failure"}


def test_busy_refusal_keeps_the_result_of_the_preview_that_held_the_folder(host, monkeypatch):
    run_id, sent = dispatch(host, "pulumi plan pipeline demo")
    host.fail.add("pulumistate/settings")
    for folder, request in sent:
        host.engine(request)
        host.step("poll", folder=folder)

    def finish():
        host.run_id = run_id
        host.step("finish")

    posted = len(host.comments)
    during(host, monkeypatch, lambda path, _: path == "issues/7/comments", finish)
    host.run("pulumi plan " + FOLDER, "failed")
    assert len(host.comments) > posted
    assert states(host) == {PLAN + FOLDER: "success", PLAN + OTHER: "failure"}


def finished(host, run_id, sent, ending):
    """Preview the first folder. The second one stays unfinished, or the workflow is interrupted."""
    host.engine(sent[0][1])
    host.step("poll", folder=FOLDER)

    def finish():
        host.run_id = run_id
        host.step("abort" if ending == "interrupted" else "finish")

    return finish


@pytest.mark.parametrize("moment", ["result first", "refusal first", "long after"])
@pytest.mark.parametrize("ending", ["unfinished", "interrupted"])
def test_busy_refusal_gives_way_to_an_uncertain_run(host, monkeypatch, ending, moment):
    run_id, sent = dispatch(host, "pulumi plan pipeline demo")
    finish = finished(host, run_id, sent, ending)
    if moment == "result first":
        during(host, monkeypatch, lambda path, _: path == "issues/7/comments", finish)
        host.run("pulumi plan " + FOLDER, "failed")
    else:
        # The uncertain folder keeps its lock, so a later pipeline is refused. The other one is free.
        def refused():
            host.run("pulumi plan pipeline demo", "failed")

        if moment == "refusal first":
            during(host, monkeypatch, lambda path, method: method == "PATCH", refused)
        finish()
        if moment == "long after":
            refused()
    assert host.db.get("run#" + run_id)["status"] == "infrastructure_error"
    wanted = "error" if ending == "interrupted" else "success"
    assert states(host) == {PLAN + FOLDER: wanted, PLAN + OTHER: "error"}
    last = {entry["context"]: entry for entry in host.statuses}
    assert "Target busy" not in str(last)
    assert ("Run interrupted" in last[PLAN + FOLDER]["description"]) is (ending == "interrupted")
    saved = host.db.get(f"status#demo#my-org/infra#{SHA}#{PLAN}{FOLDER}")
    assert saved["run_id"] == run_id and saved["yields_to"] == []


@pytest.mark.parametrize("moment", ["result first", "refusal first"])
@pytest.mark.parametrize("ending", ["engine", "access"])
def test_busy_refusal_gives_way_to_a_failed_or_denied_run(host, monkeypatch, ending, moment):
    host.run_id = run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.step("prepare")
    host.fail = {IDENTITY} if ending == "engine" else set()
    host.permission = "read" if ending == "access" else "write"
    if host.step("submit", folder=FOLDER)["pending"]:
        host.engine(host.requests[-1])
        host.step("poll", folder=FOLDER)
    host.permission = "write"

    def finish():
        host.run_id = run_id
        host.step("finish")

    def refused():
        # The run has released the folder but not reported yet. A report takes it.
        start(host, "pulumi report " + FOLDER)
        host.run("pulumi plan " + FOLDER, "failed")

    if moment == "result first":
        seen = during(host, monkeypatch, lambda path, _: path == "issues/7/comments", finish)
        host.run("pulumi plan " + FOLDER, "failed")
    else:
        seen = during(host, monkeypatch, lambda path, method: method == "PATCH", refused)
        finish()
    assert seen and states(host) == {PLAN + FOLDER: "failure"}
    assert host.statuses[-1]["description"].startswith("Preview failed")


@pytest.mark.parametrize("outcome", ["engine", "access", "success"])
def test_slow_busy_refusal_gives_way_to_a_later_preview(host, monkeypatch, outcome):
    owner, request = start(host, "pulumi report " + FOLDER)

    def act():
        end(host, owner, request)
        newer(host, outcome)()

    during(host, monkeypatch, lambda path, _: path == "issues/7/comments", act)
    host.run("pulumi plan " + FOLDER, "failed")
    assert states(host) == {PLAN + FOLDER: "success" if outcome == "success" else "failure"}
    assert "Target busy" not in str(host.statuses)


def test_busy_refusal_gives_way_to_an_incomplete_preview_before_it(host):
    host.fail.add("pulumistate/settings")
    host.run("pulumi plan pipeline demo", "failed")
    start(host, "pulumi report " + FOLDER)
    host.run("pulumi plan pipeline demo", "failed")
    assert states(host) == {PLAN + FOLDER: "success", PLAN + OTHER: "failure"}
    assert "Target busy" in host.comments[-1] and "Target busy" not in str(host.statuses)


@pytest.mark.parametrize("moment", ["result first", "refusal first"])
@pytest.mark.parametrize("holder", ["destroy preview", "other commit"])
@pytest.mark.parametrize("ending", ["engine", "incomplete", "success"])
def test_busy_refusal_hides_no_result_behind_another_review(host, monkeypatch, ending, holder, moment):
    """What holds the folder then says nothing of this commit, so its real result stays."""
    run_id, sent = dispatch(
        host, "pulumi plan " + ("pipeline demo" if ending == "incomplete" else FOLDER)
    )
    host.fail = {{"engine": IDENTITY, "incomplete": "pulumistate/settings"}.get(ending)}
    for folder, request in sent:
        host.engine(request)
        host.step("poll", folder=folder)

    def finish():
        host.run_id = run_id
        host.step("finish")

    def refused():
        event = host.hook("pulumi plan " + FOLDER)
        if holder == "destroy preview":
            start(host, "pulumi plan --destroy " + FOLDER)
        else:
            host.head = host.source_sha = "b" * 40
            start(host, "pulumi plan " + FOLDER)
            host.head = host.source_sha = SHA
        host.run(event, "failed")

    if moment == "result first":
        finish()
        refused()
    else:
        seen = during(host, monkeypatch, lambda path, method: method == "PATCH", refused)
        finish()
        assert seen
    assert "Target busy" in "".join(host.comments)
    assert states(host)[PLAN + FOLDER] == ("failure" if ending == "engine" else "success")
    last = [entry for entry in host.statuses if entry["context"] == PLAN + FOLDER][-1]
    assert "Target busy" not in last["description"] and last["sha"] == SHA


def test_busy_refusal_reports_when_the_run_before_it_never_can(host):
    """Only the finalizer without GitHub access ends a stopped run, so no result can come from it."""
    host.run("pulumi plan " + FOLDER)
    run_id, _ = dispatch(host, "pulumi plan " + FOLDER)
    host.step("finalize")
    assert host.db.get("run#" + run_id)["status"] == "infrastructure_error"
    assert states(host) == {PLAN + FOLDER: "success"}
    host.run("pulumi plan " + FOLDER, "failed")
    assert states(host) == {PLAN + FOLDER: "failure"}
    assert host.statuses[-1]["description"] == "Not previewed: Target busy"


def test_busy_refusal_without_its_record_replaces_nothing(host, monkeypatch):
    host.fail.add("pulumistate/settings")
    host.run("pulumi plan pipeline demo", "failed")
    start(host, "pulumi report " + FOLDER)
    monkeypatch.setattr(notices, "reserve", lambda *args: None)
    host.run("pulumi plan " + FOLDER, "failed")
    assert states(host)[PLAN + FOLDER] == "success"
    host.run("pulumi plan --destroy " + FOLDER, "failed")
    assert states(host)["openci-pulumi/destroy-preview/" + FOLDER] == "failure"


def test_missing_status_permission_blocks_nothing(host, monkeypatch):
    github_calls(host, monkeypatch, lambda path, method: path.startswith("statuses/"))
    plan = host.run("pulumi plan " + FOLDER)
    assert plan["commit_status_failed"] is True and "notification_failed" not in plan
    assert "previewed" in host.comments[-1]
    host.run("pulumi apply " + FOLDER)
    host.run("pulumi apply confirm " + host.token())
    assert host.mutations == [(IDENTITY, "apply")]


def test_long_status_keeps_whole_words():
    assert status.short("1 to `delete`") == "1 to delete"
    text = status.short("12345 to delete, " * 20)
    assert len(text) <= 140 and text.endswith(("delete,…", "to…", "12345…"))


# Busy folders, errors and closed gates


@pytest.mark.parametrize("holder", ["comment", "api", "ended"])
def test_busy_change_names_the_holder(host, holder):
    change(host)
    token = host.token()
    event = host.api("report") if holder == "api" else host.hook("pulumi report " + FOLDER)
    host.run_id = host.accept(event)["run_id"]
    host.step("prepare")
    assert host.step("submit", folder=FOLDER)["pending"]
    if holder == "ended":
        host.step("abort")
    host.run("pulumi apply confirm " + token, "failed")
    text = host.comments[-1]
    assert "not started" in head(text) and "**Nothing was changed by this run.**" in text
    assert "the report" in text and ("[PR #7](" in text) is (holder != "api")
    assert ("an operator must reconcile it first" in text) is (holder == "ended")
    assert f"run `pulumi plan {FOLDER}`" in text and f"`pulumi apply {FOLDER}` gives you a new" in text
    assert "was not used" in text and "config" not in visible(text)
    assert host.db.get("intent#" + token)["used"] is False and not host.mutations


def test_ended_holder_that_still_releases_needs_no_operator(host, monkeypatch):
    change(host)
    token = host.token()
    owner, request = start(host, "pulumi report " + FOLDER)
    release, seen = workflow.release, []

    def slow(db, run):
        if run["run_id"] == owner and not seen:
            seen.append(1)
            host.run("pulumi apply confirm " + token, "failed")
            seen.append(host.comments[-1])
            host.run("pulumi report " + FOLDER, "failed")
            seen.append(host.comments[-1])
            host.run_id = owner
        return release(db, run)

    monkeypatch.setattr(workflow, "release", slow)
    end(host, owner, request)
    _, confirm, read = seen
    for text in (confirm, read):
        assert "It has ended and is releasing that folder now" in text
        assert "must reconcile" not in text and "uncertain" not in text
        assert "If the folder stays busy, check that run" in text
    assert "was not used" in confirm and "owner" not in host.db.get("stack#" + IDENTITY)


@pytest.mark.parametrize("moment", ["used", "locked", "unread", "locked by unread"])
def test_second_confirmation_never_calls_an_active_one_unused(host, monkeypatch, moment):
    prompt = change(host)
    command = "pulumi apply confirm " + host.token()
    second, first = (host.accept(host.hook(command))["run_id"] for _ in range(2))
    preflight, check, raced = workflow.preflight, workflow.check_mutation, []

    def second_step():
        host.run_id = second
        host.step("prepare")
        host.run_id = first

    def racing(git, run):
        found = preflight(git, run)
        if run["run_id"] == second and not moment.startswith("locked"):
            # The first run takes the lock and the token after the second one read it as unused.
            host.run_id = first
            raced.append(host.step("prepare")["wait"])
            host.run_id = second
            if moment == "unread":
                unread(monkeypatch, lambda pk, sk: pk.startswith(("intent#", "run#" + first)))
        return found

    def locked(*args):
        if moment.startswith("locked") and not raced:
            raced.append(1)
            with monkeypatch.context() as patch:
                if moment == "locked by unread":
                    unread(patch, lambda pk, sk: pk == "run#" + first)
                second_step()
        return check(*args)

    monkeypatch.setattr(workflow, "preflight", racing)
    monkeypatch.setattr(workflow, "check_mutation", locked)
    host.run_id = first
    if moment.startswith("locked"):
        host.step("prepare")
    else:
        second_step()
    (text,) = host.comments[prompt:]
    assert "was not used" not in text and raced
    if moment == "used":
        assert "Token already used. Do not resubmit." in text and "Nothing was changed" not in text
    elif moment == "locked":
        assert "Do not confirm again" in text and "Nothing was changed" not in text
    else:
        assert "another one can have" in text
    assert host.db.table.get_item(Key={"pk": "intent#" + command[-8:], "sk": "meta"})["Item"]["used"]


def test_all_problems_of_a_folder_are_named_at_once(host):
    host.overrides[FOLDER + "/Pulumi.yaml"] = "name: demo\nprivate-value: [\n"
    host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "apply: private-1\ndestroy: private-2"
    host.run("pulumi plan " + FOLDER, "failed")
    text = host.comments[-1]
    assert "3 problems were found in the selected folder" in text
    for gate in ("apply", "destroy"):
        assert f"Invalid folder gate `{gate}` in `{FOLDER}/.openci_pulumi/config.yaml`" in text
    assert re.search(rf"- `{FOLDER}` Invalid YAML in `{FOLDER}/Pulumi.yaml` at line \d+\.", text)
    assert "shows only its first error" in text
    assert "private" not in text and "private" not in str(host.db.table.scan())
    assert host.statuses[0]["description"].startswith("Not previewed: 3 problems. Invalid folder gate")
    assert not host.requests


def test_unknown_key_hides_no_wrong_gate(host):
    host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "private-key: 1\ndestroy: 1"
    run = host.run("pulumi plan " + FOLDER, "failed")
    name = f"{FOLDER}/.openci_pulumi/config.yaml"
    assert [text.split(".")[0] for text in run["reasons"]] == [
        f"`{FOLDER}` Invalid gates in `{FOLDER}/",
        f"`{FOLDER}` Invalid folder gate `destroy` in `{FOLDER}/",
    ]
    assert host.comments[-1].count(name) >= 2 and "private" not in host.comments[-1]


def test_known_problem_survives_a_lost_read_of_the_next_file(host, monkeypatch):
    host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "apply: 1"
    answer = host.answer

    def limited(path, body=None, method=None, limit=None):
        if path.startswith(f"contents/{FOLDER}/Pulumi.yaml"):
            raise OSError("private-answer")
        return answer(path, body, method, limit)

    monkeypatch.setattr(host, "answer", limited)
    run = host.run("pulumi plan " + FOLDER, "failed")
    text = host.comments[-1]
    assert len(run["reasons"]) == 2 and "Invalid folder gate `apply`" in text
    assert f"Cannot read `{FOLDER}/Pulumi.yaml` at this commit" in text and "private" not in text


def test_every_problem_of_the_largest_request_fits(host):
    names = [f"{n:02d}" + "x" * 190 for n in range(20)]
    target = {k: host.target[k] for k in ("project", "stack", "timeout")}
    host.settings["targets"] = {name: dict(target, prefix="p" + name[:2]) for name in names}
    for name in names:
        host.overrides[name + "/.openci_pulumi/config.yaml"] = "apply: 1\ndestroy: 1"
        host.overrides[name + "/Pulumi.yaml"] = "name: other"
        host.overrides[name + "/__main__.py"] = ""
    host.head = host.source_sha = SHA
    host.run_id = host.accept(host.api(folders=names))["run_id"]
    host.step("prepare")
    run = host.db.get("run#" + host.run_id)
    assert len(run["reasons"]) == 60 and "20 of 20 selected folders cannot run" in run["reason"]
    text = comments.summary(run | {"actor": "ci-service"}, [], host.settings)
    assert len(text) < github.COMMENT_LIMIT and all(text.count(f"- `{name}` ") == 3 for name in names)


def test_every_broken_folder_is_named_without_its_content(host):
    host.overrides[FOLDER + "/Pulumi.yaml"] = "name: demo\nprivate-value: [\n"
    host.overrides[OTHER + "/.openci_pulumi/config.yaml"] = "private-gate: 1"
    host.run("pulumi plan pipeline demo", "failed")
    text = host.comments[-1]
    assert "2 of 2 selected folders cannot run" in text
    assert re.search(rf"- `{FOLDER}` Invalid YAML in `{FOLDER}/Pulumi.yaml` at line \d+\.", text)
    assert f"Invalid gates in `{OTHER}/.openci_pulumi/config.yaml`" in text
    assert "private" not in text and "private" not in str(host.db.table.scan())
    assert "run `pulumi plan pipeline demo`" in text and not host.requests


def test_a_file_that_github_did_not_return_is_not_called_broken(host, monkeypatch):
    name = FOLDER + "/Pulumi.yaml"
    with monkeypatch.context() as patch:
        github_calls(host, patch, lambda path, method: path.startswith("contents/" + name))
        host.run("pulumi plan " + FOLDER, "failed")
    text = host.comments[-1]
    assert f"Cannot read `{name}` at this commit" in text and "GitHub did not return it" in text
    assert "Correct the named files" not in text and f"Then run `pulumi plan {FOLDER}`" in text


@pytest.mark.parametrize("cause", ["registration", "permission", "closed", "gate"])
def test_used_confirmation_without_a_change_says_how_to_ask_again(host, cause):
    prompt = change(host)
    host.run_id = host.accept(host.hook("pulumi apply confirm " + host.token()))["run_id"]
    host.now += host.step("prepare")["wait"]
    if cause == "registration":
        host.settings["operators"].append("second-operator")
        host.settings["targets"][FOLDER]["prefix"] = "moved"
    elif cause == "permission":
        host.permission = "read"
    elif cause == "closed":
        host.pr_state = "closed"
    else:
        host.permission = "read"
        host.settings["enable_apply"] = False
    assert not host.step("submit", folder=FOLDER)["pending"]
    host.step("finish")
    text = host.shown(prompt)
    assert "This confirmation was used." in text and "**Nothing was changed by this run.**" in text
    if cause == "gate":
        assert "`enable_apply` is off" in text and "`pulumi apply" not in text
    else:
        assert f"Run `pulumi plan {FOLDER}` and review it. Then `pulumi apply {FOLDER}`" in text
    assert not host.mutations


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("reason", ["stack locked", "state changed", "Pulumi update failed"])
def test_failed_change_says_that_its_confirmation_is_gone(host, monkeypatch, reason, closed):
    prompt = change(host)
    token = host.token()
    run_id, request = start(host, "pulumi apply confirm " + token)
    monkeypatch.setattr(host, "execute", lambda *a: (1, MARKER + json.dumps({"error": reason})))
    host.settings["enable_apply"] = not closed
    end(host, run_id, request)
    text = host.shown(prompt)
    advice = text.split("**Next:** ")[1].split("\n")[0]
    assert advice.count("This confirmation was used.") == 1
    # The worker uses the lock label for a read after the update too. Only the other one is proof.
    assert ("**Nothing was changed by this run.**" in text) is (reason == "state changed")
    assert ("does not prove that nothing changed" in text) is (reason == "stack locked")
    again = f"`pulumi apply {FOLDER}` gives you a new confirmation"
    assert (again in advice) is (reason != "Pulumi update failed" and not closed)
    if closed and reason != "Pulumi update failed":
        assert "`enable_apply` is off" in advice
    if reason == "stack locked":
        assert "Do not resubmit or clear locks" in advice
        assert closed or advice.index("operator has settled it") < advice.index(again)


def test_engine_failure_says_what_is_left_out(host):
    host.fail.add(IDENTITY)
    host.run("pulumi plan " + FOLDER, "failed")
    assert comments.CATEGORY_ONLY in host.comments[-1]


@pytest.mark.parametrize("gate", ["account", "target", "repository"])
def test_review_only_comes_before_the_changes(host, monkeypatch, gate):
    results(host, monkeypatch, messages=dict(changes={"delete": 1}, review=[item("delete")]))
    if gate == "account":
        host.settings["enable_apply"] = False
    elif gate == "target":
        host.target["apply"] = False
    else:
        host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "apply: {allow: false}"
    host.run("pulumi plan " + FOLDER)
    text = host.comments[-1]
    reason = {
        "account": "`enable_apply` is off",
        "target": "registration",
        "repository": "`apply.allow`",
    }
    assert text.index("**Review only.**") < text.index(reason[gate]) < text.index("```diff")
    assert "`pulumi apply" not in text and "no saved plan" not in text


def test_help_offers_only_open_commands(host):
    assert ingress.handler(host.hook("pulumi aply"), None)["statusCode"] == 200
    assert "pulumi apply FOLDER" in host.comments[-1]
    host.settings["enable_apply"] = False
    assert ingress.handler(host.hook("pulumi aply"), None)["statusCode"] == 200
    assert "pulumi apply" not in host.comments[-1] and "`enable_apply` is off" in host.comments[-1]


# Old skip notices

BUSY = "busy#demo#my-org/infra#7"


def skip_busy(host, command):
    """Skip one preview while a report holds the other folder."""
    host.run_id = owner = host.accept(host.hook("pulumi report " + OTHER))["run_id"]
    host.step("prepare")
    host.step("submit", folder=OTHER)
    request = host.requests[-1]
    host.run(command, "failed")
    notice = len(host.comments)
    host.run_id = owner
    host.engine(request)
    host.step("poll", folder=OTHER)
    host.step("finish")
    host.now += 2
    return notice


def test_busy_notice_retires_once_every_folder_ran(host):
    notice = skip_busy(host, "pulumi plan pipeline demo")
    before = host.shown(notice)
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi plan --destroy " + OTHER)
    assert host.shown(notice) == before
    host.fail.add("pulumistate/settings")
    host.run("pulumi plan " + OTHER, "failed")
    text = host.shown(notice)
    assert "was skipped. Each folder now has a result" in text and "Skipped, not queued" not in text
    assert f"- `{OTHER}` [See its result]({host.comment_url(len(host.comments))})" in text
    assert "openci-pulumi **plan failed**" in text


def test_unchanged_notice_retires_but_a_removal_stays(host):
    host.settings["auto_plan"] = True
    host.files = [dict(filename="README.md", status="modified")]
    host.run(host.push())
    notice = len(host.comments)
    host.run("pulumi drift " + FOLDER)
    assert "no registered project changed" in host.shown(notice)
    host.run("pulumi plan " + FOLDER)
    assert "A later preview of this pull request has run" in host.shown(notice)
    # A later push that skips again uses the same comment.
    host.pushed = "2026-12-01T10:05:00Z"
    host.run(host.push())
    assert "no registered project changed" in host.shown(notice)
    host.files = [dict(filename=f"{OTHER}/Pulumi.yaml", status="removed")]
    host.pushed = "2026-12-01T10:10:00Z"
    host.run(host.push())
    warning = len(host.comments)
    host.run("pulumi plan " + FOLDER)
    assert warning > notice and "1 registered project removed" in host.shown(warning)


def test_notice_trouble_never_changes_a_preview(host, monkeypatch):
    notice = skip_busy(host, "pulumi plan pipeline demo")
    github_calls(host, monkeypatch, lambda path, method: path == f"issues/comments/{notice}")
    run = host.run("pulumi plan pipeline demo")
    assert run["review_published"] and "notification_failed" not in run
    assert host.db.get(run["pk"], folder_key(FOLDER))["status"] == "succeeded"


@pytest.mark.parametrize("source", ["comment", "push"])
def test_notice_retires_when_the_preview_that_held_the_folder_ends(host, source):
    event = host.hook("pulumi plan " + FOLDER)
    if source == "push":
        host.settings["auto_plan"] = True
        host.files = [dict(filename=FOLDER + "/__main__.py", status="modified")]
        event = host.push()
    owner, request = start(host, event)
    host.now += 2
    host.run("pulumi plan " + FOLDER, "failed")
    notice = len(host.comments)
    end(host, owner, request)
    text = host.shown(notice)
    assert "was skipped" in text and "later preview" not in text and "has now ended" in text
    assert f"[See its result]({host.comment_url(len(host.comments))})" in text


@pytest.mark.parametrize("holder", ["older commit", "report", "destroy preview"])
def test_notice_stays_when_its_holder_answers_something_else(host, holder):
    verb = {"report": "report", "destroy preview": "plan --destroy"}.get(holder, "plan")
    owner, request = start(host, f"pulumi {verb} {FOLDER}")
    if holder == "older commit":
        host.head = host.source_sha = "b" * 40
    host.now += 2
    host.run("pulumi plan " + FOLDER, "failed")
    notice = len(host.comments)
    end(host, owner, request)
    assert host.shown(notice) == host.comments[notice - 1]
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    assert "A later preview has run" in host.shown(notice)


def test_notice_retires_if_its_holder_ended_before_it_was_saved(host, monkeypatch):
    owner, request = start(host, "pulumi plan " + FOLDER)
    remember, saved = notices.remember, []

    def late(db, run, number):
        skipped = host.run_id
        end(host, owner, request)
        host.run_id = skipped
        saved.append(number)
        remember(db, run, number)

    monkeypatch.setattr(notices, "remember", late)
    host.run("pulumi plan " + FOLDER, "failed")
    assert "was skipped" in host.shown(saved[0]) and "has now ended" in host.shown(saved[0])


def busy_notices(host, count):
    owner, request = start(host, "pulumi report " + FOLDER)
    numbers = []
    for _ in range(count):
        host.run("pulumi plan " + FOLDER, "failed")
        numbers.append(len(host.comments))
    end(host, owner, request)
    return numbers


def test_one_refused_notice_keeps_no_other_back(host, monkeypatch):
    first, second = busy_notices(host, 2)
    with monkeypatch.context() as patch:
        github_calls(host, patch, lambda path, method: path == f"issues/comments/{first}")
        host.now += 2
        host.run("pulumi plan " + FOLDER)
    result = f"[See its result]({host.comment_url(len(host.comments))})"
    assert result in host.shown(second) and host.shown(first) == host.comments[first - 1]
    # The next preview tries the missing one again and keeps its first result.
    host.touched.clear()
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    assert result in host.shown(first) and second not in host.touched


def test_notice_that_never_changes_is_given_up(host, monkeypatch):
    (notice,) = busy_notices(host, 1)
    tried = []
    github_calls(
        host,
        monkeypatch,
        lambda path, method: path == f"issues/comments/{notice}" and not tried.append(1),
    )
    for _ in range(notices.TRIES + 2):
        host.now += 2
        host.run("pulumi plan " + FOLDER)
    assert len(tried) == notices.TRIES
    assert not host.db.get(BUSY)["notices"]


@pytest.mark.parametrize("source", ["comment", "push"])
def test_many_notices_all_retire(host, source):
    host.settings["auto_plan"] = True
    host.files = [dict(filename=FOLDER + "/Pulumi.yaml", status="modified")]
    owner, request = start(host, "pulumi report " + FOLDER)
    numbers = []
    for count in range(26):
        event = "pulumi plan " + FOLDER
        if source == "push":
            before, host.head = host.head, f"{count + 1:040x}"
            host.source_sha, host.pushed = host.head, f"2026-12-01T10:{count:02d}:00Z"
            event = host.push(before=before)
        host.run(event, "failed")
        numbers.append(len(host.comments))
    end(host, owner, request)
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    result = f"[See its result]({host.comment_url(len(host.comments))})"
    assert all(result in host.shown(number) for number in numbers)
    assert not host.db.get(BUSY)["notices"]


def test_notices_out_of_time_lose_no_try(host, monkeypatch):
    first, second = busy_notices(host, 2)
    with monkeypatch.context() as patch:
        patch.setattr(notices, "SECONDS", -1)
        for _ in range(notices.TRIES + 2):
            host.now += 2
            host.run("pulumi plan " + FOLDER)
    assert [entry["tries"] for entry in host.db.get(BUSY)["notices"]] == [0, 0]
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    assert "was skipped" in host.shown(first) and "was skipped" in host.shown(second)


def notice_edits(host, monkeypatch, numbers, before):
    """Record each edit of these notices. `before` acts while the edit is on its way to GitHub."""
    answer, sent = host.answer, []

    def watched(path, body=None, method=None, limit=None):
        number = int(path.rpartition("/")[2]) if method == "PATCH" else None
        if number in numbers:
            sent.append(number)
            before(number)
        return answer(path, body, method, limit)

    monkeypatch.setattr(host, "answer", watched)
    return sent


def finish_other(host, other):
    """Let another preview of the PR post its result now, and change notices too."""
    current = host.run_id
    end(host, *other, folder=OTHER)
    host.run_id = current


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("overlap", ["both out of time", "one out of time"])
def test_overlapping_previews_make_the_fifth_try(host, monkeypatch, overlap, refused):
    (notice,) = busy_notices(host, 1)
    clock, begin, numbers, other = [0], 0 if overlap == "both out of time" else 56, [notice], []

    def before(number):
        if number == notice:
            if refused or sent.count(notice) < notices.TRIES:
                raise github.Failure("GitHub request failed")
        elif other and clock[0] >= begin:
            finish_other(host, other.pop())
        clock[0] += 7

    sent = notice_edits(host, monkeypatch, numbers, before)
    monkeypatch.setattr(notices, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    for _ in range(notices.TRIES - 1):
        host.now += 2
        host.run("pulumi plan " + FOLDER)
    # The notice has one try left and comes last. The first preview never gets that far.
    numbers += busy_notices(host, 10)
    host.now += 2
    other.append(start(host, "pulumi plan " + OTHER))
    host.run("pulumi plan " + FOLDER)
    assert not other
    if overlap == "both out of time":
        assert sent.count(notice) == notices.TRIES - 1
        saved = {entry["comment_id"]: entry["tries"] for entry in host.db.get(BUSY)["notices"]}
        assert saved[notice] == notices.TRIES - 1
    else:
        assert sent.count(notice) == notices.TRIES
    for _ in range(3):
        host.now += 2
        host.run("pulumi plan " + FOLDER)
    assert sent.count(notice) == notices.TRIES and not host.db.get(BUSY)["notices"]
    assert ("was skipped" in host.shown(notice)) is not refused
    assert all("was skipped" in host.shown(number) for number in numbers[1:])


@pytest.mark.parametrize("refused", [False, True])
def test_preview_that_ends_during_the_fifth_try_adds_none(host, monkeypatch, refused):
    (notice,) = busy_notices(host, 1)
    other = start(host, "pulumi plan " + OTHER)

    def before(number):
        if len(sent) == notices.TRIES:
            finish_other(host, other)
        if refused or len(sent) < notices.TRIES:
            raise github.Failure("GitHub request failed")

    sent = notice_edits(host, monkeypatch, [notice], before)
    for _ in range(notices.TRIES + 2):
        host.now += 2
        host.run("pulumi plan " + FOLDER)
    assert len(sent) == notices.TRIES and not host.db.get(BUSY)["notices"]
    assert ("was skipped" in host.shown(notice)) is not refused


def test_overlapping_previews_share_the_notices(host, monkeypatch):
    numbers = busy_notices(host, 6)
    other = [start(host, "pulumi plan " + OTHER)]

    def before(number):
        if number == numbers[2] and other:
            finish_other(host, other.pop())

    sent = notice_edits(host, monkeypatch, numbers, before)
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    # Only the edit that was on its way when the other preview ended can be sent twice.
    assert sorted(sent) == sorted([*numbers, numbers[2]])
    assert not host.db.get(BUSY)["notices"]
    assert all("was skipped" in host.shown(number) for number in numbers)


def test_stopped_controller_counts_only_the_edit_it_sent(host, monkeypatch):
    numbers = busy_notices(host, 3)

    class Stopped(BaseException):
        pass

    def before(number):
        if number == numbers[1]:
            raise Stopped

    with monkeypatch.context() as patch:
        notice_edits(host, patch, numbers, before)
        host.now += 2
        with pytest.raises(Stopped):
            host.run("pulumi plan " + FOLDER)
    saved = [(entry["comment_id"], entry["tries"]) for entry in host.db.get(BUSY)["notices"]]
    assert saved == [(numbers[1], 1), (numbers[2], 0)]


def skipped(number):
    """One skipped pipeline with the most folders and the longest names, as its refusal saves it."""
    names = [f"{number:03d}/{position:02d}/".ljust(192, "x") for position in range(20)]
    run = dict(run_id=f"{number:064x}", action="plan", commit_hash=SHA, created_at=1000 + number)
    run.update(trigger_id="demo", repo_name="my-org/infra", notification_target={"pr_number": 7})
    run.update(pipeline="p" * 64, selection=names, status="failed", reason="Target busy")
    held = [dict(name=name, order=100000, holder=f"{number:064d}") for name in names]
    return dict(run, busy_folders=held)


def later(run, number):
    return dict(run, run_id=github.digest([run["run_id"], number]), created_at=10**9)


def test_the_largest_notices_keep_their_room(host):
    """Real registry writes, which refuse a row above the DynamoDB limit."""
    git = github.GitHub(host.settings)
    runs = [skipped(number) for number in range(50 + notices.RESERVED)]
    saved = [dict(notices.waiting(run), comment_id=10**10, status="failed") for run in runs[:50]]
    for number, entry in enumerate(saved):
        entry.update(comment_id=10**10 + number)
    row = dict(pk=BUSY, sk="meta", notices=saved, reserved=[notices.waiting(r) for r in runs[50:]])
    assert notices.fits(row)
    host.db.put(row)
    # Most folders get a result, with a link or without one. No notice is complete yet.
    link = host.comment_url(10**10 + 99)
    found = [
        (later(run, 1), set(run["selection"][:19]), link if n % 2 else None)
        for n, run in enumerate(runs)
    ]
    notices.retire_busy(host.db, git, BUSY, found)
    row = host.db.get(BUSY)
    entries = row["notices"] + row["reserved"]
    assert len(entries) == 60 and not host.edits
    assert all(sum("result" in folder for folder in entry["folders"]) == 19 for entry in entries)
    assert all(len(json.dumps(entry)) <= notices.space(entry) for entry in entries)
    found = [(later(run, 2), set(run["selection"][19:]), link) for run in runs]
    notices.retire_busy(host.db, git, BUSY, found)
    assert len(host.edits) == 50 and not host.db.get(BUSY)["notices"]
    assert host.edits[10**10].count(f"[See its result]({link})") == 1


def test_full_row_keeps_its_notices_and_refuses_the_next(host):
    numbers = []
    while notices.remember(host.db, skipped(len(numbers)), len(numbers) + 1):
        numbers.append(len(numbers) + 1)
    assert len(numbers) >= 50
    assert [entry["comment_id"] for entry in host.db.get(BUSY)["notices"]] == numbers


def test_notice_without_room_says_that_it_stays(host, monkeypatch):
    first = busy_notices(host, 1)[0]
    monkeypatch.setattr(notices, "ROOM", notices.space(host.db.get(BUSY)["notices"][0]) + 50)
    owner, request = start(host, "pulumi report " + FOLDER)
    run = host.run("pulumi plan " + FOLDER, "failed")
    second = len(host.comments)
    assert "notification_failed" not in run and "commit_status_failed" not in run
    text = host.shown(second)
    assert text.startswith(host.comments[second - 1]) and comments.UNFOLLOWED in text
    end(host, owner, request)
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    assert "was skipped" in host.shown(first) and host.shown(second) == text
    # The room is free again.
    (third,) = busy_notices(host, 1)
    assert comments.UNFOLLOWED not in host.shown(third)


def test_refused_edit_of_the_unchanged_notice_is_tried_again(host, monkeypatch):
    host.settings["auto_plan"] = True
    host.files = [dict(filename="README.md", status="modified")]
    host.run(host.push())
    notice = len(host.comments)
    with monkeypatch.context() as patch:
        github_calls(host, patch, lambda path, method: path == f"issues/comments/{notice}")
        host.run("pulumi plan " + FOLDER)
    assert "no registered project changed" in host.shown(notice)
    host.run("pulumi plan " + FOLDER)
    assert "A later preview of this pull request has run" in host.shown(notice)
    assert host.db.get("skip#demo#my-org/infra#7")["retired"] is True


def late(host, monkeypatch, act):
    """Run other work after a notice was posted and before its run saved it."""
    remember, saved = notices.remember, []

    def slow(db, run, number):
        if not saved:
            saved.append(number)
            current = host.run_id
            act()
            host.run_id = current
        remember(db, run, number)

    monkeypatch.setattr(notices, "remember", slow)
    return saved


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("command", ["pipeline demo", f"{FOLDER},{OTHER}"])
def test_notice_waits_for_every_holder(host, monkeypatch, command, order, saved):
    holders = [(*start(host, "pulumi plan " + name), name) for name in (FOLDER, OTHER)]
    host.now += 2
    shown = []

    def finish():
        for run_id, request, name in holders[::order]:
            end(host, run_id, request, name)
            shown.append(host.shown(3))

    if saved:
        host.run("pulumi plan " + command, "failed")
        finish()
        # One result says nothing of the other folder.
        assert shown[0] == host.comments[2]
    else:
        late(host, monkeypatch, finish)
        host.run("pulumi plan " + command, "failed")
    text = host.shown(3)
    assert states(host) == {PLAN + FOLDER: "success", PLAN + OTHER: "success"}
    assert "was skipped. Each folder now has a result from another preview" in text
    assert "Target busy" not in text and "holds" not in text and "later preview" not in text
    results = {name: n for name in (FOLDER, OTHER) for n in (4, 5) if name in host.comments[n - 1]}
    assert all(
        f"- `{name}` [See its result]({host.comment_url(results[name])})" in text for name in results
    )
    advice = "**Next:** If you still need the pipeline, comment `pulumi plan pipeline demo`."
    assert (advice in text) is (command == "pipeline demo")
    assert ("The pipeline itself was not previewed" in text) is (command == "pipeline demo")
    if command == "pipeline demo":
        host.run("pulumi apply pipeline demo step 1", "failed")
        assert "No current PR plan" in host.comments[-1]


def test_later_pipeline_preview_answers_the_whole_notice(host):
    notice = skip_busy(host, "pulumi plan pipeline demo")
    host.run("pulumi plan " + FOLDER)
    host.now += 2
    host.run("pulumi plan pipeline demo")
    text = host.shown(notice)
    assert "pipeline `demo`" in text and "was skipped. A later preview has run." in text
    assert text.count("See its result") == 1 and "**Next:**" not in text
    assert host.comment_url(len(host.comments)) in text


@pytest.mark.parametrize("after", ["nothing", "destroy preview", "push"])
def test_late_notice_finds_a_preview_that_came_after_its_holder(host, monkeypatch, after):
    owner, request = start(host, "pulumi report " + FOLDER)

    def act():
        end(host, owner, request)
        if after == "push":
            host.head = host.source_sha = "b" * 40
        # No later second is needed. It took the folder after the refusal.
        host.run("pulumi plan " + FOLDER)
        act.result = len(host.comments)
        if after == "destroy preview":
            host.run("pulumi plan --destroy " + FOLDER)

    saved = late(host, monkeypatch, act)
    host.run("pulumi plan " + FOLDER, "failed")
    text = host.shown(saved[0])
    assert f"A later preview has run. [See its result]({host.comment_url(act.result)})" in text


@pytest.mark.parametrize("case", ["finished before", "destroy preview", "drift"])
def test_late_notice_is_not_answered_by_something_else(host, monkeypatch, case):
    if case == "finished before":
        host.run("pulumi plan " + FOLDER)
    owner, request = start(host, "pulumi report " + FOLDER)

    def act():
        end(host, owner, request)
        if case != "finished before":
            host.now += 2
            host.run(f"pulumi {'drift' if case == 'drift' else 'plan --destroy'} {FOLDER}")

    saved = late(host, monkeypatch, act)
    host.run("pulumi plan " + FOLDER, "failed")
    assert host.shown(saved[0]) == host.comments[saved[0] - 1]
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    assert "A later preview has run" in host.shown(saved[0])


def test_slow_request_finds_a_later_preview_that_ended_before_its_refusal(host):
    late_run = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    result = len(host.comments)
    start(host, "pulumi report " + FOLDER)
    host.run_id = late_run
    assert host.step("prepare")["folders"] == []
    text = host.shown()
    assert f"A later preview has run. [See its result]({host.comment_url(result)})" in text


def test_older_finish_answers_no_later_request(host, monkeypatch):
    first, request = start(host, "pulumi plan " + FOLDER)
    shown = []

    def act():
        # The first run has posted and released the folder. Only its progress edit is slow.
        owner, held = start(host, "pulumi report " + FOLDER)
        host.run("pulumi plan " + FOLDER, "failed")
        shown.append(len(host.comments))
        end(host, owner, held)

    during(host, monkeypatch, lambda path, method: method == "PATCH", act)
    end(host, first, request)
    assert "not started" in head(host.shown(shown[0]))


@pytest.mark.parametrize("case", ["later", "later push", "before", "removal", "destroy preview"])
def test_late_unchanged_notice_finds_only_a_later_preview(host, case):
    host.settings["auto_plan"] = True
    name, state = ("README.md", "modified") if case != "removal" else (OTHER + "/Pulumi.yaml", "removed")
    host.files = [dict(filename=name, status=state)]
    if case == "before":
        host.run("pulumi plan " + FOLDER)
        host.now += 2
    host.run_id = skipped = host.accept(host.push())["run_id"]
    assert host.step("prepare")["folders"] == []
    if case != "before":
        host.now += 2
        if case == "later push":
            host.head = host.source_sha = "b" * 40
        host.run(f"pulumi plan {'--destroy ' if case == 'destroy preview' else ''}{FOLDER}")
    result = len(host.comments)
    host.run_id = skipped
    host.step("finish")
    text = host.shown(result + 1)
    if case in ("later", "later push"):
        assert "changed no registered project. A later preview of this pull request has run" in text
        assert f"[See its result]({host.comment_url(result)})" in text
    else:
        assert text == host.comments[result]
        assert ("1 registered project removed" in text) is (case == "removal")


def test_unchanged_notice_of_a_later_push_is_left_alone(host):
    host.settings["auto_plan"] = True
    host.files = [dict(filename="README.md", status="modified")]
    host.run_id = first = host.accept(host.push())["run_id"]
    host.step("prepare")
    host.now += 2
    host.run("pulumi plan " + FOLDER)
    host.now += 2
    host.head, host.pushed = "b" * 40, "2026-12-01T10:05:00Z"
    host.run(host.push())
    notice = len(host.comments)
    host.run_id = first
    host.step("finish")
    assert len(host.comments) == notice and "`bbbbbbb`" in host.shown(notice)
    assert "no registered project changed" in host.shown(notice)
