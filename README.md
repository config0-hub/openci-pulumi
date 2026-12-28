# OpenCI-Pulumi

Terraform remains the first priority. This note explores Pulumi as an optional sibling to OpenCI-TF and OpenCI-CF. No product or implementation exists yet.

## Proposed first test

Use Python to create one AWS SQS queue tagged `Purpose=openci-pulumi-test`. Preview the change, approve it, apply it and verify the queue and tag in AWS. Change the tag manually to test drift detection. Finish with an explicit destroy and verify removal.

An authored Config0 stack would use the existing `config0-hub:::aws::codebuild-srcfile` execution group action to run a separate package in CodeBuild through the generic AWS engine. This path requires no core or engine redesign.

The package would pin the Pulumi CLI and AWS provider and install pinned Python dependencies in an isolated environment. It would keep state in the tenant’s self-managed S3 backend, store plans separately and use AWS KMS for secrets. The test must show that separate builds select the same Pulumi stack and that each role has the required SQS, S3 and KMS permissions.

| Action | Example CLI fragments | Expected result |
| --- | --- | --- |
| Preview | `pulumi preview --save-plan plan.json` | Review one queue creation. Preview runs code, so use read-only credentials for the target account. |
| Apply | `pulumi up --plan plan.json --yes` | Verify the queue URL and tag in AWS. |
| Check drift manually | `pulumi refresh --preview-only` | Report clean before the tag edit and drift afterward. Report a failed check as an error. Leave drift unrepaired. |
| Destroy | `pulumi destroy --preview-only` then `pulumi destroy --yes` | Review the deletion before explicitly invoking `destroy.stack_name` to run the second command. Verify AWS reports the queue missing and Pulumi state no longer lists it. |

Use the existing `stack.add_interactive_order` between preview and apply. Bind approval to the source revision, inputs, stack identity and plan digest. Verify all four before applying.

Pulumi’s experimental [update plans](https://www.pulumi.com/docs/iac/operations/stack-management/update-plans/) constrain a rerun of the program. A mismatch can halt the update after some changes have applied. Destroy has no saved-plan guarantee. After an interruption, inspect state and AWS before retrying.

The test avoids Replay because it could skip generic execution. It assumes no built-in PR commands, scheduled [drift checks](https://www.pulumi.com/docs/iac/operations/stack-management/drift/) or destroy action on the Resources page.

## Related approaches

[Spacelift](https://docs.spacelift.io/vendors/pulumi/python) documents how to select a Pulumi backend for Python. [env0](https://docs.envzero.com/guides/admin-guide/templates/pulumi) documents preview, up and destroy with a custom S3 backend.
