"""Offline end-to-end tests. Drive each transition through a new handler invocation."""

import base64
import hmac
import io
import json
import os
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3

from openci_pulumi.hosted import github, ingress, transport, workflow
from openci_pulumi.hosted.evidence import BINDING
from openci_pulumi.hosted.registry import Registry, folder_key
from openci_pulumi.results import MARKER

SHA = "a" * 40
ROLE = "arn:aws:sts::123456789012:assumed-role/config0-executor/ci"
FOLDER = "examples/messages"


OTHER = "examples/settings"
ACCOUNT = "123456789012"
REGION = "us-east-1"
IDENTITY = "pulumistate/messages"


def blob(name, version):
    return dict(path=name, mode="100644", type="blob", sha=str(version) * 40)


class Harness:
    comment_id = 0
    head = SHA
    source_sha = SHA
    base_sha = "e" * 40
    now = 0
    approved = True
    pr_state = "open"
    invalid_ack = False
    ack = None
    account = ACCOUNT

    def __init__(self, monkeypatch, tmp_path):
        self.tmp = tmp_path
        self.mutations = []
        self.states = {}
        self.fail = set()
        self.overrides = {}
        self.permission = "write"
        self.fork = False
        self.comments = []
        self.edits = {}
        self.touched = []
        self.statuses = []
        self.pulls = {}
        self.files = []
        self.diffs = {}
        self.trees = {}
        self.pushed = "2026-12-01T10:00:00Z"
        self.settings = json.loads(Path("infra/registration.example.json").read_text())
        self.settings.update(webhook_secret="s" * 32, enable_apply=True, external_id="external")
        self.settings["state_bucket"] = "pulumistate"
        for target in self.settings["targets"].values():
            target.update(apply=True, destroy=True)
        self.target = self.settings["targets"][FOLDER]
        self.pipeline = {"steps": [{"folder": FOLDER}, {"folder": OTHER}]}
        self.s3 = boto3.client("s3")
        for bucket in ("packaging", "results"):
            self.s3.create_bucket(Bucket=bucket)
        self.db = Registry()
        self.db.table.meta.client.create_table(
            TableName="runs",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk", "gsi1pk", "gsi1sk")
            ],
            KeySchema=self.schema(""),
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "repo_created",
                    "KeySchema": self.schema("gsi1"),
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        self.keys = {}
        self.requests = []
        self.assumes = []
        self.outer = {}
        monkeypatch.setattr(boto3, "client", self.aws)
        monkeypatch.setattr(transport, "seal", self.encrypt)
        monkeypatch.setattr(github.GitHub, "request", lambda _, *args, **kw: self.answer(*args, **kw))
        monkeypatch.setattr(time, "sleep", lambda _: None)
        clock = time.time
        from openci_pulumi.hosted import registry

        for module in (workflow, workflow.gates, registry):
            monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock() + self.now))
        real_collect = transport.collect
        monkeypatch.setattr(
            transport,
            "collect",
            lambda row: real_collect(dict(row, submitted_at=row["submitted_at"] - self.now)),
        )

    @staticmethod
    def schema(prefix):
        return [
            {"AttributeName": prefix + k, "KeyType": t} for k, t in (("pk", "HASH"), ("sk", "RANGE"))
        ]

    def encrypt(self, env, key):
        assert key == "kms" and env["AWS_ACCESS_KEY_ID"] == "target"
        token = os.urandom(16).hex().encode()
        self.keys[token] = env
        return token

    def answer(self, path, body=None, method=None, limit=None):
        if method == "PATCH":
            # Keep the original text in comments, so a test can tell a post from an edit.
            number = int(path.removeprefix("issues/comments/"))
            self.edits[number] = body["body"]
            self.touched.append(number)
            return {"id": number, "html_url": self.comment_url(number)}
        return self.github(path, body)

    def github(self, path, body=None):
        if path.startswith("collaborators/"):
            return {"permission": self.permission}
        if path == "pulls/7":
            repo = {"full_name": self.settings["repo"]}
            return {
                "state": self.pr_state,
                "head": {"sha": self.head, "repo": {"full_name": "fork/repo"} if self.fork else repo},
                "base": {"ref": "main", "sha": self.base_sha, "repo": repo},
                "user": {"login": "author"},
                "updated_at": self.pushed,
                "changed_files": len(self.files),
            }
        if path.startswith(("compare/", "git/")):
            return self.objects(path)
        if path.removeprefix("pulls/").isdigit():
            return self.pulls[int(path.removeprefix("pulls/"))]
        if path.startswith("pulls/7/reviews"):
            return [
                {
                    "state": "APPROVED" if self.approved else "DISMISSED",
                    "commit_id": self.head,
                    "user": {"login": "reviewer"},
                }
            ]
        if path == "issues/7/comments":
            self.comments.append(body["body"])
            number = len(self.comments)
            self.touched.append(number)
            return {"id": number, "html_url": self.comment_url(number)}
        if path.startswith("statuses/"):
            self.statuses.append({"sha": path.removeprefix("statuses/"), **body})
            return {"id": len(self.statuses)}
        assert path.startswith("contents/") and path.endswith("?ref=" + self.source_sha)
        name = path.split("?")[0].removeprefix("contents/")
        blob = (
            self.overrides[name]
            if name in self.overrides
            else json.dumps(self.pipeline)
            if "pipelines/" in name
            else Path(name).read_text()
        ).encode()
        return {
            "type": "file",
            "size": len(blob),
            "encoding": "base64",
            "content": base64.b64encode(blob).decode(),
        }

    def comment_url(self, number):
        return f"https://github.com/{self.settings['repo']}/pull/7#issuecomment-{number}"

    def shown(self, number=None):
        """What a comment says now. Without a number, the one that was written last."""
        number = number or self.touched[-1]
        return self.edits.get(number, self.comments[number - 1])

    def objects(self, path):
        """Answers that depend only on the commits or trees in the path, never on the live head."""
        if path.startswith("git/trees/"):
            sha = path.removeprefix("git/trees/").removesuffix("?recursive=1")
            return {"sha": sha, "truncated": False, "tree": self.trees[sha]}
        sha = path.removeprefix("git/commits/").split("...")[-1].removesuffix("?per_page=1")
        files = self.diffs.get(sha, self.files)
        same = [dict(path="docs", mode="040000", type="tree", sha="0" * 40), blob("docs/same.md", 0)]
        before = [f.get("previous_filename", f["filename"]) for f in files if f["status"] != "added"]
        after = [f["filename"] for f in files if f["status"] != "removed"]
        base_tree, head_tree = (github.digest([side, sha])[:40] for side in ("base", "head"))
        self.trees[base_tree] = same + [blob(name, 1) for name in before]
        self.trees[head_tree] = same + [blob(name, 2) for name in after]
        if path.startswith("git/commits/"):
            return {"sha": sha, "tree": {"sha": head_tree}}
        assert path.startswith(f"compare/{self.base_sha}...")
        return {
            "merge_base_commit": {"sha": "d" * 40, "commit": {"tree": {"sha": base_tree}}},
            "files": files[:300],
        }

    def aws(self, service, **kwargs):
        if service == "secretsmanager":
            return SimpleNamespace(
                get_secret_value=lambda **k: {"SecretString": json.dumps(self.settings)}
            )
        if service == "stepfunctions":
            return SimpleNamespace(start_execution=self.start)
        if service == "sts":
            return SimpleNamespace(
                assume_role=self.assume,
                get_caller_identity=lambda: {"Account": self.account, "Arn": self.role},
            )
        if service == "lambda":
            return SimpleNamespace(invoke=self.invoke)
        assert service == "s3"
        return self.s3

    def assume(self, **kwargs):
        assert kwargs["ExternalId"] == "external"
        self.assumes.append(kwargs["RoleArn"])
        self.role = f"arn:aws:sts::{ACCOUNT}:assumed-role/{kwargs['RoleArn'].split('/')[-1]}/{kwargs['RoleSessionName']}"
        return {
            "Credentials": {
                "AccessKeyId": "target",
                "SecretAccessKey": "secret",
                "SessionToken": "session",
            }
        }

    def invoke(self, Payload, **kwargs):
        payload = json.loads(Payload)
        assert len(payload) == 8 and payload["execution_target"] == "codebuild"
        assert payload["timeout_seconds"] == 1200
        self.requests.append(payload)
        ack = self.ack or {
            "status": "ok",
            "trigger_id": "bad" if self.invalid_ack else payload["trigger_id"],
        }
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(ack).encode())}

    def start(self, stateMachineArn, name, input):
        if stateMachineArn == "outer":
            assert json.loads(input) == {"run_id": name}
            self.outer[name] = input
        else:
            assert stateMachineArn == "inner"
            payload = json.loads(input)
            assert payload["execution_target"] == "codebuild" and payload["trigger_id"] == name
            assert payload["sfn_timeout_seconds"] == 1800 and payload["build_timeout_minutes"] == 23
            assert payload["timeout_seconds"] == "1200"
            self.requests.append(payload)
        return {"executionArn": stateMachineArn + ":" + name}

    def unseal(self, blob):
        return self.keys[blob]

    def engine(self, payload):
        trigger = payload["trigger_id"]
        assert payload["s3_package_uri"] == f"s3://packaging/{trigger}.zip"
        assert payload["done_endpoint"] == f"s3://results/{trigger}/done"
        (command,) = json.loads(base64.b64decode(payload["commands_b64"]))
        assert command == "sh job.sh"
        blob = self.s3.get_object(Bucket="packaging", Key=trigger + ".zip")["Body"].read()
        root = self.tmp / trigger
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            (wheel,) = [name for name in archive.namelist() if name.endswith(".whl")]
            assert set(archive.namelist()) == {
                wheel,
                "job.sh",
                "bootstrap.py",
                "requirements.txt",
                "secrets.enc.json",
            }
            env = self.unseal(archive.read("secrets.enc.json"))
            assert env["AWS_SECRET_ACCESS_KEY"].encode() not in archive.read("secrets.enc.json")
            archive.extractall(root)
        code, output = self.execute(root, env, command, trigger)
        status = "failed" if code else "succeeded"
        result = {
            "trigger_id": trigger,
            "status": status,
            "steps": [
                {
                    "step_name": "step-0",
                    "duration_seconds": 1,
                    "status": status,
                    "exit_code": code,
                    "output": output,
                }
            ],
        }
        self.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(result).encode())
        self.result = result

    def execute(self, root, env, command, trigger):
        job = json.loads(env["OPENCI_PULUMI_JOB"])
        assert job["execution_id"] == trigger and job["files"]["__main__.py"]
        identity, action = job["identity"], job["action"]
        if identity in self.fail:
            return 1, "sensitive-output"
        if action in ("apply", "destroy"):
            assert job["expected_state"] == self.states.get(identity, SHA + "0" * 24)
            self.mutations.append((identity, action))
            self.states[identity] = github.digest(trigger)
        result = {k: job[k] for k in BINDING}
        result.update(
            outcome={
                "apply": "applied",
                "destroy": "destroyed",
                "drift": "drift_detected",
                "report": "reported",
            }.get(action, "previewed"),
            changes={} if action == "report" else {"update": 1},
            review=[],
            managed=0,
            state_digest=self.states.get(identity, SHA + "0" * 24),
        )
        return 0, MARKER + json.dumps(result)

    def api(self, action="plan", **override):
        body = {
            "trigger_id": "demo",
            "commit_hash": SHA,
            "action": action,
            "folder_mode": "explicit",
            "folders": [FOLDER],
            "idempotency_key": "idempotent-" + action,
        }
        body.update(override)
        return {
            "routeKey": "POST /runs",
            "body": json.dumps(body),
            "requestContext": {"authorizer": {"iam": {"userArn": ROLE}}},
        }

    def hook(self, text, login="ci-service"):
        self.comment_id += 1
        actor = {"login": login}
        raw = json.dumps(
            {
                "action": "created",
                "repository": {"full_name": self.settings["repo"]},
                "issue": {"number": 7, "pull_request": {}},
                "sender": actor,
                "comment": {
                    "id": self.comment_id,
                    "user": actor,
                    "body": text,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            }
        ).encode()
        return self.signed(raw, "issue_comment")

    @staticmethod
    def signed(raw, name):
        signature = hmac.digest(b"s" * 32, raw, "sha256").hex()
        return {
            "routeKey": "POST /webhook",
            "headers": {"X-Hub-Signature-256": "sha256=" + signature, "X-GitHub-Event": name},
            "isBase64Encoded": True,
            "body": base64.b64encode(raw).decode(),
        }

    def push(self, action="synchronize", sender="ci-service", fork=False, base="main", **extra):
        """A signed pull request event for the present head."""
        if action == "synchronize":
            extra = {"before": "0" * 40, "after": self.head, **extra}
        repo = {"full_name": self.settings["repo"]}
        data = {
            "action": action,
            "number": 7,
            "repository": repo,
            "sender": {"login": sender},
            "pull_request": {
                "number": 7,
                "head": {"sha": self.head, "repo": {"full_name": "fork/repo"} if fork else repo},
                "base": {"ref": base, "repo": repo},
                "updated_at": self.pushed,
            },
            **extra,
        }
        return self.signed(json.dumps(data).encode(), "pull_request")

    def accept(self, event):
        response = ingress.handler(event, None)
        assert response["statusCode"] == 202, response
        result = json.loads(response["body"])
        assert result["run_id"] in self.outer
        return result

    def step(self, name, **extra):
        return workflow.handler(dict(run_id=self.run_id, phase=name, **extra), None)

    def run(self, command, expected="succeeded"):
        event = self.hook(command) if isinstance(command, str) else command
        self.run_id = self.accept(event)["run_id"]
        prepared = self.step("prepare")
        if prepared["wait"]:
            self.now += prepared["wait"]
        pending = {}
        for folder in prepared["folders"]:
            if self.step("submit", folder=folder)["pending"]:
                assert self.step("poll", folder=folder) == {"pending": True}
                pending[folder] = self.requests[-1]
        for folder, payload in pending.items():
            self.engine(payload)
            assert self.step("poll", folder=folder) == {"pending": False}
        self.step("finish")
        run = self.db.get("run#" + self.run_id)
        assert run["status"] == expected, run
        self.row = self.db.get(run["pk"], folder_key(FOLDER))
        return run

    def token(self):
        return json.loads(self.comments[-1].split("```json\n")[1].split("\n")[0])["confirm_token"]
