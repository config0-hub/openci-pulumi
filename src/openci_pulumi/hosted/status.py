"""One GitHub commit status per previewed folder, on the exact reviewed commit.

A status only reports. No gate reads it, and a token that cannot write it changes nothing else.
It is sent after the run released its folders, so a later preview can overtake it. The order in which
previews took a folder decides which status stays, not the order in which they end. A preview that was
refused because a folder was busy never took one, so it gives way to the previews that did.
"""

import hashlib
import logging
import time
from http.client import HTTPException

from botocore.exceptions import BotoCoreError, ClientError

from ..results import Failure
from . import comments

KINDS = {"plan": "preview", "plan_destroy": "destroy-preview"}
DESCRIPTION_LIMIT = 140  # GitHub refuses a longer description.
SECONDS = 60  # Stop early if GitHub is slow. The result and the locks are already settled.


def context(action, folder):
    """Name one folder. GitHub ignores case in a context, but `apps/Web` and `apps/web` differ.

    So a name with capitals also carries its own hash. No folder name can contain a `#`.
    """
    name = f"openci-pulumi/{KINDS[action]}/{folder}"
    if folder == folder.lower():
        return name
    return f"{name}#{hashlib.sha256(folder.encode()).hexdigest()[:12]}"


def short(text):
    """Cut between words, so that no count is cut in half."""
    text = " ".join(text.replace("`", "").split())
    if len(text) <= DESCRIPTION_LIMIT:
        return text
    return text[: DESCRIPTION_LIMIT - 1].rsplit(" ", 1)[0] + "…"


def same_review(run, other):
    """Tell whether another run reports to the same statuses as this one."""
    return (
        other
        and other["run_id"] != run["run_id"]
        and other.get("ingress_source") == "github"
        and all(other.get(k) == run[k] for k in ("action", "commit_hash", "repo_name"))
    )


def covered(db, run, identity):
    """Tell whether another run speaks for this commit: a valid review, or a preview that still runs."""
    target = db.get("stack#" + identity) or {}
    for key in ("last_plan", "owner"):
        other = db.get("run#" + target[key]) if target.get(key) else None
        if same_review(run, other) and (
            other.get("review_published") is True or other["status"] == "running"
        ):
            return True
    return False


def reported(db, run, name):
    """Tell whether the preview that held this folder at the refusal has ended and reports it itself."""
    held = [f["holder"] for f in run.get("busy_folders", []) if f["name"] == name and "holder" in f]
    other = db.get("run#" + held[0]) if held else None
    return same_review(run, other) and other["status"] in ("succeeded", "failed")


def verdict(run, name, row, reviewed):
    """Return the state and description of one folder. Only a fully published preview is a success.

    An interrupted run proves nothing as a whole, so none of its folders is green. A folder that
    failed by itself takes nothing from the others.
    """
    if row is None:
        state = "error" if run["status"] == "infrastructure_error" else "failure"
        own = [text for text in run.get("reasons", []) if text.startswith(f"`{name}` ")]
        reason = own[0].split(" ", 1)[1] if own else run.get("reason")
        if len(own) > 1:
            reason = f"{len(own)} problems. {reason}"
        return state, f"Not previewed: {reason or 'the run stopped before it started'}"
    text = comments.state(row)[2]
    if row.get("outcome") == "previewed" and row["status"] == "succeeded":
        doubts = []
        if run.get("reason") == comments.INTERRUPTED:
            doubts.append("Run interrupted. Check it before a new preview.")
        if reviewed is None:
            doubts.append("Not confirmed that the full review was published.")
        elif not reviewed:
            doubts.append("Full review not published.")
        if doubts:
            return "error", " ".join([*doubts, text])
        if run["status"] != "succeeded":
            text = f"Previewed, but the run is incomplete and cannot authorize a change. {text}"
        return "success", text
    return ("failure" if row["status"] == "failed" else "error"), f"Preview {text}"


def overtaken(saved, entry):
    """Tell whether the saved status belongs to a later preview than this one.

    The revision of the lock row only grows. Another state target has its own row and count. The
    release of a folder counts too, so a busy refusal also names the previews that it gives way to.
    """
    if saved["run_id"] in entry["yields_to"]:
        return True
    if entry["run_id"] in saved.get("yields_to", []):
        return False
    key = "order" if saved["identity"] == entry["identity"] else "created_at"
    return saved[key] > entry[key]


def refusal(db, run, name):
    """Place a busy refusal by what the registry showed then. By now others can have used the folder.

    It gives way to the run that held the folder and to the one that previewed it last. It replaces an
    older status only if one of them was a preview of this commit, which can have died without a
    report. What else holds a folder says nothing of this commit, so then it replaces nothing.
    """
    found = next((f for f in run.get("busy_folders", []) if f["name"] == name), {})
    before = sorted({found[key] for key in ("holder", "last_plan") if key in found})
    order = found["order"] if any(same_review(run, db.get("run#" + other)) for other in before) else 0
    return dict(order=order, yields_to=before, identity=run["identities"][name])


def report(db, git, run, entry, end):
    """Post one status unless a later preview has one. Return False if GitHub did not take it.

    Two runs can post at once, and GitHub keeps what arrives last. So save first. Whoever posted last
    then reads the row again and corrects GitHub.
    """
    body = entry["body"]
    names = ("trigger_id", "repo_name", "commit_hash")
    key = "#".join(["status", *(run[name] for name in names), body["context"]])

    def save(row):
        if "body" in row and overtaken(row, entry):
            return None
        row.update(entry)
        return True

    if not db.change(key, save):
        return True
    while True:
        accepted = True
        try:
            git.request(f"statuses/{run['commit_hash']}", body)
        except (Failure, HTTPException, OSError, ValueError) as exc:
            # Name the kind of error only. An answer or an address can hold private data.
            logging.warning("No commit status for run %s: %s", run["run_id"], type(exc).__name__)
            accepted = False
        latest = db.get(key)["body"]
        if latest == body:
            return accepted
        if time.monotonic() > end:
            return False
        body = latest


def publish(db, git, run, rows, reviewed, url=None):
    """Report each selected folder. Return False if GitHub did not take every status.

    Nothing is ever pending, because a stopped controller could not end it.
    """
    if run["action"] not in KINDS or run["ingress_source"] != "github" or run.get("skipped"):
        return True
    found = {row["folder"]: row for row in rows}
    accepted, end = True, time.monotonic() + SECONDS
    for name in run.get("jobs") or run.get("selection") or run.get("folders") or []:
        target = git.settings["targets"].get(name)
        if not target:
            continue
        if time.monotonic() > end:
            return False
        state, text = verdict(run, name, found.get(name), reviewed)
        body = dict(state=state, context=context(run["action"], name), description=short(text))
        entry = dict(run_id=run["run_id"], created_at=run["created_at"], identity=target["identity"])
        entry.update(yields_to=[])
        entry.update(body=body | ({"target_url": url} if url else {}))
        try:
            if name in found:
                entry.update(order=run.get("preview_order", {}).get(name, 0))
                entry.update(identity=run["identities"][name])
            else:
                # It never took the folder. Read the count first, so any later preview is above it.
                entry.update(order=(db.get("stack#" + entry["identity"]) or {}).get("revision", 0))
                if run.get("reason") == "Target busy":
                    entry.update(refusal(db, run, name))
                if covered(db, run, entry["identity"]) or reported(db, run, name):
                    continue
            accepted = report(db, git, run, entry, end) and accepted
        except (BotoCoreError, ClientError) as exc:
            # Without the registry a stale status could replace a later one.
            logging.warning("No commit status for run %s: %s", run["run_id"], type(exc).__name__)
            accepted = False
    return accepted
