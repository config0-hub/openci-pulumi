"""Retire a skip notice once a preview of the same PR posted the result that it waits for.

A preview can post its result before the notice that waits for it exists. Then the run that posts the
notice looks for that result. A notice that warns of a removed project stays as it is. Nothing here
can change a run.
"""

import json
import logging
import time
from http.client import HTTPException

from botocore.exceptions import BotoCoreError, ClientError

from ..results import Failure
from . import comments
from .registry import folder_key

# DynamoDB refuses an item above 400 KB, which is 409,600 bytes. The rest is for the other fields.
ROOM = 400_000
RESERVED = (
    10  # Runs between their refusal and their notice. A crashed one stays until others push it out.
)
TRIES = 5  # Each later preview tries a refused edit once more. A deleted comment never answers.
SECONDS = 60  # Stop early if GitHub is slow. The rest waits for the next preview and loses no try.


def skip_key(run):
    return f"skip#{run['trigger_id']}#{run['repo_name']}#{run['notification_target']['pr_number']}"


def busy_key(run):
    return "busy#" + skip_key(run).partition("#")[2]


def space(entry):
    """Return the most bytes that this notice can ever need, whatever results it still gets.

    A result takes the place of the holder and is never longer. JSON is longer than what DynamoDB
    counts, because each key, text and number has more around it.
    """
    folders = [
        {"name": f["name"], "order": f.get("order", 0), "holder": "0" * 64} for f in entry["folders"]
    ]
    whole = {**entry, "folders": folders, "comment_id": 10**12, "status": "failed", "tries": TRIES}
    return len(json.dumps(whole)) + 2


def fits(row):
    """Tell whether every notice of this row can still get its results."""
    return sum(space(e) for key in ("reserved", "notices") for e in row.get(key, [])) <= ROOM


def reserve(db, run, owner):
    """Save at the refusal what the coming notice waits for, so no result before it gets lost.

    Several runs can hold the selected folders. The owner held the one that refused this run, even if
    it has released that folder since.
    """
    folders = []
    try:
        for name in run["selection"]:
            target = db.get("stack#" + run["identities"][name]) or {}
            held = owner if name == run["busy_folder"] else target.get("owner")
            folder = {"name": name, "order": target.get("revision", 0)}
            if held and held != run["run_id"]:
                folder.update(holder=held)
            if "last_plan" in target:
                folder.update(last_plan=target["last_plan"])
            folders.append(folder)
        run.update(busy_folders=folders)
        if run.get("removed_folders"):
            return

        def add(row):
            row["reserved"] = [*row.get("reserved", []), waiting(run)][-RESERVED:]
            return True if fits(row) else None

        db.change(busy_key(run), add)
    except (BotoCoreError, ClientError):
        logging.warning("Could not reserve the notice of run %s", run["run_id"])


def waiting(run):
    """Describe a skipped preview and each folder that still has no result."""
    entry = {k: run[k] for k in ("run_id", "action", "commit_hash", "created_at")}
    if run.get("pipeline"):
        entry.update(pipeline=run["pipeline"])
    known = run.get("busy_folders") or [{"name": name} for name in run["selection"]]
    entry.update(folders=[{k: v for k, v in f.items() if k != "last_plan"} for f in known])
    return entry


def remember(db, run, number):
    """Save the comment of the notice, with the results that were posted since the refusal.

    Return False if the row is full. The notices that already wait in it then stay.
    """
    if run.get("removed_folders"):
        return True

    def add(row):
        reserved = row.get("reserved", [])
        entry = next((e for e in reserved if e["run_id"] == run["run_id"]), None) or waiting(run)
        entry.update(comment_id=number, status=run["status"])
        row["reserved"] = [e for e in reserved if e["run_id"] != run["run_id"]]
        row["notices"] = [*row.get("notices", []), entry]
        return True if fits(row) else None

    return db.change(busy_key(run), add) is not None


def catch_up(db, git, run):
    """Look once for results that were posted before this run reserved its notice."""
    if run.get("removed_folders"):
        return
    found = {}
    for folder in run.get("busy_folders", []):
        for run_id in {folder.get("holder"), folder.get("last_plan")} - {None}:
            found.setdefault(run_id, []).append(folder["name"])
    results = []
    for run_id, names in sorted(found.items()):
        other = db.get("run#" + run_id)
        same = ("trigger_id", "repo_name", "notification_target", "action")
        if (
            other
            and all(other.get(key) == run[key] for key in same)
            and other["status"] in ("succeeded", "failed")
            and not other.get("notification_failed")
        ):
            rows = [db.get(other["pk"], folder_key(name)) for name in names]
            results.append((other, previewed(rows), other.get("result_url")))
    retire_busy(db, git, busy_key(run), results, only=run["run_id"])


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


def answers(run, entry, folder):
    """Tell whether this result is what the notice waits for in one folder.

    That is any later preview, or the run that held this folder if it read the same commit. A preview
    is later if it was requested later, or if it took the folder after the refusal.
    """
    taken = run.get("preview_order", {}).get(folder["name"], 0)
    return (
        entry["created_at"] < run["created_at"]
        or ("order" in folder and taken > folder["order"])
        or (folder.get("holder") == run["run_id"] and entry["commit_hash"] == run["commit_hash"])
    )


def mark(entry, run, ran, url):
    """Save this result for each folder that waits for it. Return whether there was one."""
    if entry["action"] != run["action"]:
        return False
    fits = [f for f in entry["folders"] if f["name"] in ran and answers(run, entry, f)]
    if all("result" in folder for folder in fits):
        return False
    for folder in fits:
        # One preview of every folder says more than the single results before it.
        if "result" in folder and len(fits) < len(entry["folders"]):
            continue
        # The comment number names the run and its link. Full ones would fill the row.
        number = (url or "").rpartition("#issuecomment-")[2]
        result = {"comment": int(number)} if number.isdecimal() else {"run": run["run_id"][:12]}
        result.update(held=folder.get("holder") == run["run_id"])
        if entry.get("pipeline"):
            result.update(pipeline=run.get("pipeline") == entry["pipeline"])
        folder.update(result=result)
        folder.pop("holder", None)
    return True


def retire(db, git, run, rows, url):
    """Point older skip notices to this result. Only folders that really ran count."""
    ran = previewed(rows)
    if not ran:
        return
    retire_busy(db, git, busy_key(run), [(run, ran, url)])
    if run["action"] == "plan":
        retire_unchanged(db, git, skip_key(run), latest(run, url))


def latest(run, url):
    """What a notice that no project changed needs to know of a later preview."""
    found = {k: run[k] for k in ("run_id", "commit_hash", "created_at")}
    return found | ({"url": url} if url else {})


def retire_busy(db, git, key, results, only=None):
    """Replace each notice whose folders all have a result. It stays saved until its edit succeeds.

    A run that only looks for its own notice names it. Then the others keep their tries.

    Two previews can do this at the same time. Each try is saved just before its own edit, so the row
    never counts one that is still to come, and a notice with no try left can go.
    """

    def settle(row):
        kept, ready, changed = [], [], False
        for entry in [] if only else row.get("reserved", []):
            for result in results:
                changed = mark(entry, *result) or changed
        for entry in row.get("notices", []):
            kept.append(entry)
            if only and entry["run_id"] != only:
                continue
            for result in results:
                changed = mark(entry, *result) or changed
            if all("result" in folder for folder in entry["folders"]):
                changed = True
                if entry.setdefault("tries", 0) >= TRIES:
                    kept.pop()
                else:
                    ready.append(entry)
        for run, _, url in [] if only else results:
            # A notice that no project changed can still be on its way. Keep only the latest preview.
            if run["action"] == "plan" and row.get("latest", run)["created_at"] <= run["created_at"]:
                changed = True
                row["latest"] = latest(run, url)
        row["notices"] = kept
        # One that GitHub keeps refusing must not use up the time of the others.
        ready.sort(key=lambda e: e["tries"])
        return [(e["comment_id"], e["tries"]) for e in ready] if changed else None

    done, end = set(), time.monotonic() + SECONDS
    _, _, repo, pr = key.split("#")
    link = f"https://github.com/{repo}/pull/{pr}#issuecomment-"
    ready = db.change(key, settle) or []

    def claim(row):
        """Drop the notices that changed and count one try of the next. Return it, or {} at the end."""
        saved = row.get("notices", [])
        row["notices"] = [e for e in saved if e["comment_id"] not in done]
        left = {(e["comment_id"], e["tries"]): e for e in row["notices"] if "tries" in e}
        # Another preview changed or tried each one that is gone or has more tries now.
        pick = next((n for n in ready if n in left), None)
        if pick and time.monotonic() <= end:
            left[pick]["tries"] += 1
            return left[pick]
        return {} if len(row["notices"]) < len(saved) else None

    while ready and (entry := db.change(key, claim)):
        if show(git, entry["comment_id"], comments.answered(entry, link)):
            done.add(entry["comment_id"])


def show(git, number, text):
    """Edit one notice. One that GitHub refuses must not keep the others from changing."""
    try:
        git.edit(number, text)
        return True
    except (Failure, HTTPException, OSError, ValueError) as exc:
        logging.warning("Could not change notice %s: %s", number, type(exc).__name__)
        return False


def catch_up_unchanged(db, git, run):
    """A preview that was requested after this push can post its result before this run its notice."""
    if run.get("removed_folders"):
        return
    found = (db.get(busy_key(run)) or {}).get("latest")
    # No preview ends within the second of its request, so an equal time proves nothing here.
    if found and found["created_at"] > run["created_at"]:
        retire_unchanged(db, git, skip_key(run), found, only=run["run_id"])


def retire_unchanged(db, git, key, found, only=None):
    """Do the same for the notice that no registered project changed."""

    def settle(row):
        if "comment_id" not in row or row.get("retired") or "text" not in row:
            return None
        if row.get("shown_removed", row.get("removed_folders")):
            return None
        if only and row.get("run_id") != only:
            return None  # A later push owns the notice now.
        if row.get("created_at", 0) > found["created_at"]:
            return None  # This preview was requested before the push that the notice is about.
        commit = found["commit_hash"]
        # A notice of another commit is older only if this run reviewed the live head.
        if row.get("commit_hash") != commit and git.live_head(key.rpartition("#")[2]) != commit:
            return None
        row.update(text=comments.unchanged(row.get("commit_hash", commit), found.get("url")))
        return row["comment_id"], row["text"]

    if not (saved := db.change(key, settle)):
        return
    number, mine = saved
    text = mine
    if not show(git, number, text):
        return  # Not marked as done, so the next preview tries again.
    # A later push can write between the save and the edit. The row holds what must stay.
    while (newest := db.get(key)["text"]) != text:
        git.edit(number, newest)
        text = newest

    def finish(row):
        if row.get("text") != mine:
            return None
        row.update(retired=True)
        return True

    db.change(key, finish)
