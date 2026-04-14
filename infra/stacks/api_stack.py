from aws_cdk import (
    Duration,
    Stack,
)
from aws_cdk import (
    aws_apigateway as apigw,
)
from aws_cdk import (
    aws_lambda as lambda_,
)
from aws_cdk import (
    aws_logs as logs,
)
from constructs import Construct


class ApiStack(Stack):
    def __init__(self, scope: Construct, id: str, storage, **kwargs):
        super().__init__(scope, id, **kwargs)

        # Lambda wrapping the Flask webhook (via Mangum ASGI adapter)
        webhook_fn = lambda_.Function(
            self,
            "WebhookFn",
            runtime=lambda_.Runtime.PYTHON_3_11,
            handler="bridge.webhook.handler",
            code=lambda_.Code.from_asset(
                ".",
                exclude=[".git", "infra", "tests", "__pycache__", "*.pyc"],
            ),
            timeout=Duration.seconds(30),
            memory_size=512,
            environment={
                "PHASE": "1",
                "APPROVAL_TIMEOUT_SECONDS": "1800",
                "AGENTS_CONFIG": "config/agents.yaml",
                "STATE_TABLE": storage.state_table.table_name,
                "ARTIFACTS_BUCKET": storage.artifacts_bucket.bucket_name,
            },
            log_retention=logs.RetentionDays.ONE_MONTH,
        )

        storage.state_table.grant_read_write_data(webhook_fn)
        storage.artifacts_bucket.grant_read_write(webhook_fn)

        api = apigw.RestApi(
            self,
            "WebhookApi",
            rest_api_name="agent-bridge-api",
            description="WhatsApp webhook receiver for the agent coding pyramid",
        )

        webhook_resource = api.root.add_resource("webhook")
        integration = apigw.LambdaIntegration(webhook_fn)
        webhook_resource.add_method("POST", integration)
        webhook_resource.add_method("GET", integration)

        health_resource = api.root.add_resource("health")
        health_resource.add_method("GET", integration)

        self.api_url = api.url
