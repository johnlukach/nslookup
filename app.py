#!/usr/bin/env python3
import os

os.environ.setdefault('JSII_RUNTIME_PACKAGE_CACHE_ROOT', os.path.expanduser('~/.jsii-package-cache'))

import aws_cdk as cdk

from nslookup.nslookup_stack import NslookupStack
from nslookup.tables_stack import TablesStack
from nslookup.regional_stack import RegionalStack
from nslookup.runner_stack import RunnerStack

app = cdk.App()

NslookupStack(
    app, 'NslookupStack',
    env = cdk.Environment(
        account = os.getenv('CDK_DEFAULT_ACCOUNT'),
        region = 'us-east-2'
    ),
    synthesizer = cdk.DefaultStackSynthesizer(
        qualifier = 'lukach'
    )
)

RunnerStack(
    app, 'NslookupRunner',
    env=cdk.Environment(account=os.getenv('CDK_DEFAULT_ACCOUNT'), region='us-east-2'),
    synthesizer=cdk.DefaultStackSynthesizer(qualifier='lukach'),
)

tables = TablesStack(
    app, 'NslookupTables',
    env=cdk.Environment(account=os.getenv('CDK_DEFAULT_ACCOUNT'), region='us-east-1'),
    synthesizer=cdk.DefaultStackSynthesizer(qualifier='lukach'),
)

for region in ('us-east-1', 'us-west-2'):
    regional = RegionalStack(
        app, f'Nslookup-{region}',
        env=cdk.Environment(account=os.getenv('CDK_DEFAULT_ACCOUNT'), region=region),
        synthesizer=cdk.DefaultStackSynthesizer(qualifier='lukach'),
    )
    regional.add_stack_dependency(tables)

cdk.Tags.of(app).add('Alias','nslookup')
cdk.Tags.of(app).add('GitHub','https://github.com/johnlukach/nslookup')
cdk.Tags.of(app).add('Org','lukach.io')

app.synth()