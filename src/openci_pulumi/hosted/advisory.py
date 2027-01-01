"""Find the unmerged PR that last applied to a target. Advice only, so a failed lookup blocks nothing."""

import logging
import re
import time
from http.client import HTTPException

from botocore.exceptions import BotoCoreError, ClientError

from ..results import Failure
from .comments import NEUTRAL
from .registry import Conflict

# What a check can add to a folder row.
FIELDS = ("unmerged_apply", "apply_history_unknown")
# The job can only report these before Pulumi starts to change anything.
UNCHANGED_FAILURES = ("Bootstrap failed", "wrong session", "state changed", "stack locked")


def applied(run, complete):
    """What to keep on the target row. Run rows expire, but the change stays in AWS."""
    return {
        "pr_number": run["notification_target"]["pr_number"],
        "repo_name": run["repo_name"],
        "applied_at": int(time.time()),
        "complete": complete,
    }


def saved(target):
    """Return the prior record, or only where to find it for a target changed before this field existed."""
    if "last_apply" in target or target.get("deleted") is not False:
        return target.get("last_apply")
    return {"unread_run_id": target["mutation_run_id"]} if "mutation_run_id" in target else None


def chain(latest):
    """List the latest apply, then the older ones that it may have left in place."""
    if not latest:
        return []
    return [{k: v for k, v in latest.items() if k != "earlier"}, *latest.get("earlier", [])]


def join(records):
    if not records:
        return None
    return records[0] | ({"earlier": records[1:]} if records[1:] else {})


def history(db, target):
    """List earlier applies. One whose run cannot be read now keeps its run ID for a later read."""
    records = []
    for record in chain(saved(target)):
        if "unread_run_id" in record:
            try:
                run = db.get("run#" + record["unread_run_id"])
            except (BotoCoreError, ClientError):
                logging.warning("Could not read the earlier apply run %s", record["unread_run_id"])
            else:
                if not run:
                    continue  # Its record expired.
                record = applied(run, True) | {"applied_at": run["updated_at"]}
        records.append(record)
    return records


def possible(run, prior):
    """Name this PR without a claim that it changed anything, and keep what came before."""
    latest = applied(run, False)
    same = {key: latest[key] for key in ("pr_number", "repo_name")}
    # A new attempt replaces only an unfinished one of the same PR. An unread one was complete.
    earlier = [
        old for old in chain(prior) if old.get("complete", True) or not same.items() <= old.items()
    ]
    return latest | {"earlier": earlier}


def begin(db, target, run):
    """Assume an unknown result before dispatch, and keep the prior record until one arrives."""
    prior = join(history(db, target))
    target.pop("prior_apply", None)
    # Dispatch drops the run ID that older rows are found by, so save what it led to.
    target.update(last_apply=prior)
    if run["action"] == "apply":
        target.update(
            last_apply=possible(run, prior), prior_apply={"run_id": run["run_id"], "record": prior}
        )


def restore(target, run):
    """Nothing was dispatched, or nothing changed. An operator may have left another run's record."""
    if target.get("prior_apply", {}).get("run_id") == run["run_id"]:
        target.update(last_apply=target.pop("prior_apply")["record"])


def conclude(target, run, row):
    """Record a proven apply result. An unchanged target keeps its earlier PR."""
    if row["status"] == "failed":
        changed = row["reason"] not in UNCHANGED_FAILURES
    else:
        changed = any(n for op, n in row["changes"].items() if op not in NEUTRAL)
    restore(target, run)
    prior = target.setdefault("last_apply", None)
    if changed:
        complete = row["status"] == "succeeded"
        target.update(last_apply=applied(run, True) if complete else possible(run, prior))


def read_pull(git, number):
    """Return the state and the author login, or nothing for a merged PR."""
    try:
        pull = git.request(f"pulls/{number}")
        if pull["merged"] is True:
            return None
        found = {"state": {"open": "open", "closed": "closed"}[pull["state"]]}
        # Leave out the title. Anyone can write anything in it, a secret included.
        if re.fullmatch(r"[A-Za-z0-9_-]+(\[bot\])?", pull["user"]["login"]):
            found["author"] = pull["user"]["login"]
        return found
    except (Failure, HTTPException, OSError, ValueError, KeyError, TypeError):
        logging.warning("Could not read earlier PR %s", number)
        return {"state": "unknown"}


def findings(db, git, pr, target, seen=None):
    """Return the folder fields about other PRs that are not merged.

    `unmerged_apply` is the newest, with any older ones under `earlier`. `apply_history_unknown` says
    that an earlier apply could not be read. Each call reads GitHub, because that can change.
    """
    seen = {} if seen is None else seen
    found, fields = [], {}
    for record in history(db, target) if target else []:
        if "unread_run_id" in record:
            fields["apply_history_unknown"] = True
            continue
        number = record["pr_number"]
        if number == pr or record["repo_name"] != git.repo:
            continue
        if number not in seen:
            seen[number] = read_pull(git, number)
        if seen[number] is not None:
            kept = {key: record[key] for key in ("pr_number", "applied_at", "complete")}
            found.append(kept | seen[number] | {"checked_at": int(time.time())})
    if found:
        fields["unmerged_apply"] = join(found)
    return fields


def annotate(db, git, run, rows):
    """Save the finding on each previewed folder, for the PR result and the console."""
    seen = {}
    for row in rows:
        if row.get("outcome") != "previewed":
            continue
        try:
            target = db.get("stack#" + row["identity"])
        except (BotoCoreError, ClientError):
            logging.warning("Could not check earlier applies for run %s", run["run_id"])
            fields = {"apply_history_unknown": True}
        else:
            fields = findings(db, git, run["notification_target"]["pr_number"], target, seen)
        if not fields:
            continue
        row.update(fields)
        try:
            db.put(row)
        except (BotoCoreError, ClientError, Conflict):
            logging.warning("Could not save earlier applies for run %s", run["run_id"])
