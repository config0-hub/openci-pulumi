# openci-pulumi runs Python Pulumi projects on AWS

The header's `just update` refers only to the llm-config-setup kit. In openci-tf it deploys.
Use the [local compose instructions](.shared-llm/this_repo/README.md) to regenerate these files.

The [hosted GitOps setup](docs/HOSTED.md#prepare-the-demo) needs an existing aws-execution-engine.
Use `openci-pulumi-pipeline` to trace GitHub PR commands through `src/openci_pulumi/hosted/`.
The local CLI in `src/openci_pulumi/cli.py` and the [Config0 trial](docs/CONFIG0.md) are separate.
Preview runs Python. Apply and destroy run native Pulumi mutations without a saved plan.
Get explicit user approval for live actions, cloud access and Git pushes.

On Linux x86_64, activate a Python 3.13 venv and run `python -m pip install -r requirements-dev.txt`.
Use `make check` for the wheel and fast tests, or `make ci` to include simulated lifecycles.
Neither needs cloud credentials. See [README](README.md#build-and-test-without-cloud-credentials) for downloads and disk space.
