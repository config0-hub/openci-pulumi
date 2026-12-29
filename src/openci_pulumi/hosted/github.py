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


class ClosedPullRequest(Failure):
    """Trusted repository and operator, but the PR is closed."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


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
    except (
        yaml.YAMLError,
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


class GitHub:
    def __init__(self, settings):
        self.settings = settings
        self.repo = settings["repo"]
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo), "Invalid registration")

    def request(self, suffix, body=None):
        conn = HTTPSConnection("api.github.com", timeout=8)
        try:
            conn.request(
                "GET" if body is None else "POST",
                f"/repos/{self.repo}/{suffix}",
                None if body is None else json.dumps(body).encode(),
                {
                    "Authorization": "Bearer " + self.settings["github_token"],
                    "User-Agent": "openci-pulumi",
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            require(response.status == (200 if body is None else 201), "GitHub request failed")
            return json.loads(response.read(2**20))
        finally:
            conn.close()

    def head(self, pr, actor, approval=False, expected_sha=None):
        require(actor in self.settings["operators"], "Unauthorized operator")
        permission = self.request(f"collaborators/{quote(actor, safe='')}/permission")
        require(permission["permission"] in ("admin", "write", "maintain"), "Write access required")
        pull = self.request(f"pulls/{pr}")
        require(
            pull["head"]["repo"]["full_name"] == self.repo
            and pull["base"]["repo"]["full_name"] == self.repo
            and pull["base"]["ref"] == self.settings["base"],
            "Untrusted PR",
        )
        sha = pull["head"]["sha"]
        require(re.fullmatch("[0-9a-f]{40}", sha), "Invalid commit")
        if pull["state"] == "closed" or pull.get("merged") is True:
            raise ClosedPullRequest("Closed PR")
        require(pull["state"] == "open", "Untrusted PR")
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

    def comment(self, pr, text):
        require(len(text) < COMMENT_LIMIT, "Review too large")
        self.request(f"issues/{pr}/comments", {"body": text})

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
        except (Failure, ValueError, KeyError, TypeError, HTTPException, OSError):
            raise Failure(f"Cannot read pipeline `{filename}` at this commit") from None
        data = load_yaml(filename, source)
        try:
            return pipeline_steps(data)
        except Failure as exc:
            raise Failure(f"Pipeline `{filename}` — {exc}") from None

    def config(self, sha, folder):
        binding = self.settings["targets"][folder]
        root = path(folder) + "/"
        config_path = root + ".openci_pulumi/config.yaml"
        data = load_yaml(config_path, self.file(sha, config_path))
        require(isinstance(data, dict) and set(data) <= {"apply", "destroy"}, "Invalid gates")
        gates = {}
        for action in ("apply", "destroy"):
            block = data.get(action, {"allow": False})
            require(
                isinstance(block, dict) and set(block) == {"allow"} and type(block["allow"]) is bool,
                "Invalid folder gate",
            )
            gates[action] = block["allow"]

        manifest_path = root + "Pulumi.yaml"
        manifest = self.file(sha, manifest_path)
        project = load_yaml(manifest_path, manifest)
        require(
            isinstance(project, dict)
            and set(project) <= {"name", "description", "runtime"}
            and isinstance(project.get("description", ""), str)
            and project.get("name") == binding["project"]
            and project.get("runtime") == "python",
            "Expected registered Python project",
        )
        # The program crosses the controller as opaque UTF-8 data only.
        files = {"Pulumi.yaml": manifest, "__main__.py": self.file(sha, root + "__main__.py")}
        pin = digest(
            [sha, folder, files, data, binding, self.settings["roles"], self.settings["external_id"]]
        )
        return dict(binding, files=files, pin=pin) | gates
