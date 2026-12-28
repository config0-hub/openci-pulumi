def run(stackargs):
    if os.environ.get("DESTROY", "").lower() not in ("true", "1"):
        raise ValueError("pulumi_sqs_destroy requires an explicit removal")
    os.environ["METHOD"] = "destroy"
    stack = newStack(stackargs)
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

    submit(stack, "destroy")
    return stack.get_results()
