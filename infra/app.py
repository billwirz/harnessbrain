#!/usr/bin/env python3
"""
infra/app.py — CDK app entry point.

Deploy:
  cdk deploy --app "python3 infra/app.py" StorageStack
  cdk deploy --app "python3 infra/app.py" ApiStack
"""

import aws_cdk as cdk
from stacks.api_stack import ApiStack
from stacks.storage_stack import StorageStack

app = cdk.App()

env = cdk.Environment(
    account=app.node.try_get_context("account"),
    region=app.node.try_get_context("region") or "us-east-1",
)

storage = StorageStack(app, "StorageStack", env=env)
ApiStack(app, "ApiStack", env=env, storage=storage)

app.synth()
