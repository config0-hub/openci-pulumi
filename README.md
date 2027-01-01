# openci-pulumi

openci-pulumi runs Python Pulumi projects in one AWS account per installation.
The [hosted GitOps setup](docs/HOSTED.md#prepare-the-demo) requires an existing
aws-execution-engine. After setup, post `pulumi plan pipeline demo` as a GitHub
PR comment to preview the [demo pipeline](.openci_pulumi/pipelines/demo.yaml).
Its queue and parameter have separate S3 state. Each mutation needs a reviewed
PR preview and a single-use confirmation. Results
[lead with the outcome](docs/HOSTED.md#read-a-pr-result) and put deletions first.
[Previews on every push](docs/HOSTED.md#automatic-previews) are optional and off by default. IAM `POST /runs` supports reads only.
Pulumi runs native updates. No Pulumi Cloud account or saved plan is required.

See [controller installation and removal](docs/INSTALL.md) for prerequisites,
`just install`, `just verify`, `just uninstall` and `just verify-clean`.

The standalone CLI and Config0 trial use a separate project, `openci-sqs`. It manages
the standard queue `openci-pulumi-<stack>` with `Purpose=openci-pulumi-test` and
exports `queueUrl`. Use a dedicated stack and reserve its queue name in the account
and region. Pulumi owns updates, locking and state.

The [Config0 guide](docs/CONFIG0.md) covers the CodeBuild source, authored orders,
result handling and removal. **Live use is pending.** The inspected Jiffy path
does not select a read-only target session per operation. Resolve that permission
gap before running the example in Config0. The hosted controller assumes its own
separate roles. Config0 GitOps routing still requires platform work.

## Read the hosted registry locally

Install once from the checkout with Python 3.13. Use an authorized AWS SDK
profile or environment credentials. Replace the three values with the hosted
controller's Region, RegistryTable output and registered trigger_id.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
export AWS_REGION=us-east-1
export OPENCI_REGISTRY_TABLE=replace-with-registry-table
export OPENCI_TRIGGER_ID=replace-with-trigger
just console
```

The installed command `openci-pulumi console` also works outside the checkout.
Open **http://127.0.0.1:8765/** on the same computer. Use
`openci-pulumi console --port 8766` to change the port. Stop with Ctrl+C.
The SDK uses AWS_REGION when set and otherwise its usual Region configuration.
No frontend build, registration secret, GitHub token or Pulumi installation is needed.

Use a trusted workstation. Local processes can read the console. Do not expose
or forward the port. Grant DynamoDB Query on the table's `repo_created` index
and GetItem on the table to a trusted operator. The table also holds sensitive
records. Only the local Python server uses AWS credentials. Each load or
**Refresh** queries every index page for the configured trigger and reads the
retained run and folder rows consistently. Large histories take more time and
read capacity. Newly accepted runs can take time to appear in the index.

For a quick check, search for a known run ID, compare Map and List, then open
the target and compare the commit, native counts and PR link with GitHub.
A run opens with its risk and changes. In a preview, search the change groups by
operation, public type or folder, or show only deletes and replacements. **Needs
attention** keeps a drift finding until a newer check of that same folder settles it.
Drift shows the latest check for each repository folder. Select an older tile
to compare evidence or open Target history. Missing or failed checks cannot
prove clean drift. **Applies and destroys** lists each confirmed or attempted change with who
asked, who confirmed, its outcome and Pulumi's native counts. The risk of a plan uses the same
words as the PR, such as `1 to delete, 1 to replace`. PR comments have no link to the console,
because it only answers on your own computer. A run that removes projects shows how many and names up to 20.
A rejected confirmation shows who attempted it. Only GitHub handles approvals and
confirmations.

Standalone runs and downloaded Config0 results have no local run journal.
The [offline design preview](docs/console-preview/README.md) uses simulated
records and never connects to the registry. To test the installed console
without AWS, run `make check` as below. To include desktop and phone checks
with Node, Chrome at `/usr/bin/google-chrome` and Playwright already installed,
run the following after `make check`.

```bash
PLAYWRIGHT_PATH=/absolute/path/to/node_modules/playwright \
OPENCI_CAPTURES="$PWD/.local/console" python -m pytest -q tests/test_console.py
```

## Build and test without cloud credentials

Use Linux x86_64 and Python 3.13 with venv and pip, matching the engine image.
Run in a clean checkout. The integration test needs several GB of temporary space.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
make ci
```

`make build` produces the sdist, universal wheel, `dist/source.zip` and
`dist/config0-assets.zip`. `make hosted` adds the Lambda bundle `dist/hosted.zip`.
It verifies the openci-tf SHA-256 for SOPS 3.9.4 linux.amd64. Set `SOPS_BIN`,
put that binary on PATH or allow its download from GitHub Releases.
`make check` also installs the wheel into the active environment, lints the
templates and Python, checks the distributions and runs the fast tests.
`make ci` adds both installed lifecycles. GitHub Actions runs the same target
and retains all five artifacts.

Builds and cache preparation download from Python package indexes and
`get.pulumi.com/releases`. The lifecycle itself uses a local wheel directory,
verified cached binaries, dummy credentials, loopback Moto and a rejecting proxy
for nonlocal CLI traffic. It uses the real CLI, Python SDK and provider against
simulated STS, S3, KMS, SSM and SQS. It tests a second installation, duplicate init,
KMS denial, previews, repeat update, tag drift, a denied read, unchanged checkpoint,
destroy and lock traffic. Order tests simulate the Config0 runtime and its decision
handling. The hosted test signs simulated comments and executes the sealed jobs
through two apply and two reverse destroy checkpoints. See [verification notes](docs/VERIFICATION.md).

## Install the standalone runner

Use the same freshly extracted source as CodeBuild. This example assumes the build
above has finished. Use an empty directory for each new installation.

```bash
python -m zipfile -e dist/source.zip build/job
cd build/job
unset PYTHONPATH PYTHONHOME
python3 -I bootstrap.py
.runtime/bin/openci-pulumi --help
```

`bootstrap.py` installs the included openci-pulumi wheel and exact Python pins in
`.runtime`, verifies embedded SHA-256 digests of both downloaded archives and installs
Pulumi **3.225.1**, its Python host, and AWS plugin **7.20.0**. SDK versions match
the binaries. Automatic plugin acquisition and CLI update checks are off during jobs.
To reuse verified archives set `OPENCI_DOWNLOAD_CACHE` to a trusted absolute directory.
The script needs network access for downloads unless a local cache and pip wheelhouse
are supplied as in the tests. For result collection alone,
`python -m pip install dist/openci_pulumi-0.1.0-py3-none-any.whl` from the repository
root installs the CLI without the deployment toolchain.

## Operate the trial

These examples use Bash from the extracted directory. They address real AWS when
given real credentials. Use only an authorized disposable target. Supply a target
session through the normal AWS credential chain. The runner checks STS against the
expected account before running Pulumi. The region applies to boto3 and the provider.
Use the same nonsecret inputs in every fresh build. The stack name must fit in an
SQS name with the prefix above. Choose a simple name such as `con-173`.

```bash
cli=.runtime/bin/openci-pulumi
stack=con-173
region=ap-northeast-1
backend='s3://replace-with-tenant-bucket/openci-pulumi?region=ap-northeast-1&awssdk=v2'
target=(--account 570017720022 --region "$region" --stack "$stack" --backend "$backend")
run_trial() { "$cli" run "$@" --project-dir sqs "${target[@]}"; }
```

1. Have the tenant supply a dedicated S3 prefix and KMS key. With setup permissions
   initialize the stack **once**. The bucket and key must already exist.

   ```bash
   run_trial init --secrets-provider 'awskms://alias/replace-with-tenant-key?region=ap-northeast-1'
   ```

2. Under a read-only target session with backend access run `run_trial preview`.
   Read the queue action and changes. If declined, stop. Preview can execute Python.
3. Only after approval use the mutation session and run `run_trial up`. The worker
   runs Pulumi's native update once. It checks the queue URL against the exported
   deployment and reads the Purpose tag from SQS. A later preview should show no
   further creation. A matching queue outside state blocks adoption.
4. With inspection credentials use `run_trial drift`. Both `clean` and
   `drift_detected` are successful checks. Failed checks exit nonzero. Refresh
   uses preview-only mode and leaves the observed drift in place.
5. Use `run_trial destroy-preview` under inspection credentials. Review the
   proposed deletion and verify the queue still exists. Only on explicit removal
   use the mutation session and run `run_trial destroy`. A successful removal
   requires zero managed resources and SQS reporting the named queue absent.
   The empty Pulumi stack, backend history and KMS key remain.

**Preview and up use recorded state without a refresh.** A preview can show
no changes even after someone edits the tag or deletes the queue in AWS.
An update can then leave AWS unchanged and fail the URL or tag check. Use
`drift` for a live comparison. Neither that check nor a normal update is a
drift repair procedure.

The mutation commands are direct operator actions. Standalone callers control
authorization. Config0 uses its existing interactive order for updates. Neither
path saves a plan or guarantees identical changes between preview and execution.
Serialize work on the target. After interruption, failure or an unclear result,
inspect the original engine marker, stack export, pending operations, locks and
SQS before deciding what to do. Never automatically repeat a mutation.

Each invocation copies only `Pulumi.yaml` and `__main__.py` from the selected
project into a fresh directory. This is the included two-file Python project
contract. The runner selects the existing stack on every subsequent job with
`PULUMI_BACKEND_URL` and `pulumi stack select`. It also passes `--stack` to
operations and exports. `PULUMI_FALLBACK_TO_STATE_SECRETS_MANAGER=true` lets
Pulumi recover KMS settings from state without shipping a stack YAML or key.
Keep backend URLs public and credential-free. For isolated local fixtures the
CLI also accepts an absolute `file://` backend with `--secrets-provider passphrase`
and `PULUMI_CONFIG_PASSPHRASE`. This changes only the state store. SQS and STS
still require separate simulation to avoid real AWS.

## Recover a failed operation

Stop new mutations. Check the original job and confirm that no other operator
or build is working on this stack. From the extracted directory, use the same
Bash variables as above and a verified target session with backend access.
Native commands bypass the runner's STS account check. Confirm the account
independently first. Keep history and exported state private.

```bash
export PATH="$PWD/.runtime/bin:$PATH" PULUMI_HOME="$PWD/.runtime/home"
export PULUMI_BACKEND_URL="$backend" PULUMI_FALLBACK_TO_STATE_SECRETS_MANAGER=true
export AWS_REGION="$region" AWS_DEFAULT_REGION="$region" PULUMI_SKIP_UPDATE_CHECK=true
pulumi -C sqs stack history --stack "$stack"
umask 077
inspection=$(mktemp -d)
pulumi -C sqs stack export --stack "$stack" --file "$inspection/state.json"
```

Compare the deployment with SQS in that account and region. Check the queue
URL, ARN and Purpose tag. A pending operation or an identity mismatch requires
operator reconciliation before proceeding. Keep the checkpoint intact.

* **Stack locked.** A preview may still succeed. Wait for active work to end.
  Only if the lock is confirmed stale and cancellation is authorized, run
  `pulumi -C sqs cancel --stack "$stack"` interactively in the same environment.
  Cancellation can leave inconsistent state. Inspect state and AWS again.
* **Access denied.** Verify session expiry, S3 and KMS access and the SQS
  permissions of the failing role. In particular, creation can succeed before
  `GetQueueAttributes` fails. Pulumi may record `initErrors` and a null ARN.
  After fixing access, confirm the recorded ID is the queue URL for this
  account and name, the output region matches and no operation is pending.
  Review a fresh preview and obtain approval before completing the update, or
  review a destroy preview and explicitly request removal. Do not create
  another queue or initialize another stack.
* **Stack not found.** Check the backend prefix, project, stack and credentials
  against the original job. Reserve `init` for a genuinely new stack.

## License

openci-pulumi is licensed under the [GNU Affero General Public License v3.0 only](LICENSE).
Bundled fonts and icons retain their own licenses in the [console assets](src/openci_pulumi/web/).
