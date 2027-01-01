"""Interrupted, refused and repeated work keeps locks, earlier previews and earlier applies truthful."""

import json

import pytest
from botocore.exceptions import ClientError

from openci_pulumi.console import snapshot
from openci_pulumi.hosted import github
from openci_pulumi.hosted.advisory import findings
from openci_pulumi.hosted.registry import Registry, folder_key
from openci_pulumi.results import MARKER, Failure
from tests.hosted_harness import FOLDER, IDENTITY, OTHER

OTHER_IDENTITY = "pulumistate/settings"


def prior(host, *numbers, **extra):
    """Record applies of other open PRs. The first one is the latest."""
    for number in numbers:
        host.pulls[number] = dict(state="open", merged=False, user={"login": f"author-{number}"})
    records = [
        dict(pr_number=n, repo_name=host.settings["repo"], applied_at=1796000000, complete=True)
        for n in numbers
    ]
    target = host.db.get("stack#" + IDENTITY) or {"pk": "stack#" + IDENTITY, "sk": "meta"}
    target.update(last_apply=dict(records[0], **extra))
    host.db.put(target)


def stack(host):
    return host.db.get("stack#" + IDENTITY)


def seen_by(host, number):
    found = findings(host.db, github.GitHub(host.settings), number, stack(host)).get("unmerged_apply")
    return [(f["pr_number"], f["complete"]) for f in [found, *found.get("earlier", [])]] if found else []


def request_apply(host):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    return "pulumi apply confirm " + host.token()


def answer(host, *, error=None, changes=None, raw=None):
    """Replace the job result of the next mutation."""
    execute = host.execute

    def job(*args):
        if raw or error:
            return 1, raw or MARKER + json.dumps({"error": error})
        code, output = execute(*args)
        return code, MARKER + json.dumps(json.loads(output.removeprefix(MARKER)) | {"changes": changes})

    host.execute = job
    return execute


EARLY = [
    dict(error="state changed"),
    dict(error="wrong session"),
    dict(error="stack locked"),
    dict(raw="Bootstrap failed"),
]


@pytest.mark.parametrize("case", [*EARLY, dict(changes={"same": 2, "create": 0})])
def test_apply_that_changed_nothing_keeps_the_earlier_pr(host, case):
    prior(host, 5)
    before = stack(host)["last_apply"]
    command = request_apply(host)
    assert "[PR #5]" in host.comments[-1]
    execute = answer(host, **case)
    host.run(command, "succeeded" if "changes" in case else "failed")
    target = stack(host)
    assert target["last_apply"] == before and "prior_apply" not in target and "owner" not in target
    # The gates still treat the dispatch as spent.
    assert "last_plan" not in target and "intent_id" not in target
    host.execute = execute
    host.run("pulumi apply " + FOLDER, "failed")
    host.now += 2
    request_apply(host)
    assert all("[PR #5]" in text for text in host.comments[-1:])
    assert "tried to apply" not in host.comments[-1]


@pytest.mark.parametrize("error", ["access denied", "incomplete state", "Pulumi update failed"])
def test_failure_that_may_have_changed_something_names_both_prs(host, error):
    prior(host, 5)
    command = request_apply(host)
    execute = answer(host, error=error)
    host.run(command, "failed")
    host.execute = execute
    assert seen_by(host, 9) == [(7, False), (5, True)]
    assert seen_by(host, 7) == [(5, True)]
    assert seen_by(host, 5) == [(7, False)]
    host.pulls[5].update(merged=True, state="closed")
    assert seen_by(host, 9) == [(7, False)] and seen_by(host, 7) == []
    # A later complete apply replaces the whole record.
    host.pulls[5].update(merged=False, state="open")
    host.now += 2
    host.run(request_apply(host))
    assert seen_by(host, 9) == [(7, True)]


def test_repeated_attempts_keep_one_record_per_unfinished_pr(host):
    prior(host, 6, complete=False)
    target = stack(host)
    target["last_apply"]["earlier"] = [dict(target["last_apply"], pr_number=5, complete=True)]
    host.db.put(target)
    host.pulls[5] = dict(host.pulls[6])
    for _ in range(2):
        command = request_apply(host)
        execute = answer(host, error="access denied")
        host.run(command, "failed")
        host.execute = execute
        host.now += 2
        assert seen_by(host, 9) == [(7, False), (6, False), (5, True)]


def older_row(host):
    """A target changed before the field existed names its latest run only."""
    run = host.run(request_apply(host))
    run["notification_target"]["pr_number"] = 5
    host.db.put(run)
    host.pulls[5] = dict(state="open", merged=False, user={"login": "sam"})
    target = stack(host)
    del target["last_apply"]
    host.db.put(target)
    host.now += 2


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_older_target_row_keeps_its_pr_through_an_early_failure(host, action):
    older_row(host)
    plan = "plan --destroy" if action == "destroy" else "plan"
    host.run(f"pulumi {plan} {FOLDER}")
    host.run(f"pulumi {action} {FOLDER}")
    answer(host, error="state changed")
    host.run(f"pulumi {action} confirm {host.token()}", "failed")
    assert "mutation_run_id" not in stack(host) and seen_by(host, 7) == [(5, True)]


def test_first_apply_without_changes_claims_nothing(host):
    command = request_apply(host)
    answer(host, changes={"same": 1})
    run = host.run(command)
    assert stack(host)["mutation_run_id"] == run["run_id"] and seen_by(host, 9) == []


UNREAD = f"The earlier applies to `{FOLDER}` could not be read"


@pytest.fixture
def unreadable(host, monkeypatch):
    """Refuse every read of the run that an older target row names, until told to stop."""
    older_row(host)
    previous = "run#" + stack(host)["mutation_run_id"]
    get = Registry.get

    def refuse(db, pk, sk="meta"):
        if pk == previous:
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "private-value"}}, "GetItem"
            )
        return get(db, pk, sk)

    def switch(off):
        monkeypatch.setattr(Registry, "get", refuse if off else get)

    switch(True)
    return switch


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_unreadable_history_is_named_and_blocks_nothing(host, unreadable, action):
    host.run(f"pulumi {'plan --destroy' if action == 'destroy' else 'plan'} {FOLDER}")
    assert UNREAD in host.comments[-1] and "PR #5" not in host.comments[-1]
    assert host.row["apply_history_unknown"] is True and "unmerged_apply" not in host.row
    view = snapshot(host.db.table, "demo")["runs"][0]["folders"][0]
    assert view["apply_history_unknown"] is True
    host.run(f"pulumi {action} {FOLDER}")
    assert UNREAD in host.comments[-1]
    host.run(f"pulumi {action} confirm {host.token()}")
    assert host.mutations[-1] == (IDENTITY, action)
    assert "private-value" not in str([host.comments, host.edits, host.db.table.scan()])


def test_unreadable_history_relaxes_no_gate(host, unreadable):
    host.run("pulumi plan " + FOLDER)
    host.approved = False
    host.run("pulumi apply " + FOLDER, "failed")
    assert "approval required" in host.comments[-1]
    host.approved = True
    host.run("pulumi apply " + FOLDER)
    command = "pulumi apply confirm " + host.token()
    host.run(command)
    host.run(command, "failed")
    assert len(host.mutations) == 2


def test_prompt_reads_the_history_again(host, unreadable):
    host.run("pulumi plan " + FOLDER)
    unreadable(False)
    host.run("pulumi apply " + FOLDER)
    assert UNREAD not in host.comments[-1] and "[PR #5]" in host.comments[-1]


@pytest.mark.parametrize("case", [dict(changes={"same": 2}), dict(error="state changed")])
def test_unread_history_survives_an_apply_that_changed_nothing(host, unreadable, case):
    source = stack(host)["mutation_run_id"]
    command = request_apply(host)
    answer(host, **case)
    host.run(command, "succeeded" if "changes" in case else "failed")
    target = stack(host)
    assert target["last_apply"] == {"unread_run_id": source}
    # Checkpoint credit never comes from the saved source.
    assert target.get("mutation_run_id") == (host.run_id if "changes" in case else None)
    unreadable(False)
    assert seen_by(host, 7) == [(5, True)]


def test_unread_history_stays_behind_a_partial_apply_only(host, unreadable):
    for error, expected in [("access denied", [(7, False), (5, True)]), (None, [(7, True)])]:
        command = request_apply(host)
        execute = host.execute
        if error:
            answer(host, error=error)
        host.run(command, "failed" if error else "succeeded")
        host.execute = execute
        unreadable(False)
        assert seen_by(host, 9) == expected
        unreadable(True)
        host.now += 2


def test_expired_history_claims_nothing(host, unreadable):
    command = request_apply(host)
    answer(host, changes={"same": 2})
    host.run(command)
    unreadable(False)
    source = stack(host)["last_apply"]["unread_run_id"]
    host.db.table.delete_item(Key={"pk": "run#" + source, "sk": "meta"})
    assert findings(host.db, github.GitHub(host.settings), 9, stack(host)) == {}


@pytest.mark.parametrize("sent", [True, False])
def test_lost_answer_is_possible_and_a_refusal_is_not(host, monkeypatch, sent):
    prior(host, 5)
    command = request_apply(host)
    start = host.start

    def lost(**request):
        if request["stateMachineArn"] != "inner":
            return start(**request)
        if sent:
            raise OSError("private-value")
        response = {
            "Error": {"Code": "AccessDeniedException"},
            "ResponseMetadata": {"RetryAttempts": 0, "HTTPStatusCode": 400},
        }
        raise ClientError(response, "StartExecution")

    monkeypatch.setattr(host, "start", lost)
    run = host.run(command, "infrastructure_error")
    target = stack(host)
    assert (target.get("owner") == run["run_id"]) is sent
    assert seen_by(host, 9) == ([(7, False), (5, True)] if sent else [(5, True)])
    if sent:
        # An operator reconciles and removes the owner. A later read must not rewrite the record.
        del target["owner"]
        host.db.put(target)
        host.now += 2
        host.run("pulumi plan " + FOLDER)
        assert seen_by(host, 9) == [(7, False), (5, True)] and "[PR #5]" in host.comments[-1]


# Locks and earlier previews


def race(monkeypatch, *reasons):
    """Let another run take the target between this run's read and its write."""
    put = Registry.put

    def contested(db, row, **kwargs):
        if row["pk"] == "stack#" + IDENTITY and kwargs.get("lock_run"):
            monkeypatch.setattr(Registry, "put", put)
            if not reasons:
                put(db, dict(db.get(row["pk"]) or {"pk": row["pk"], "sk": "meta"}, owner="f" * 64))
            else:
                response = {
                    "Error": {"Code": "TransactionCanceledException"},
                    "CancellationReasons": [{"Code": code} for code in reasons],
                }
                raise ClientError(response, "TransactWriteItems")
        return put(db, row, **kwargs)

    monkeypatch.setattr(Registry, "put", contested)


def test_lost_lock_race_names_the_busy_target(host, monkeypatch):
    race(monkeypatch)
    run = host.run("pulumi plan pipeline demo", "failed")
    text = host.comments[-1]
    assert run["reason"] == "Target busy" and run["busy_folder"] == FOLDER
    assert f"Another run holds `{FOLDER}`" in text and "Do not resubmit" in text
    assert stack(host)["owner"] == "f" * 64 and not host.requests
    assert "owner" not in (host.db.get("stack#" + OTHER_IDENTITY) or {})


@pytest.mark.parametrize(
    "reasons",
    [
        ("ConditionalCheckFailed", "None"),
        ("ConditionalCheckFailed", "ConditionalCheckFailed"),
        ("None", "ThrottlingError"),
        ("None", "TransactionConflict"),
    ],
)
def test_other_lock_failures_stay_infrastructure_errors(host, monkeypatch, reasons):
    race(monkeypatch, *reasons)
    run = host.run("pulumi plan " + FOLDER, "infrastructure_error")
    assert "busy_folder" not in run and "Target busy" not in host.comments[-1]
    assert not host.requests and "owner" not in (stack(host) or {})


def test_busy_sibling_leaves_the_waiting_preview_valid(host):
    preview = host.run("pulumi plan " + FOLDER)
    owner = host.accept(host.hook("pulumi drift " + OTHER))["run_id"]
    host.run_id = owner
    host.step("prepare")
    run = host.run("pulumi plan pipeline demo", "failed")
    assert run["busy_folder"] == OTHER and stack(host)["last_plan"] == preview["run_id"]
    assert host.db.get("stack#" + OTHER_IDENTITY)["owner"] == owner
    host.run("pulumi apply " + FOLDER)
    assert host.token()


# Replies


@pytest.mark.parametrize("posted", [True, False])
def test_abort_keeps_the_finished_sibling_and_the_recovery_advice(host, monkeypatch, posted):
    host.target["apply"] = False
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    host.step("prepare")
    for folder in (FOLDER, OTHER):
        host.step("submit", folder=folder)
    host.engine(host.requests[0])
    host.step("poll", folder=FOLDER)
    if not posted:

        def refuse(*args):
            raise Failure("private-value")

        monkeypatch.setattr(github.GitHub, "comment", refuse)
    host.step("abort")
    run = host.db.get("run#" + host.run_id)
    progress = host.edits[1]
    assert "result unknown" in progress and "Do not resubmit" in progress
    assert ("could not be posted" in progress) is (not posted)
    assert run.get("notification_failed", False) is (not posted)
    assert "private-value" not in str([host.edits, run])
    assert host.db.get(run["pk"], folder_key(FOLDER))["status"] == "succeeded"
    if posted:
        assert f"**`{FOLDER}`** 1 to update" in host.comments[-1]
        assert f"**`{OTHER}`** result unknown" in host.comments[-1]
        assert f"The registration does not allow apply for `{FOLDER}`." in host.comments[-1]


@pytest.mark.parametrize("posted", [True, False])
def test_abort_keeps_the_earlier_apply_of_a_finished_sibling(host, monkeypatch, posted):
    prior(host, 5)
    host.run_id = host.accept(host.hook("pulumi plan pipeline demo"))["run_id"]
    host.step("prepare")
    for folder in (FOLDER, OTHER):
        host.step("submit", folder=folder)
    host.engine(host.requests[0])
    host.step("poll", folder=FOLDER)
    if not posted:

        def refuse(*args):
            raise Failure("private-value")

        monkeypatch.setattr(github.GitHub, "comment", refuse)
    host.step("abort")
    done, lost = snapshot(host.db.table, "demo")["runs"][0]["folders"]
    assert done["unmerged_apply"]["pr_number"] == 5 and done["outcome"] == "previewed"
    assert lost["uncertain"] and "unmerged_apply" not in lost
    assert "owner" not in stack(host) and "owner" in host.db.get("stack#" + OTHER_IDENTITY)
    assert "Do not resubmit" in host.edits[1]
    if posted:
        text = host.comments[-1]
        assert "[PR #5]" in text and "Do not resubmit" in text
        assert f"**`{FOLDER}`** 1 to update" in text and f"**`{OTHER}`** result unknown" in text


@pytest.mark.parametrize("key", ["repo", "trigger_id"])
@pytest.mark.parametrize("phase", ["finish", "abort"])
def test_changed_registration_never_edits_a_comment(host, key, phase):
    host.run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.step("prepare")
    host.settings[key] += "-new"
    host.step(phase)
    assert len(host.comments) == 1 and not host.edits
    assert host.db.get("run#" + host.run_id)["status"] == "infrastructure_error"


@pytest.mark.parametrize("plan,verb", [("plan", "apply"), ("plan --destroy", "destroy")])
@pytest.mark.parametrize("sibling", ["succeeded", "failed"])
def test_repository_gate_is_named_next_to_an_open_sibling(host, plan, verb, sibling):
    host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "{}"
    if sibling == "failed":
        host.fail.add(OTHER_IDENTITY)
    run = host.run(f"pulumi {plan} {FOLDER},{OTHER}", sibling)
    text = host.comments[-1]
    assert run["blocked_folders"] == [FOLDER]
    assert f"The repository blocks {verb} for `{FOLDER}`. Review `{verb}.allow`" in text
    assert f"`pulumi {verb} {FOLDER}`" not in text
    assert (f"`pulumi {verb} {OTHER}`" in text) is (sibling == "succeeded")
    host.run(f"pulumi {verb} {FOLDER}", "failed")


def test_open_gates_and_other_reads_record_no_blocked_folder(host):
    assert "blocked_folders" not in host.run("pulumi plan " + FOLDER)
    host.overrides[FOLDER + "/.openci_pulumi/config.yaml"] = "{}"
    assert "blocked_folders" not in host.run("pulumi drift " + FOLDER)


@pytest.mark.parametrize("gate", ["registration", "repository"])
@pytest.mark.parametrize("blocked", [FOLDER, OTHER])
@pytest.mark.parametrize("plan,action", [("plan", "apply"), ("plan --destroy", "destroy")])
@pytest.mark.parametrize("previewed", [True, False])
def test_refused_first_step_is_never_suggested(host, gate, blocked, plan, action, previewed):
    """Step 1 needs the gates of the whole pipeline, so either closed folder refuses it."""
    if gate == "registration":
        host.settings["targets"][blocked][action] = False
    else:
        host.overrides[blocked + "/.openci_pulumi/config.yaml"] = "{}"
    if previewed:
        host.run(f"pulumi {plan} pipeline demo")
    run = host.run(f"pulumi {action} pipeline demo step 2", "failed")
    text = host.comments[-1]
    assert f"pulumi {action} pipeline demo" not in text and f"`{blocked}`" in text
    assert ("registration" in text or "registered target" in text) is (gate == "registration")
    assert (f"`{action}.allow`" in text) is (gate == "repository")
    assert run["reason"].startswith("Step 1 needs" if previewed else "Missing plan")
    host.run(f"pulumi {action} pipeline demo step 1", "failed")
    assert not host.mutations


@pytest.mark.parametrize("plan,action", [("plan", "apply"), ("plan --destroy", "destroy")])
def test_open_first_step_is_still_suggested(host, plan, action):
    host.run(f"pulumi {action} pipeline demo step 2", "failed")
    assert f"restart with `pulumi {action} pipeline demo step 1`" in host.comments[-1]
    host.run(f"pulumi {plan} pipeline demo")
    host.run(f"pulumi {action} pipeline demo step 2", "failed")
    assert f"requesting `pulumi {action} pipeline demo step 1`" in host.comments[-1]
    host.run(f"pulumi {action} pipeline demo step 1")
    assert host.token()
