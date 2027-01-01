# Verification and handoff

## Offline evidence

`make ci` builds the wheel from the source distribution. Tests import the installed
wheel. The lifecycle extracts the actual source zip twice, runs the launcher
using the authored preview environment through the three srcfile shell steps,
and exercises fresh projects against the same simulated S3 backend. No AWS or
Pulumi Cloud login is needed. Tool versions are openci-pulumi 0.1.0, Python 3.13,
Pulumi CLI and Python 3.225.1, AWS provider and Python 7.20.0, Moto 5.1.22.

Observed on Linux x86_64 with `--non-interactive --stack fixture --json`:

| Native command | Observed behavior and interpretation |
| --- | --- |
| `preview` | One document with `steps`, `duration` and `changeSummary`. Initial create included both the stack and the queue. A later unchanged preview reported two same and could omit the unchanged queue step |
| `up --yes --skip-preview` | One JSON event per line. A completed non-preview `summaryEvent` had `maybeCorrupt=false` and `resourceChanges`. The normal stream ended in `cancelEvent`. A second update returned the same queue URL |
| `refresh --preview-only` | Both clean and changed exited zero. The clean summary was `{"same":2}` even though steps said `refresh`. Changing Purpose yielded `{"same":1,"update":1}`. Denying GetQueueAttributes failed. The S3 checkpoint bytes and edited tag were unchanged |
| `destroy --preview-only` | One preview document. Two deletes included the stack. The queue still existed |
| `destroy --yes --skip-preview` | Mutation event stream. SQS no longer found the queue. The deployment no longer contained a managed resource |

Using `up --yes --json` without skipping the preview produced a preview document
followed by the event stream. The runner uses the event-only form after the
separate review. It rejects a failed command, error event, corrupt or missing
summary. On an empty deployment the pinned CLI can omit both steps and summary
for refresh and destroy previews. That shape is accepted only with a duration
and a separate empty inventory. The v3 stack export itself omits `resources`
after removal. This inventory, excluding root and provider, supplies the count
markers. Native change totals are unsuitable for that count.

The simulator recorded KMS decryption and S3 lock writes and deletes. Without
the explicit state secrets-manager fallback, the new working directory asked
for a passphrase. With fallback it recovered the KMS configuration. A denied
Decrypt failed the preview. The order tests exercise the packaged workflow code
with a stand-in for `newWorkflow` and simulate stop-on-denial and stop-on-failure.
The engine result envelopes in the tests are fixtures.

The recovery cases deny `GetQueueAttributes` after `CreateQueue`. Pulumi
records the URL, region, initialization errors and a null ARN. After access
returns, preview proposes an update. The tests exercise explicit removal
from this partial state and, separately, completing the update before removal.
Each scenario checks for one creation and one deletion. A wrong-region
destroy fails before deletion. A simulated lock blocks an update and remains
in place. A denied creation fails without a second request. The normal
update test also checks that an externally edited tag stays edited and fails
verification even after a no-change preview.

The offline authoring tests inspect both packaged `run.py` members with Python's
AST before exercising the order logic. They check the placement and literal
values of declarations, initialization order, the worker binding and the
example's update budget. CI needs no Jiffy checkout. Separately, an isolated
copy of Jiffy `2f6195719c` accepted both stacks through `introspect_stack`,
discovered all nine archive members, parsed the source-file action and read
the 4800-second run limit from the v2 example.

## Hosted verification

`make check` imports handlers in isolation from the extracted Lambda ZIP, checks
the nested worker against the standalone artifact and checks wheel, source
distribution, authored assets, examples, deployment files and exclusions.
It runs Ruff, cfn-lint and the simulated controller tests against the installed
package. The tests sign issue comments over the raw payload, emulate GitHub
contents at the PR SHA, reviews and permissions, and drive fresh controller
invocations in workflow order. They use Moto for the registry and engine
buckets. Both the eight-field init request and the named Standard mutation
request are checked. The harness submits every folder before supplying
results. GitHub and the engine transports are simulated.

The installed hosted test executes the decoded shell command from each
generated job ZIP. It uses the packaged SOPS binary with loopback KMS,
short-lived simulated STS sessions, two freshly initialized backend prefixes
and the pinned real Pulumi toolchain. It checks the queue and parameter
independently after each mutation. It also checks secret output exclusion,
the report inventories, clean drift, an external tag change, fresh previews
and reverse deletion with separate native lock paths. The recorded traffic
includes S3 lock writes on preview-only refresh and destroy and the SSM
provider's `DescribeParameters` read. The demo role confines inspection
writes to lock objects and the test rejects writes elsewhere in state.

Fault tests cover invalid signatures and callers, replay, fork and head
changes, revoked gates or review, changed pipelines and programs, expired
evidence, replaced state, interrupted grace, missing markers, partial reads,
failed publication, lost terminal writes, ambiguous starts and lock ownership.
Result tests drive the signed comment through to the PR reply. They cover outcomes,
order, truncation, the size limit, rejected confirmations, failed siblings, busy
targets, older commits, progress edits and the unmerged apply notice. Comment tests follow
one comment from request to result, including a deleted comment, a request from an older
version, lost edits, failed registry reads and an interrupted run. They also cover commit statuses, a
token without that permission, lost answers, folder names that differ only by case, two comments with one
confirmation, closed gates and retired skip notices with refused edits. They let previews of one folder
overlap while a status, a progress edit or a notice is on its way, after normal and interrupted runs.
A busy refusal meets failed, incomplete, interrupted and denied previews in both orders. Registry writes
at the DynamoDB limit cover 50 notices with 20 of the longest folder names, a full row and edits that run
out of time.
Recovery tests cover applies that failed early, partly or without an answer, unreadable apply history,
lost lock races, closed pipeline gates and interrupted runs. Automatic preview tests sign `opened` and `synchronize` events
and follow them through ingress, registry, the sealed job and the PR result. They
cover the missing setting, forks, other senders, repeated and outdated deliveries, pushes within one second, a
head or base branch that moves at each stage or moves and returns, overlapping skip notices, renamed and
removed projects, PRs of up to 3,000 files, interrupted reads, incomplete comparisons and trees
and the unchanged gates. Chrome checks cover the console at desktop and phone size, by
keyboard and in both themes. No live GitHub delivery has been tested for these events.

The template tests inspect ingress authorization, Map concurrency, error
handling and role separation. These tests don't emulate AWS IAM evaluation,
API Gateway signature validation, real Step Functions scheduling or GitHub
delivery. See [hosted prerequisites and recovery](HOSTED.md).

## Checks still open

Only with separate authorization and coordination with CON-172, use tenant
`570017720022` in `ap-northeast-1`. Verify the [credential prerequisites](CONFIG0.md)
first. No live story, deployment or cleanup is implied by the simulator.

- [ ] Confirm approved inspection and mutation bindings, bucket isolation, locks,
      actual KMS and SQS permissions, build image, download access and time budgets.
- [ ] Scan the authored assets, validate the v2 scenario and run applicable Jiffy
      task and feature checks in the platform change. Verify the real publisher,
      SOPS, engine completion, log visibility and order dependencies.
- [ ] Preview and deny. Check AWS for absence. Preview again and approve. Verify
      one queue, URL and tag, then repeat preview from another build.
- [ ] Verify clean drift, deliberately change the tag, observe drift without repair
      and exercise a denied read. Check state independently.
- [ ] Preview deletion, verify presence, explicitly remove, check both count lines,
      zero managed resources and absence in AWS. Record the run IDs, exact artifact
      and revisions, expected and observed results and remaining backend artifacts.
