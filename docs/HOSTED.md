# Hosted openci-pulumi jobs

Deploy one controller per trusted GitHub repository and trigger in one commercial
AWS account and Region. The example runs [messages](../examples/messages/__main__.py)
and [settings](../examples/settings/__main__.py) as separate Python projects.
A Standard Step Functions workflow locks the targets in DynamoDB and sends one
job per selected folder to an existing aws-execution-engine installation. The
controller reads the engine's S3 results and posts a review on the originating PR.
Use the [standalone or authored trial](../README.md) separately, on its own stack.

**Trust the repository, selected commits and operators before enabling reads.**
Preview runs Python. A collaborator can write arbitrary code, read state, call AWS
using the job's privileges or try to reach the build service role. This package
doesn't sandbox hostile programs. Use private, controlled contributions, a dedicated
engine and restricted network, build role and bucket policies. Keep deployment
code, engine source and done objects writable only by trusted services. A forged
done object can misrepresent execution. Never give the target roles access to
these buckets, the SOPS key, registration, registry or controller.

## Project contract

Each folder has three inputs at the full commit SHA.

* `Pulumi.yaml` declares the registered project name and `runtime: python`.
  An optional string description is the only other field.
* `__main__.py` is the complete UTF-8 program. It may use the standard library
  and the [pinned packages](../src/openci_pulumi/requirements.txt), including
  Pulumi 3.225.1 and pulumi-aws 7.20.0. Use the default AWS provider with the
  supplied Region and credentials. Manage AWS resources with Pulumi. Avoid
  side effects in Python. Use public resource type names for reviews.
* `.openci_pulumi/config.yaml` contains only the independent opt-ins below.
  Omitting a gate leaves it closed. Use `{}` for reads only.

```yaml
apply:
  allow: true
destroy:
  allow: true
```

Only the manifest and program enter the scratch directory. There is no repository
checkout, local helper import, dependency install from the PR, stack YAML,
custom runtime, other provider or shared folder. Inputs come from GitHub's
contents API using `?ref=<40-hex-sha>`. Each file is limited to 100,000 bytes.
The sealed job including escaped source must be under 120,000 JSON characters.
Preflight checks every folder's compact JSON before taking locks or assuming
roles. This includes both files, Unicode escapes, the session ARN and, for
mutations, the state digest. Packaging checks the final job again.
The controller parses YAML as data, rejects duplicate keys and aliases, and
never imports or executes the program. Python runs in CodeBuild only.

Registration supplies the account, Region, state bucket, unique single-component
prefix, project, stack, timeout and allowed public `review_types`. Use simple
letters, digits, underscores and dashes for the three names, starting with a letter
or digit, up to 64 characters. Use a dedicated bucket without dots. Reserve one
prefix per target permanently. Each prefix has its own initialized DIY backend,
KMS-backed secrets manager and native Pulumi lock files. The controller also
locks `stack#<bucket>/<prefix>`. Keep a single writer for each stack and avoid
sharing physical AWS resources across projects.

## Prepare the demo

These are operator steps for a future authorized deployment. Only simulation has
been verified. Run `make ci` as in the [README](../README.md) first.

1. Use Linux x86_64, a private deployment bucket, the existing engine's internal
   package and done buckets, SOPS KMS key, init-job Lambda and unqualified Standard
   CodeBuild workflow ARN. Use the engine's default Python 3.13 image with enough
   temporary space for a fresh bootstrap per job. Allow downloads from the Python
   package index and get.pulumi.com. Keep all resources in the installation account
   and Region. Set lifecycles on packages and results. Extra bucket encryption
   keys require corresponding IAM and key policy grants.
2. Supply a private, versioned state bucket and a separate KMS key for Pulumi
   secrets. Use a setup session with state, lock, KMS encrypt and decrypt access.
   Verify account and Region first. Initialize each stack **once**. The following
   Bash example runs from the checkout and uses only the demo manifests for setup.
   Replace the three variables and choose a new empty installation directory.

```bash
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
state_bucket=replace-with-dedicated-state-bucket
state_key=alias/replace-with-state-key
account=123456789012
test "$(aws sts get-caller-identity --query Account --output text)" = "$account" || exit 1
python3 -m zipfile -e dist/source.zip build/setup
(
  set -eu
  cd build/setup
  unset PYTHONPATH PYTHONHOME
  python3 -I bootstrap.py
  export PATH="$PWD/.runtime/bin:$PATH" PULUMI_HOME="$PWD/.runtime/home"
  export PULUMI_SKIP_UPDATE_CHECK=true
  init_project() {
    mkdir "$1"
    cp "../../examples/$1/Pulumi.yaml" "$1/"
    export PULUMI_BACKEND_URL="s3://$state_bucket/$1?region=$AWS_REGION&awssdk=v2"
    pulumi -C "$1" stack init "$2" --non-interactive \
      --secrets-provider "awskms://$state_key?region=$AWS_REGION"
  }
  init_project messages inbox
  init_project settings config
)
```

3. Prepare a Secrets Manager secret encrypted with the service default key.
   Copy the shape of [registration.example.json](../infra/registration.example.json).
   Replace the examples, including the random webhook secret of at least 32
   characters and a different random STS external ID of at least 16 characters.
   Use a token restricted to the registered repository with contents, metadata,
   PR, collaborator permission and review reads plus issue comment write access.
   Add **Commit statuses** write access to also get a [result next to the merge
   button](#commit-statuses). Everything else works without it.
   Register the exact repo, base, operators, reviewers, API role ARNs, bucket,
   account and Region. Reserve the two named target roles and put their prospective
   ARNs in the secret. Leave mutation gates disabled. Keep filled registrations
   outside the checkout. The source distribution includes only the two deployment
   templates and the example registration from `infra/`.
4. Upload `dist/hosted.zip` to a new immutable deployment key and deploy
   [hosted.yaml](../infra/hosted.yaml) with `CAPABILITY_IAM`. Supply `CodeBucket`,
   `CodeKey`, `RegistrationSecretArn`, `PackageBucket`, `DoneBucket`, `SopsKeyArn`,
   `EngineInitArn`, `EngineCodeBuildArn`, `PreviewRoleArn` and `ExecuteRoleArn`.
   Use exact ARNs. The controller checks both lanes against deployment values.
   The service creates separate ingress, controller and finalizer Lambda roles,
   a retained DynamoDB table, the workflow, a terminal event rule and an HTTP API.
   Restrict direct Lambda, Step Functions and registry writes to these services.
5. Deploy [demo-roles.yaml](../infra/demo-roles.yaml) with `CAPABILITY_NAMED_IAM`,
   the first stack's `ControllerRoleArn` output, matching `ExternalId`, `StateBucket`
   and `StateKeyArn`. Use a secure channel for the external ID. Check the role
   outputs against registration. The controller requests the session tag
   `PulumiPrefix` for each target. The example grants state object access under
   the selected prefix, bucket listing, KMS decrypt and relevant resource reads.
   Inspection can create and remove objects only under the selected backend's
   `.pulumi/locks/`. Pulumi needs those locks even for some preview-only commands.
   Only the execution role can write checkpoints and mutate the selected demo
   resource. The SSM provider calls `DescribeParameters`. This exposes parameter
   metadata across the Region to the settings session. Review that visibility.
   Reserve the queue `openci-pulumi-messages` and parameter
   `/openci-pulumi/settings`. Adapt the trust tag list, resource policies,
   review types and key policies for other projects. Verify effective grants
   including boundaries and resource policies before use.

   For plan, destroy preview, drift and report the controller combines the
   AWS managed [ReadOnlyAccess](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ReadOnlyAccess.html)
   policy with an [inline session policy](../src/openci_pulumi/hosted/transport.py).
   Both apply only to the assumed session. Existing role grants still limit
   provider inspection, including EC2 Describe calls for other projects.
   Check the managed policy and restrict the role's access to sensitive data.

   The session also permits role-authorized
   [`secretsmanager:GetSecretValue`](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_GetSecretValue.html)
   for secret version lookups and drift checks. The demo roles have no such
   grant. Role authors must limit reads to the secret ARNs each project needs
   and check any associated KMS decrypt grants. Preview code can read those
   values. Keep them out of logs and outputs.

   The inline policy excludes SQS message receipt and denies S3 puts and
   deletes outside `s3://<registered bucket>/<prefix>/.pulumi/locks/*`.
   Workload buckets can retain role-authorized object and version reads.
   The provider needs `s3:GetObject` even for [HeadObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html)
   during drift and preview lookups.

   **Before upgrading the controller or adding a target**, update both roles.
   Keep the state bucket dedicated and scope state grants to the tagged prefix.
   In the template's shared policy, repeat the explicit deny for every reserved
   prefix. Use the same literal prefix in the bucket path and the
   `StringNotEquals` test against `aws:PrincipalTag/PulumiPrefix`. This blocks
   other stacks' object and version reads, puts and deletes even with a broad
   workload grant. Retain the deny after retiring a stack. Custom roles need
   equivalent isolation. Verify both roles before enabling runs.

   The controller sends only the selected backend in the session policy.
   Adding siblings leaves the workload read permissions and session size
   unchanged. The controller rejects an inline policy plus managed ARN above
   [2,048 characters](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRole.html).
   A 63-character bucket and 64-character prefix use 1,693 in `ap-southeast-2`.
   Check the rendered role policies separately against the
   [10,240-character aggregate inline limit per role](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html).
   If the policy update fails, leave the new target disabled until both roles
   protect its prefix.

   Inspection needs KMS decrypt for Pulumi secrets. If the bucket uses
   SSE-KMS, verify existing role and key grants for decrypt and
   `kms:GenerateDataKey` on its encryption key. The session permits data-key
   generation only through regional S3 with the lock object ARN or, for
   [S3 Bucket Keys](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html#encryption-context),
   the registered bucket ARN as encryption context. S3 still enforces the
   lock path in both cases. The demo template supplies no data-key grant.
   A denied assumption or missing read grant has no unrestricted fallback.
   Keep the separate preview role and check both mappings against role outputs.
   The session policy covers the supplied credentials only. It cannot isolate
   Python from other credentials available to the build.
6. Make the example files and [pipeline](../.openci_pulumi/pipelines/demo.yaml)
   available on the trusted head. Configure a GitHub webhook on the repository
   using output `WebhookUrl`, the registered HMAC secret, JSON, TLS verification
   and **Issue comments** events. Add **Pull requests** events only for
   [automatic previews](#automatic-previews), which start off. Grant authorized API callers `execute-api:Invoke`
   on `InvokeRunsArn`. Start with reads, inspect the actual sessions and results,
   then explicitly enable the desired mutation gates. Drain active runs and
   discard pending reviews before changing the deployment, targets or permissions.

## PR commands

Post each command as one line in its own new comment. Start `pulumi` in column
one and omit the trailing newline. Indented examples, quotes, fenced blocks,
inline code and unrelated comments are ignored silently. Use the token returned
by the confirmation request instead of the placeholder. Check each terminal result before
continuing.

After preparing a read, the controller tries to post the run ID and commit
before dispatch. After consuming a confirmation it writes the folder, the run ID
and the time before which nothing starts into the comment that asked for the confirmation. The run ID is
the Step Functions execution name. An operator can stop that execution until that time. Delivery
can be delayed or fail, so check the execution and registry before acting
on a missing or late reply. An accepted command can still fail its checks.

```text
pulumi plan examples/messages
pulumi apply examples/messages
pulumi apply confirm TOKEN
pulumi report examples/messages,examples/settings
pulumi drift examples/messages
pulumi plan --destroy examples/messages
pulumi destroy examples/messages
pulumi destroy confirm TOKEN
```

Reads accept 1–20 distinct comma-separated folders. Each ad hoc mutation takes
one folder. A named pipeline uses `.openci_pulumi/pipelines/<name>.yaml`.
For example, the following group is also valid as the complete demo pipeline.

```yaml
steps:
  - parallel:
      - folder: examples/messages
      - folder: examples/settings
```

Each step is a single `folder` or a nonempty `parallel` list of folders.
Use up to 20 distinct registered folders. Names are repository relative, at
most 192 characters, with ASCII alphanumerics, dots, dashes, underscores and
slashes. Empty, dot, parent and `.git` components are refused. Nested pipelines
are unsupported. If the pipeline file is missing, unreadable, empty or
malformed, the PR result names the pinned file and omits its contents.
Before starting any read job, the controller validates every
selected manifest and folder configuration at the pinned SHA and fetches the
programs as data. A malformed folder blocks the whole batch before role
assumption. The result lists every problem found in every selected folder, each with its file.
YAML parse errors add the line. File contents are never shown. The parser stops at the first
error of a file, so a file with invalid YAML shows only that one and a later preview can find more.
Each submission rechecks its inputs against the recorded digest.
Reads fan out together regardless of groups. A runtime failure fails the run
while siblings can finish and show their own outcomes.
Preview dependencies must already be available when the full preview starts.

```text
pulumi plan pipeline demo
pulumi apply pipeline demo step 1
pulumi apply confirm TOKEN
pulumi plan pipeline demo
pulumi apply pipeline demo step 2
pulumi apply confirm NEW_TOKEN
pulumi report pipeline demo
pulumi drift pipeline demo
pulumi plan --destroy pipeline demo
pulumi destroy pipeline demo step 1
pulumi destroy confirm DELETE_TOKEN
pulumi plan --destroy pipeline demo
pulumi destroy pipeline demo step 2
pulumi destroy confirm LAST_TOKEN
```

Apply flattens the listed order. Destroy reverses the entire flattened order,
including the members of a parallel group. The first step defaults to 1. Each
checkpoint changes exactly one folder. Start a fresh full preview in a later
epoch second than the last successful confirmation. Every folder must succeed.
Every earlier checkpoint must still be the target's latest successful mutation,
with matching retained terminal run and folder evidence, head, PR, action,
pipeline digest, position, input pin, state digest and predecessor IDs. A
replacement, opposite mutation or expired history invalidates later progress.
Restart at step 1 after a new preview if necessary.

For the demo, apply changes `examples/messages` first and `examples/settings`
second. Destroy starts with `examples/settings`. Use the step numbers in the
current preview. A folder preview or an API run cannot replace the full PR
preview between steps. If a push interrupts a drift check or report, repeat
the same read on the same folders or pipeline at the new head.

For an unused confirmation after a push, preview the new commit and obtain
any required approval again. If only the token expired, request a new one
while the preview is still current. If a token was already used or the
previous run's outcome is uncertain, [check that run](#if-a-run-stalls-or-the-target-stays-busy)
before proceeding. A push does not cancel a dispatched job.

### Automatic previews

With this setting on, opening a pull request or pushing to it previews the registered
projects it changes. No comment is needed. The result has the same format as
`pulumi plan <folders>`, and it names who opened the PR or pushed.

**Previews run the pushed Python with the preview role.** Every push by a registered
operator then runs code without another step. Keep the setting off unless you
accept that. It is off for new installations and for every installation that
upgrades, because a missing setting means off.

To turn it on, first upgrade the controller. Then add `"auto_plan": true` at the
top level of the registration secret, next to `enable_apply`, and edit the GitHub
webhook to also send **Pull requests** events. Keep **Issue comments** selected.
No IAM, role or token change is needed. The registered PR and contents reads and
issue comment writes cover it. Only the JSON value `true` turns it on, and any value
that is not a boolean makes the registration invalid.

To turn it off, set `"auto_plan": false` or remove it. The change applies to the next
event and to accepted runs that have not started. Runs already dispatched finish.
Comment commands work either way.

| Event | What happens |
| --- | --- |
| A project's `Pulumi.yaml`, `__main__.py` or `.openci_pulumi/config.yaml` changes | That folder is previewed. Several folders share one run and one result |
| No registered project changes | Later pushes usually update one skip notice. A push that removes another project posts a new notice because GitHub sends no notification for an edit. Check the commit if pushes overlap |
| A project file is removed or moved away | The heading counts the removed projects. The result names them and does not preview any. Nothing is destroyed. The notice speaks of its own commit, and a removal does not require a destroy |
| More than 20 registered projects change or are removed | The run fails, and the heading says **not started**. The text below it counts the projects and names up to 20 removed ones |
| Over 3,000 files change, GitHub does not return the complete list, or the PR or its base branch changes while it is read | The run fails with a request to comment. It never previews part of the list |
| A target is held by another run | The whole run is skipped, not queued. The reply names the folder and the command to repeat. Earlier previews of the other folders stay valid |
| GitHub sends the same event again | No second run or result |
| A push returns to an earlier commit | A new preview, even within the same second. The signed commits before and after the push tell them apart |
| A newer push arrives | The older result says that it does not cover the new commit. If that older preview still runs, the new one is skipped as busy. Comment the command when it ends |

The files are those of the whole PR, not only the latest push. The controller compares
the head commit with its merge base by their hashes, so a push and a push back during
the read cannot hide a project. GitHub names at most 300 files in a comparison. From
300 files on, the controller compares the complete Git trees of both commits. It
refuses a tree that GitHub truncates, which can happen in a very large repository.
Comment the command there. These reads need only the registered contents permission.

Changes to shared
files or pipeline files select no project. Run `pulumi plan pipeline <name>` after
such a change.

An event passes the same signature, repository, base branch, operator and
permission checks as a comment. Forks, other base branches, closed PRs and events for
an older head are ignored with HTTP 200 and a reason. An unregistered sender gets 403
and no PR reply. This includes bots that are not operators. Only `opened` and
`synchronize` start a preview. Reopening a PR, marking it ready for review or
changing its base does not. Draft PRs are previewed like others.

Each skip notice names its commit. If GitHub does not answer an edit in time and applies
it later, an older notice can come back until the next push. Compare its commit with the
PR head.

When several pushes arrive in one second, the controller checks the current PR head and
the commits before and after each push. An older removal warning can stay until the next
push, even if the project was restored and the run has no `notification_failed` flag.
If GitHub does not return the head, existing notices stay and a newly removed project
can still get its own notice. Check the commit on the notice before acting on it.

GitHub does not resend a failed delivery by itself. Redeliver it from the webhook
settings or comment `pulumi plan <folders>`. If one second holds the same push from
the same commit twice, the second counts as a repeated delivery. Comment if the
latest commit has no result.

An automatic preview never requests, confirms or runs an apply or destroy. It is
an ordinary folder preview, so `pulumi apply <folder>` can use it under the same
gates. A pipeline step still needs `pulumi plan pipeline <name>`. Like every preview
it replaces the target's latest preview. A push on one PR therefore invalidates the
waiting preview of another PR for the same folder. Leave the setting off where
Config0 or another system already previews the same targets.

### What authorizes a change

The webhook validates the raw HMAC-SHA256 body, event, repository, matching
sender and actor, comment time (at most ten minutes old and at most one minute
ahead), and positive PR and comment IDs. A registered operator needs current
write, maintain or admin permission. The PR must be open with both head and
base in the registered repository and the configured base branch. The service
resolves the current SHA at ingress and checks it again before dispatch.
Duplicate comment IDs reuse the same run. Changed content or head conflicts.

After signature, sender, operator, permission and repository checks, a command
on a closed or merged PR gets a short ignored reply. This also covers comments
created while closed and delivered after reopening. An invalid `pulumi` command
on an open PR gets usage help, including when it has a trailing newline.
The webhook returns HTTP 200 with reason `pull_request_not_open` or
`invalid_command`. Neither case starts a workflow or consumes a token.
The service never deletes user comments. Submit a correction as a new comment.

The webhook reserves the comment ID before posting a rejection. Redeliveries
cannot repeat the reply or convert the rejection into a run. If the POST fails
or its response is lost, the webhook returns HTTP 502 with `feedback_failed`.
A reserved reply may be missing because the service never repeats that POST.

For both apply and destroy, enable account `enable_apply`, the specific
`targets[folder].apply` or `.destroy` and the corresponding repository
`allow`. The gates apply to the selected and remaining folders. With the default
`require_approval: true`, at least one registered reviewer other than the PR
author must have a current approval on this SHA. A later change request or
dismissal by that reviewer revokes their approval.

A published PR preview of the correct kind must still be latest for every
required target, match the inputs and be less than an hour old. A superseding
API preview cannot authorize a mutation. The controller records
`review_published=true` on a successful PR preview only after GitHub accepts
the full summary. A skipped, failed or abbreviated review cannot authorize
a change, even after restoring registration. Run a new preview after upgrading
because older runs lack this evidence.

The confirmation request opens with the planned counts of that folder, the folder and the
AWS account. Deletions and replacements follow by registered public type, then any warning
about an unmerged apply. One block holds the only command to copy, next to its exact expiry,
the requester and the short commit. **Target and confirmation record** holds the source run,
full commit, Region, project, stack, backend, native totals and the JSON for scripts.
Change groups that do not fit are counted, never dropped silently. Review the native delete
and replacement counts against the source preview. Counts can include stack and
provider operations. Replacement phases can describe the same resource.
**Apply can delete or replace resources even when destroy is disabled.**
The destroy gates control the explicit destroy command. The fenced JSON contains `intent_id`,
`confirm_token`, `expires_at`, `pipeline` and `step`. The eight-hex token is
public to PR readers. A new signed command from an authorized operator must
consume it once within 600 seconds. An authorized operator can automate this
step. Confirmation alone does not establish human review. The controller conditionally records the
consumer, then waits at least 15 seconds for apply or 60 seconds for destroy
with a one-second rounding allowance. Expiry after consumption is allowed.
The workflow rechecks ownership, head, approval, source, gates and checkpoint
evidence after grace. Closing the PR, revoking access or stopping the workflow
during grace can prevent dispatch. Changes after the last check can race a job.

### One comment per change

The comment that asks for a confirmation also shows what happens next: the wait, the run
and the result. The record with its JSON stays in the comment, marked as used. Each new
request gets its own comment, so earlier changes stay on the PR as history.

* GitHub sends no notification for an edit, and no `created` webhook event. Look at the
  comment or the console for the result.
* While the run waits, the comment names the UTC time before which nothing starts. An operator
  can stop the run until then. After that time Pulumi can be running, even if the comment still
  says **confirmed**, because GitHub can refuse the edit that says **running**.
* If the comment was deleted or GitHub refuses the edit twice, the run gets one new comment
  for its progress and result. That comment also changes to **running** and then to the result.
  Only if that one cannot change either, the result is posted again.
* A registry read that fails does not remove the JSON from the comment of the request.
* A rejected, repeated or expired confirmation gets its own reply. It never changes the
  comment of the request.
* If the comment stops changing, for example because an operator stopped the run, check the
  run in the registry. The comment alone never proves that nothing is running.
* A request from before this version stays as it is. Its run gets one new comment.

### What the review means

| Command | Native operation and evidence |
| --- | --- |
| plan | `pulumi preview --json` against recorded state |
| plan --destroy | `pulumi destroy --preview-only --json` |
| apply | One native `pulumi up --yes --skip-preview --json` after approval |
| destroy | One native `pulumi destroy --yes --skip-preview --json` and an empty managed inventory |
| drift | `pulumi refresh --preview-only --json`. Clean and changes are both successful checks |
| report | Stack export with managed resource counts by public type |

Every operation selects the existing stack, checks the pinned CLI, Python SDK and
provider, and checks the deployment for pending operations and KMS secrets.
Before a mutation the worker checks that the exported deployment digest still
matches the reviewed state. This detects a replaced checkpoint. Pulumi evaluates
the update itself, with **no saved plan or guarantee of identical changes**.
There is a race before native locking, so exclude external writers. A plan
compares recorded state, while drift compares against AWS. Neither repairs
drift. Destroy leaves the stack, history, state bucket and keys. Pulumi's own
retention settings can leave physical resources in AWS.

PRs show planned changes, native totals, managed counts and grouped step types. Only registered public types are named. Other
types are grouped as `other`. An unchanged step can be absent. Inspect the
pinned source for resource details. Raw inputs, names, values, outputs,
diagnostics, environment and exported state stay out of comments and registry.
The worker reports fixed failure categories. For a preview or update failure,
inspect the pinned `__main__.py` for syntax errors, unavailable imports and
provider calls. Reproduce with the pinned dependencies in an isolated test
stack. The PR and engine result omit the Python traceback. Check for partial
changes after an update failure. A failed drift check leaves drift unknown
for that folder. Neither changed nor failed drift invalidates an earlier
preview or unused token. Investigate the result, reconcile state and review
a fresh preview before requesting another confirmation. A normal preview
still compares the program with recorded state.

### Read a PR result

The heading answers first. This example is from a preview of two folders.

```text
## ⚠️ Pulumi preview of 2 folders: 2 to delete, 1 to replace, 1 to update

Commit `aaaaaaa`. Requested by ci-service.

- ⚠️ `examples/messages` 2 to delete, 1 to replace
- 📝 `examples/settings` 1 to update
```

* Failures come first, then deletions and replacements, then other changes.
  Unchanged folders come last. Pipeline results keep their step numbers.
* `1 to replace` is one resource. Its native create and delete phases are not added.
  Stack and provider steps are left out when the grouped steps show a type. If a
  count comes only from native totals, the result says so. The native totals
  stay under **Run details and files** with the full commit, run ID and source links.
* Deletes and replacements are red, creates are green and other changes are orange
  in the grouped steps. Above 25 lines the list is folded.
* A result too large for a comment keeps its totals, the result of every folder, the
  advice and as many whole delete and replace entries as fit. It counts the change groups,
  earlier applies and file links that are missing. A preview like this is marked failed
  and cannot authorize a change. Preview fewer folders in one command.
* If one folder fails or the run is interrupted, the results of finished siblings
  stay, with any warning about an earlier apply. The incomplete review still cannot authorize a change.
  After an interruption check the run before a new preview, even if every folder finished.
* A folder that its registration or `.openci_pulumi/config.yaml` blocks is named with
  the reason, also next to folders that can change. No command is suggested for it. A
  pipeline step needs the gates of every remaining folder. If one is closed, a request for
  a later step names that gate instead of suggesting an earlier step.
* The progress reply of a read changes to a short note with a link once the run ends. If the
  outcome is uncertain it says **result unknown** and **Do not resubmit**, even when the
  result itself could not be posted. If GitHub's answer was lost, it says that the result is not
  confirmed, so look on the PR first.
* **Review only** comes before the changes if the account gate, the registration or the
  repository blocks every apply or destroy that could follow. It names the closed gate.
* **Nothing was changed by this run** appears only if an apply or destroy provably ended before
  any change. An uncertain result never says it. A failure with `stack locked` does not say it either.
  The job gives that label to a lock before the update and to one while it reads the state afterwards.
* A failed apply or destroy says if it used its confirmation. The commands for a new one follow only
  if the gates are open. They come without a condition if nothing was changed, and after the
  operator's check if the stack was locked. After other failures check for partial changes first.
* If another run holds the folder, the result names the kind of run and its PR, if it has
  one, and what to wait for. If that run has ended and only releases the folder, the result says so
  and asks for an operator only if the folder stays busy. It calls a confirmation unused only if the
  registry shows that. If two comments send the same confirmation, the second one is told not to
  confirm again and to check the other run.
* A failure shows every recorded category with the next thing to check. Pulumi's own text
  can contain secrets, so it is not published, and the result says so.
* When every folder that a skipped preview left out has a later result, the old skip notice
  changes to a short note with links. Several runs can hold the folders. Each one counts for the
  folder it held, if it has the same PR, action and commit, in whatever order they end. A result that
  was posted while the skip notice was still on its way counts too. An earlier preview that had ended
  before the refusal does not.
* If a whole pipeline was skipped and its folders were previewed in other runs, the note links each
  result and says that the pipeline itself was not previewed. Its steps still need
  `pulumi plan pipeline <name>`.
* The notice that no registered project changed gets the same note after any later preview, also if
  that preview ended first. A notice about removed projects stays.
* If GitHub refuses such an edit, the next preview of the PR tries it again. A notice about a busy
  folder gets five tries in all. Other notices change anyway. Each try counts just before its edit is
  sent, also when several previews end together. If the controller runs out of time before it tries a
  notice, that does not count as a try. The next preview goes on with the rest.
* All skipped previews of one PR that wait for a result share one registry row, and DynamoDB stores at
  most 400 KB in a row. That is enough for more than 1,000 skipped previews of one folder with a short
  name, or for at least 50 with 20 folder names of 192 characters each. In a full row the earlier
  notices stay and still get their results. The next one says **This notice will not change**. Its
  command stays valid. Room returns when a preview answers earlier notices.
* An apply or destroy result names who requested and who confirmed it. If the
  confirmation was rejected, for example because its token was used or expired, the result
  says **Confirmation attempted by** instead. It names the requester only if known.
* A drift finding does not make the check fail. The result suggests finding the cause
  and never recommends an apply as the repair.

### Commit statuses

Each preview from a PR also reports one result per folder next to the merge button, on the
exact commit it reviewed. The context is `openci-pulumi/preview/<folder>` for a plan and
`openci-pulumi/destroy-preview/<folder>` for a destroy preview. The link opens the result.

GitHub ignores case in a context, so `apps/Web` and `apps/web` would share one. A folder name with
a capital letter therefore ends with `#` and the first 12 digits of the SHA-256 of its exact name.
Names without capitals stay as they are.

| Folder | Context of its plan |
| --- | --- |
| `apps/web` | `openci-pulumi/preview/apps/web` |
| `apps/Web` | `openci-pulumi/preview/apps/Web#f341f0036e08` |

`printf %s apps/Web | sha256sum | cut -c1-12` prints those digits.

| State | Meaning |
| --- | --- |
| success | The folder was previewed and its full review is on the PR. If another folder failed, the text says that the run is incomplete and cannot authorize a change |
| failure | The preview of this folder failed, or the run was refused before it started |
| error | The outcome is unknown, the run was interrupted, or the full review is not confirmed on the PR |

An interrupted run turns every folder it started red, also those that finished. **Full review not
published** means that GitHub refused it or that it was too long. **Not confirmed that the full review
was published** means that the answer was lost, so look on the PR.

Green means **previewed**, not approved or safe to apply. The text gives the planned counts.
No gate of this controller reads a status, and a status never authorizes a change.

This permission is optional. The token needs **Commit statuses** write access of a fine-grained
token, or `repo:status` of a classic one. Without it, previews, comments and changes work as before.
The run then carries `commit_status_failed`, the console says so and the controller log names
the kind of error. The same happens if the registry cannot be read for a status. If the registry
cannot be written either, only the log has it.

Before you require a context in branch protection:

* Folders without a preview get no status. This includes skipped automatic previews, removed
  projects, drift checks, reports, API runs, applies and destroys. A run that is refused
  before its folders are known has none either, such as an unreadable pipeline file or more
  than 20 changed projects. A PR that never previews
  the folder then waits forever on a required context. Require only folders that every PR
  previews, or comment the plan command on the PR.
* There is no pending state, because a stopped controller could not end it. A missing status
  means that no result was reported.
* A status belongs to one commit. After a push the new commit needs its own preview. A change
  of the base branch or of live resources does not turn a green status red.
* If a later request for the same commit is refused, a published preview that is still the
  latest of its folder keeps its status.
* If the refusal is **Target busy**, the latest preview result of that commit and folder stays, whichever
  run reports first and whatever holds the folder. This includes failed, incomplete and interrupted
  previews. The refusal is reported only if there is no result yet, or if the latest preview of that
  commit was stopped and could not report one. The result of the refused run still says that it was
  skipped.
* A preview releases its folders before it reports, so a later preview of the same commit can end
  first. The status of the preview that took the folder last stays, for each folder on its own. An
  older run that reports afterwards changes nothing, also if it was interrupted. If both report at
  once, the last one reads the registry again and corrects GitHub. An older status can still stay if
  GitHub applies a request after the controller stopped waiting for it, or if the controller stops,
  loses the registry or runs out of time before that correction. Compare its link with the latest result.
* An earlier result also stays if you preview the same commit again and that run is stopped or
  times out, because only the finalizer without GitHub access ends such a run. Until a new preview
  ends, a green status can then be older than the last request. Check the run in the registry or
  the console. The gates do not read the status, and the stopped preview cannot authorize a change.
* Two controllers that register the same folder of one repository write the same context.

### Earlier applies from other pull requests

**Another PR last applied here** appears on a preview and on the confirmation
prompt if the latest apply to that target came from a different PR that is not
merged. Your branch may lack those changes, so an update can remove or revert them.
It also appears on a preview without changes. The notice gives the PR, who opened it
and when it applied. The prompt checks GitHub again. If the lookup fails, the notice
says that the merge status is unknown. It never blocks or locks anything. Applies from
before the upgrade are found while their run records exist.

If the record of an earlier apply cannot be read, the preview, the prompt and the console
say that the **earlier applies could not be read**. The gates and the confirmation work as
usual. An apply that changes nothing keeps the reference, so a later preview can find it.

| How an apply ended | What the notice names afterwards |
| --- | --- |
| Succeeded with changes | That PR |
| Succeeded, and Pulumi reported only unchanged, read or refreshed resources | The earlier PR, as before |
| Failed before any change: `state changed`, `wrong session`, `Bootstrap failed`, or refused at dispatch | The earlier PR, as before |
| Failed with `stack locked` | The earlier PR, as before. The label does not show at which step the lock was met, so check the stack before you rely on it |
| Any other failure, or no result | That PR as **tried to apply**, and the earlier PRs too |

### Compared with openci-tf

Both products lead with the outcome, list failures and destructive changes first and
warn about an unmerged apply. The evidence differs.

| Result | openci-tf | openci-pulumi |
| --- | --- | --- |
| Planned changes | Resource addresses and redacted field changes from a saved plan | Counts per operation and registered public type. No resource names or field values |
| Replacement | Names the fields that force it | Counts only |
| Apply | Applies the reviewed plan file | Runs the program again. Changes can differ from the preview |
| Apply and destroy counts | Terraform's own result | Pulumi's native totals, which can include the stack and provider |
| Failure | Redacted error text | A fixed failure category and where to look |
| Field values before and after | Shown with redaction | Never shown, because the worker returns no field values |
| Drift commands | Pipelines | Folders or pipelines. The result gives native totals per folder, not which resources drifted |
| Automatic previews | On by default for a new standalone repository | Off until you turn them on |
| Files that select a folder | Any file under a configured folder | The three project inputs |
| Busy folder in an automatic run | Skips that folder | Skips the whole run, because a preview locks all its targets first |

This is a generic AWS resource inventory. The standalone SQS URL and Purpose
checks still belong to the original trial.

## API and registry

Sign `POST /runs` under the stack's `ApiUrl` for service `execute-api`.
Use one of the exact registered IAM callers and a permitted read action
(`plan`, `drift` or `report`). Assumed role callers are normalized to pathless
IAM role ARNs. The authorized API operator is responsible for selecting a
trusted commit. Send exactly these fields, with 1–20 unique explicit folders.

```json
{
  "trigger_id": "demo",
  "commit_hash": "0123456789abcdef0123456789abcdef01234567",
  "action": "plan",
  "idempotency_key": "c0-12345678",
  "folder_mode": "explicit",
  "folders": ["examples/messages", "examples/settings"]
}
```

HTTP 202 returns `run_id` and boolean `created`. Use 8–128 characters matching
`[A-Za-z0-9._=-]+` for the key. During the 90-day retention period, repeating
the same request returns the original ID with `created=false`. A conflicting
request returns 409. After expiry, reusing the key creates a fresh run ID even
if DynamoDB still holds some or all of the previous results. If startup returns
503, retry with the same key. An accepted run starts a named Standard execution.
Acceptance alone gives no completion guarantee.

Authorize trusted readers for DynamoDB GetItem and Query on `RegistryTable`
and Query on its `repo_created` index. The table includes short-lived tokens.
Use consistent reads for the actual run and folder rows.

* `run#<run_id>/meta` carries trigger, repo, commit, action and status.
  Match `command_comment_id` exactly and check `notification_target.type`
  and PR number. A destroy plan has action `plan_destroy`. Pipeline intents
  include `pipeline_step`. Successful confirmations add `pipeline`,
  `step_index` and `step_count` without `pipeline_step`.
  Rejected comments reserve the same key with `reply_claimed` and no run ID,
  status or index entry. Separate `progress` and `summary` sort keys reserve
  the acceptance and terminal PR replies. Each reservation lasts for the run
  retention period. The controller never retries a lost progress POST.
  The `prompt` sort key of the requesting run holds the comment ID of its confirmation
  request and the reviewed counts.
* Runs started by a push carry `request_source=pull_request`, `event` and `before`, the
  commit before the push or `opened`. They can
  carry `skipped`, `removed_folders` and, like any PR run, `newer_head` or
  `busy_folder`. In a run with `confirm`, `actor` sent the confirmation. It was accepted
  only if the run also has `source_run_id`. `requested_by` names the requester if known.
  A plan, apply or destroy can carry `blocked_folders`, whose repository config refuses
  the change. `busy_run` gives the run ID, action and PR number of the run that held `busy_folder`
  and whether it had `ended`. With `releasing`, that run had settled every job and was only
  dropping its locks. `same_confirmation` says that it came from the same token.
  `confirm_unused` is true only if the registry showed the token as unused at that moment and the
  run that held the folder is known and did not come from the same token.
  `busy_folders` lists each selected folder of a skipped preview with its `holder` at that moment,
  the `last_plan` and the `order`, which is the revision of its stack row. `preview_order` holds the
  same count for each folder that a preview took, so a higher one is later. `result_url` links
  the published result of a preview.
  `reasons` lists every problem that kept a folder from running, each starting with the folder.
  A confirmed run keeps the `request` with the comment ID and the public record of its confirmation.
  `commit_status_failed` says that at least one commit status was not reported.
  A previewed folder can carry `unmerged_apply` with the PR number, state, author,
  apply time, check time and `complete`. If `complete` is false, that apply did not report
  success, and `earlier` lists the older PRs in the same form. `apply_history_unknown` says
  that an earlier apply could not be read. Stack rows keep
  `last_apply` after the run expires. `prior_apply` holds its previous value while an
  apply runs or its outcome is uncertain. Either can hold `unread_run_id`, the run of an
  earlier apply that could not be read yet. The `skip#<trigger_id>#<repo>#<pr>/meta` row
  holds the skip notice's comment ID, text, push time, commits and removed folders for 90 days.
  `shown_removed` belongs to the text, and `removed_folders` lists what a sent comment told.
  `retired` marks a notice that a later preview replaced. The
  `busy#<trigger_id>#<repo>#<pr>/meta` row lists skipped previews under `notices`, also for 90 days.
  Each of their `folders` names the run that was the `holder` until it has a `result`. That holds the
  number of the PR `comment`, or the start of the `run` ID if the link is unknown. `tries` counts the
  edits of a notice whose folders all have a result, each one just before it is sent. `reserved`
  lists skipped previews whose notice is not saved yet, and `latest` names the latest plan that ended
  on the PR.
* `status#<trigger_id>#<repo>#<commit>#<context>/meta` holds the latest commit status of one folder
  for 90 days: its `body`, the `run_id` and the `order` of the preview that it came from. A busy refusal
  lists under `yields_to` the runs whose status replaces it. No gate reads it.
* API acceptance writes the key reservation and run metadata together. The
  original deterministic request key now holds `api_run_id`. Earlier runs at
  that key remain replayable until expiry. Use the returned run ID for lookups.
* The GSI uses `gsi1pk=repo#<trigger_id>` and `gsi1sk=<20-digit epoch>#<run_id>`.
  Folder summaries have the same partition key as their run with
  `sk=folder#<sha256(folder)>`. For drift, true wins and false requires every
  folder to answer false. Missing means unknown.
* `accepted` and `running` are nonterminal. Only `succeeded` confirms success.
  `failed` and `infrastructure_error` are terminal. Run, folder and
  `intent#<token>/meta` records have 90-day TTL. Stack rows persist.
  Pipeline digest is SHA-256 of compact JSON arrays of folder groups in forward order.

At Jiffy `2f6195719c`, the Config0 GitOps driver emits openci-tf commands and the
watcher grant names the openci-tf registry. Future platform work must map the openci-pulumi
registration, typed operations, command prefix, source selection, existing
approval path, registry watch permissions and write-back. A consumer should
persist the accepted ID before parking and resume from the registry. This
package makes no platform change. The existing [authored integration](CONFIG0.md)
keeps its own interactive order and three-step engine collector.

## Dispatch, interruption and recovery

The workflow follows openci-cf `688339e` for ingress, controller tasks,
conditional ownership, checkpoint history and terminal EventBridge handling.
The command and registry conventions follow openci-tf `9e128b2`. The only
external execution service is aws-execution-engine `2635b40` contract 5.2.

1. The controller assumes the appropriate tagged target role and checks its
   STS account and session ARN. The worker verifies both again. Job timeout
   is 61–3000 seconds. The session lasts at least 900 seconds and includes
   600 seconds above the job budget within the one-hour role chaining limit.
2. SOPS encrypts the credentials and pinned job with the engine's KMS key.
   A fresh ZIP contains `secrets.enc.json`, the trusted wheel, requirements,
   bootstrap and a fixed shell launcher. Only normal engine fields reach the
   engine workflow. Source, tokens and credentials stay out of workflow inputs.
3. Reads invoke init-job synchronously for submission with `execution_target=codebuild`.
   Mutations start the engine's Standard CodeBuild workflow once with a unique
   name, derived deadlines and the normal engine image. All use `sh job.sh`.
   The bootstrap installs verified CLI and plugin archives and exact Python pins.
4. The controller checks `s3://<done>/<execution_id>/done` every 60 seconds
   until the per-folder deadline including startup and polling margin. It
   validates age, size, trigger, single command, exit and one matching report.
   Within the 1,000,000-byte marker limit, a CodeBuild fallback can include
   long private build context. Only recognized failure labels reach the PR
   and registry. A fallback cannot prove a mutation stopped. The controller
   retains the owner and reports an uncertain result for reconciliation.
   Only Poll retries transient Lambda service, SDK or throttle errors, with
   the openci-tf backoff of 1, 2 and 4 seconds. Submit never retries. After
   an uncaught submission or exhausted polling error, the Map discards the
   error payload and Finish reads the registry. An unsettled dispatched job
   can retain its lock even if the engine finished.
   A successful mutation commits the target checkpoint and folder result in
   one conditional transaction. Overlapping polls read the same result or
   continue polling the same execution while the transaction is in progress.
   If DynamoDB throttles the write, the next scheduled Poll can retry the
   checkpoint within the same polling deadline. A failed revision check
   never triggers a retry. The engine job runs only once.
   The existing registry grants cover these [transactional writes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html).
   A failed PR preview publication blocks authorization. For an executed
   mutation, inspect `notification_failed` and the terminal registry evidence.
   If the repo or trigger no longer matches at Finish, the controller flags the
   skipped mutation reply without changing the outcome or retrying the POST.

On a caught workflow failure, Abort records the terminal outcome and handles
locks before attempting a PR summary. Finish and Abort reserve a single reply
between them. For a confirmed change Abort can still write the outcome into the comment of
the request, because an edit adds no second reply. If the registration is unavailable or changed, GitHub is
unreachable or a previous summary was already attempted, the abort notice may
be absent. Check the registry even if an earlier success comment appeared
before a terminal write failed. The separate EventBridge finalizer has only
registry access and sends no PR notification.

### If a run stalls or the target stays busy

Stop further changes. Do not resubmit. For a missing result or `Target busy`,
use consistent registry reads to trace the lock, including for read jobs.

1. Match the PR run ID to `run#<run_id>/meta` and the named controller execution.
   For the affected folder, look up `stack#<identities[folder]>/meta`. If it has
   an `owner`, follow **that** run ID. A refused command can have a different ID.
   Stack locks have no TTL.
2. Check the owner's folder row for `dispatch_possible`. Match `execution_id` to
   the engine execution, CodeBuild status and `s3://<done>/<execution_id>/done`.
   A missing acknowledgement or result cannot rule out execution.
3. Compare the original stack export, current checkpoint, pending operations,
   Pulumi backend locks and live AWS resources. Keep raw evidence private.

A scoped EventBridge rule handles stopped, timed-out or failed outer executions.
It preserves terminal results and releases only undispatched or settled targets.
The controller records `dispatch_possible` before sending. An exact init-job
resource refusal or definitive first-attempt service denial permits release.
Missing or malformed evidence, lost acknowledgements and uncertain mutation
timeouts can retain the owner. Event delivery may be delayed or missed.
Stopping the outer workflow does **not** cancel an engine job.

Never redrive a mutation, clear a live lock or initialize over an existing stack.
Confirm that controller and engine have stopped. Reconcile any partial changes
and stale Pulumi lock under operator control. Only then conditionally remove
the exact DynamoDB owner with a revision check and increment. If the owner or
revision changed, stop and investigate again. Preserve the stack row and
checkpoint history. A change requires a fresh full PR preview and confirmation.
There is no automatic takeover, mutation retry, repair or rollback.
Investigate stuck accepted runs against the named workflow before
resubmitting the same API request. Review retained state and the retained table
separately when removing infrastructure.
