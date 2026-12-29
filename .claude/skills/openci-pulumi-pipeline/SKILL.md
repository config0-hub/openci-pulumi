---
name: openci-pulumi-pipeline
description: Trace plans, drift, approvals and destroy order in the hosted openci-pulumi pipeline and its tests.
---

# Trace the openci-pulumi demo

Start with `docs/HOSTED.md` under “Prepare the demo”. Hosted GitOps needs an existing
aws-execution-engine. The local CLI and Config0 SQS trial have a separate workflow.
Use the tests to follow PR commands through `src/openci_pulumi/hosted/`.

1. **Plan.** Trace the PR comment `pulumi plan pipeline demo` through `ingress.py` and
   `github.py` to `.openci_pulumi/pipelines/demo.yaml` at the PR head. In `workflow.py`,
   follow `prepare` through `submit` and `poll`. Reads run together. Check the separate
   S3 prefixes for messages and settings in `infra/registration.example.json`.
2. **Drift.** Compare `evidence.py` with `worker.py`. Plan runs `pulumi preview` against
   recorded state. Drift runs `pulumi refresh --preview-only` against AWS. A successful
   check can report drift without fixing it. Preview can execute Python.
3. **Approval.** In `gates.py`, check that the latest full PR preview succeeded and
   the account, target and folder allow the action. API reads cannot authorize changes.
   By default `github.py` requires a registered reviewer other than the author
   to approve the current head.
   Follow the single-use confirmation and the checks after the grace period in `workflow.py`.
4. **Apply and destroy.** `worker.py` checks the state digest before native `up` or
   `destroy`. There is no saved plan. Apply runs on `messages` then `settings`, one folder
   per confirmation. Destroy needs `pulumi plan --destroy pipeline demo` and reverses
   that order. For both actions, the next step needs a fresh full preview that starts
   in a later second than the last successful confirmation. Never retry an uncertain mutation.

With the README prerequisites, `make check` covers approval, order and fresh previews in
`tests/test_hosted.py`. `make ci` adds simulated drift and deletion in `tests/test_hosted_lifecycle.py`.
