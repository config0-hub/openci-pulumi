"""The complete allowlist of values that can cross from Pulumi to a review."""

import re

from ..results import drift_outcome, require, validate_counts

PREVIEWS = {
    "plan": ["preview"],
    "plan_destroy": ["destroy", "--preview-only"],
    "drift": ["refresh", "--preview-only"],
}
MUTATIONS = {"apply": "up", "destroy": "destroy"}
OPERATIONS = {
    "same",
    "create",
    "update",
    "delete",
    "replace",
    "create-replacement",
    "delete-replaced",
    "read",
    "read-replacement",
    "refresh",
    "discard",
    "discard-replaced",
    "remove-pending-replace",
    "import",
    "import-replacement",
}
BINDING = (
    "execution_id",
    "action",
    "pin",
    "account",
    "region",
    "project",
    "stack",
    "identity",
    "commit_hash",
    "folder",
)
COMMAND_ERRORS = {"preview": "Pulumi preview failed", "up": "Pulumi update failed"}
ERRORS = {
    *COMMAND_ERRORS.values(),
    "access denied",
    "stack locked",
    "stack not found",
    "state changed",
    "incomplete state",
    "wrong session",
    "Pulumi job failed",
}


# The job reports these before Pulumi starts to change anything. Only "stack locked" is no proof of
# that, because a lock error from the state export after an update gets the same label.
UNCHANGED_FAILURES = ("Bootstrap failed", "wrong session", "state changed", "stack locked")


def validate(job, result):
    action = job["action"]
    require(
        set(result) == {*BINDING, "changes", "review", "state_digest", "managed", "outcome"}
        and all(result[k] == job[k] for k in BINDING),
        "Wrong job evidence",
    )
    changes = validate_counts(result["changes"])
    require(
        changes.keys() <= OPERATIONS and re.fullmatch("[a-f0-9]{64}", result["state_digest"]),
        "Invalid evidence",
    )
    managed = result["managed"]
    require(type(managed) is int and managed >= 0, "Invalid state count")
    review = result["review"]
    require(
        isinstance(review, list)
        and len(review) <= 200
        and all(
            isinstance(item, dict)
            and set(item) == {"op", "type", "count"}
            and item["op"] in ({"managed"} if action == "report" else OPERATIONS)
            and item["type"] in {"other", *job["review_types"]}
            and type(item["count"]) is int
            and item["count"] > 0
            for item in review
        ),
        "Invalid review",
    )
    outcome = result["outcome"]
    if action in ("plan", "plan_destroy"):
        require(
            outcome == "previewed" and (changes or (action == "plan_destroy" and not managed)),
            "Missing preview",
        )
    elif action == "report":
        require(
            not changes and outcome == "reported" and sum(i["count"] for i in review) == managed,
            "Invalid inventory",
        )
    elif action == "drift":
        require(outcome == drift_outcome(changes) and (changes or not managed), "Invalid drift")
    elif action == "apply":
        require(outcome == "applied" and changes and not review, "Invalid update")
    else:
        require(
            action == "destroy" and outcome == "destroyed" and managed == 0 and not review,
            "Invalid destruction",
        )
    return {k: result[k] for k in ("outcome", "changes", "review", "managed", "state_digest")}
