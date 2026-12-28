def run(stackargs):
    if os.environ.get("DESTROY", "").lower() in ("true", "1"):
        raise ValueError("Removal must use pulumi_sqs_destroy")
    stack = newStack(stackargs)
    stack.parse.add_required(
        key="pulumi_action", types="str", choices=["preview", "update", "drift", "destroy-preview"]
    )
    stack.parse.add_optional(key="answer_wait_seconds", types="int")
    configure(stack)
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
