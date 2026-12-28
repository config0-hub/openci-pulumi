"""Shared isolated AWS fixtures."""

import threading
from pathlib import Path

import pytest
from moto import mock_aws
from moto.server import DomainDispatcherApplication, create_backend_app
from werkzeug.serving import make_server

from tests.hosted_harness import ACCOUNT, REGION, Harness


@pytest.fixture
def host(monkeypatch, tmp_path):
    for key, value in {
        "AWS_DEFAULT_REGION": REGION,
        "AWS_REGION": REGION,
        "INSTALL_ACCOUNT": ACCOUNT,
        "REGISTRATION": "secret",
        "REGISTRY": "runs",
        "WORKFLOW": "outer",
        "PACKAGE_BUCKET": "packaging",
        "DONE_BUCKET": "results",
        "ENGINE_INIT": "init",
        "PREVIEW_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/pulumi-preview",
        "EXECUTE_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/pulumi-execute",
        "ENGINE_CODEBUILD_STATE_MACHINE_ARN": "inner",
        "OPENCI_PULUMI_KMS_KEY": "kms",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LAMBDA_TASK_ROOT", str(Path("dist").resolve()))
    with mock_aws():
        yield Harness(monkeypatch, tmp_path)


@pytest.fixture(scope="module")
def aws():
    app = DomainDispatcherApplication(create_backend_app)
    denied = set()
    requests = []

    def dispatch(env, respond):
        action = env.get("HTTP_X_AMZ_TARGET", "").split(".")[-1]
        requests.append((env["REQUEST_METHOD"], env["PATH_INFO"], action))
        if action in denied:
            respond("403 Forbidden", [("Content-Type", "application/x-amz-json-1.0")])
            return [b'{"__type":"AccessDenied","message":"fixture denied"}']
        return app(env, respond)

    server = make_server("127.0.0.1", 0, dispatch, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", denied, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
