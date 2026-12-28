def run(workflowargs):
    if os.environ.get("DESTROY", "").lower() not in ("true", "1"):
        raise ValueError("pulumi_sqs_destroy requires an explicit removal")
    os.environ["METHOD"] = "destroy"
    workflow = newWorkflow(workflowargs)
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

    submit(workflow, "destroy")
    return workflow.get_results()
