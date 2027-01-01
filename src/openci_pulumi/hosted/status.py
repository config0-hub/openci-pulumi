"""One GitHub commit status per previewed folder, on the exact reviewed commit.

A status only reports. No gate reads it, and a token that cannot write it changes nothing else.
"""

import logging
import time
from http.client import HTTPException

from ..results import Failure
from . import comments

KINDS = {"plan": "preview", "plan_destroy": "destroy-preview"}
DESCRIPTION_LIMIT = 140  # GitHub refuses a longer description.
SECONDS = 60  # Stop early if GitHub is slow. The result and the locks are already settled.


def context(action, folder):
    return f"openci-pulumi/{KINDS[action]}/{folder}"


def short(text):
    """Cut between words, so that no count is cut in half."""
    text = " ".join(text.replace("`", "").split())
    if len(text) <= DESCRIPTION_LIMIT:
        return text
    return text[: DESCRIPTION_LIMIT - 1].rsplit(" ", 1)[0] + "…"


def covered(db, run, identity):
    """Tell whether another run speaks for this commit: a valid review, or a preview that still runs."""
    target = db.get("stack#" + identity) or {}
    for key in ("last_plan", "owner"):
        other = db.get("run#" + target[key]) if target.get(key) else None
        if (
            other
            and other["run_id"] != run["run_id"]
            and other.get("ingress_source") == "github"
            and all(other.get(k) == run[k] for k in ("action", "commit_hash", "repo_name"))
            and (other.get("review_published") is True or other["status"] == "running")
        ):
            return True
    return False


def verdict(run, name, row, reviewed):
    """Return the state and description of one folder. Only a fully published preview is a success."""
    if row is None:
        state = "error" if run["status"] == "infrastructure_error" else "failure"
        own = [text for text in run.get("reasons", []) if text.startswith(f"`{name}` ")]
        reason = own[0].split(" ", 1)[1] if own else run.get("reason")
        return state, f"Not previewed: {reason or 'the run stopped before it started'}"
    text = comments.state(row)[2]
    if row.get("outcome") == "previewed" and row["status"] == "succeeded":
        if not reviewed:
            return "error", f"Full review not published. {text}"
        if run["status"] != "succeeded":
            text = f"Previewed, but the run is incomplete. Preview again before a change. {text}"
        return "success", text
    return ("failure" if row["status"] == "failed" else "error"), f"Preview {text}"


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
        if not target or (name not in found and covered(db, run, target["identity"])):
            continue
        if time.monotonic() > end:
            return False
        state, text = verdict(run, name, found.get(name), reviewed)
        body = dict(state=state, context=context(run["action"], name), description=short(text))
        try:
            git.request(f"statuses/{run['commit_hash']}", body | ({"target_url": url} if url else {}))
        except (Failure, HTTPException, OSError, ValueError) as exc:
            # Name the kind of error only. An answer or an address can hold private data.
            logging.warning("No commit status for run %s: %s", run["run_id"], type(exc).__name__)
            accepted = False
    return accepted
