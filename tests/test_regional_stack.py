import os
import unittest

os.environ.setdefault(
    "JSII_RUNTIME_PACKAGE_CACHE_ROOT",
    os.path.expanduser("~/.jsii-package-cache"),
)

import aws_cdk as cdk
from aws_cdk import assertions

from nslookup.regional_stack import RegionalStack


class RegionalStackTests(unittest.TestCase):
    def test_functions_use_python_315_arm64_and_matching_layer(self):
        for region, bucket in (
            ("us-east-1", "packages-use1-lukach-io"),
            ("us-west-2", "packages-usw2-lukach-io"),
        ):
            with self.subTest(region=region):
                app = cdk.App()
                stack = RegionalStack(
                    app, "Regional",
                    env=cdk.Environment(account="123456789012", region=region),
                )
                template = assertions.Template.from_stack(stack)
                for name in ("nslookup", "resolver"):
                    template.has_resource_properties("AWS::Lambda::Function", {
                        "FunctionName": name,
                        "Runtime": "python3.15",
                        "Architectures": ["arm64"],
                    })
                template.has_resource_properties("AWS::Lambda::LayerVersion", {
                    "Content": {
                        "S3Bucket": bucket,
                        "S3Key": "python3.15/dnspython.zip",
                    },
                    "CompatibleRuntimes": ["python3.15"],
                    "CompatibleArchitectures": ["arm64"],
                })


if __name__ == "__main__":
    unittest.main()
