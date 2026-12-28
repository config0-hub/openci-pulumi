import pulumi
import pulumi_aws as aws

queue = aws.sqs.Queue(
    "trial",
    name=f"openci-pulumi-{pulumi.get_stack()}",
    tags={"Purpose": "openci-pulumi-test"},
)
pulumi.export("queueUrl", queue.url)
