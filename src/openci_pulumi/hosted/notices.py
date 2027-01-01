"""Retire a skip notice once a later preview of the same PR posted its result.

A notice that warns of a removed project stays as it is. Nothing here can change a run.
"""

import time

from . import comments
from .registry import Conflict

KEPT = 50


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
    """Save which folders a preview left out because a target was busy."""
    if run.get("removed_folders"):
        return
    entry = {k: run[k] for k in ("run_id", "action", "commit_hash", "created_at", "status")}
    entry.update(comment_id=number, folders=run["selection"], missing=run["selection"])

    def add(row):
        row["notices"] = [*row.get("notices", []), entry][-KEPT:]
        return True

    change(db, busy_key(run), add)


def retire(db, git, run, rows, url):
    """Point older skip notices to this result. Only folders that really ran count."""
    ran = {row["folder"] for row in rows if row.get("dispatch_possible") and "execution_id" in row}
    ran &= {row["folder"] for row in rows if row["status"] in ("succeeded", "failed")}
    if not ran:
        return

    def settle(row):
        done, left, changed = [], [], False
        for entry in row.get("notices", []):
            if entry["action"] == run["action"] and entry["created_at"] < run["created_at"]:
                changed = changed or bool(ran & set(entry["missing"]))
                entry["missing"] = [name for name in entry["missing"] if name not in ran]
            (left if entry["missing"] else done).append(entry)
        row["notices"] = left
        return done if changed else None

    for entry in change(db, busy_key(run), settle) or []:
        git.edit(entry["comment_id"], comments.replaced(entry, url))
    if run["action"] == "plan":
        retire_unchanged(db, git, run, url)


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
        row.update(text=comments.replaced(entry, url), retired=True)
        return row["comment_id"], row["text"]

    if not (saved := change(db, key, settle)):
        return
    number, text = saved
    git.edit(number, text)
    # A later push can write between the save and the edit. The row holds what must stay.
    while (latest := db.get(key)["text"]) != text:
        git.edit(number, latest)
        text = latest
