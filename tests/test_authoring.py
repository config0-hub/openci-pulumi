"""Exercise the packaged workflow bodies and order envelopes without loading Jiffy."""

import ast
import base64
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import yaml

EXAMPLE = yaml.safe_load(Path("examples/config0/config0.yaml").read_text())
INPUTS = EXAMPLE["workflows"]["trial"]["arguments"]
REMOVAL = EXAMPLE["destroy"]["arguments"]


class Workflow:
    def __init__(self, **values):
        vars(self).update(values)
        self.share_dir = "/var/tmp/share"
        self.run_id = "run1"
        self.tmp_bucket = "tmp"
        self.orders = []
        self.parse = SimpleNamespace(add_required=lambda **kw: None, add_optional=self.add_optional)

    def add_optional(self, key, default=None, **kwargs):
        vars(self).setdefault(key, default)

    def add_execgroup(self, fqn, label):
        assert fqn == "config0-hub:::aws::openci-pulumi"
        setattr(self, label, SimpleNamespace(insert=lambda **order: self.orders.append(order)))

    def init_variables(self):
        pass

    def init_execgroups(self):
        pass

    def verify_variables(self):
        pass

    def serialize(self, value, **kwargs):
        assert kwargs == {"json": False}
        return base64.b64encode(json.dumps(value).encode()).decode()

    def add_interactive_order(self, **order):
        self.orders.append(order)

    def get_results(self):
        return self.orders


def packaged_source(name):
    with ZipFile("dist/config0-assets.zip") as assets:
        return assets.read(f"workflows/_config0_configs/{name}/_files/run.py")


def load(name):
    namespace = {"newWorkflow": lambda args: Workflow(**args)}
    exec(compile(packaged_source(name), name, "exec"), namespace)
    return namespace["run"]


@pytest.mark.parametrize("name", ["pulumi_sqs", "pulumi_sqs_destroy"])
def test_packaged_workflow_declarations(name):
    """Jiffy's ordinary workflow scanner reads declarations without executing helpers."""
    tree = ast.parse(packaged_source(name))
    (run,) = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run"]
    assert [arg.arg for arg in run.args.args] == ["workflowargs"]
    direct = {stmt.value for stmt in run.body if isinstance(stmt, ast.Expr)}
    calls = {}
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        verb = ast.unparse(call.func)
        if verb in {
            "workflow.parse.add_required",
            "workflow.parse.add_optional",
            "workflow.add_execgroup",
            "workflow.init_variables",
            "workflow.init_execgroups",
        }:
            assert call in direct, f"{verb} at line {call.lineno} must be a standalone call in run"
            calls.setdefault(verb, []).append(call)

    (variables,) = calls["workflow.init_variables"]
    (groups,) = calls["workflow.init_execgroups"]
    (worker,) = calls["workflow.add_execgroup"]
    assert worker.lineno < groups.lineno
    assert [ast.literal_eval(arg) for arg in worker.args] == [
        "config0-hub:::aws::openci-pulumi",
        "pulumi_worker",
    ]

    def inputs(verb):
        values = {}
        for call in calls[verb]:
            assert call.lineno < variables.lineno
            kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
            values[kwargs.pop("key")] = kwargs
        return values

    required = {
        key: {"types": "str"}
        for key in ("pulumi_account", "pulumi_backend", "pulumi_stack", "aws_default_region")
    }
    optional = {
        "share_dir": {"types": "str", "default": "/var/tmp/share"},
        "build_timeout": {"types": "int", "default": 1200},
    }
    if name == "pulumi_sqs":
        required["pulumi_action"] = {
            "types": "str",
            "choices": ["preview", "update", "drift", "destroy-preview"],
        }
        optional["answer_wait_seconds"] = {"types": "int"}
    assert inputs("workflow.parse.add_required") == required
    assert inputs("workflow.parse.add_optional") == optional


def test_trial_run_budget_includes_approval():
    trial = EXAMPLE["workflows"]["trial"]
    name = trial["workflow"].split("::")[-1]
    orders = load(name)(dict(INPUTS, pulumi_action="update"))
    assert trial["run_timeout"] > sum(order["timeout"] for order in orders)


def decode(order):
    outer = json.loads(order["env_vars"])
    data = json.loads(base64.b64decode(outer["CODEBUILD_PARAMS_HASH"]))
    build = data["build_env_vars"]
    assert data["env_vars"] == build
    assert outer["APP_DIR"] == build["WORKING_SUBDIR"] == "var/tmp/openci-pulumi"
    assert outer["WORKING_DIR"] == outer["CHROOTFILES_DEST_DIR"] == build["RUN_SHARE_DIR"]
    assert build["RUN_SHARE_DIR"] == f"/var/tmp/share/{build['STATEFUL_ID']}"
    assert order["timeout"] == build["BUILD_TIMEOUT"] + 600
    assert order["retries"] == 1
    assert build["SCRIPT_NAME"] == "run.sh"
    assert build["PULUMI_PROJECT_DIR"] == "sqs"
    return build


@pytest.mark.parametrize("action", ["preview", "drift", "destroy-preview"])
def test_inspection_stops(action):
    (job,) = load("pulumi_sqs")(dict(INPUTS, pulumi_action=action, build_timeout=1200))
    assert decode(job)["PULUMI_OPERATION"] == action
    assert decode(job)["METHOD"] == "create"


def test_update_orders():
    before, ask, after = load("pulumi_sqs")(dict(INPUTS, pulumi_action="update", build_timeout=1200))
    preview, up = decode(before), decode(after)
    assert (preview["PULUMI_OPERATION"], up["PULUMI_OPERATION"]) == ("preview", "up")
    assert "preview order log" in ask["message"] and ask["timeout"] == INPUTS["answer_wait_seconds"]
    assert preview["STATEFUL_ID"] != up["STATEFUL_ID"]
    for key in ("PULUMI_STACK", "PULUMI_BACKEND_URL", "AWS_DEFAULT_REGION", "PULUMI_ACCOUNT"):
        assert preview[key] == up[key]
    assert preview["METHOD"] == up["METHOD"] == "create"


@pytest.mark.parametrize("action", ["up", "destroy", "init"])
def test_no_bypass(action):
    with pytest.raises(ValueError):
        load("pulumi_sqs")(dict(INPUTS, pulumi_action=action))


def test_explicit_removal(monkeypatch):
    assert all(INPUTS[key] == value for key, value in REMOVAL.items())
    name = EXAMPLE["destroy"]["workflow_name"].split("::")[-1]
    destroy = load(name)
    monkeypatch.delenv("DESTROY", raising=False)
    with pytest.raises(ValueError):
        destroy(REMOVAL)
    monkeypatch.setenv("DESTROY", "True")
    monkeypatch.setenv("METHOD", "create")
    with pytest.raises(ValueError):
        load("pulumi_sqs")(INPUTS)
    (job,) = destroy(dict(REMOVAL, build_timeout=1200))
    assert os.environ["METHOD"] == decode(job)["METHOD"] == decode(job)["PULUMI_OPERATION"] == "destroy"


def test_archives():
    with ZipFile("dist/config0-assets.zip") as assets, ZipFile("dist/source.zip") as source:
        group = "execgroups/_config0_configs/openci-pulumi"
        assert yaml.safe_load(assets.read(f"{group}/_actions/30-exec_codebuild.yaml")) == {
            "scripts": ["config0-hub:::aws::codebuild-srcfile"]
        }
        (wheel,) = Path("dist").glob("*.whl")
        assert set(source.namelist()) == {
            wheel.name,
            "bootstrap.py",
            "requirements.txt",
            "run.sh",
            "sqs/Pulumi.yaml",
            "sqs/__main__.py",
        }
        for name in source.namelist():
            assert assets.read(f"{group}/_chrootfiles/var/tmp/openci-pulumi/{name}") == source.read(name)
        assert source.read(wheel.name) == wheel.read_bytes()
    with tarfile.open(next(Path("dist").glob("*.tar.gz"))) as sdist, ZipFile(wheel) as package:
        for name in sdist.getnames() + package.namelist() + assets.namelist():
            assert ".rexhub" not in name and ".local" not in name and "secrets.enc.json" not in name


@pytest.mark.parametrize(
    "preview_ok,answer,executed",
    [
        (False, "approve", ["preview"]),
        (True, "deny", ["preview"]),
        (True, "approve", ["preview", "up"]),
    ],
)
def test_update_with_simulated_serial_worker(preview_ok, answer, executed):
    # Model Jiffy's prior_all interactive wait and stop-on-failure semantics.
    orders = load("pulumi_sqs")(dict(INPUTS, pulumi_action="update", build_timeout=1200))
    ran = []
    for order in orders:
        if "message" in order:
            if answer != "approve":
                break
        else:
            op = decode(order)["PULUMI_OPERATION"]
            ran.append(op)
            if op == "preview" and not preview_ok:
                break
    assert ran == executed
