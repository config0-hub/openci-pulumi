"""Signed pull request events through ingress, registry, execution and the PR result."""

import json

import pytest

from openci_pulumi.hosted import comments, github, ingress, workflow
from openci_pulumi.hosted.registry import folder_key
from tests.hosted_harness import FOLDER, IDENTITY, OTHER

LATER = "2026-12-01T11:00:00Z"
EARLIER = "2026-12-01T09:00:00Z"


@pytest.fixture
def auto(host):
    host.settings["auto_plan"] = True
    host.files = changed(FOLDER + "/__main__.py")
    return host


def changed(*names, status="modified", **extra):
    return [dict(filename=name, status=status, patch="private-value", **extra) for name in names]


def send(host, event):
    result = ingress.handler(event, None)
    return result["statusCode"], json.loads(result["body"])


def idle(host):
    return not (host.outer or host.comments or host.assumes or host.db.table.scan()["Items"])


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_event_previews_only_the_changed_project(auto, action):
    run = auto.run(auto.push(action))
    assert run["action"] == "plan" and run["jobs"] == [FOLDER] and run["commit_hash"] == auto.head
    assert run["request_source"] == "pull_request" and "command_comment_id" not in run
    notice, text = auto.comments
    assert "Automatic preview" in notice and FOLDER in notice
    assert text.startswith(f"## 📝 Pulumi preview of `{FOLDER}`: 1 to update")
    assert "**Automatic preview** of changed projects" in text and auto.head[:7] in text
    assert ("opening the pull request" in text) is (action == "opened")
    assert OTHER not in text and "private-value" not in str([auto.comments, auto.db.table.scan()])
    # Only the preview role ran, and nothing was requested or confirmed.
    assert auto.assumes == [auto.settings["roles"]["preview"]] and not auto.mutations
    assert "confirm_token" not in str(auto.comments)


def test_same_result_as_the_comment_command(auto):
    auto.run(auto.push())
    automatic = auto.comments[-1]
    auto.run("pulumi plan " + FOLDER)
    manual = auto.comments[-1]

    def body(text):
        return [
            line
            for line in text.splitlines()
            if not line.startswith("Commit ") and "**plan succeeded**" not in line
        ]

    assert body(automatic) == body(manual)


def test_several_changed_projects_share_one_result(auto):
    auto.files = changed("README.md", FOLDER + "/Pulumi.yaml", OTHER + "/.openci_pulumi/config.yaml")
    run = auto.run(auto.push())
    assert run["jobs"] == [FOLDER, OTHER] and len(auto.comments) == 2
    assert FOLDER in auto.comments[-1] and OTHER in auto.comments[-1]


@pytest.mark.parametrize("setting", [None, False])
def test_off_or_missing_setting_starts_nothing(auto, setting):
    del auto.settings["auto_plan"]
    if setting is not None:
        auto.settings["auto_plan"] = setting
    auto.github = lambda *args: pytest.fail("GitHub must not be read")
    assert send(auto, auto.push()) == (200, {"ignored": True, "reason": "auto_plan_disabled"})
    assert idle(auto)


@pytest.mark.parametrize("setting", ["true", 1, None])
def test_setting_must_be_a_boolean(auto, setting):
    auto.settings["auto_plan"] = setting
    assert send(auto, auto.push())[0] == 400 and idle(auto)


def test_disabled_before_start_stops_the_preview(auto):
    auto.run_id = auto.accept(auto.push())["run_id"]
    auto.settings["auto_plan"] = False
    auto.step("prepare")
    assert "Automatic previews disabled" in auto.comments[-1] and not auto.requests
    auto.run("pulumi plan " + FOLDER)


def test_explicit_commands_do_not_need_the_setting(auto):
    auto.settings["auto_plan"] = False
    auto.run("pulumi plan " + FOLDER)


@pytest.mark.parametrize(
    "event,code,reason",
    [
        (dict(fork=True), 200, "fork"),
        (dict(base="release"), 200, "other_base_branch"),
        (dict(action="reopened"), 200, "unsupported_event"),
        (dict(action="ready_for_review"), 200, "unsupported_event"),
        (dict(action="closed"), 200, "unsupported_event"),
        (dict(sender="stranger"), 403, None),
        (dict(repository={"full_name": "other/repo"}), 403, None),
        (dict(number=8), 400, None),
        (dict(number="7"), 400, None),
        (dict(pull_request=None), 400, None),
    ],
)
def test_refused_events_start_nothing(auto, event, code, reason):
    status, body = send(auto, auto.push(**event))
    assert status == code and body.get("reason") == reason
    assert idle(auto)


@pytest.mark.parametrize("case", ["signature", "permission", "live fork", "closed", "deleted fork"])
def test_live_state_and_signature_decide(auto, case):
    event = auto.push()
    if case == "signature":
        event["headers"]["X-Hub-Signature-256"] = "sha256=" + "0" * 64
    elif case == "permission":
        auto.permission = "read"
    elif case == "live fork":
        auto.fork = True
    elif case == "closed":
        auto.pr_state = "closed"
    else:
        pull = {
            "number": 7,
            "head": {"sha": auto.head, "repo": None},
            "base": {"ref": "main"},
            "updated_at": auto.pushed,
        }
        event = auto.push(pull_request=pull)
    status, body = send(auto, event)
    assert status == {"signature": 403, "permission": 400, "live fork": 400}.get(case, 200)
    assert body.get("reason") == {"closed": "pull_request_not_open", "deleted fork": "fork"}.get(case)
    assert idle(auto)


def test_comment_payload_under_another_event_name_is_refused(auto):
    event = auto.hook("pulumi plan " + FOLDER)
    event["headers"]["X-GitHub-Event"] = "pull_request"
    assert send(auto, event)[1]["reason"] == "unsupported_event"
    event = auto.push()
    event["headers"]["X-GitHub-Event"] = "issue_comment"
    assert send(auto, event)[0] in (200, 400) and idle(auto)


def test_repeated_delivery_starts_and_reports_once(auto):
    event = auto.push()
    run = auto.run(event)
    before = auto.comments.copy()
    event["headers"]["X-GitHub-Delivery"] = "another"
    for _ in range(2):
        assert auto.accept(event) == {"created": False, "run_id": run["run_id"]}
    auto.step("prepare")
    auto.step("finish")
    assert auto.comments == before and len(auto.requests) == 1


def test_returning_to_an_earlier_commit_gets_a_new_preview(auto):
    first = auto.push()
    one = auto.run(first)
    original, auto.head = auto.head, "b" * 40
    auto.source_sha, auto.pushed = auto.head, LATER
    two = auto.run(auto.push())
    auto.head = auto.source_sha = original
    auto.pushed = "2026-12-01T12:00:00Z"
    three = auto.run(auto.push())
    assert len({run["run_id"] for run in (one, two, three)}) == 3
    # An old delivery for the same commit finds its own finished run.
    assert auto.accept(first) == {"created": False, "run_id": one["run_id"]}


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_pushes_in_one_second_are_separate(auto, action):
    """From A to B and back to A, with one timestamp for all three."""
    first = auto.push(action)
    one, original = auto.run(first), auto.head
    auto.head = auto.source_sha = "b" * 40
    there = auto.push(before=original)
    two = auto.run(there)
    auto.head = auto.source_sha = original
    back = auto.push(before="b" * 40)
    three = auto.run(back)
    assert len({run["run_id"] for run in (one, two, three)}) == 3
    for event, run in ((first, one), (there, two), (back, three)):
        assert auto.accept(event) == {"created": False, "run_id": run["run_id"]}
    assert auto.db.get("stack#" + IDENTITY)["last_plan"] == three["run_id"]
    auto.run("pulumi apply " + FOLDER)


@pytest.mark.parametrize(
    "extra", [dict(before=None), dict(before="main"), dict(after="b" * 40), dict(after=None)]
)
def test_push_must_name_both_commits(auto, extra):
    assert send(auto, auto.push(**extra))[0] == 400 and idle(auto)


def test_outdated_event_is_ignored(auto):
    event = auto.push()
    auto.head, auto.pushed = "b" * 40, LATER
    assert send(auto, event) == (200, {"ignored": True, "reason": "pull_request_head_changed"})
    assert idle(auto)


def test_slow_github_head_is_checked_again(auto):
    event = auto.push()
    auto.head, auto.pushed = "c" * 40, EARLIER
    auto.run_id = auto.accept(event)["run_id"]
    # GitHub caught up before Prepare.
    auto.head = auto.source_sha
    assert auto.step("prepare")["folders"] == [FOLDER]


@pytest.mark.parametrize("when", ["before", "while listing", "after"])
def test_new_push_never_inherits_the_result(auto, when):
    auto.run_id = auto.accept(auto.push())["run_id"]
    newer = "b" * 40
    if when == "before":
        auto.head = newer
    elif when == "while listing":
        listing = auto.github

        def move(path, body=None):
            answer = listing(path, body)
            if "/files" in path:
                auto.head = newer
            return answer

        auto.github = move
    prepared = auto.step("prepare")
    if when == "after":
        assert prepared["folders"] == [FOLDER]
        auto.head = newer
        assert not auto.step("submit", folder=FOLDER)["pending"]
        auto.step("finish")
    else:
        assert prepared["folders"] == []
    text = auto.comments[-1]
    assert "Head moved" in text and "gets its own automatic preview" in text
    assert auto.db.get("run#" + auto.run_id)["status"] == "failed" and not auto.requests


def test_no_registered_project_changed(auto):
    auto.files = changed("README.md", FOLDER + "/README.md", "examples/messages-old/__main__.py")
    run = auto.run(auto.push())
    (text,) = auto.comments
    assert text.startswith("## ⏭️ Pulumi preview skipped")
    assert "Nothing ran" in text and auto.head[:7] in text and "pulumi apply" not in text
    assert run["skipped"] and not run.get("review_published") and not run.get("notification_failed")
    assert not auto.assumes and not auto.db.get("stack#" + IDENTITY)
    # Later pushes update that one notice.
    auto.head, auto.pushed = "b" * 40, LATER
    auto.run(auto.push())
    assert len(auto.comments) == 1 and "bbbbbbb" in auto.edits[1]
    # A skip authorizes nothing.
    auto.head = auto.source_sha
    auto.run("pulumi apply " + FOLDER, "failed")


def test_deleted_skip_notice_is_posted_again(auto, monkeypatch):
    auto.files = []
    auto.run(auto.push())

    def missing(*args):
        raise github.Failure("GitHub request failed")

    monkeypatch.setattr(github.GitHub, "edit", missing)
    auto.pushed = LATER
    auto.run(auto.push())
    assert len(auto.comments) == 2


@pytest.mark.parametrize("same_second", [True, False])
def test_older_push_never_replaces_a_newer_skip(auto, same_second):
    auto.files = []
    auto.run(auto.push())
    old = auto.run_id = auto.accept(auto.push(before="d" * 40))["run_id"]
    auto.step("prepare")
    auto.head = "b" * 40
    if not same_second:
        auto.pushed = LATER
    auto.run(auto.push())
    current = auto.edits[1]
    auto.run_id = old
    auto.step("finish")
    assert auto.db.get("run#" + old)["status"] == "succeeded"
    assert auto.edits[1] == current and "bbbbbbb" in current and len(auto.comments) == 1


def test_newly_removed_project_gets_its_own_notice(auto):
    def push(hour, *files):
        auto.files, auto.pushed = files, f"2026-12-01T{hour}:00:00Z"
        auto.run(auto.push())

    docs = changed("README.md")
    gone = changed(FOLDER + "/Pulumi.yaml", status="removed")
    push(11, *docs)
    push(12, *docs, *gone)
    assert len(auto.comments) == 2 and "still exist" in auto.comments[-1] and not auto.edits
    push(13, *docs, *gone)
    assert len(auto.comments) == 2 and "still exist" in auto.edits[2]
    push(14, *docs, *gone, *changed(OTHER + "/Pulumi.yaml", status="removed"))
    assert len(auto.comments) == 3 and OTHER in auto.comments[-1]
    push(15, *docs)
    assert len(auto.comments) == 3 and "no registered project changed" in auto.edits[3]
    push(16, *docs, *gone)
    assert len(auto.comments) == 4


def test_skip_notice_from_before_the_upgrade_is_edited(auto):
    auto.files = []
    auto.run(auto.push())
    key = f"skip#demo#{auto.settings['repo']}#7"
    notice = auto.db.get(key)
    del notice["pushed_at"], notice["removed_folders"]
    auto.db.put(notice)
    auto.pushed = LATER
    auto.run(auto.push())
    assert len(auto.comments) == 1 and 1 in auto.edits


def test_busy_target_is_skipped_with_the_next_command(auto):
    auto.run_id = auto.accept(auto.hook("pulumi drift " + FOLDER))["run_id"]
    auto.step("prepare")
    assert auto.step("submit", folder=FOLDER)["pending"]
    run = auto.run(auto.push(), "failed")
    text = auto.comments[-1]
    assert run["reason"] == "Target busy" and "not started" in text.splitlines()[0]
    assert "Skipped, not queued" in text and f"`pulumi plan {FOLDER}`" in text
    assert "pending" not in text and len(auto.requests) == 1


def test_removed_project_is_named_and_siblings_still_run(auto):
    auto.files = [
        *changed(FOLDER + "/__main__.py"),
        *changed(OTHER + "/Pulumi.yaml", status="removed"),
    ]
    run = auto.run(auto.push())
    assert run["jobs"] == [FOLDER] and run["removed_folders"] == [OTHER]
    assert f"`{OTHER}` was not previewed" in auto.comments[-1]
    assert "still exist" in auto.comments[-1]


def test_rename_counts_for_both_projects(auto):
    auto.files = changed(
        FOLDER + "/__main__.py", status="renamed", previous_filename=OTHER + "/__main__.py"
    )
    run = auto.run(auto.push())
    assert run["jobs"] == [FOLDER] and run["removed_folders"] == [OTHER]


@pytest.mark.parametrize("pages", [1, 3])
def test_every_page_of_changed_files_is_read(auto, pages):
    filler = changed(*(f"docs/{n}.md" for n in range((pages - 1) * github.FILE_PAGE)))
    auto.files = [*filler, *changed(FOLDER + "/__main__.py")]
    assert auto.run(auto.push())["jobs"] == [FOLDER]


def test_repeated_file_across_pages_is_an_incomplete_list(auto):
    """The count matches, but a file is missing behind the one that GitHub listed twice."""
    auto.files = changed(*(f"docs/{n}.md" for n in range(github.FILE_PAGE)), FOLDER + "/__main__.py")
    listing = auto.github

    def shifted(path, body=None):
        return auto.files[:1] if path.endswith("&page=2") else listing(path, body)

    auto.github = shifted
    run = auto.run(auto.push(), "failed")
    assert "incomplete list" in run["reason"] and "skipped" not in run and not auto.requests


@pytest.mark.parametrize("field", ["base", "count"])
def test_diff_that_moves_while_listing_is_refused(auto, field):
    """The pages agree with the first count, but they can come from two different diffs."""
    listing = auto.github

    def move(path, body=None):
        answer = listing(path, body)
        if "/files" in path:
            auto.files = [*auto.files, *changed("docs/new.md")] if field == "count" else auto.files
            auto.base_sha = "f" * 40 if field == "base" else auto.base_sha
        return answer

    auto.github = move
    run = auto.run(auto.push(), "failed")
    assert "changed while GitHub listed its files" in run["reason"] and not auto.requests
    assert "Comment `pulumi plan`" in auto.comments[-1]


@pytest.mark.parametrize("removed,modified", [(21, 0), (20, 1), (1, 20)])
def test_removed_projects_count_toward_the_limit(auto, removed, modified):
    names = [f"examples/p{n:02}" for n in range(removed + modified)]
    for name in names:
        auto.settings["targets"][name] = dict(auto.target, prefix=name.split("/")[1])
    auto.files = changed(*(f"{name}/Pulumi.yaml" for name in names[:removed]), status="removed")
    auto.files += changed(*(f"{name}/Pulumi.yaml" for name in names[removed:]))
    run = auto.run(auto.push(), "failed")
    text = auto.comments[-1]
    assert run["removed_folders"] == names[:removed] and "skipped" not in run and not auto.requests
    assert "21 registered projects changed or removed, more than the limit of 20" in text
    assert "not started" in text.splitlines()[0] and "still exist" in text
    assert ("Comment `pulumi plan`" in text) is bool(modified)


@pytest.mark.parametrize("case", ["short", "limit", "projects"])
def test_incomplete_selection_fails_visibly(auto, case, monkeypatch):
    answer = auto.github
    if case == "projects":
        for n in range(21):
            auto.settings["targets"][f"examples/p{n}"] = dict(auto.target, prefix=f"p{n}")
        auto.files = changed(*(f"examples/p{n}/__main__.py" for n in range(21)))
    else:
        total = 2 if case == "short" else github.FILE_LIMIT + 1

        def pull(path, body=None):
            data = answer(path, body)
            return data | {"changed_files": total} if path == "pulls/7" else data

        auto.github = pull
    auto.run(auto.push(), "failed")
    text = auto.comments[-1]
    assert "not started" in text and "Comment `pulumi plan`" in text and "skipped:" not in text
    assert not auto.requests


def test_automatic_preview_still_needs_request_approval_and_confirmation(auto):
    auto.run(auto.push())
    auto.approved = False
    auto.run("pulumi apply " + FOLDER, "failed")
    assert "approval required" in auto.comments[-1]
    auto.approved = True
    auto.run("pulumi apply " + FOLDER)
    assert not auto.mutations
    auto.run("pulumi apply confirm " + auto.token())
    assert auto.mutations == [(IDENTITY, "apply")]
    # It is a folder preview, so it cannot stand in for a full pipeline review.
    auto.pushed = LATER
    auto.run(auto.push())
    auto.run("pulumi apply pipeline demo step 1", "failed")


def test_automatic_run_can_only_preview(auto):
    auto.run_id = auto.accept(auto.push())["run_id"]
    run = auto.db.get("run#" + auto.run_id)
    run["action"] = "apply"
    auto.db.put(run)
    auto.step("prepare")
    assert auto.db.get(run["pk"])["status"] == "failed" and not auto.requests and not auto.mutations


def test_failed_sibling_keeps_the_other_result(auto):
    auto.files = changed(FOLDER + "/__main__.py", OTHER + "/__main__.py")
    auto.fail.add("pulumistate/settings")
    auto.run(auto.push(), "failed")
    text = auto.comments[-1]
    assert "1 of 2 folders failed" in text.splitlines()[0] and "1 to update" in text
    assert auto.db.get("run#" + auto.run_id, folder_key(FOLDER))["status"] == "succeeded"


def test_inputs_match_what_a_job_reads(host):
    read = set()
    request = host.github

    def watch(path, body=None):
        if path.startswith("contents/"):
            read.add(path.split("?")[0].removeprefix(f"contents/{FOLDER}/"))
        return request(path, body)

    host.github = watch
    workflow.resolve(
        github.GitHub(ingress.registration()),
        {"commit_hash": host.head, "identities": {FOLDER: IDENTITY}},
        FOLDER,
    )
    assert read == set(comments.INPUTS)
