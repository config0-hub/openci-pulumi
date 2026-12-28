"""Read the pinned CLI's two JSON formats and the generic engine's terminal marker."""

import json
import re

MARKER = "OPENCI_PULUMI_RESULT="
OUTCOMES = {
    "init": {"initialized"},
    "preview": {"previewed"},
    "up": {"applied"},
    "drift": {"clean", "drift_detected"},
    "destroy-preview": {"previewed"},
    "destroy": {"destroyed"},
}
QUEUE = "aws:sqs/queue:Queue"


class Failure(Exception):
    """A diagnostic safe for the order log."""


def require(condition, message):
    if not condition:
        raise Failure(message)


def _diagnostics(stdout):
    # Preview emits one document. Mutations emit one event per line. Resource
    # snapshots can include old initErrors, so only inspect current diagnostics.
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError:
        lines = stdout.splitlines()
    else:
        if isinstance(document, dict):
            diagnostics = document.get("diagnostics")
            if isinstance(diagnostics, list):
                yield from diagnostics
            yield document.get("diagnosticEvent")
        return
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event.get("diagnosticEvent")


def failure_reason(stderr, stdout):
    """Only fixed labels may leave the worker. Pulumi errors can contain secrets."""
    if "the stack is currently locked" in stderr.lower():
        return "stack locked"
    if "no stack named" in stderr.lower():
        return "stack not found"
    denied = re.compile(r"\b(access ?denied(?:exception)?|not authorized to perform)\b", re.I)
    if denied.search(stderr):
        return "access denied"
    for diagnostic in _diagnostics(stdout):
        if isinstance(diagnostic, dict) and diagnostic.get("severity") == "error":
            message = diagnostic.get("message")
            if isinstance(message, str) and denied.search(message):
                return "access denied"
    return None


def validate_counts(changes):
    require(
        isinstance(changes, dict)
        and all(re.fullmatch("[a-z-]+", op) and type(n) is int and n >= 0 for op, n in changes.items()),
        "Invalid Pulumi change summary",
    )
    return changes


def drift_outcome(changes):
    return "drift_detected" if any(n for kind, n in changes.items() if kind != "same") else "clean"


def preview_document(raw, empty=False):
    doc = json.loads(raw)
    require(isinstance(doc, dict) and type(doc.get("duration")) is int, "Incomplete Pulumi preview")
    for diagnostic in doc.get("diagnostics", []):
        require(diagnostic.get("severity") != "error", "Pulumi reported a preview error")
    # Refresh and destroy previews of an empty deployment omit both fields.
    if empty and "steps" not in doc and "changeSummary" not in doc:
        return {}, []
    changes = validate_counts(doc.get("changeSummary"))
    require(changes and isinstance(doc.get("steps"), list) and doc["steps"], "Missing preview steps")
    return changes, doc["steps"]


def preview(raw, empty=False):
    changes, steps = preview_document(raw, empty)
    review = []
    for step in steps:
        if f"::{QUEUE}::" in step["urn"]:
            require(re.fullmatch("[a-z-]+", step["op"]), "Invalid queue step")
            item = {"queue": step["op"]}
            if step.get("diffReasons"):
                item["fields"] = [key for key in step["diffReasons"] if re.fullmatch(r"\w+", key)]
            inputs = step.get("newState", {}).get("inputs", {})
            if inputs.get("tags", {}).get("Purpose") == "openci-pulumi-test":
                item["Purpose"] = "openci-pulumi-test"
            review.append(item)
    return changes, review


def mutation(raw):
    # --skip-preview gives NDJSON. cancelEvent is the normal stream terminator.
    summaries = []
    for line in raw.splitlines():
        event = json.loads(line)
        require(
            "resOpFailedEvent" not in event
            and event.get("diagnosticEvent", {}).get("severity") != "error",
            "Pulumi reported a resource failure",
        )
        if "summaryEvent" in event:
            summaries.append(event["summaryEvent"])
    require(len(summaries) == 1, "Missing or ambiguous mutation summary")
    summary = summaries[0]
    require(
        summary.get("maybeCorrupt") is False and summary.get("isPreview") is False,
        "Unconfirmed mutation",
    )
    return validate_counts(summary.get("resourceChanges"))


def collect(marker, expected, trigger_id):
    """Interpret a downloaded xe_result.json. Never submit or retry work."""
    require(trigger_id and marker.get("trigger_id") == trigger_id, "Wrong execution ID")
    require(
        marker.get("status") == "succeeded" and not marker.get("error"), "Engine did not confirm success"
    )
    steps = marker.get("steps")
    require(isinstance(steps, list) and len(steps) == 3, "Missing srcfile steps")
    lines = []
    for index, step in enumerate(steps):
        require(
            step.get("step_name") == f"step-{index}"
            and step.get("status") == "succeeded"
            and type(step.get("exit_code")) is int
            and step["exit_code"] == 0
            and isinstance(step.get("output"), str),
            "Unconfirmed srcfile step",
        )
        lines.extend(step["output"].splitlines())
    reports = [line for line in lines if line.startswith(MARKER)]
    require(
        len(reports) == 1 and reports[0] in steps[-1]["output"].splitlines(),
        "Missing or duplicate Pulumi report",
    )
    result = json.loads(reports[0][len(MARKER) :])
    require(
        all(result.get(k) == v for k, v in expected.items())
        and result.get("execution_id") == trigger_id,
        "Pulumi report does not match the job",
    )
    operation = expected["operation"]
    require(result.get("outcome") in OUTCOMES[operation], "Unexpected Pulumi outcome")
    changes = validate_counts(result.get("changes"))
    if operation in ("preview", "drift", "destroy-preview"):
        require(isinstance(result.get("review"), list), "Missing preview evidence")
        if operation == "preview":
            require(changes, "Missing preview changes")
        if operation == "drift":
            require(result["outcome"] == drift_outcome(changes), "Contradictory drift evidence")
    if operation == "up":
        require(
            changes
            and isinstance(result.get("queue_url"), str)
            and result["queue_url"].endswith(f"/{expected['account']}/{expected['queue']}")
            and result.get("Purpose") == "openci-pulumi-test",
            "Missing queue verification",
        )
    if operation == "destroy":
        for phase in ("pre", "post"):
            key = f"CONFIG0_DESTROY_{phase.upper()}_STATE_COUNT="
            count = result.get(phase + "_count")
            require(
                type(count) is int
                and count >= 0
                and [line for line in lines if line.startswith(key)] == [key + str(count)],
                "Missing or inconsistent destroy counts",
            )
        require(result["post_count"] == 0 and result.get("absent") is True, "Removal not verified")
    return result
