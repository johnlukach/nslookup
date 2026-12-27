import datetime

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_lambda_event_sources as event_sources,
    aws_logs as logs,
    aws_s3 as s3,
    aws_sqs as sqs,
    aws_ssm as ssm,
)
from constructs import Construct


class RegionalStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        region_code = {"us-east-1": "use1", "us-west-2": "usw2"}[self.region]
        bucket = s3.Bucket.from_bucket_name(
            self, "packages", f"packages-{region_code}-lukach-io"
        )
        dns_layer = lambda_.LayerVersion(
            self, "dnspython",
            layer_version_name="dnspython",
            description=(
                "dnspython with DNS-over-HTTPS dependencies "
                f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d}"
            ),
            code=lambda_.Code.from_bucket(bucket, "python3.15/dnspython.zip"),
            compatible_architectures=[lambda_.Architecture.ARM_64],
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_15],
        )
        dlq = sqs.Queue(
            self, "dlq",
            queue_name="nslookup-dlq",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
        )
        queue = sqs.Queue(
            self, "queue",
            queue_name="nslookup",
            max_message_size_bytes=1048576,
            visibility_timeout=Duration.seconds(1080),
            retention_period=Duration.days(4),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=5),
        )
        current = dynamodb.Table.from_table_name(self, "current", "nslookup")
        history = dynamodb.Table.from_table_name(self, "history", "history")
        code = lambda_.Code.from_asset("lambda")
        common = dict(
            runtime=lambda_.Runtime.PYTHON_3_15,
            architecture=lambda_.Architecture.ARM_64,
            code=code,
            memory_size=256,
        )
        submitter = lambda_.Function(
            self, "nslookup",
            function_name="nslookup",
            handler="submitter.handler",
            timeout=Duration.seconds(90),
            environment={"TABLE_NAME": "nslookup", "QUEUE_URL": queue.queue_url},
            **common,
        )
        resolver = lambda_.Function(
            self, "resolver",
            function_name="resolver",
            handler="resolver.handler",
            timeout=Duration.seconds(180),
            environment={"TABLE_NAME": "nslookup", "HISTORY_TABLE_NAME": "history"},
            layers=[dns_layer],
            **common,
        )
        submitter.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:BatchGetItem"],
            resources=[current.table_arn],
        ))
        queue.grant_send_messages(submitter)
        resolver.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:PutItem"],
            resources=[current.table_arn, history.table_arn],
        ))
        resolver.add_event_source(event_sources.SqsEventSource(
            queue,
            batch_size=5,
            report_batch_item_failures=True,
            max_concurrency=20,
        ))
        for name in ("nslookup", "resolver"):
            logs.LogGroup(
                self, f"{name}-logs",
                log_group_name=f"/aws/lambda/{name}",
                retention=logs.RetentionDays.ONE_WEEK,
                removal_policy=RemovalPolicy.RETAIN,
            )
        for account_name in ("agent", "beta"):
            account = ssm.StringParameter.value_for_string_parameter(
                self, f"/account/{account_name}"
            )
            submitter.add_permission(
                f"invoke-{account_name}",
                principal=iam.AccountPrincipal(account),
                action="lambda:InvokeFunction",
            )
