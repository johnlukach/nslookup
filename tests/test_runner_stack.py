import os
import unittest

os.environ.setdefault(
    "JSII_RUNTIME_PACKAGE_CACHE_ROOT",
    os.path.expanduser("~/.jsii-package-cache"),
)

import aws_cdk as cdk
from aws_cdk import assertions

from nslookup.runner_stack import RunnerStack


class RunnerStackTests(unittest.TestCase):
    def test_runner_uses_github_connection_and_workflow_job_webhook(self):
        app = cdk.App()
        stack = RunnerStack(
            app, "Runner",
            env=cdk.Environment(account="123456789012", region="us-east-2"),
        )
        template = assertions.Template.from_stack(stack)
        template.has_resource_properties("AWS::CodeBuild::Project", {
            "Name": "nslookup",
            "Source": {
                "Type": "GITHUB",
                "Location": "https://github.com/johnlukach/nslookup.git",
                "Auth": {
                    "Type": "CODECONNECTIONS",
                    "Resource": {"Ref": "GitHubConnectionArn"},
                },
            },
            "Triggers": {
                "Webhook": True,
                "FilterGroups": [[{"Type": "EVENT", "Pattern": "WORKFLOW_JOB_QUEUED"}]],
            },
        })


if __name__ == "__main__":
    unittest.main()
