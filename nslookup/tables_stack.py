from aws_cdk import (
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_ssm as ssm,
)
from constructs import Construct


class TablesStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        accounts = [
            ssm.StringParameter.value_for_string_parameter(self, "/account/agent"),
            ssm.StringParameter.value_for_string_parameter(self, "/account/beta"),
        ]
        bootstrap_tables = self.node.try_get_context("bootstrap_tables") == "true"

        for name in ("nslookup", "history"):
            def policy(region):
                return iam.PolicyDocument(statements=[
                    iam.PolicyStatement(
                        principals=[iam.AccountPrincipal(account) for account in accounts],
                        actions=["dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query"],
                        resources=[f"arn:{self.partition}:dynamodb:{region}:{self.account}:table/{name}"],
                    )
                ])

            dynamodb.TableV2(
                self, name,
                table_name=name,
                partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
                sort_key=(
                    dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING)
                    if name == "history" else None
                ),
                billing=dynamodb.Billing.on_demand(),
                resource_policy=None if bootstrap_tables else policy("us-east-1"),
                replicas=[dynamodb.ReplicaTableProps(
                    region="us-west-2",
                    resource_policy=None if bootstrap_tables else policy("us-west-2"),
                    deletion_protection=True,
                )],
                deletion_protection=True,
                removal_policy=RemovalPolicy.RETAIN,
            )
