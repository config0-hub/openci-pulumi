"""Signed pull request events through ingress, registry, execution and the PR result."""

import json
from http.client import IncompleteRead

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
            if path.startswith("compare/"):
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


def notice(host):
    return host.db.get(f"skip#demo#{host.settings['repo']}#7")


def overlap(host, method, newer, lost=False):
    """Run a newer push between the moment an older one writes to GitHub and the answer it gets."""
    answer, old = host.answer, host.run_id

    def delayed(path, body=None, method_=None, limit=None):
        if (method_ or ("POST" if body else "GET")) == method:
            host.answer = answer
            newer()
            host.run_id = old
            if lost:
                raise OSError("private-value")
        return answer(path, body, method_, limit)

    host.answer = delayed


def begin_push(host, head, minute, *files, before="0"):
    host.head, host.pushed, host.files = head * 40, f"2026-12-01T10:{minute:02}:00Z", files
    host.run_id = host.accept(host.push(before=before * 40))["run_id"]
    host.step("prepare")


GONE = changed(FOLDER + "/Pulumi.yaml", status="removed")


@pytest.mark.parametrize("minute", [1, 2])
def test_slow_edit_of_an_older_push_is_corrected(auto, minute):
    auto.files = GONE
    auto.run(auto.push())

    def restore():
        begin_push(auto, "c", 2, *changed("README.md"), before="b")
        auto.step("finish")
        assert "ccccccc" in auto.edits[1]

    begin_push(auto, "b", minute, *GONE)
    overlap(auto, "PATCH", restore)
    auto.step("finish")
    assert "ccccccc" in auto.edits[1] and "no registered project changed" in auto.edits[1]
    assert len(auto.comments) == 1 and notice(auto)["removed_folders"] == []
    assert auto.db.get("run#" + auto.run_id)["status"] == "succeeded"


@pytest.mark.parametrize("first", [True, False])
def test_slow_post_of_an_older_push_is_corrected(auto, first):
    """A newly removed project posts a new notice. It can arrive after the folder is back."""
    if not first:
        auto.files = []
        auto.run(auto.push())

    def restore():
        begin_push(auto, "c", 2, *changed("README.md"))
        auto.step("finish")

    begin_push(auto, "b", 1, *GONE)
    overlap(auto, "POST", restore)
    auto.step("finish")
    last = len(auto.comments)
    assert last == 2 and "bbbbbbb" in auto.comments[-1] and "ccccccc" in auto.edits[last]
    assert "no registered project changed" in auto.edits[last]
    assert notice(auto)["comment_id"] == last and notice(auto)["removed_folders"] == []
    # The next push edits that one. A new removal still gets its own notice.
    begin_push(auto, "d", 3)
    auto.step("finish")
    assert len(auto.comments) == last and "ddddddd" in auto.edits[last]
    begin_push(auto, "e", 4, *GONE)
    auto.step("finish")
    assert len(auto.comments) == last + 1


def test_third_push_during_the_correction_wins(auto):
    auto.files = GONE
    auto.run(auto.push())

    def push(head, minute):
        begin_push(auto, head, minute)
        auto.step("finish")

    def second():
        push("c", 2)
        # The correction of the first slow edit is slow too.
        overlap(auto, "PATCH", lambda: push("d", 3))

    begin_push(auto, "b", 1, *GONE)
    overlap(auto, "PATCH", second)
    auto.step("finish")
    assert "ddddddd" in auto.edits[1] and "ddddddd" in notice(auto)["text"]


def heads(host, *answers):
    """Before each later read of the PR, do the next thing. None makes that read fail."""
    answer, left = host.answer, list(answers)

    def scripted(path, *args, **kw):
        if path == "pulls/7" and left:
            act = left.pop(0)
            if act is None:
                raise OSError("private-value")
            old = host.run_id
            host.answer = answer
            act()
            host.answer, host.run_id = scripted, old
        return answer(path, *args, **kw)

    host.answer = scripted
    return left


def finish_as(host, run_id):
    host.run_id = run_id
    host.step("finish")
    return host.db.get("run#" + run_id)


@pytest.mark.parametrize("first", ["sees b", "fails", "sees a"])
@pytest.mark.parametrize("second", ["fails", "sees a", "sees a, finished"])
def test_late_skip_never_erases_the_warning_of_a_later_push(auto, first, second):
    """Commits a, b and a again in one second. Only b removes a project, and the first a ends last."""
    docs = changed("README.md")
    begin_push(auto, "a", 1, *docs, before="9")
    old = auto.run_id
    begin_push(auto, "b", 1, *GONE, before="a")
    newer = auto.run_id

    def publish():
        auto.head, auto.files = "b" * 40, GONE
        finish_as(auto, newer)
        assert "1 registered project removed" in auto.comments[-1]

    latest = []

    def back(finish=False):
        if not latest:
            begin_push(auto, "a", 1, *docs, before="b")
            latest.append(auto.run_id)
        if finish:
            finish_as(auto, *latest)

    publish()
    if first == "sees a":
        back()
    left = heads(
        auto,
        None if first == "fails" else lambda: None,
        None if second == "fails" else lambda: back("finished" in second),
    )
    run = finish_as(auto, old)
    assert not left and run["status"] == "succeeded" and len(auto.comments) == 1
    assert "private-value" not in str(auto.db.table.scan())
    if second == "sees a, finished":
        assert "no registered project changed" in auto.edits[1] and "Older" not in auto.edits[1]
        assert notice(auto)["removed_folders"] == []
        return
    assert not auto.edits and "bbbbbbb" in notice(auto)["text"]
    assert notice(auto)["removed_folders"] == [FOLDER]
    # The last push still replaces the warning, in place.
    back(finish=True)
    assert "no registered project changed" in auto.edits[1] and "Older" not in auto.edits[1]
    assert len(auto.comments) == 1 and notice(auto)["removed_folders"] == []


def test_late_skip_keeps_a_warning_that_it_cannot_order(auto):
    """Commits a, b, c and a again in one second. No signed commit links the first a to c."""
    docs = changed("README.md")
    begin_push(auto, "a", 1, *docs, before="9")
    old = auto.run_id
    begin_push(auto, "c", 1, *GONE, before="b")
    auto.step("finish")
    begin_push(auto, "a", 1, *docs, before="c")
    latest = auto.run_id
    run = finish_as(auto, old)
    assert run["status"] == "succeeded" and run["notification_failed"]
    assert len(auto.comments) == 1 and not auto.edits
    assert "ccccccc" in notice(auto)["text"] and notice(auto)["removed_folders"] == [FOLDER]
    assert not finish_as(auto, latest).get("notification_failed")
    assert len(auto.comments) == 1 and "no registered project changed" in auto.edits[1]
    assert notice(auto)["removed_folders"] == []


def test_unknown_head_never_hides_a_new_removal_or_replaces_a_notice(auto):
    """Two pushes in one second, and GitHub does not tell the head when the second one ends."""
    begin_push(auto, "a", 1, *changed("README.md"), before="9")
    auto.step("finish")
    begin_push(auto, "b", 1, *GONE, before="a")
    heads(auto, None, None)
    # The signed commits prove the order, and the removal gets its own comment.
    assert not finish_as(auto, auto.run_id).get("notification_failed")
    assert len(auto.comments) == 2 and "bbbbbbb" in auto.comments[1] and not auto.edits
    begin_push(auto, "c", 1, *changed("README.md"), before="b")
    heads(auto, None, None)
    assert finish_as(auto, auto.run_id)["notification_failed"]
    assert len(auto.comments) == 2 and not auto.edits and "bbbbbbb" in notice(auto)["text"]


def test_lost_notice_post_is_not_recorded_as_told(auto):
    begin_push(auto, "b", 1, *GONE)
    overlap(auto, "POST", lambda: None, lost=True)
    auto.step("finish")
    run = auto.db.get("run#" + auto.run_id)
    assert run["notification_failed"] and not auto.comments and "comment_id" not in notice(auto)
    begin_push(auto, "c", 2, *GONE)
    auto.step("finish")
    assert len(auto.comments) == 1 and notice(auto)["removed_folders"] == [FOLDER]


def test_repeated_skip_delivery_writes_nothing(auto):
    auto.files = GONE
    event = auto.push()
    auto.run(event)
    assert auto.accept(event)["created"] is False
    auto.step("prepare")
    auto.step("finish")
    assert len(auto.comments) == 1 and not auto.edits


def test_removal_never_asks_for_a_destroy(auto):
    auto.files = GONE
    auto.run(auto.push())
    (text,) = auto.comments
    assert "as of this commit" in text and "Nothing was destroyed" in text
    assert "does not require a destroy" in text and "Only if you no longer want them" in text
    assert "pulumi destroy" not in text and "plan --destroy" not in text


def test_skip_notice_from_before_the_upgrade_is_edited(auto):
    auto.files = []
    auto.run(auto.push())
    row = notice(auto)
    del row["pushed_at"], row["removed_folders"], row["text"]
    auto.db.put(row)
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


def many(count, *last):
    """A PR of this many files that ends with the named ones."""
    return [*changed(*(f"docs/{n}.md" for n in range(count - len(last)))), *last]


def watch(host):
    """Record every path that reads GitHub."""
    paths, answer = [], host.github

    def record(path, body=None):
        paths.append(path)
        return answer(path, body)

    host.github = record
    return paths


@pytest.mark.parametrize("count", [1, 101, 299, 300, 301, 3000])
def test_every_changed_file_is_read_from_pinned_commits(auto, count):
    auto.files = many(count, *changed(FOLDER + "/__main__.py"))
    paths = watch(auto)
    assert auto.run(auto.push())["jobs"] == [FOLDER]
    assert not [path for path in paths if "/files" in path]
    assert len([path for path in paths if path.startswith(("compare/", "git/"))]) == (
        1 if count < 300 else 4
    )
    assert "private-value" not in str([auto.comments, auto.edits, auto.db.table.scan()])


@pytest.mark.parametrize("count", [2, 101, 301])
def test_push_and_push_back_while_listing_hides_no_project(auto, count):
    """The live list shows the other head, with the same count, between two reads of this head."""
    mine = many(count, *changed(FOLDER + "/__main__.py", OTHER + "/__main__.py"))
    other = many(count, *changed(FOLDER + "/__main__.py", "z/README.md"))
    here, there = auto.head, "b" * 40
    auto.diffs = {here: mine, there: other}
    auto.files = mine
    answer = auto.github

    def moving(path, body=None):
        if path.startswith("pulls/7/files"):
            size, page = (int(part.split("=")[1]) for part in path.split("?")[1].split("&"))
            return (other if page * size >= count else mine)[(page - 1) * size : page * size]
        if path.startswith(("compare/", "git/")):
            auto.head, auto.files = there, other
            try:
                return answer(path, body)
            finally:
                auto.head, auto.files = here, mine
        return answer(path, body)

    auto.github = moving
    assert auto.run(auto.push())["jobs"] == [FOLDER, OTHER]


def test_large_pr_keeps_the_rules_for_removed_and_renamed_inputs(auto):
    auto.files = many(
        400,
        *changed(FOLDER + "/Pulumi.yaml", status="added"),
        *changed("old/x.py", status="renamed", previous_filename=OTHER + "/__main__.py"),
    )
    run = auto.run(auto.push())
    assert run["jobs"] == [FOLDER] and run["removed_folders"] == [OTHER]


def test_changed_file_mode_in_a_large_pr_selects_the_project(auto):
    auto.files = many(300, *changed(FOLDER + "/__main__.py"))
    answer = auto.github

    def same_content(path, body=None):
        data = answer(path, body)
        for entry in data["tree"] if path.startswith("git/trees/") else []:
            if entry["path"].startswith(FOLDER):
                entry.update(mode="100755" if entry["sha"][0] == "2" else "100644", sha="1" * 40)
        return data

    auto.github = same_content
    assert auto.run(auto.push())["jobs"] == [FOLDER]


@pytest.mark.parametrize(
    "count,part,change",
    [
        (101, "compare/", dict(files=many(100))),
        (101, "compare/", dict(files=many(100) + many(1))),
        (101, "compare/", dict(files=None)),
        (301, "compare/", dict(merge_base_commit=None)),
        (301, "git/trees/", dict(truncated=True)),
        (301, "git/trees/", dict(truncated=None)),
        (301, "git/trees/", dict(sha="f" * 40)),
        (301, "git/trees/", dict(tree=[])),
        (301, "git/commits/", dict(tree=dict(sha="main"))),
        (301, "git/", None),
    ],
)
def test_incomplete_or_unavailable_comparison_is_refused(auto, count, part, change):
    auto.files = many(count, *changed(FOLDER + "/__main__.py"))
    answer = auto.github

    def partial(path, body=None):
        if not path.startswith(part):
            return answer(path, body)
        if change is None:
            raise github.Failure("GitHub request failed")
        return answer(path, body) | change

    auto.github = partial
    run = auto.run(auto.push(), "failed")
    assert "complete list of changed files" in run["reason"] and "skipped" not in run
    assert "Comment `pulumi plan`" in auto.comments[-1] and not auto.requests


def snapshots(host, change, *numbers):
    """Change these answers about the PR. Prepare checks it, reads it twice for the diff, checks again."""
    answer, seen = host.github, []

    def altered(path, body=None):
        data = answer(path, body)
        if path == "pulls/7":
            seen.append(path)
            if len(seen) in numbers:
                change(data)
        return data

    host.github = altered


@pytest.mark.parametrize("count", [101, 300, 3000])
@pytest.mark.parametrize("numbers", [(2, 3), (2,), (3,)])
def test_diff_against_another_base_branch_is_refused(auto, count, numbers):
    """The other branch already has one of the two changes. The PR is back before the last check."""
    auto.files = many(count, *changed(FOLDER + "/__main__.py", OTHER + "/__main__.py"))
    main, release = auto.base_sha, "f" * 40
    objects = auto.objects

    def compared(path):
        if not path.startswith(f"compare/{release}..."):
            return objects(path)
        auto.base_sha, auto.files = release, auto.files[:-1]
        try:
            return objects(path)
        finally:
            auto.base_sha = main

    def retarget(pull):
        pull["base"].update(ref="release", sha=release)
        pull["changed_files"] = count - 1

    auto.objects = compared
    auto.run_id = auto.accept(auto.push())["run_id"]
    snapshots(auto, retarget, *numbers)
    assert auto.step("prepare")["folders"] == []
    run = auto.db.get("run#" + auto.run_id)
    assert run["status"] == "failed" and "changed while GitHub listed its files" in run["reason"]
    assert "Comment `pulumi plan`" in auto.comments[-1]
    assert not auto.requests and not auto.assumes and not auto.db.get("stack#" + IDENTITY)


@pytest.mark.parametrize("number", [2, 3])
@pytest.mark.parametrize(
    "change,reason",
    [
        (lambda pull: pull["head"].update(repo={"full_name": "fork/repo"}), "changed while"),
        (lambda pull: pull["base"].update(repo={"full_name": "other/repo"}), "changed while"),
        (lambda pull: pull["head"].update(sha="b" * 40), "Head moved"),
        (lambda pull: pull.update(state="closed"), "Closed PR"),
        (lambda pull: pull.update(merged=True), "Closed PR"),
    ],
)
def test_diff_of_another_or_closed_pr_is_refused(auto, number, change, reason):
    auto.run_id = auto.accept(auto.push())["run_id"]
    snapshots(auto, change, number)
    assert auto.step("prepare")["folders"] == [] and not auto.requests
    assert reason in auto.db.get("run#" + auto.run_id)["reason"]


@pytest.mark.parametrize("error", [IncompleteRead(b"private-value", 25), TimeoutError("private-value")])
@pytest.mark.parametrize(
    "number,part", [(2, "pulls/7"), (3, "pulls/7"), (1, "compare/"), (2, "git/trees/")]
)
def test_interrupted_read_of_the_diff_says_what_to_do(auto, error, number, part):
    auto.files = many(301, *changed(FOLDER + "/__main__.py"))
    auto.run_id = auto.accept(auto.push())["run_id"]
    answer, seen = auto.github, []

    def cut(path, body=None):
        if path.startswith(part):
            seen.append(path)
            if len(seen) == number:
                raise error
        return answer(path, body)

    auto.github = cut
    assert auto.step("prepare")["folders"] == [] and not auto.requests and not auto.assumes
    run = auto.db.get("run#" + auto.run_id)
    assert run["status"] == "failed" and "complete list of changed files" in run["reason"]
    assert "Comment `pulumi plan`" in auto.comments[-1]
    assert "private-value" not in str([auto.comments, auto.db.table.scan()])


@pytest.mark.parametrize("field", ["base", "count"])
def test_diff_that_moves_while_listing_is_refused(auto, field):
    """The pages agree with the first count, but they can come from two different diffs."""
    listing = auto.github

    def move(path, body=None):
        answer = listing(path, body)
        if path.startswith("compare/"):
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
