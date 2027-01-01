"""Retire a skip notice once a preview of the same PR posted the result that it waits for.

A notice that warns of a removed project stays as it is. Nothing here can change a run.
"""

import logging
import time
from http.client import HTTPException

from ..results import Failure
from . import comments
from .registry import Conflict, folder_key

KEPT = 50
TRIES = 5  # Each later preview tries a refused edit once more. A deleted comment never answers.
SECONDS = 60  # Stop early if GitHub is slow. The rest waits for the next preview.


def skip_key(run):
    return f"skip#{run['trigger_id']}#{run['repo_name']}#{run['notification_target']['pr_number']}"


def busy_key(run):
    return "busy#" + skip_key(run).partition("#")[2]


def change(db, key, edit):
    """Apply an edit to the newest row, or nothing if it returns None. Two runs can end together."""
    while True:
        row = db.get(key) or {"pk": key, "sk": "meta"}
        result = edit(row)
        if result is None:
            return None
        row.update(expire_ttl=int(time.time()) + 90 * 86400)
        try:
            db.put(row)
            return result
        except Conflict:
            continue


def remember(db, run, number):
    """Save which folders a preview left out because a target was busy, and which run held it."""
    if run.get("removed_folders"):
        return
    entry = {k: run[k] for k in ("run_id", "action", "commit_hash", "created_at", "status")}
    entry.update(comment_id=number, folders=run["selection"], missing=run["selection"])
    entry.update(holder=(run.get("busy_run") or {}).get("run_id"))

    def add(row):
        row["notices"] = [*row.get("notices", []), entry][-KEPT:]
        return True

    change(db, busy_key(run), add)


def catch_up(db, git, run):
    """The holder can post its result before this run saved its notice. Then it found nothing."""
    holder = (run.get("busy_run") or {}).get("run_id")
    found = db.get("run#" + holder) if holder else None
    same = ("action", "commit_hash", "notification_target")
    if (
        found
        and all(found.get(key) == run[key] for key in same)
        and found["status"] in ("succeeded", "failed")
        and not found.get("notification_failed")
    ):
        rows = [db.get(found["pk"], folder_key(name)) for name in found.get("jobs", [])]
        retire_busy(db, git, found, previewed(rows), None)


def previewed(rows):
    """Return the folders that really ran and ended."""
    return {
        row["folder"]
        for row in rows
        if row
        and row.get("dispatch_possible")
        and "execution_id" in row
        and row["status"] in ("succeeded", "failed")
    }


def answers(run, entry):
    """Tell whether this result is what the notice waits for.

    That is any later preview, or the run that held the folder if it read the same commit.
    """
    return entry["action"] == run["action"] and (
        entry["created_at"] < run["created_at"]
        or (entry.get("holder") == run["run_id"] and entry["commit_hash"] == run["commit_hash"])
    )


def retire(db, git, run, rows, url):
    """Point older skip notices to this result. Only folders that really ran count."""
    ran = previewed(rows)
    if not ran:
        return
    retire_busy(db, git, run, ran, url)
    if run["action"] == "plan":
        retire_unchanged(db, git, run, url)


def retire_busy(db, git, run, ran, url):
    """Replace each notice whose folders all have a result. It stays saved until its edit succeeds."""
    key = busy_key(run)

    def settle(row):
        kept, ready, changed = [], [], False
        for entry in row.get("notices", []):
            if ran & set(entry["missing"]) and answers(run, entry):
                changed = True
                entry["missing"] = [name for name in entry["missing"] if name not in ran]
                if not entry["missing"]:
                    entry.update(url=url, held=entry.get("holder") == run["run_id"])
            if not entry["missing"]:
                changed = True
                entry["tries"] = entry.get("tries", 0) + 1
                ready.append(entry)
                if entry["tries"] > TRIES:
                    ready.pop()
                    continue
            kept.append(entry)
        row["notices"] = kept
        return ready if changed else None

    done, end = set(), time.monotonic() + SECONDS
    for entry in change(db, key, settle) or []:
        if time.monotonic() > end:
            break
        if show(git, entry["comment_id"], comments.replaced(entry, entry["url"])):
            done.add(entry["comment_id"])

    def drop(row):
        row["notices"] = [e for e in row.get("notices", []) if e["comment_id"] not in done]
        return True

    if done:
        change(db, key, drop)


def show(git, number, text):
    """Edit one notice. One that GitHub refuses must not keep the others from changing."""
    try:
        git.edit(number, text)
        return True
    except (Failure, HTTPException, OSError, ValueError) as exc:
        logging.warning("Could not change notice %s: %s", number, type(exc).__name__)
        return False


def retire_unchanged(db, git, run, url):
    """Do the same for the notice that no registered project changed."""
    key = skip_key(run)

    def settle(row):
        if "comment_id" not in row or row.get("retired") or "text" not in row:
            return None
        if row.get("shown_removed", row.get("removed_folders")):
            return None
        commit = run["commit_hash"]
        # A notice of another commit is older only if this run reviewed the live head.
        if row.get("commit_hash") != commit and git.live_head(key.rpartition("#")[2]) != commit:
            return None
        entry = dict(run_id=run["run_id"], commit_hash=row.get("commit_hash", commit))
        row.update(text=comments.replaced(entry, url))
        return row["comment_id"], row["text"]

    if not (saved := change(db, key, settle)):
        return
    number, mine = saved
    text = mine
    if not show(git, number, text):
        return  # Not marked as done, so the next preview tries again.
    # A later push can write between the save and the edit. The row holds what must stay.
    while (latest := db.get(key)["text"]) != text:
        git.edit(number, latest)
        text = latest

    def finish(row):
        if row.get("text") != mine:
            return None
        row.update(retired=True)
        return True

    change(db, key, finish)
