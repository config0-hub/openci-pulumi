def run(stackargs):
    if os.environ.get("DESTROY", "").lower() in ("true", "1"):
        raise ValueError("Removal must use pulumi_sqs_destroy")
    stack = newStack(stackargs)
    stack.parse.add_required(
        key="pulumi_action", types="str", choices=["preview", "update", "drift", "destroy-preview"]
    )
    stack.parse.add_optional(key="answer_wait_seconds", types="int")
    stack.parse.add_required(key="pulumi_account", types="str")
    stack.parse.add_required(key="pulumi_backend", types="str")
    stack.parse.add_required(key="pulumi_stack", types="str")
    stack.parse.add_required(key="aws_default_region", types="str")
    stack.parse.add_optional(key="share_dir", default="/var/tmp/share", types="str")
    stack.parse.add_optional(key="build_timeout", default=1200, types="int")
    stack.add_execgroup("config0-hub:::aws::openci-pulumi", "pulumi_worker")
    stack.init_variables()
    stack.init_execgroups()
    stack.verify_variables()
    if not stack.pulumi_backend.startswith("s3://"):
        raise ValueError("Use the persistent tenant S3 backend")

    if stack.pulumi_action == "update":
        submit(stack, "preview")
        stack.add_interactive_order(
            message=(
                f"Review the preview order log for {stack.pulumi_stack} "
                f"in {stack.pulumi_account} / {stack.aws_default_region}. "
                "Approve a native Pulumi update or deny to stop."
            ),
            timeout=stack.answer_wait_seconds,
        )
        submit(stack, "up")
    elif stack.pulumi_action in ("preview", "drift", "destroy-preview"):
        submit(stack, stack.pulumi_action)
    else:
        raise ValueError("Unsupported Pulumi action")
    return stack.get_results()
