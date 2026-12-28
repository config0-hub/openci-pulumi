# OpenCI-Pulumi

This trial runs one Python Pulumi project, `openci-sqs`, in one AWS account. It manages
the standard queue `openci-pulumi-<stack>` with `Purpose=openci-pulumi-test` and
exports `queueUrl`. Use a dedicated stack and reserve its queue name in the account
and region. Pulumi owns updates, locking and state. No Pulumi Cloud account is needed.

The [Config0 guide](docs/CONFIG0.md) covers the CodeBuild source, authored orders,
result handling and removal. **Live use is pending.** The inspected Jiffy path
does not select a read-only target session per operation. Resolve that permission
gap before running the example in Config0.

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
`dist/config0-assets.zip`. `make check` also installs the wheel into the active
environment, lints and runs the fast tests. `make ci` adds the installed lifecycle.
The GitHub Actions workflow runs the same target and retains the four artifacts.

Builds and cache preparation download from Python package indexes and
`get.pulumi.com/releases`. The lifecycle itself uses a local wheel directory,
verified cached binaries, dummy credentials, loopback Moto and a rejecting proxy
for nonlocal CLI traffic. It uses the real CLI, Python SDK and provider against
simulated STS, S3, KMS and SQS. It tests a second installation, duplicate init,
KMS denial, previews, repeat update, tag drift, a denied read, unchanged checkpoint,
destroy and lock traffic. Order tests simulate the Config0 runtime and its decision
handling. See [verification notes](docs/VERIFICATION.md).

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

`bootstrap.py` installs the included OpenCI-Pulumi wheel and exact Python pins in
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
target=(--account 570017720022 --region ap-northeast-1 --stack con-173
        --backend 's3://replace-with-tenant-bucket/openci-pulumi?region=ap-northeast-1&awssdk=v2')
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
