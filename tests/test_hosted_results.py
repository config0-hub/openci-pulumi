"""What an operator reads on the pull request after each kind of result."""

import json
import re

import pytest

from openci_pulumi.hosted import comments, github
from openci_pulumi.hosted.registry import Conflict, Registry, folder_key
from openci_pulumi.results import MARKER
from tests.hosted_harness import FOLDER, IDENTITY, OTHER

QUEUE = "aws:sqs/queue:Queue"
PARAMETER = "aws:ssm/parameter:Parameter"


def item(op, count=1, kind=QUEUE):
    return dict(op=op, type=kind, count=count)


def results(host, monkeypatch, **by_folder):
    """Give each folder its own native evidence. Keys are the two demo names."""
    execute = host.execute

    def run(*args):
        code, output = execute(*args)
        if code:
            return code, output
        result = json.loads(output.removeprefix(MARKER))
        if result["outcome"] in ("previewed", "drift_detected"):
            result.update(by_folder.get(result["folder"].split("/")[-1], {}))
        return code, MARKER + json.dumps(result)

    monkeypatch.setattr(host, "execute", run)


def head(text):
    return text.splitlines()[0]


def visible(text):
    """The part shown before anyone opens a section."""
    return re.sub(r"<details>.*?</details>", "", text, flags=re.S)


def test_preview_leads_with_removals_and_replacements(host, monkeypatch):
    # Pinned CLI shape: one `replace` step per resource, with the stack in the totals only.
    results(
        host,
        monkeypatch,
        messages=dict(
            changes={"create": 1, "delete": 2, "replace": 3, "same": 4},
            review=[item("create"), item("delete", 2), item("replace", 3), item("same", 3)],
        ),
    )
    host.run("pulumi plan " + FOLDER)
    text = host.comments[-1]
    assert head(text) == (f"## ⚠️ Pulumi preview of `{FOLDER}`: 2 to delete, 3 to replace, 1 to create")
    assert f"Commit `{host.head[:7]}`. Requested by ci-service." in text
    lines = text.split("```diff\n")[1].split("\n```")[0].splitlines()
    assert lines == [
        f"- delete 2 × {QUEUE}",
        f"- replace 3 × {QUEUE}",
        f"+ create 1 × {QUEUE}",
        f"  same 3 × {QUEUE}",
    ]
    assert host.run_id not in visible(text) and host.run_id in text
    assert "native totals create 1, delete 2, replace 3, same 4" in text
    assert f"`pulumi apply {FOLDER}`" in text and "no saved plan" in text
    assert "@" not in text


def test_replacement_phases_are_never_added_to_replacements():
    row = dict(
        changes={"replace": 1},
        review=[item("create-replacement"), item("replace"), item("delete-replaced")],
    )
    assert comments.phrase(comments.planned(row)[0]) == "1 to replace"
    phases = dict(changes={"create-replacement": 2}, review=[item("create-replacement", 2)])
    assert "number of replaced resources unknown" in comments.phrase(comments.planned(phases)[0])


def test_native_only_changes_are_not_called_no_changes(host):
    host.run("pulumi plan " + FOLDER)
    text = host.comments[-1]
    assert "1 to update" in head(text) and "no changes" not in text
    assert "No resource type was listed" in text


def test_unchanged_preview_is_short(host, monkeypatch):
    results(host, monkeypatch, messages=dict(changes={"same": 2}))
    host.run("pulumi plan " + FOLDER)
    text = host.comments[-1]
    assert head(text) == f"## ✅ Pulumi preview of `{FOLDER}`: no changes"
    assert len(visible(text).strip().splitlines()) <= 3 and "pulumi apply" not in text


def test_failed_sibling_comes_first_and_keeps_good_results(host, monkeypatch):
    results(host, monkeypatch, messages=dict(changes={"delete": 1}, review=[item("delete")]))
    host.fail.add("pulumistate/settings")
    host.run("pulumi plan pipeline demo", "failed")
    text = host.comments[-1]
    assert head(text) == ("## ❌ Pulumi preview of pipeline `demo`: 1 of 2 folders failed; 1 to delete")
    failed, good = (text.index(f"Step {n} · **`{name}`**") for n, name in ((2, OTHER), (1, FOLDER)))
    assert failed < good
    assert "incomplete review cannot authorize" in text and "pulumi apply" not in text
    assert "sensitive-output" not in text


def test_pipeline_list_keeps_execution_numbers(host, monkeypatch):
    results(
        host,
        monkeypatch,
        messages=dict(changes={"same": 2}),
        settings=dict(changes={"replace": 1}, review=[item("replace", kind=PARAMETER)]),
    )
    host.run("pulumi plan pipeline demo")
    text = host.comments[-1]
    assert text.index("Step 2 · ") < text.index("Step 1 · ")
    first, second = (
        f"`{f}` · `pulumi apply pipeline demo step {n}`" for n, f in ((1, FOLDER), (2, OTHER))
    )
    assert text.index(first) < text.index(second)
    host.run("pulumi plan --destroy pipeline demo")
    text = host.comments[-1]
    assert f"`{OTHER}` · `pulumi destroy pipeline demo step 1`" in text
    assert "Pulumi destroy preview" in head(text)


@pytest.mark.parametrize("gate", ["account", "target"])
def test_preview_never_suggests_a_refused_change(host, gate):
    if gate == "account":
        host.settings["enable_apply"] = False
    else:
        host.target["apply"] = False
    host.run("pulumi plan " + FOLDER)
    text = host.comments[-1]
    assert "does not allow apply" in text and "`pulumi apply" not in text


def test_drift_results_stay_apart_from_planned_changes(host, monkeypatch):
    clean = dict(changes={"same": 2}, outcome="clean", review=[item("refresh")])
    changed = dict(changes={"same": 1, "update": 1}, review=[item("refresh", kind=PARAMETER)])
    results(host, monkeypatch, messages=clean, settings=changed)
    host.run("pulumi drift pipeline demo")
    text = host.comments[-1]
    assert head(text) == ("## ⚠️ Pulumi drift check of pipeline `demo`: drift found in 1 of 2 folders")
    assert f"**`{OTHER}`** drift found: update 1" in text and f"**`{FOLDER}`** no drift" in text
    assert "to update" not in text and "No drift was repaired" in text and "update the code" in text
    host.run("pulumi drift " + FOLDER)
    assert head(host.comments[-1]).endswith("no drift") and "fresh preview" not in host.comments[-1]


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_mutation_names_requester_and_confirmer(host, action):
    host.settings["operators"].append("second-operator")
    host.run(f"pulumi {'plan --destroy' if action == 'destroy' else 'plan'} {FOLDER}")
    host.run(f"pulumi {action} {FOLDER}")
    event = host.hook(f"pulumi {action} confirm {host.token()}", "second-operator")
    run = host.run(event)
    text = host.shown()
    assert head(text) == f"## ✅ Pulumi {action} of `{FOLDER}` finished"
    assert "Requested by ci-service. Confirmed by second-operator." in text
    assert "Pulumi reported update 1" in text and "author" not in text
    assert run["requested_by"] == "ci-service" and run["actor"] == "second-operator"


def test_progress_becomes_final_without_a_second_post(host):
    host.run("pulumi plan " + FOLDER)
    assert len(host.comments) == 2 and "accepted" in host.comments[0]
    assert list(host.edits) == [1]
    assert "plan ended" in host.edits[1] and host.run_id in host.edits[1]
    assert "#issuecomment-2" in host.edits[1]


def lose_result(host, monkeypatch):
    """The prompt is gone and GitHub refuses the result. Only the progress note works."""
    prompt, post, edit = len(host.comments), github.GitHub.comment, github.GitHub.edit

    def refuse_result(self, pr, text):
        if "accepted" not in text:
            raise github.Failure("GitHub request failed")
        return post(self, pr, text)

    def refuse_prompt(self, number, text):
        if number == prompt or ("accepted" not in text and text.startswith("##")):
            raise OSError("private-value")
        return edit(self, number, text)

    monkeypatch.setattr(github.GitHub, "comment", refuse_result)
    monkeypatch.setattr(github.GitHub, "edit", refuse_prompt)


@pytest.mark.parametrize("broken", ["edit", "summary"])
def test_progress_edit_never_changes_the_outcome(host, monkeypatch, broken):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    event = host.hook("pulumi apply confirm " + host.token())
    if broken == "edit":

        def lost(*args):
            raise OSError("private-value")

        monkeypatch.setattr(github.GitHub, "edit", lost)
    else:
        lose_result(host, monkeypatch)
    run = host.run(event)
    assert run["status"] == "succeeded" and len(host.mutations) == 1
    assert bool(run.get("notification_failed")) is (broken == "summary")
    if broken == "summary":
        assert "could not be posted" in host.edits[max(host.edits)]


def test_interrupted_run_says_unknown(host):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    host.run_id = host.accept(host.hook("pulumi apply confirm " + host.token()))["run_id"]
    host.now += host.step("prepare")["wait"]
    assert host.step("submit", folder=FOLDER)["pending"]
    host.step("abort")
    text = host.shown()
    assert head(text) == f"## ❔ Pulumi apply of `{FOLDER}`: result unknown"
    assert "Do not resubmit" in text and "pulumi plan" not in text


def test_busy_read_is_skipped_and_never_queued(host):
    host.run_id = owner = host.accept(host.hook("pulumi report " + OTHER))["run_id"]
    host.step("prepare")
    assert host.step("submit", folder=OTHER)["pending"]
    run = host.run("pulumi plan pipeline demo", "failed")
    text = host.comments[-1]
    assert "not started" in head(text) and run["busy_folder"] == OTHER
    assert (
        f"Skipped, not queued. Another run, the report of [PR #7](https://github.com/{host.settings['repo']}/pull/7), holds `{OTHER}`"
        in text
    )
    assert "`pulumi plan pipeline demo`" in text and "Do not resubmit" in text
    assert host.db.get("stack#pulumistate/settings")["owner"] == owner
    assert "owner" not in (host.db.get("stack#" + IDENTITY) or {})


def test_result_for_an_older_commit_suggests_a_new_preview(host):
    host.run_id = host.accept(host.hook("pulumi plan " + FOLDER))["run_id"]
    host.step("prepare")
    host.step("submit", folder=FOLDER)
    host.engine(host.requests[-1])
    host.step("poll", folder=FOLDER)
    host.head = "b" * 40
    host.step("finish")
    text = host.comments[-1]
    assert "**Older commit.**" in text and "`bbbbbbb`" in text
    assert "pulumi apply" not in text and f"`pulumi plan {FOLDER}`" in text
    host.source_sha = host.head
    host.run("pulumi apply " + FOLDER, "failed")
    assert "Head moved" in host.comments[-1]


@pytest.mark.parametrize("action", ["plan", "plan_destroy", "drift", "report", "apply", "destroy"])
@pytest.mark.parametrize("status", ["succeeded", "failed", "infrastructure_error"])
@pytest.mark.parametrize("rows", [0, 1, 2])
def test_sparse_and_older_rows_always_render(action, status, rows):
    run = dict(action=action, status=status, run_id="1" * 64, commit_hash="a" * 40, repo_name="o/r")
    records = [dict(folder=name, status=status, action=action) for name in (FOLDER, OTHER)[:rows]]
    for compact in (False, True):
        assert comments.summary(run, records, compact=compact).startswith("## ")
    run.update(checkpoint={"pipeline": "demo", "step_index": 1, "step_count": 2}, confirm="0" * 8)
    run.update(run["checkpoint"])
    assert "Traceback" not in comments.summary(run, records)


def test_oversized_review_keeps_whole_destructive_entries(host, monkeypatch):
    types = [f"aws:{'a' * 93}{i:03}:{'B' * 96}" for i in range(100)]
    for target in host.settings["targets"].values():
        target["review_types"] = types
    review = [item(op, 1, kind) for kind in types for op in ("delete", "update")]
    evidence = dict(changes={"delete": 100, "update": 100}, review=review)
    results(host, monkeypatch, messages=evidence, settings=evidence)
    run = host.run("pulumi plan pipeline demo", "failed")
    text = host.comments[-1]
    assert len(text) < github.COMMENT_LIMIT and run["notification_failed"]
    assert "200 to delete, 200 to update" in head(text) and "Review too large" in text
    shown = [line for line in text.splitlines() if line.startswith("- delete ")]
    assert shown and all(
        re.fullmatch(r"- delete 1 × aws:\w+:B{96} in examples/\w+", line) for line in shown
    )
    assert f"{400 - len(shown)} of 400 change groups are not shown" in text
    assert "pulumi apply" not in text
    host.run("pulumi apply pipeline demo step 1", "failed")
    host.target["apply"] = False
    host.now += 2
    host.run("pulumi plan pipeline demo", "failed")
    assert f"The registration does not allow apply for `{FOLDER}`." in host.comments[-1]
    assert "Review too large" in host.comments[-1]


def test_long_review_is_one_click_away(host, monkeypatch):
    types = [f"aws:lambda/function:Kind{i}" for i in range(30)]
    host.target["review_types"] = types
    review = [item("create", 1, kind) for kind in types]
    results(host, monkeypatch, messages=dict(changes={"create": 30}, review=review))
    host.run("pulumi plan " + FOLDER)
    text = host.comments[-1]
    assert "Show 30 change groups" in text and types[0] not in visible(text) and types[0] in text


# Another pull request applied last


def apply_from(host, number, **pull):
    """Complete a real apply on PR 7, then present it as another PR."""
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    host.run("pulumi apply confirm " + host.token())
    target = host.db.get("stack#" + IDENTITY)
    assert target["last_apply"]["pr_number"] == 7 and target["last_apply"]["complete"] is True
    target["last_apply"]["pr_number"] = number
    host.db.put(target)
    host.pulls[number] = {
        "state": "open",
        "merged": False,
        "user": {"login": "earlier-author"},
        "title": "password=private-value",
        **pull,
    }
    host.now += 2


def test_unmerged_apply_is_shown_on_preview_and_rechecked_on_the_prompt(host, monkeypatch):
    apply_from(host, 5)
    results(
        host,
        monkeypatch,
        messages=dict(changes={"delete": 2, "same": 1}, review=[item("delete", 2)]),
        settings=dict(changes={"delete": 9}, review=[item("delete", 9, PARAMETER)]),
    )
    host.run("pulumi plan pipeline demo")
    text = host.comments[-1]
    link = f"[PR #5](https://github.com/{host.settings['repo']}/pull/5) opened by earlier-author"
    assert link in text and "Open, not merged." in text and "This notice blocks nothing." in text
    (notice,) = [line for line in text.splitlines() if line.startswith("> - ")]
    assert FOLDER in notice and notice.endswith("preview has 2 to delete.")
    row = host.db.get("run#" + host.run_id, folder_key(FOLDER))
    assert row["unmerged_apply"]["state"] == "open" and row["unmerged_apply"]["pr_number"] == 5
    host.run("pulumi apply pipeline demo step 1")
    assert link in host.comments[-1] and host.token()
    # It merged between the preview and this prompt.
    host.pulls[5].update(merged=True, state="closed")
    host.run("pulumi apply pipeline demo step 1")
    assert "PR #5" not in host.comments[-1] and host.token()
    assert "private-value" not in str([host.comments, host.db.table.scan()])


@pytest.mark.parametrize(
    "state,words", [("closed", "Closed without merging."), (None, "could not be checked")]
)
def test_closed_or_unreadable_earlier_pr_never_blocks(host, state, words):
    apply_from(host, 5, state=state)
    host.run("pulumi plan " + FOLDER)
    assert words in host.comments[-1]
    assert ("is not merged" in host.comments[-1]) is (state is not None)
    host.run("pulumi apply " + FOLDER)
    assert words in host.comments[-1]
    host.run("pulumi apply confirm " + host.token())
    assert host.db.get("stack#" + IDENTITY)["last_apply"]["pr_number"] == 7


@pytest.mark.parametrize("number,merged", [(7, False), (5, True)])
def test_own_or_merged_apply_needs_no_notice(host, number, merged):
    apply_from(host, number, merged=merged)
    host.run("pulumi plan " + FOLDER)
    assert "[!WARNING]" not in host.comments[-1]
    assert "unmerged_apply" not in host.row


def test_destroy_notice_and_clear_after_destroy(host):
    apply_from(host, 5)
    host.run("pulumi plan --destroy " + FOLDER)
    assert "even after it is merged" in host.comments[-1]
    host.run("pulumi destroy " + FOLDER)
    assert "PR #5" in host.comments[-1] and "Do not confirm" in host.comments[-1]
    host.run("pulumi destroy confirm " + host.token())
    assert "last_apply" not in host.db.get("stack#" + IDENTITY)
    host.run("pulumi plan " + FOLDER)
    assert "PR #5" not in host.comments[-1]


def test_failed_apply_is_remembered_as_partial(host):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    host.fail.add(IDENTITY)
    host.run("pulumi apply confirm " + host.token(), "failed")
    host.fail.clear()
    target = host.db.get("stack#" + IDENTITY)
    assert target["last_apply"]["complete"] is False and "mutation_run_id" not in target
    target["last_apply"]["pr_number"] = 5
    host.db.put(target)
    host.pulls[5] = {"state": "open", "merged": False, "user": {"login": "earlier-author"}}
    host.run("pulumi plan " + FOLDER)
    assert "may have changed some resources" in host.comments[-1]
    assert "last applied here" not in host.comments[-1]


def test_target_changed_before_the_upgrade_still_warns(host):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    prior = host.run("pulumi apply confirm " + host.token())
    target = host.db.get("stack#" + IDENTITY)
    del target["last_apply"]
    host.db.put(target)
    prior["notification_target"]["pr_number"] = 5
    host.db.put(prior)
    host.pulls[5] = {"state": "open", "merged": False, "user": {"login": "earlier-author"}}
    host.run("pulumi plan " + FOLDER)
    assert "PR #5" in host.comments[-1]


def test_advisory_write_failure_never_fails_the_preview(host, monkeypatch):
    apply_from(host, 5)
    put = Registry.put

    def refuse(db, row, **kwargs):
        if "unmerged_apply" in row:
            raise Conflict
        return put(db, row, **kwargs)

    monkeypatch.setattr(Registry, "put", refuse)
    assert host.run("pulumi plan " + FOLDER)["review_published"]


# Removed projects, confirmers, folder gates and limits


def removing(host, count, *changed):
    """Push a PR that removes this many registered projects and changes the named folders."""
    names = [f"examples/p{n:02}" for n in range(count)]
    for name in names:
        host.settings["targets"][name] = dict(host.target, prefix=name.split("/")[1])
    host.settings["auto_plan"] = True
    host.files = [dict(filename=f"{name}/Pulumi.yaml", status="removed") for name in names]
    host.files += [dict(filename=f"{name}/__main__.py", status="modified") for name in changed]
    return names


@pytest.mark.parametrize("count", [1, 20])
def test_removed_projects_are_counted_and_not_called_unchanged(host, count):
    names = removing(host, count)
    run = host.run(host.push())
    text = host.comments[-1]
    assert run["skipped"] and run["removed_folders"] == names
    noun = "project" if count == 1 else "projects"
    assert head(text) == f"## ⚠️ Pulumi preview skipped: {count} registered {noun} removed"
    assert "no registered project changed" not in text and "pulumi plan" not in text
    assert "still exist" in text and "does not require a destroy" in text
    assert text.count("` was not previewed") == count


def test_removed_projects_stay_visible_next_to_a_clean_preview(host, monkeypatch):
    results(host, monkeypatch, messages=dict(changes={"same": 2}))
    names = removing(host, 19, FOLDER)
    run = host.run(host.push())
    text = host.comments[-1]
    assert run["review_published"]
    assert head(text) == f"## ⚠️ Pulumi preview of `{FOLDER}`: no changes; 19 registered projects removed"
    assert not any(f"pulumi plan {name}" in text for name in names)


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_rejected_confirmation_names_who_tried(host, action):
    host.settings["operators"].append("second-operator")
    host.run(f"pulumi {'plan --destroy' if action == 'destroy' else 'plan'} {FOLDER}")
    host.run(f"pulumi {action} {FOLDER}")
    assert "Requested by ci-service." in host.comments[-1]
    token = host.token()
    host.run(f"pulumi {action} confirm {token}")
    assert "Requested by ci-service. Confirmed by ci-service." in host.shown()
    # A replay, and a token that never existed.
    for used in (token, "0" * 8):
        host.run(host.hook(f"pulumi {action} confirm {used}", "second-operator"), "failed")
        text = host.comments[-1]
        assert "Confirmation attempted by second-operator." in text
        assert "Requested by second-operator" not in text and "Confirmed by" not in text
        assert used not in text
    host.run(f"pulumi {action} {FOLDER}", "failed")
    assert "Requested by ci-service." in host.comments[-1] and "attempted" not in host.comments[-1]


def test_expired_confirmation_names_both_people(host):
    host.settings["operators"].append("second-operator")
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    event = host.hook("pulumi apply confirm " + host.token(), "second-operator")
    intent = host.db.get("intent#" + host.token())
    intent["expires_at"] = 1
    host.db.put(intent)
    host.run(event, "failed")
    assert "Requested by ci-service. Confirmation attempted by second-operator." in host.comments[-1]


def finished(action, *rows, **extra):
    run = dict(action=action, status="succeeded", run_id="1" * 64, commit_hash="a" * 40)
    run.update(repo_name="my-org/infra", actor="sam", folders=[row["folder"] for row in rows])
    return dict(run, jobs=run["folders"], **extra)


def previewed(folder, action="plan", op="delete", **extra):
    row = dict(folder=folder, action=action, status="succeeded", outcome="previewed", managed=1)
    row.update(project="project", stack="dev", changes={op: 1}, review=[item(op)])
    return dict(row, **extra)


@pytest.mark.parametrize("action,verb", [("plan", "apply"), ("plan_destroy", "destroy")])
@pytest.mark.parametrize("pipeline", [None, "demo"])
def test_folder_config_gate_suppresses_the_command(host, action, verb, pipeline):
    rows = [previewed(FOLDER, action), previewed(OTHER, action)]
    for folder_rows, blocked in ((rows[:1], [FOLDER]), (rows, [FOLDER]), (rows, [FOLDER, OTHER])):
        run = finished(action, *folder_rows, pipeline=pipeline, blocked_folders=blocked)
        text = comments.summary(run, folder_rows, host.settings)
        if pipeline or len(blocked) == len(folder_rows):
            assert f"`pulumi {verb}" not in text and f"Review `{verb}.allow`" in text
        else:
            assert f"`pulumi {verb} {FOLDER}`" not in text and f"`pulumi {verb} {OTHER}`" in text
    del run["blocked_folders"]
    assert f"`pulumi {verb}" in comments.summary(run, rows, host.settings)


def test_unchanged_preview_shows_an_earlier_unmerged_apply():
    earlier = dict(pr_number=5, state="open", complete=True, applied_at=1796000000, author="sam")
    row = previewed(FOLDER, op="same", unmerged_apply=earlier)
    text = comments.summary(finished("plan", row), [row])
    assert head(text).endswith("no changes") and "[PR #5]" in text and "[!WARNING]" in text
    assert "show no changes now" in text and "If this branch lacks" not in text


def test_every_earlier_pr_is_named_without_a_false_claim():
    older = dict(pr_number=5, state="closed", complete=True, applied_at=1796000000, author="sam")
    latest = dict(pr_number=6, state="open", complete=False, applied_at=1796000060, earlier=[older])
    row = previewed(FOLDER, unmerged_apply=latest, account="1" * 12, region="us-east-1", identity="b/p")
    run = finished("plan", row)
    intent = dict(action="apply", folders=[FOLDER], source_run_id="2" * 64, commit_hash="a" * 40)
    intent.update(token="0" * 8, intent_id="intent-1", expires_at=1)
    for text in (comments.summary(run, [row]), comments.prompt(run, intent, row)):
        first, second = (line for line in text.splitlines() if line.startswith("> - "))
        assert "[PR #6]" in first and "tried to apply 2026" in first and "may have changed" in first
        assert "1 to delete" in first and "1 to delete" not in second
        assert "[PR #5]" in second and "sam, applied 2026" in second and "Closed without" in second
        assert "**Another pull request last applied here and is not merged**" in text
    # The open pull request did not prove its apply, and the proven one may be merged.
    latest["earlier"] = [dict(older, state="unknown")]
    assert "last applied here and may not be merged**" in comments.summary(run, [row])
    latest["earlier"] = [dict(older, pr_number=n) for n in range(100, 1100)]
    text = comments.prompt(run, intent, row)
    assert len(text) < github.COMMENT_LIMIT and "[PR #6]" in text
    assert re.search(r"\d+ of 1001 earlier applies are not listed here", text)


def test_interrupted_preview_keeps_the_finished_sibling():
    rows = [
        previewed(FOLDER),
        dict(folder=OTHER, action="plan", status="infrastructure_error", dispatch_possible=True),
    ]
    run = finished("plan", *rows, reason="Workflow interrupted. An engine job may still be running")
    run.update(status="infrastructure_error")
    text = comments.summary(run, rows)
    assert "result unknown for 1 of 2 folders; 1 to delete" in head(text)
    assert f"**`{FOLDER}`** 1 to delete" in text and "incomplete review cannot authorize" in text
    assert "Do not resubmit" in text and "pulumi apply" not in text
    for action, words in (("plan", "review incomplete"), ("apply", "run interrupted")):
        row = previewed(FOLDER, action, outcome="previewed" if action == "plan" else "applied")
        run = dict(finished(action, row), status="infrastructure_error")
        text = comments.summary(run, [row])
        assert words in head(text) and "Do not resubmit" in text


@pytest.mark.parametrize("posted", [True, False])
def test_progress_of_an_uncertain_apply_is_never_called_ended(host, monkeypatch, posted):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    event = host.hook("pulumi apply confirm " + host.token())
    start = host.start

    def lost(**request):
        reply = start(**request)
        if request["stateMachineArn"] == "inner":
            raise OSError("private-value")
        return reply

    monkeypatch.setattr(host, "start", lost)
    if not posted:
        lose_result(host, monkeypatch)
    run = host.run(event, "infrastructure_error")
    assert host.db.get("stack#" + IDENTITY)["owner"] == run["run_id"]
    text = host.shown()
    assert "result unknown" in text and "Do not resubmit" in text
    assert "ended" not in text and "private-value" not in text
    assert ("could not be posted" in text) is (not posted)


def test_progress_after_a_lost_failure_says_failed(host, monkeypatch):
    host.run("pulumi plan " + FOLDER)
    host.run("pulumi apply " + FOLDER)
    event = host.hook("pulumi apply confirm " + host.token())
    lose_result(host, monkeypatch)
    host.fail.add(IDENTITY)
    host.run(event, "failed")
    text = host.edits[max(host.edits)]
    assert "apply failed" in text and "Check for partial changes" in text
    host.fail.clear()
    host.now += 2
    host.run("pulumi plan " + FOLDER, "failed")
    text = host.edits[max(host.edits)]
    assert "plan failed" in text and "cannot authorize a change" in text
    assert f"`pulumi plan {FOLDER}`" in text


@pytest.mark.parametrize("types", [0, 26, 100])
@pytest.mark.parametrize("failing", [0, 10])
@pytest.mark.parametrize("pipeline", [None, "p" * 192])
def test_compact_result_always_fits(types, failing, pipeline):
    names = [f"services/{'q' * 181}{n}" for n in range(10, 30)]
    review = [item("delete", 1, f"aws:{'a' * 93}{n:03}:{'B' * 96}") for n in range(types)]
    earlier = dict(pr_number=5, state="open", complete=False, applied_at=1796000000, author="s" * 39)
    earlier["earlier"] = [dict(earlier, pr_number=4, complete=True)]
    rows = [
        previewed(name, review=review, changes={"delete": types or 1}, unmerged_apply=earlier)
        for name in names
    ]
    for row in rows[:failing]:
        row.update(status="infrastructure_error", dispatch_possible=True, reason="Engine job failed")
        del row["outcome"], row["unmerged_apply"]
    run = finished("plan", *rows, incomplete=True, pipeline=pipeline)
    run.update(
        status="infrastructure_error" if failing else "failed",
        repo_name=f"{'o' * 39}/{'r' * 100}",
        removed_folders=[f"gone/{'g' * 180}{n}" for n in range(300)],
        newer_head="b" * 40,
        blocked_folders=names,
    )
    if types:
        assert len(comments.summary(run, rows)) >= github.COMMENT_LIMIT
    text = comments.summary(run, rows, {"enable_apply": False, "targets": {}}, compact=True)
    assert "The registration does not allow apply" in text and "The repository blocks apply" in text
    assert len(text) < github.COMMENT_LIMIT
    good = 20 - failing
    assert f"{(types or 1) * good} to delete" in head(text)
    assert "300 registered projects removed" in head(text)
    assert all(f"**`{name}`**" in text for name in names)
    assert (
        f"openci-pulumi **plan {run['status']}** · `{run['run_id']}` at `{run['commit_hash']}`" in text
    )
    assert "incomplete review cannot authorize" in text and "**Next:**" in text
    assert ("Do not resubmit" in text) is bool(failing)
    assert "280 more removed projects" in text and "pulumi apply" not in text
    # Every entry is whole, and every omission is counted.
    assert text.count("```") % 2 == 0 and text.count("<details>") == text.count("</details>")
    shown = [line for line in text.splitlines() if line.startswith("- delete ")]
    assert all(re.fullmatch(r"- delete 1 × aws:\w+:B{96} in services/q+\d+", s) for s in shown)
    assert f"{types * 20 - len(shown)} of {types * 20} change groups are not shown" in text
    links = [line for line in text.splitlines() if "[`Pulumi.yaml`]" in line]
    assert all(line.endswith("config.yaml)") for line in links)
    missing = (
        [f"- Details and file links of {20 - len(links)} folders are not shown."]
        if len(links) < 20
        else []
    )
    assert [line for line in text.splitlines() if "file links of" in line] == missing
    notices = sum(line.startswith("> - `") for line in text.splitlines())
    assert notices == 2 * good or f"{2 * good - notices} of {2 * good} earlier applies" in text


def test_large_review_is_published_and_still_cannot_authorize(host, monkeypatch):
    """Twenty long folder names once left the PR without any final reply."""
    names = [f"services/{'q' * 181}{n}" for n in range(10, 30)]
    types = [f"aws:group/service{n}:Service{n}" for n in range(26)]
    host.settings["repo"] = "fictional-organization/" + "long-repository-name" * 3
    host.settings["targets"] = {
        name: dict(host.target, review_types=types, prefix=f"p{n}") for n, name in enumerate(names)
    }
    host.pulls[5] = dict(state="open", merged=False, user={"login": "sam"})
    earlier = dict(pr_number=5, repo_name=host.settings["repo"], applied_at=1796000000, complete=True)
    for n in range(20):
        host.db.put(dict(pk=f"stack#pulumistate/p{n}", sk="meta", last_apply=earlier))
    github_answer, execute = host.github, host.execute

    def answer(path, body=None):
        if path.startswith("contents/"):
            for name in names:
                path = path.replace(name, FOLDER)
        return github_answer(path, body)

    def deletions(*args):
        code, output = execute(*args)
        result = json.loads(output.removeprefix(MARKER))
        result.update(changes={"delete": 26}, review=[item("delete", 1, kind) for kind in types])
        return code, MARKER + json.dumps(result)

    monkeypatch.setattr(host, "github", answer)
    monkeypatch.setattr(host, "execute", deletions)
    run = host.run("pulumi plan " + ",".join(names), "failed")
    text = host.comments[-1]
    assert "review incomplete; 520 to delete" in head(text) and len(text) < github.COMMENT_LIMIT
    assert "Preview fewer folders in one command" in text and not run.get("review_published")
    host.run("pulumi apply " + names[0], "failed")
    assert "No current PR plan" in host.comments[-1]
