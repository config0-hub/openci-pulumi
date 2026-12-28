def run(workflowargs):
    if os.environ.get("DESTROY", "").lower() in ("true", "1"):
        raise ValueError("Removal must use pulumi_sqs_destroy")
    workflow = newWorkflow(workflowargs)
    workflow.parse.add_required(
        key="pulumi_action", types="str", choices=["preview", "update", "drift", "destroy-preview"]
    )
    workflow.parse.add_optional(key="answer_wait_seconds", types="int")
    workflow.parse.add_required(key="pulumi_account", types="str")
    workflow.parse.add_required(key="pulumi_backend", types="str")
    workflow.parse.add_required(key="pulumi_stack", types="str")
    workflow.parse.add_required(key="aws_default_region", types="str")
    workflow.parse.add_optional(key="share_dir", default="/var/tmp/share", types="str")
    workflow.parse.add_optional(key="build_timeout", default=1200, types="int")
    workflow.add_execgroup("config0-hub:::aws::openci-pulumi", "pulumi_worker")
    workflow.init_variables()
    workflow.init_execgroups()
    workflow.verify_variables()
    if not workflow.pulumi_backend.startswith("s3://"):
        raise ValueError("Use the persistent tenant S3 backend")

    if workflow.pulumi_action == "update":
        submit(workflow, "preview")
        workflow.add_interactive_order(
            message=(
                f"Review the preview order log for {workflow.pulumi_stack} "
                f"in {workflow.pulumi_account} / {workflow.aws_default_region}. "
                "Approve a native Pulumi update or deny to stop."
            ),
            timeout=workflow.answer_wait_seconds,
        )
        submit(workflow, "up")
    elif workflow.pulumi_action in ("preview", "drift", "destroy-preview"):
        submit(workflow, workflow.pulumi_action)
    else:
        raise ValueError("Unsupported Pulumi action")
    return workflow.get_results()
