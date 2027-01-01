"""Step Functions tasks. Only run IDs, folder names and wait times enter workflow history."""

import logging
import os
import re
import time
import uuid
from http.client import HTTPException

from botocore.exceptions import BotoCoreError, ClientError

from ..results import Failure, require
from . import advisory, comments, gates, notices, status, transport
from .engine import ResourceRefused
from .evidence import BINDING
from .github import COMMENT_LIMIT, GitHub, Problems, Refusals, Unconfirmed, problems
from .registry import Busy, Conflict, Registry, folder_key, registration

TERMINAL = ("succeeded", "failed", "infrastructure_error")


def verify(git, run):
    require(bound(git, run), "Registration changed")
    if run["ingress_source"] == "github":
        if run.get("request_source") == "pull_request":
            require(
                git.settings.get("auto_plan") is True and run["action"] == "plan",
                "Automatic previews disabled",
            )
        git.head(
            run["notification_target"]["pr_number"],
            run["actor"],
            approval=run["action"] in gates.GRACE,
            expected_sha=run["commit_hash"],
        )
    else:
        require(
            run["ingress_source"] == "api"
            and run["action"] in git.settings["callers"].get(run["caller"], []),
            "Unauthorized action",
        )


def resolve(git, run, name):
    try:
        cfg = git.config(run["commit_hash"], name)
    except Failure as exc:
        raise Problems([f"`{name}` {text}" for text in problems(exc)]) from None
    require(cfg["identity"] == run["identities"][name], "Target changed")
    return cfg


def build_job(run, folder, cfg, expected_state):
    job = dict(
        action=run["action"],
        commit_hash=run["commit_hash"],
        folder=folder,
        execution_id="pulumi-" + uuid.uuid4().hex,
        files=cfg["files"],
        backend=cfg["backend"],
        **{
            k: cfg[k]
            for k in ("account", "region", "project", "stack", "identity", "pin", "review_types")
        },
    )
    if run["action"] in gates.GRACE:
        job["expected_state"] = expected_state
    return job


def preflight(git, run):
    """Check every folder before any lock, so one answer names every problem found."""
    configs, reasons, failed = {}, [], set()
    for name in run["selection"]:
        try:
            cfg = resolve(git, run, name)
        except Failure as exc:
            reasons += problems(exc)
            failed.add(name)
            continue
        # UUIDs and reviewed SHA-256 state digests are fixed-width hex.
        # Measure the complete job without assuming a role or taking a lock.
        job = build_job(run, name, cfg, expected_state="0" * 64)
        _, job["session_arn"] = transport.target_session(git.settings, job)
        try:
            transport.serialize_job(job)
        except Failure as exc:
            reasons.append(f"`{name}` {exc}")
            failed.add(name)
        configs[name] = cfg
    if reasons:
        raise Refusals(reasons, len(failed), len(run["selection"]))
    return configs


def check_mutation(db, git, run, intent, consume, configs=None):
    if intent:
        names, checkpoint = gates.selection(git, run, intent)
        require(names == run["selection"] and checkpoint == run["checkpoint"], "Changed pipeline")
    if configs is None:
        configs = {name: resolve(git, run, name) for name in run["selection"]}
    targets = {name: db.owned(run, cfg["identity"]) for name, cfg in configs.items()}
    checked, selected = gates.checked_plan(db, git, run, configs, targets)
    folder = checked["folders"][0]
    verify(git, run)
    if intent:
        gates.authorize(db, run, intent, checked, targets[folder], consume)
    else:
        gates.issue(db, git, run, checked, targets[folder], selected)
    return folder, configs[folder], targets[folder], selected["state_digest"]


def unsettled(row):
    """Tell whether a job can still act. Its lock then stays until an operator reconciles it."""
    return bool(
        row
        and row.get("dispatch_possible", bool(row.get("execution_id")))
        and row["status"] not in ("succeeded", "failed")
    )


def busy_run(db, run, identity):
    """Return what the PR may know of the run that holds a target. An unknown holder is no error."""
    try:
        owner = (db.get("stack#" + identity) or {}).get("owner")
        found = db.get("run#" + owner) if owner else None
        if not found or any(found.get(key) != run[key] for key in ("repo_name", "trigger_id")):
            return {}
        holder = {
            "run_id": owner,
            "action": found["action"],
            "ended": found["status"] in TERMINAL,
        }
        if holder["ended"]:
            # A settled run writes its end first and drops its locks right after.
            held = [name for name, value in found.get("identities", {}).items() if value == identity]
            rows = [db.get(found["pk"], folder_key(name)) for name in held]
            holder.update(releasing=not any(unsettled(row) for row in rows))
    except (BotoCoreError, ClientError):
        return {}
    if number := found.get("notification_target", {}).get("pr_number"):
        holder.update(pr_number=number)
    if "confirm" in run and found.get("confirm") == run["confirm"]:
        holder.update(same_confirmation=True)
    return holder


def check_unused(db, run, intent):
    """Another comment can use the token while this run waits. Claim nothing that was not read."""
    try:
        used = (db.get(intent["pk"]) or {}).get("used")
    except (BotoCoreError, ClientError):
        return
    require(used is False, gates.USED_TOKEN)
    # An unknown holder can be the run that is about to use this same token.
    holder = run["busy_run"]
    run.update(confirm_unused="run_id" in holder and not holder.get("same_confirmation"))


def edit(git, number, text):
    """Change one comment of this controller. Return the reply, or None if it cannot change."""
    for _ in range(2):  # Both attempts write the same text.
        try:
            return git.edit(number, text) or {}
        except (Failure, HTTPException, OSError, ValueError):
            continue
    return None


def keep_record(run, number, text, request=None):
    """The comment that asked for the confirmation keeps its record under every later text."""
    request = request or run.get("request")
    if request and number == request["comment_id"]:
        return comments.with_record(text, request)
    return text


def acknowledge(db, git, run, ready_at=None):
    try:
        if claim := db.claim_reply(run["pk"], "progress"):
            text = comments.accepted(run, ready_at)
            number = (run.get("request") or {}).get("comment_id")
            if not number or edit(git, number, keep_record(run, number, text)) is None:
                number = git.comment(run["notification_target"]["pr_number"], text)["id"]
            claim.update(comment_id=number)
            db.put(claim)
    except Exception:
        # A lost progress reply must never cause a second POST or change dispatch.
        logging.warning("Could not acknowledge run %s", run["run_id"])


def started(db, git, run):
    """Say that the confirmed change runs now, in the comment that follows this run.

    The dispatch is already recorded. The waiting text names its end, so it stays true without this.
    """
    try:
        number = (db.get(run["pk"], "progress") or {}).get("comment_id")
        number = number or (run.get("request") or {}).get("comment_id")
        if number:
            require(
                edit(git, number, keep_record(run, number, comments.accepted(run))) is not None,
                "Start not shown",
            )
    except Exception:
        logging.warning("Could not show the start of run %s", run["run_id"])


def bound(git, run):
    """A changed registration must not reach another repository's comments."""
    return git.repo == run["repo_name"] and git.settings["trigger_id"] == run["trigger_id"]


def replace(db, git, run, text, intent=None):
    """Show a result in a comment that this change already has. Return the reply, or None.

    That is the comment that asked for the confirmation. Without it, the progress reply of the run.
    """
    if "confirm" not in run:
        return None
    asked = (intent or {}).get("comment_id")
    if asked and (reply := edit(git, asked, keep_record(run, asked, text, intent))) is not None:
        return {"id": asked, **reply}
    try:
        number = (db.get(run["pk"], "progress") or {}).get("comment_id")
    except (BotoCoreError, ClientError):
        return None
    if number and number != asked:
        if (reply := edit(git, number, keep_record(run, number, text, intent))) is not None:
            return {"id": number, **reply}
    return None


def publish(db, git, run, text, intent=None):
    """Put a result on the PR once. Only a run without a comment that can change posts a new one."""
    if (reply := replace(db, git, run, text, intent)) is not None:
        return reply
    return git.comment(run["notification_target"]["pr_number"], text)


def refused(exc):
    """Tell whether GitHub surely has no new comment. A lost answer proves nothing."""
    return isinstance(exc, Failure) and not isinstance(exc, Unconfirmed)


def settle(db, git, run, url, rows, shown, reviewed):
    """Replace the progress text of a finished run. This never changes its outcome."""
    if not bound(git, run):
        return
    try:
        progress = db.get(run["pk"], "progress")
        # Never cover a result that already stands in the same comment.
        if progress and "comment_id" in progress and progress["comment_id"] != shown:
            number = progress["comment_id"]
            text = comments.settled(run, url, rows, git.settings, posted=reviewed)
            text = keep_record(run, number, text)
            require(edit(git, number, text) is not None, "End not shown")
    except Exception:
        logging.warning("Could not settle the progress reply of run %s", run["run_id"])


def follow_up(db, git, run, rows, shown, url, reviewed):
    """Report beside the merge button and retire old notices. The run and its locks are settled.

    The review is reviewed (True), surely not on the PR in full (False) or unconfirmed (None).
    """
    if not bound(git, run):
        return
    try:
        complete = status.publish(db, git, run, rows, reviewed, url)
    except Exception as exc:
        logging.warning("No commit status for run %s: %s", run["run_id"], type(exc).__name__)
        complete = False
    if not complete:
        run["commit_status_failed"] = True
        try:
            db.put(run)
        except Exception:
            logging.warning("Could not record the missing commit status of run %s", run["run_id"])
    if run["action"] not in gates.PREVIEW.values() or (shown is None and not run.get("skipped")):
        return
    try:
        if run.get("skipped"):
            notices.catch_up_unchanged(db, git, run)
        elif run.get("reason") == "Target busy":
            if notices.remember(db, run, shown) is False:
                logging.warning("No room to follow the notice of run %s", run["run_id"])
                text = f"{comments.summary(run, rows, git.settings)}\n\n{comments.UNFOLLOWED}"
                edit(git, shown, text)
            notices.catch_up(db, git, run)
        else:
            notices.retire(db, git, run, rows, url)
    except Exception:
        logging.warning("Could not update the earlier notices of run %s", run["run_id"])


def select_changed(git, run):
    """Choose the registered projects whose inputs this PR changes."""
    present, removed = git.changed_files(run["notification_target"]["pr_number"], run["commit_hash"])
    # The listing follows the live head. Reject it if that moved while reading pages.
    verify(git, run)
    changed, gone = [], []
    for name in git.settings["targets"]:
        inputs = {f"{name}/{path}" for path in comments.INPUTS}
        if inputs & removed:
            gone.append(name)
        elif inputs & present:
            changed.append(name)
    if gone:
        run.update(removed_folders=gone)
    text = (
        f"{len(changed) + len(gone)} registered projects changed or removed, more than the limit of 20"
    )
    if changed:
        text += ". Comment `pulumi plan` with at most 20 folders"
    require(len(changed) + len(gone) <= 20, text)
    run.update(folders=changed)
    if not changed:
        run.update(skipped=True)


def newer_head(git, run):
    """Return the live head if it is not the reviewed one. Unknown changes nothing."""
    sha = git.live_head(run["notification_target"]["pr_number"])
    return sha if sha != run["commit_hash"] else None


def prepare(db, git, run):
    require(run["status"] == "accepted", "Already started")
    verify(git, run)
    intent = gates.token_record(db, run) if "confirm" in run else None
    if intent:
        # Dispatch invalidates the plan. Don't tell a second consumer to replan.
        require(intent["used"] is False, gates.USED_TOKEN)
        # This actor confirms. The request can come from another operator.
        run.update(requested_by=db.get("run#" + intent["intent_run_id"])["actor"])
    if run.get("request_source") == "pull_request":
        select_changed(git, run)
        if run.get("skipped"):
            run.update(status="running", jobs=[])
            db.put(run)
            return {"run_id": run["run_id"], "folders": [], "wait": 0}
    names, checkpoint = gates.selection(git, run, intent)
    unknown = ", ".join(f"`{name}`" for name in names if name not in git.settings["targets"])
    require(not unknown, f"Unregistered folder {unknown}")
    identities = {name: git.settings["targets"][name]["identity"] for name in names}
    require(len(set(identities.values())) == len(names), "Repeated target")
    run.update(status="running", selection=names, checkpoint=checkpoint, identities=identities)
    configs = preflight(git, run)
    if run["action"] not in gates.GRACE:
        run["read_pins"] = {name: cfg["pin"] for name, cfg in configs.items()}
    for action, preview in gates.PREVIEW.items():
        blocked = [name for name in names if configs[name][action] is not True]
        if run["action"] in (action, preview) and blocked:
            run.update(blocked_folders=blocked)
    db.put(run)
    targets = {}
    for name, identity in sorted(identities.items(), key=lambda item: item[1]):
        try:
            targets[name] = db.lock(run, identity)
        except Busy as exc:
            run.update(busy_folder=name, busy_run=busy_run(db, run, identity))
            if run["action"] in gates.PREVIEW.values() and run["ingress_source"] == "github":
                notices.reserve(db, run, exc.owner)
            if intent:
                check_unused(db, run, intent)
            raise
    # Supersede earlier previews only once every target is held. A busy run changes none.
    if run["action"] in ("plan", "plan_destroy"):
        for target in targets.values():
            target.update(last_plan=run["run_id"])
            db.put(target)
        # Only the owner of a lock changes its row, so its revision orders the previews of a folder.
        run.update(preview_order={name: target["revision"] for name, target in targets.items()})
    wait = 0
    if run["action"] in gates.GRACE:
        folder, _, _, _ = check_mutation(db, git, run, intent, True, configs)
        names = [folder] if intent else []
        if intent:
            wait = gates.GRACE[run["action"]] + 1
            run.update(source_run_id=intent["source_run_id"])
            # Keep the request with the run. A later failed read then cannot lose its record.
            if request := gates.asked(db, run):
                run.update(request=request)
    run.update(jobs=names)
    db.put(run)
    if names and run["ingress_source"] == "github":
        acknowledge(db, git, run, intent and intent["ready_at"])
    return {"run_id": run["run_id"], "folders": names, "wait": wait}


def submit(db, git, run, folder):
    action = run["action"]
    expected_state = None
    if action in gates.GRACE:
        intent = gates.token_record(db, run)
        expected, cfg, target, expected_state = check_mutation(db, git, run, intent, False)
        require(expected == folder, "Wrong checkpoint")
    else:
        verify(git, run)
        cfg = resolve(git, run, folder)
        require(cfg["pin"] == run["read_pins"][folder], "Inputs changed after preflight")
        db.owned(run, cfg["identity"])

    now = int(time.time())
    job = build_job(run, folder, cfg, expected_state)
    row = dict(
        {k: job[k] for k in (*BINDING, "review_types")},
        pk=run["pk"],
        sk=folder_key(folder),
        status="preparing",
        dispatch_possible=False,
        submitted_at=now,
        deadline=now + cfg["timeout"] + 180,
    )
    db.put(row)

    def before_send():
        # Packaging and STS can take time. Fence a stopped run and recheck the
        # operator, head and settings before crossing the dispatch boundary.
        current = registration()
        require(current == git.settings, "Registration changed")
        verify(GitHub(current), run)
        if action in gates.GRACE:
            plan = db.get("run#" + intent["source_run_id"])
            require(plan["created_at"] + 3600 > time.time(), "Expired plan")
            advisory.begin(db, target, run)
            # Invalidate credit even on a partial or ambiguous mutation.
            target.pop("intent_id")
            target.pop("last_plan")
            target.pop("mutation_run_id", None)
            db.put(target)
        row.update(status="submitting", dispatch_possible=True)
        db.put(row, lock_run=run)

    ack = transport.dispatch(git.settings, job, cfg["timeout"], before_send)
    row.update(status="running", **ack)
    db.put(row)
    if action in gates.GRACE:
        started(db, git, run)
    return {"pending": True}


def poll(db, run, folder):
    row = db.get(run["pk"], folder_key(folder))
    require(row["status"] == "running", "Unacknowledged job")
    target = db.owned(run, row["identity"])
    evidence = transport.collect(row)
    if evidence is None:
        return {"pending": True}
    failed = evidence.get("status") == "failed"
    if failed:
        row.update(evidence)
    else:
        row.update(status="succeeded", **evidence)
    if row["action"] in gates.GRACE:
        if not failed:
            target.update(
                deleted=row["action"] == "destroy",
                mutation_run_id=run["run_id"],
                state_digest=evidence["state_digest"],
            )
        if row["action"] == "apply":
            advisory.conclude(target, run, row)
        elif not failed:
            target.pop("last_apply", None)
        committed = db.commit_mutation(target, row)
        require(committed or time.time() < transport.poll_deadline(row), "Checkpoint write timed out")
        return {"pending": not committed}
    db.put(row)
    return {"pending": False}


def link(git, reply):
    url = reply.get("html_url")
    return (
        url if re.fullmatch(rf"https://github\.com/{re.escape(git.repo)}/[\w/#-]+", url or "") else None
    )


def supersedes(git, run, notice, gone, untold):
    """Tell whether this push is later than the one in the notice. Fail if nothing shows it.

    Two pushes can share one second. Then the live head and the signed commit before each push tell
    their order. After a push and a push back, the head alone fits the first push and the last one.
    """
    pushed = run.get("pushed_at", 0)
    if "pushed_at" not in notice or notice["pushed_at"] != pushed:
        return pushed >= notice.get("pushed_at", 0)
    commit, live = run["commit_hash"], git.live_head(run["notification_target"]["pr_number"])
    if run.get("newer_head") or live not in (None, commit):
        return False
    follows, followed = run.get("before") == notice.get("commit_hash"), notice.get("before") == commit
    if followed and not follows:
        return False
    # Other pushes can lie between the two. Then a removal that only the notice shows must stay.
    require(follows or not set(notice.get("shown_removed", [])) - set(gone), "Latest push unknown")
    # Without the head, only a new comment is safe. It tells of a removal and replaces no warning.
    require(live or (follows and not followed and untold), "Latest push unknown")
    return True


def publish_skip(db, git, run, text):
    """Keep one skip notice per PR, so pushes add no noise. Only a newly removed project adds one.

    Pushes can overlap, and GitHub applies their replies in any order. The row holds the text of the
    latest push. Whoever wrote to GitHub last reads it again and corrects the notice.
    """
    pr = run["notification_target"]["pr_number"]
    key = notices.skip_key(run)
    pushed, gone = run.get("pushed_at", 0), run.get("removed_folders", [])
    while True:
        notice = db.get(key) or {"pk": key, "sk": "meta"}
        untold = set(gone) - set(notice.get("removed_folders", []))
        if not supersedes(git, run, notice, gone, untold):
            return None  # The notice already covers a later push.
        # GitHub tells nobody about an edit, and a newly removed project can matter to its owner.
        fresh = "comment_id" not in notice or untold
        # Save first, so a slower run for an older push finds this one.
        notice.update(pushed_at=pushed, text=text, expire_ttl=int(time.time()) + 90 * 86400)
        # What this text shows. The removed_folders are those that a sent comment told.
        notice.update(commit_hash=run["commit_hash"], before=run.get("before"), shown_removed=gone)
        notice.update(run_id=run["run_id"], created_at=run["created_at"])
        notice.pop("retired", None)
        if not fresh:
            notice.update(removed_folders=gone)
        try:
            db.put(notice)
            break
        except Conflict:
            continue
    number, url = notice.get("comment_id"), None
    if not fresh:
        try:
            git.edit(number, text)
        except Failure:
            fresh = True  # Someone deleted the notice. Post it again.
    if fresh:
        reply = git.comment(pr, text)
        number, url = reply["id"], link(git, reply)
        while True:
            notice = db.get(key)
            # Overlapping pushes can each post one. Later pushes edit the last one.
            notice.update(comment_id=max(number, notice.get("comment_id", 0)))
            if notice["text"] == text:
                notice.update(removed_folders=gone)
            try:
                db.put(notice)
                break
            except Conflict:
                continue
    while (latest := db.get(key)["text"]) != text:
        git.edit(number, latest)
        text = latest
    return url


def finish(db, git, run, failure=None):
    if run["status"] in TERMINAL:
        return release(db, run)
    rows = []
    for folder in run.get("jobs", []):
        row = db.get(run["pk"], folder_key(folder))
        if not row or row["status"] not in TERMINAL:
            row = row or {"pk": run["pk"], "sk": folder_key(folder), "folder": folder}
            row.update(status="infrastructure_error")
            db.put(row)
        rows.append(row)
    statuses = {r["status"] for r in rows}
    run["status"] = failure or next(
        (s for s in ("infrastructure_error", "failed") if s in statuses), "succeeded"
    )
    if run["action"] == "drift":
        if any(r.get("drift_detected") is True for r in rows):
            run["drift_detected"] = True
        elif rows and all(r.get("drift_detected") is False for r in rows):
            run["drift_detected"] = False
    if "confirm" in run and run["status"] == "succeeded" and run["checkpoint"]:
        run.update(run["checkpoint"])
    preview = run["action"] in gates.PREVIEW.values()
    url = shown = None
    reviewed = False
    if (
        git
        and bound(git, run)
        and run["ingress_source"] == "github"
        and (not run.get("intent_id") or run["status"] != "succeeded")
    ):
        if preview:
            advisory.annotate(db, git, run, rows)
            if sha := newer_head(git, run):
                run.update(newer_head=sha)
        intent = gates.asked(db, run)
        reserve = len(comments.with_record("", intent)) if intent else 0
        text = comments.summary(run, rows, git.settings)
        try:
            if not db.claim_reply(run["pk"], "summary"):
                reviewed = None  # An earlier attempt can have posted it.
                raise Failure("Summary already claimed")
            if len(text) + reserve >= COMMENT_LIMIT:
                # Keep the uncertainty warning. A partial review cannot authorize a change.
                run["notification_failed"] = True
                if run["status"] == "succeeded" and preview:
                    run["status"] = "failed"
                    run["incomplete"] = True
                text = comments.summary(run, rows, git.settings, compact=True, reserve=reserve)
            if run.get("skipped"):
                url = publish_skip(db, git, run, text)
            else:
                reviewed = not run.get("notification_failed")
                reply = publish(db, git, run, text, intent)
                shown, url = reply.get("id"), link(git, reply)
            if preview and not run.get("skipped"):
                if url:
                    run["result_url"] = url
                if run["status"] == "succeeded":
                    run["review_published"] = True
        except (
            Failure,
            HTTPException,
            OSError,
            ValueError,
            RuntimeError,
            BotoCoreError,
            ClientError,
        ) as exc:
            run["notification_failed"] = True
            if reviewed:
                reviewed = False if refused(exc) else None
    elif git and "confirm" in run and run["ingress_source"] == "github":
        # Finish skipped a mutation reply because registration no longer matches.
        run["notification_failed"] = True
    if preview and run["ingress_source"] == "github" and run["status"] == "succeeded":
        if not run.get("review_published") and not run.get("skipped"):
            run.update(status="failed", notification_failed=True)
    db.put(run)
    result = release(db, run)
    if git and run["ingress_source"] == "github":
        settle(db, git, run, url, rows, shown, reviewed)
        follow_up(db, git, run, rows, shown, url, reviewed)
    return result


def report_abort(db, git, run, claimed):
    """Show what is known of every folder. Siblings that finished keep their results.

    Without the claim, an earlier attempt can already have posted. Then only an edit is safe.
    """
    rows = [db.get(run["pk"], folder_key(folder)) for folder in run.get("jobs", [])]
    url = shown = None
    if not claimed and "confirm" not in run:
        settle(db, git, run, None, rows, None, None)
        return follow_up(db, git, run, rows, None, None, None)
    intent = gates.asked(db, run)
    if run["action"] in gates.PREVIEW.values():
        advisory.annotate(db, git, run, rows)
    reserve = len(comments.with_record("", intent)) if intent else 0
    text = comments.summary(run, rows, git.settings)
    reviewed = len(text) + reserve < COMMENT_LIMIT
    if not reviewed:
        text = comments.summary(run, rows, git.settings, compact=True, reserve=reserve)
    try:
        if claimed:
            reply = publish(db, git, run, text, intent)
        else:
            reply = replace(db, git, run, text, intent)
            require(reply is not None, "Result not shown")
        shown, url = reply.get("id"), link(git, reply)
    except (Failure, HTTPException, OSError, ValueError, RuntimeError) as exc:
        run["notification_failed"] = True
        if not claimed:
            reviewed = None  # The earlier attempt can have posted it.
        elif reviewed:
            reviewed = False if refused(exc) else None
    settle(db, git, run, url, rows, shown, reviewed)
    if run.get("notification_failed"):
        db.put(run)
    follow_up(db, git, run, rows, shown, url, reviewed)


def abort(db, run):
    # Fence late submissions and settle locks before any external notification.
    run["reason"] = comments.INTERRUPTED
    result = finish(db, None, run, "infrastructure_error")
    if run["ingress_source"] == "github":
        try:
            git = GitHub(registration())
            if bound(git, run):
                report_abort(db, git, run, bool(db.claim_reply(run["pk"], "summary")))
        except Exception:
            # The registry is already terminal. Never redrive for a lost reply.
            logging.warning("Could not publish abort for run %s", run["run_id"])
    return result


def release(db, run):
    # Hold an ambiguous submission until operator reconciliation. Never unlock a different owner.
    for name, identity_value in run.get("identities", {}).items():
        target = db.get("stack#" + identity_value)
        if not target or target.get("owner") != run["run_id"]:
            continue
        if unsettled(db.get(run["pk"], folder_key(name))):
            continue
        del target["owner"]
        advisory.restore(target, run)
        db.put(target)
    return {}


def task(event):
    db = Registry()
    run = db.get("run#" + event["run_id"])
    phase = event["phase"]
    if run["status"] in TERMINAL:
        return release(db, run)
    git = None
    try:
        if phase == "finalize":
            return finish(db, None, run, "infrastructure_error")
        if phase == "abort":
            return abort(db, run)
        if phase in ("poll", "submit"):
            require(run["status"] == "running" and event["folder"] in run["jobs"], "Invalid task")
        if phase == "poll":
            return poll(db, run, event["folder"])
        git = GitHub(registration())
        if phase == "prepare":
            return prepare(db, git, run)
        if phase == "submit":
            return submit(db, git, run, event["folder"])
        if phase == "finish":
            return finish(db, git, run)
        raise ValueError
    except Exception as exc:
        if phase in ("abort", "finalize", "finish"):
            raise
        if phase == "prepare":
            run["failure_stage"] = "prepare"
            if isinstance(exc, Failure):
                run["reason"] = str(exc)
            if isinstance(exc, Refusals):
                run["reasons"] = exc.reasons
            finish(db, git, run, "failed" if isinstance(exc, Failure) else "infrastructure_error")
            return {"run_id": run["run_id"], "folders": [], "wait": 0}
        row = db.get(run["pk"], folder_key(event["folder"])) or {
            "pk": run["pk"],
            "sk": folder_key(event["folder"]),
            "folder": event["folder"],
        }
        if row.get("status") in TERMINAL:
            return {"pending": False}
        if isinstance(exc, Failure):
            row["reason"] = str(exc)
        if isinstance(exc, ResourceRefused):
            row["dispatch_possible"] = False
        row["failure_stage"] = phase
        row["status"] = (
            "failed"
            if isinstance(exc, Failure) and "execution_id" not in row
            else "infrastructure_error"
        )
        db.put(row)
        return {"pending": False}


def finalize_event(event, context):
    """Handle terminal Standard workflow events even when no Task is active."""
    detail = event["detail"]
    machine = os.environ["WORKFLOW"]
    name = detail["name"]
    expected = machine.replace(":stateMachine:", ":execution:") + ":" + name
    require(
        event["source"] == "aws.states"
        and event["detail-type"] == "Step Functions Execution Status Change"
        and detail["status"] in ("FAILED", "TIMED_OUT", "ABORTED")
        and detail["stateMachineArn"] == machine
        and detail["executionArn"] == expected
        and re.fullmatch("[a-f0-9]{64}", name),
        "Unexpected workflow event",
    )
    return handler({"phase": "finalize", "run_id": name}, context)


def handler(event, context):
    try:
        return task(event)
    except Exception:
        # Avoid Lambda exception rendering of untrusted inputs and AWS messages.
        raise RuntimeError("openci-pulumi workflow task failed") from None
