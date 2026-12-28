import pulumi
import pulumi_aws as aws

mode = aws.ssm.Parameter("mode", name="/openci-pulumi/settings", type="String", value="demo")
pulumi.export("mode", mode.name)
