# Manage the hosted openci-pulumi controller

These commands operate on **one real CloudFormation controller stack**. Use a trusted
checkout, a dedicated installation name and an authorized deployment session. Keep
a single operator during changes. The local CLI and target stacks are separate.

## Before deploying

1. Follow [hosted setup steps 1–3](HOSTED.md#prepare-the-demo). Supply an existing
   aws-execution-engine, private deployment bucket in its Region, engine buckets,
   key and job ARNs, registration secret and matching prospective target role ARNs.
   Keep everything in the installation account and Region. Supply the versioned
   state bucket and separate secrets key. Initialize each backend once and reserve
   a unique prefix per stack. Leave mutations disabled. Preview executes Python.
2. Use Linux x86_64, Git, tar, make, just, a recent AWS CLI v2 supporting
   `s3api put-object --if-none-match`, and the [Python 3.13 build environment](../README.md#build-and-test-without-cloud-credentials)
   with SOPS 3.9.4 on PATH, an absolute `SOPS_BIN` or access to its download.
   Run `make ci` before setup.
   `python -m pytest -q tests/test_install.py` exercises the recipes against a simulated
   AWS CLI. Without just it tests the controller script directly.
3. Outside the checkout, prepare a trusted JSON object with exactly the ten string
   parameters of [hosted.yaml](../infra/hosted.yaml). Use a **new immutable CodeKey**
   on every deployment. Supply only references here. Keep registration contents,
   GitHub tokens, webhook secrets and external IDs in their existing secure locations.

```json
{
  "CodeBucket": "<private deployment bucket>",
  "CodeKey": "<unused ZIP key>",
  "RegistrationSecretArn": "<registration secret ARN>",
  "PackageBucket": "<engine package bucket>",
  "DoneBucket": "<engine results bucket>",
  "SopsKeyArn": "<engine KMS key ARN>",
  "EngineInitArn": "<engine init Lambda ARN>",
  "EngineCodeBuildArn": "<engine CodeBuild workflow ARN>",
  "PreviewRoleArn": "<registered preview role ARN>",
  "ExecuteRoleArn": "<registered execution role ARN>"
}
```

## Install or upgrade

Replace all examples. Use the same selectors throughout. The CLI honors your AWS
profile. Each command checks the installation account with STS and uses `AWS_REGION`
or, if unset, `AWS_DEFAULT_REGION`. For upgrades, pause webhook and API submissions,
drain controller and engine jobs and discard pending reviews first.

```bash
export AWS_PROFILE=my-operator AWS_REGION=eu-west-1 INSTALL_ACCOUNT=123456789012
export OPENCI_STACK=my-pulumi-controller OPENCI_PARAMETERS=/secure/controller.json
just install
just verify
```

Install builds committed HEAD in a temporary directory, uploads the fresh ZIP
without overwriting an object and creates or updates the controller with
`CAPABILITY_IAM`. It waits and verifies the result. If interrupted, inspect stack
events and the upload before retrying. An uploaded key stays used even if deployment fails.

Verify checks stack status, parameters and all five outputs against the stack
resources. It compares the S3 SHA-256 with the active ingress, controller and
finalizer Lambda packages. Install also checks against the local build. Record the
stack ARN, checksum and registry table. An older upload without SHA-256 needs a
fresh deployment for this check.

Complete [hosted steps 5–6](HOSTED.md#prepare-the-demo) separately. Check
target role trust against `ControllerRoleArn`, restrict API callers, and configure
the GitHub webhook at `WebhookUrl` with **Issue comments** events, JSON, TLS
verification and the registered HMAC secret. Exercise reads before enabling changes. Verify does
not exercise the webhook, permissions, engine or targets. Replan after upgrades.

### Upgrade to the current PR results

The upgrade needs no change to parameters, roles or registration. The existing token keeps
working. To also get a [result next to the merge button](HOSTED.md#commit-statuses), give it
the **Commit statuses** write permission. Until then each PR preview records
`commit_status_failed` and nothing else changes. Drain runs
and replan as above. New PR results use the
[outcome-first format](HOSTED.md#read-a-pr-result). If a script reads PR replies,
check it first. The fenced confirmation JSON and the line
`openci-pulumi **<action> <status>**` remain, and that line now sits under
**Run details and files**. Progress replies are edited when a run ends.

The result of an apply or destroy now appears in the comment that asked for the
confirmation. GitHub sends no notification and no `created` event for that edit. A script
that waits for a new comment must read the registry or the edited comment instead. While a change
waits, its comment says **confirmed** and names the UTC time before which nothing starts.

[Automatic previews](HOSTED.md#automatic-previews) stay off after an upgrade. To use
them, set `"auto_plan": true` in the registration secret and add **Pull requests**
events to the webhook. Do both only after `just verify` passes. An older controller
ignores these events.

Update the local console from the same checkout with `python -m pip install .` to see
the new fields. It needs no new permission.

## Remove only this controller

Disable the webhook, stop API submissions and drain all runs. Reconcile uncertain
jobs and locks before removal. Save the table name and confirm the full stack ARN
from verification. Removal checks the product, resources and retention policies,
then requests native stack deletion by ARN and waits.

```bash
OPENCI_DELETE_STACK_ID='<exact controller stack ARN>' just uninstall
just verify-clean
```

Verify-clean checks only that the selected stack name is absent in this account
and Region. Access errors fail the check. The retained registry contains sensitive
history and locks. Reinstallation creates a new table without reconnecting it.
Keep the old records secure and reconcile ownership before resuming. The engine,
buckets, ZIPs, keys, secrets, external roles, GitHub webhook, service logs and
Pulumi state, stacks and user resources remain outside removal. Retire the webhook separately and check the
user resources independently. Target destruction requires its own reviewed request.
