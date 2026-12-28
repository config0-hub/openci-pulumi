def run(stackargs):
    if os.environ.get("DESTROY", "").lower() not in ("true", "1"):
        raise ValueError("pulumi_sqs_destroy requires an explicit removal")
    os.environ["METHOD"] = "destroy"
    stack = newStack(stackargs)
    configure(stack)
    submit(stack, "destroy")
    return stack.get_results()
