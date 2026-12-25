from aws_cdk import (
    CfnParameter,
    Stack,
    aws_codebuild as codebuild,
    aws_iam as iam,
)
from constructs import Construct


class RunnerStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        connection = CfnParameter(
            self, "GitHubConnectionArn",
            type="String",
            description="ARN of the existing GitHub CodeConnections connection",
        )
        role = iam.Role(
            self, "GitHubRunnerRole",
            assumed_by=iam.ServicePrincipal("codebuild.amazonaws.com"),
            inline_policies={
                "Connection": iam.PolicyDocument(statements=[
                    iam.PolicyStatement(
                        actions=[
                            "codeconnections:GetConnection",
                            "codeconnections:GetConnectionToken",
                            "codeconnections:UseConnection",
                        ],
                        resources=[connection.value_as_string],
                    )
                ])
            },
        )
        runner = codebuild.Project(
            self, "GitHubRunner",
            project_name="nslookup",
            role=role,
            source=codebuild.Source.git_hub(
                owner="johnlukach",
                repo="nslookup",
                webhook=True,
                report_build_status=False,
                webhook_filters=[
                    codebuild.FilterGroup.in_event_of(codebuild.EventAction.WORKFLOW_JOB_QUEUED)
                ],
            ),
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
            ),
        )
        project = runner.node.default_child
        assert isinstance(project, codebuild.CfnProject)
        project.add_property_override("Source.Auth", {
            "Type": "CODECONNECTIONS",
            "Resource": connection.value_as_string,
        })
