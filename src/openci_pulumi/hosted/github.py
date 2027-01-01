"""Single registered repository. Only GitHub JSON and pinned data files cross this boundary."""

import base64
import hashlib
import json
import re
from http.client import HTTPException, HTTPSConnection
from urllib.parse import quote

import yaml

from ..results import Failure, require

COMMENT_LIMIT = 60000
FILE_LIMIT = 3000
COMPARE_LIMIT = 300  # GitHub names no more files in a comparison of two commits.
# A read that GitHub refuses, cuts off or answers in another form.
UNREADABLE = (Failure, ValueError, KeyError, TypeError, HTTPException, OSError)
DIFF_MOVED = (
    "The pull request changed while GitHub listed its files. Comment `pulumi plan` with the "
    "folders to preview"
)
DIFF_UNREADABLE = (
    "GitHub did not return a complete list of changed files. Comment `pulumi plan` with the "
    "folders to preview"
)


class Unconfirmed(Failure):
    """GitHub answered with its own error. It can still have done what was asked."""


class Problems(Failure):
    """Every problem found in one folder, each with a safe text."""

    def __init__(self, reasons):
        super().__init__(". ".join(reasons))
        self.reasons = reasons


def problems(exc):
    return exc.reasons if isinstance(exc, Problems) else [str(exc)]


class Refusals(Failure):
    """Every problem that keeps the selected folders from running."""

    def __init__(self, reasons, failed, total):
        text = f"{failed} of {total} selected folders cannot run. No folder was started"
        if total == 1:
            text = f"{len(reasons)} problems were found in the selected folder. It was not started"
        super().__init__(reasons[0] if len(reasons) == 1 else text)
        self.reasons = reasons


class ClosedPullRequest(Failure):
    """Trusted repository and operator, but the PR is closed."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def object_id(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value), "Invalid commit")
    return value


def path(value):
    require(
        isinstance(value, str)
        and 0 < len(value) <= 192
        and all(
            re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in (".", "..", ".git")
            for part in value.split("/")
        ),
        "Invalid path",
    )
    return value


def folders(values):
    require(
        isinstance(values, list) and 0 < len(values) <= 20 and len(set(values)) == len(values),
        "Expected 1 to 20 distinct folders",
    )
    return [path(value) for value in values]


def command(body):
    # Indentation can turn a confirmation into a Markdown code example.
    require(
        len(body) <= 4096 and body.startswith("pulumi ") and body.splitlines() == [body],
        "Expected one unindented command",
    )
    parts = body.split()
    require(len(parts) >= 2, "Expected action")
    _, action, *args = parts
    mutation = action in ("apply", "destroy")
    require(mutation or action in ("plan", "report", "drift"), "Invalid command")
    if action == "plan" and args[:1] == ["--destroy"]:
        action = "plan_destroy"
        args.pop(0)
    if mutation and args[:1] == ["confirm"]:
        require(len(args) == 2 and re.fullmatch("[0-9a-f]{8}", args[1]), "Invalid confirmation")
        return {"action": action, "confirm": args[1]}
    if args[:1] == ["pipeline"]:
        require(len(args) >= 2 and args[1] != "all", "Expected pipeline name")
        if mutation:
            if len(args) == 2:
                args.extend(["step", "1"])
            require(
                len(args) == 4 and args[2] == "step" and re.fullmatch("[1-9][0-9]?", args[3]),
                "Invalid step",
            )
            return {"action": action, "pipeline": path(args[1]), "pipeline_step": int(args[3])}
        require(len(args) == 2, "Invalid pipeline")
        return {"action": action, "pipeline": path(args[1])}
    require(len(args) == 1 and (not mutation or "," not in args[0]), "Expected folder")
    return {"action": action, "folders": folders(args[0].split(","))}


def pipeline_steps(data):
    require(
        isinstance(data, dict) and set(data) == {"steps"} and isinstance(data["steps"], list),
        "Expected a steps list",
    )
    groups = []
    for step in data["steps"]:
        group = step["parallel"] if isinstance(step, dict) and set(step) == {"parallel"} else [step]
        require(
            isinstance(group, list)
            and group
            and all(isinstance(entry, dict) and set(entry) == {"folder"} for entry in group),
            "Expected a folder or parallel list of folders",
        )
        groups.append([path(entry["folder"]) for entry in group])
    return folders([f for group in groups for f in group]), digest(groups)


class DataLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        require(len(mapping) == len(node.value), "Duplicate configuration key")
        return mapping

    def compose_node(self, parent, index):
        require(not self.check_event(yaml.AliasEvent), "YAML aliases disabled")
        return super().compose_node(parent, index)


def load_yaml(filename, source):
    # Explicit tags can raise Python constructor errors outside yaml.YAMLError.
    try:
        return yaml.load(source, DataLoader)
    except yaml.YAMLError as exc:
        # The line is safe to show. The parser's own text can repeat the content.
        mark = getattr(exc, "problem_mark", None)
        line = f" at line {mark.line + 1}" if mark else ""
        raise Failure(f"Invalid YAML in `{filename}`{line}") from None
    except (
        ValueError,
        RecursionError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        OverflowError,
    ):
        raise Failure(f"Invalid YAML in `{filename}`") from None
    except Failure as exc:
        raise Failure(f"{exc} in `{filename}`") from None


def folder_gates(filename, source, binding):
    """Return the parsed file and both gates. Name every gate that is wrong."""
    data = load_yaml(filename, source)
    require(isinstance(data, dict), f"Invalid gates in `{filename}`")
    gates, wrong = {}, []
    if not set(data) <= {"apply", "destroy"}:
        wrong.append(f"Invalid gates in `{filename}`")
    for action in ("apply", "destroy"):
        block = data.get(action, {"allow": False})
        if isinstance(block, dict) and set(block) == {"allow"} and type(block["allow"]) is bool:
            gates[action] = block["allow"]
        else:
            wrong.append(
                f"Invalid folder gate `{action}` in `{filename}`. "
                "Use only `allow: true` or `allow: false`"
            )
    if wrong:
        raise Problems(wrong)
    return data, gates


def project_manifest(filename, source, binding):
    project = load_yaml(filename, source)
    require(
        isinstance(project, dict)
        and set(project) <= {"name", "description", "runtime"}
        and isinstance(project.get("description", ""), str)
        and project.get("name") == binding["project"]
        and project.get("runtime") == "python",
        "Expected registered Python project: "
        f"`{filename}` needs the registered name, `runtime: python` and no other settings",
    )


class GitHub:
    def __init__(self, settings):
        self.settings = settings
        self.repo = settings["repo"]
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo), "Invalid registration")

    def request(self, suffix, body=None, method=None, limit=2**20):
        method = method or ("GET" if body is None else "POST")
        conn = HTTPSConnection("api.github.com", timeout=8)
        try:
            conn.request(
                method,
                f"/repos/{self.repo}/{suffix}",
                None if body is None else json.dumps(body).encode(),
                {
                    "Authorization": "Bearer " + self.settings["github_token"],
                    "User-Agent": "openci-pulumi",
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            if response.status >= 500:
                raise Unconfirmed("GitHub request failed")
            require(response.status == (201 if method == "POST" else 200), "GitHub request failed")
            return json.loads(response.read(limit))
        finally:
            conn.close()

    def registered(self, pull):
        """Tell whether a PR goes from the registered repository to its registered base branch."""
        return (
            pull["head"]["repo"]["full_name"] == self.repo
            and pull["base"]["repo"]["full_name"] == self.repo
            and pull["base"]["ref"] == self.settings["base"]
        )

    def pull(self, pr, actor):
        """Return a live PR only if it and the operator are trusted."""
        require(actor in self.settings["operators"], "Unauthorized operator")
        permission = self.request(f"collaborators/{quote(actor, safe='')}/permission")
        require(permission["permission"] in ("admin", "write", "maintain"), "Write access required")
        pull = self.request(f"pulls/{pr}")
        require(self.registered(pull), "Untrusted PR")
        sha = pull["head"]["sha"]
        require(re.fullmatch("[0-9a-f]{40}", sha), "Invalid commit")
        if pull["state"] == "closed" or pull.get("merged") is True:
            raise ClosedPullRequest("Closed PR")
        require(pull["state"] == "open", "Untrusted PR")
        return pull

    def head(self, pr, actor, approval=False, expected_sha=None):
        pull = self.pull(pr, actor)
        sha = pull["head"]["sha"]
        require(expected_sha is None or sha == expected_sha, "Head moved")
        if approval and self.settings.get("require_approval", True) is not False:
            latest = {}
            for page in range(1, 11):
                reviews = self.request(f"pulls/{pr}/reviews?per_page=100&page={page}")
                for review in reviews:
                    if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                        latest[review["user"]["login"]] = review
                if len(reviews) < 100:
                    break
            else:
                raise ValueError("Too many reviews")
            require(
                any(
                    user != pull["user"]["login"]
                    and user in self.settings["reviewers"]
                    and review["state"] == "APPROVED"
                    and review["commit_id"] == sha
                    for user, review in latest.items()
                ),
                "Current approval required. Ask a registered reviewer other than the PR author "
                "to approve this commit",
            )
        return sha

    def live_head(self, pr):
        """Return the head of the PR now, or None if GitHub does not tell."""
        try:
            sha = self.request(f"pulls/{pr}")["head"]["sha"]
            return sha if re.fullmatch("[0-9a-f]{40}", sha) else None
        except UNREADABLE:
            return None

    def comment(self, pr, text):
        require(len(text) < COMMENT_LIMIT, "Review too large")
        return self.request(f"issues/{pr}/comments", {"body": text})

    def edit(self, comment_id, text):
        """Only for comments of this controller, by the ID that GitHub returned for them."""
        require(len(text) < COMMENT_LIMIT, "Review too large")
        return self.request(f"issues/comments/{comment_id}", {"body": text}, "PATCH")

    def diff_range(self, pr, sha):
        """Return the base commit and file count of an open, registered PR at this head, or fail.

        Every answer is checked. The base branch can change and change back between two reads.
        """
        try:
            pull = self.request(f"pulls/{pr}")
            head, registered = pull["head"]["sha"], self.registered(pull)
            is_open = pull["state"] == "open" and pull.get("merged") is not True
            found = pull["base"]["sha"], pull["changed_files"]
        except UNREADABLE:
            raise Failure(DIFF_UNREADABLE) from None
        require(head == sha, "Head moved")
        require(registered, DIFF_MOVED)
        if not is_open:
            raise ClosedPullRequest("Closed PR")
        return found

    def tree(self, sha):
        """Map every file of one immutable tree to its mode, type and hash."""
        data = self.request(f"git/trees/{object_id(sha)}?recursive=1", limit=2**24)
        require(data["sha"] == sha and data["truncated"] is False, "Incomplete tree")
        return {
            entry["path"]: (entry["mode"], entry["type"], entry["sha"])
            for entry in data["tree"]
            if entry["type"] != "tree"
        }

    def pinned_diff(self, base, sha, total):
        """Return (present, removed) paths between the merge base and the head, or fail.

        Both commits are fixed. The file list of a PR follows its live head instead, so a push and a
        push back while it is read can hide a file without a trace.
        """
        # Files come with their patch, so this answer can be much larger than others.
        found = self.request(f"compare/{object_id(base)}...{object_id(sha)}?per_page=1", limit=2**24)
        if total < COMPARE_LIMIT:
            present, removed, names = set(), set(), set()
            for entry in found["files"]:
                names.add(entry["filename"])
                (removed if entry["status"] == "removed" else present).add(entry["filename"])
                if entry["status"] == "renamed":
                    removed.add(entry["previous_filename"])
            require(len(found["files"]) == len(names) == total, "Incomplete comparison")
            return present, removed - present
        # A comparison names no more files than that. Compare the two complete trees.
        before = self.tree(found["merge_base_commit"]["commit"]["tree"]["sha"])
        after = self.tree(self.request(f"git/commits/{sha}")["tree"]["sha"])
        present = {name for name, entry in after.items() if before.get(name) != entry}
        removed = before.keys() - after.keys()
        # GitHub counts a rename once. Here it is two paths.
        require(total <= len(present) + len(removed) <= 2 * total, "Another comparison")
        return present, removed

    def changed_files(self, pr, sha):
        """Return (present, removed) paths of the whole PR diff at this head, or fail. Never return a part of it."""
        before = base, total = self.diff_range(pr, sha)
        require(
            type(total) is int and 0 <= total <= FILE_LIMIT,
            f"More than {FILE_LIMIT} files changed. Comment `pulumi plan` with the folders to preview",
        )
        try:
            found = self.pinned_diff(base, sha, total)
        except UNREADABLE:
            found = None
        # The base can move under the same head and the same count.
        require(self.diff_range(pr, sha) == before, DIFF_MOVED)
        require(found is not None, DIFF_UNREADABLE)
        return found

    def file(self, sha, name):
        blob = self.request(f"contents/{name}?ref={sha}")
        require(
            blob["type"] == "file" and blob["encoding"] == "base64" and blob["size"] <= 100000,
            "Invalid repository file",
        )
        content = base64.b64decode("".join(blob["content"].split()), validate=True)
        require(len(content) == blob["size"], "Truncated repository file")
        return content.decode()

    def pipeline(self, sha, name):
        filename = f".openci_pulumi/pipelines/{path(name)}.yaml"
        try:
            source = self.file(sha, filename)
        except UNREADABLE:
            raise Failure(f"Cannot read pipeline `{filename}` at this commit") from None
        data = load_yaml(filename, source)
        try:
            return pipeline_steps(data)
        except Failure as exc:
            raise Failure(f"Pipeline `{filename}` — {exc}") from None

    def project_file(self, sha, name):
        """Name the file that GitHub did not return."""
        try:
            return self.file(sha, name)
        except Failure as exc:
            raise Failure(f"Cannot read `{name}` at this commit. {exc}") from None

    def config(self, sha, folder):
        """Read the three project inputs. Report every problem that can be seen in one pass."""
        binding = self.settings["targets"][folder]
        root = path(folder) + "/"
        found, wrong = {}, []
        for name, check in (
            (".openci_pulumi/config.yaml", folder_gates),
            ("Pulumi.yaml", project_manifest),
            ("__main__.py", None),
        ):
            filename = root + name
            try:
                source = self.project_file(sha, filename)
                found[name] = source, check(filename, source, binding) if check else None
            except Failure as exc:
                wrong += problems(exc)
            except UNREADABLE:
                if not wrong:
                    raise
                # What is already known stays useful without this file.
                wrong.append(f"Cannot read `{filename}` at this commit")
        if wrong:
            raise Problems(wrong)
        data, gates = found[".openci_pulumi/config.yaml"][1]
        # The program crosses the controller as opaque UTF-8 data only.
        files = {name: found[name][0] for name in ("Pulumi.yaml", "__main__.py")}
        pin = digest(
            [sha, folder, files, data, binding, self.settings["roles"], self.settings["external_id"]]
        )
        return dict(binding, files=files, pin=pin) | gates
