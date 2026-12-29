# Connecting the existing Config0 hooks

This is an example for later adoption. Nothing here installs a Config0 asset,
submits a job, provisions permissions or edits a platform repository.

## Prerequisite that still needs live work

**Inspection must have a read-only target session.** Preview executes Python.
At Jiffy `2f6195719c`, `config0-worker/internal/consumer/executor.go` calls
`AssumeTarget(ctx, scheduleID, durationSeconds)`. The hub's
`config0_hub/auth/credentials.py` selects `config0-executor-remote` and applies
no inspection session policy to `assume_target`. Changing `PULUMI_OPERATION`
or the UI label does nothing to that grant. STS identity checks verify the
account only. A normal single schedule cannot demonstrate a privilege change
between preview and up. Do not use a write-capable binding for inspection.
Before live use verify how restricted inspection credentials and separately
authorized mutation credentials reach the appropriate orders. If the installation
only has the inspected default binding, safe combined update is blocked there.
The interactive wait controls order execution. It cannot restrict the shared
role's permissions. The hosted controller's read policy does not run here.
The standalone commands can use separate operator-supplied sessions.

The tenant must supply and test the following access. Treat the reviewed program,
wheel, dependencies, workflow code, source storage and marker writers as trusted.

| Scope | What to verify |
| --- | --- |
| Every job | Target STS GetCallerIdentity, correct account and region, provider account checks, and availability of the pinned binaries and Python wheels |
| Inspection | Queue reads including GetQueueUrl, GetQueueAttributes and ListQueueTags. Deny target mutations. Run preview, drift and destroy-preview this way |
| Setup and backend | Dedicated S3 bucket prefix, bucket listing and object reads. Test writes, copies and deletes for initialization, checkpoints, history, backups and locks as needed. Verify KMS Encrypt at setup and Decrypt from a fresh build, including key policy |
| Authorized changes | GetQueueUrl, GetQueueAttributes and ListQueueTags plus CreateQueue, SetQueueAttributes, TagQueue, UntagQueue or DeleteQueue as appropriate. Verify state writes and lock release |
| Engine | Existing publisher staging, SOPS age key in SSM, engine package access, CodeBuild startup and result writing. Leave the shared image and roles alone |

These are access checks, not a deployable IAM policy. Trace the actual requests
for each role. The simulated backend used `.pulumi/meta.yaml`,
`.pulumi/stacks/openci-sqs/`, `.pulumi/locks/organization/openci-sqs/`,
`.pulumi/history/openci-sqs/` and `.pulumi/backups/openci-sqs/` beneath
the chosen prefix. Account for lock coordination separately from resource writes.
Keep this tree outside Terraform state and temporary build buckets. Terraform's
object grants do not cover it. Keep the backend URL, account, region, stack name,
program and KMS key stable. Initialize once following the [README](../README.md).

## Assets and orders

Run `make build`. The two archives serve different purposes.

* `dist/source.zip` is an **unsealed** worker source. At its root are
  `run.sh`, `bootstrap.py`, `requirements.txt`, the wheel and the `sqs/` project.
  Only explicitly selected wheel members and the wheel enter the archive.
* `dist/config0-assets.zip` is the authored tree relative to an AWS authoring root.
  It already contains the expanded worker files. Inspect it in an empty folder
  with `python -m zipfile -e dist/config0-assets.zip build/assets`.
  The scanner must receive the expanded tree including the wheel. Keep generated
  files out of unrelated execgroups. Never substitute the entire checkout or a
  previously bootstrapped directory.

```text
execgroups/_config0_configs/openci-pulumi/
  _actions/30-exec_codebuild.yaml
  _chrootfiles/var/tmp/openci-pulumi/   (expanded source.zip)
workflows/_config0_configs/pulumi_sqs/_files/run.py
workflows/_config0_configs/pulumi_sqs_destroy/_files/run.py
```

[Source templates](../examples/config0) share an order builder. Packaging inlines
it into each self-contained `run.py`. Keep the literal input declarations,
execgroup registration and initialization calls directly inside each `run`.
Jiffy's ordinary workflow scanner rejects these statements in module-level helpers,
even if the helper is never called. The example assumes future publication under
`config0-hub:::aws`. If another owner or repo hosts the assets, change the
execgroup reference in both workflow templates and both workflow references in the
[example v2 config](../examples/config0/config0.yaml) before building.
Keep the shared script reference `config0-hub:::aws::codebuild-srcfile`.
Use the normal versioned asset scan and locks. A future authorized live story
belongs in a fresh `pulumi-sqs/config0.yaml` scenario in
`williaumwu/config0_yamls_repos`, per Jiffy's `.claude/references/test-configs.md`.
Replace the bucket placeholder in **both** argument blocks. No such story was
registered by this package.

Use a dedicated Pulumi-only run definition. The example's `pulumi_action` controls
the normal workflow. All orders run serially and use the existing failure behavior.

| Action | Orders and result |
| --- | --- |
| `preview` | A single CodeBuild inspection. Read the queue review in the order log |
| `update` | Preview, `workflow.add_interactive_order`, then `up`. Supply a positive `answer_wait_seconds`. The wait depends on all prior orders. Only approval releases the update. Failed preview, denial or expiry stops it |
| `drift` | Independent inspection. Read `clean` or `drift_detected` in the output. A failed read fails the order |
| `destroy-preview` | Independent inspection with `METHOD=create`. Review it before requesting removal. A remove order would require zero remaining resources |
| Explicit removal | The run definition's `destroy.workflow_name` selects `pulumi_sqs_destroy` with `destroy.arguments`. The workflow checks `DESTROY` and sets `METHOD=destroy` before building the remove order. Only this path invokes `destroy` |

**Remove can destroy existing resources even after a preview-only trial.**
Preview never starts removal. Explicit Remove uses its own arguments and runs
native destroy without another prompt or a required destroy preview. Before
choosing Remove, compare the account, Region, backend and stack in both argument
blocks against the intended disposable target. Run and review `destroy-preview`
for that exact target first. The workflow does not cross-check those blocks.

Preview and the approved `up` compare the program with recorded state without
refreshing it. A changed Purpose tag or an externally deleted queue can leave
the preview showing no changes, then fail verification after `up`. Use the
independent `drift` order to compare AWS with state. It neither adopts nor
repairs changes. Do not use an update order to repair drift.

The interactive message points to the preceding log. The workflow builds orders
before the preview runs, so it cannot interpolate the resulting diff. The
generic create path records no Pulumi resource row. A custom destroy replaces
the default removal path and could skip other tools' resources. Do not mix tools
here. Replay can skip generic execution. This authored path has no Resources-page
destroy, scheduled drift or Terraform executor integration. The independent
[hosted controller](HOSTED.md) handles PR commands and pipelines.

## One engine submission

1. The authored workflow inserts the execgroup with JSON `env_vars`. The outer
   environment sets `APP_NAME=openci-pulumi`, `APP_DIR=var/tmp/openci-pulumi`,
   `AWS_DEFAULT_REGION`, `WORKING_DIR`, `CHROOTFILES_DEST_DIR` and
   `CODEBUILD_PARAMS_HASH`. The latter is
   `workflow.serialize({"env_vars": build, "build_env_vars": build}, json=False)`.
   See [common.py](../examples/config0/common.py) for all paths and inputs.
   Each run and operation gets its own staging identity, stable through finalize.
   This is independent of the Pulumi stack identity.
2. `CodebuildSrcFileHelper` zips the contents of the staged app directory.
   The plain source goes to the stateful or temporary bucket at
   `<stateful_id>/state/src.<stateful_id>.zip`. Never put credentials in it.
   Truthy build values become strings. The helper adds `EXECUTION_ID` and
   seals the target `CONFIG0_TARGET_AWS_*` values last as ordinary AWS keys
   and session token. It adds `secrets.enc.json` and uploads the sealed package
   to the internal bucket. This SOPS mechanism is independent of Pulumi KMS.
3. The helper supplies `trigger_id`, `s3_package_uri`, `sops_type=ssm`,
   `sops_path`, `commands_b64`, `done_endpoint`, `execution_target=codebuild`
   and `timeout_seconds`. Leave `DIRECT` unset. The three commands test for
   `SCRIPT_NAME=run.sh`, chmod it to 755, then execute it at the extracted
   root without arguments. The launcher clears inherited Python paths, bootstraps
   and runs one operation. There is no second submission, custom buildspec or
   image change.
4. Following the ToFu example, `BUILD_TIMEOUT` defaults to 1200 seconds and
   includes extraction, decryption, installation and the operation. Order timeout
   adds 600 seconds for provisioning. Keep it within the 3600-second session cap.
   The publisher's CodeBuild watch adds 720 seconds to the build budget.
   The example sets `workflows.trial.run_timeout` to 4800 seconds. That covers
   two 1800-second orders, a 600-second approval and 600 seconds of overhead.
   The run clock continues during approval. Adjust the run limit when increasing
   the build or approval timeouts.
   `retries=1` spends the order attempt budget on the first try. Zero or omitted
   defaults to two. This does not ensure exactly-once delivery.

## Completion and recovery

An invocation acknowledgement or exit 135 leaves the order waiting. Finalize
reads the terminal `ExecutionResult` at
`s3://<done-bucket>/executions/<execution_id>/xe_result.json`. A missing
marker leaves success unconfirmed. A failed marker, including the CodeBuild
finalizer's empty-steps fallback, fails the job. The helper logs combined step
output. The last command prints one `OPENCI_PULUMI_RESULT=` JSON line after
native checks. A destroy also prints exactly one pair of standalone counts.

```text
CONFIG0_DESTROY_PRE_STATE_COUNT=1
CONFIG0_DESTROY_POST_STATE_COUNT=0
```

The counts come from exported managed resources. Stack and provider bookkeeping
do not count. The CLI remove finalizer receives the engine evidence via resource
JSON. A row disappearing alone proves nothing about AWS.

For independent verification of a trusted downloaded marker, use the installed
CLI and the same Bash target array as the README. Supply the expected operation
and the execution ID from the original order.

```bash
"$cli" collect preview "${target[@]}" --trigger-id "$EXECUTION_ID" --result xe_result.json
```

`collect` checks the trigger, all three successful steps, one matching worker
report, target, outcome and operation-specific evidence. It only reads the file.
The generic publisher checks terminal status and forwards logs. It does not
invoke this stricter package reader or compare all fields. If evidence is missing,
contradictory or interrupted, withhold approval and inspect the original job,
backend, locks and AWS. Never re-fire to find out what happened.

The worker reports fixed labels for recognized Pulumi errors and suppresses
the raw diagnostic. Use the [operator recovery steps](../README.md#recover-a-failed-operation)
with the original order's backend, region, stack and project. For **stack locked**,
check the other execution even if preview passed. Never cancel active work to
unblock an order. For **stack not found**, check the original target before
assuming initialization is needed.

For **access denied**, check the failing role. A queue may already exist if
the provider lost read access after creation. Restore the required reads and
compare SQS with the exported state. With `initErrors` and a null ARN, the
runner requires a matching account and queue in the recorded URL and a matching
output region. Pending operations still block the run. Once reconciled, use
the normal `update` sequence with fresh approval or `destroy-preview` followed
by explicit removal. No order retries the mutation or clears a lock for you.

## Source map

The original checks used Jiffy `2f6195719c`, aws-execution-engine `2635b404`
contract 5.2 and openci-cf main `688339e`. The paths below use the new
Config0 workflow names. The openci-cf wheel layout and split between
submission and terminal evidence carry over. Hosted orchestration is adapted
separately. Change sets and the single-file publisher adapter are specific to openci-cf.

| Jiffy path below `src/` | Contract used |
| --- | --- |
| `authoring/aws/` | `openci-tf-addon-tofu` action, `openci_tf_install` staging, `draft_pr` wait, `openci_tf_destroy` guard |
| `packages/config0_workflow_runtime/config0_workflow_runtime/{workflow,orders}.py` | Interactive dependencies, METHOD role and retry defaults |
| `packages/config0_publisher/config0_publisher/cloud/aws/{codebuild_srcfile_helper,xe_engine}.py` | Packaging, sealing, marker and output handling |
| `packages/config0_cli/config0_cli/handlers/_resource_record.py` | Destroy count verification |
| `services/aws/config0-saas-api/config0_saas_api/run_definition_lib/remove_run_definition.py` | Custom removal selection |
