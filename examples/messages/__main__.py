import pulumi
import pulumi_aws as aws

inbox = aws.sqs.Queue("inbox", name="openci-pulumi-messages", tags={"Purpose": "demo"})
pulumi.export("inbox", inbox.url)
