"""AWS CDK infrastructure assertion tests."""

from __future__ import annotations

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template
from stacks.nfc_control_stack import NfcControlStack


def test_cdk_stack_synthesizes_expected_resources() -> None:
    app = cdk.App()
    stack = NfcControlStack(
        app,
        "TestNfcControlStack",
        domain_name="nfc.example.com",
        hosted_zone_name="example.com",
        hosted_zone_id="Z1234567890ABC",
        enable_custom_domain=True,
        ssm_prefix="/bgstats-nfc",
        allow_source_fallback=True,
        env=cdk.Environment(account="123456789012", region="us-east-1"),
    )
    template = Template.from_stack(stack)

    # DynamoDB table with GSI1, TTL, Stream, and PITR
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "BillingMode": "PAY_PER_REQUEST",
            "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True},
            "StreamSpecification": {"StreamViewType": "NEW_AND_OLD_IMAGES"},
            "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
            "GlobalSecondaryIndexes": Match.array_with([Match.object_like({"IndexName": "GSI1"})]),
        },
    )

    # Web + Sheets + TitleWorker Lambdas running Python 3.12
    template.resource_count_is("AWS::Lambda::Function", 3)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Handler": "bgstats_nfc.handlers.web_handler.handler",
            "Timeout": 29,
            "Environment": {
                "Variables": Match.object_like(
                    {
                        "BASE_URL": "https://nfc.example.com",
                        "SSM_PREFIX": "/bgstats-nfc",
                        "SHELF_MODE_TIMEOUT_SECONDS": "300",
                        "AI_TITLES_ENABLED": "true",
                        "TITLE_WORKER_FUNCTION_NAME": Match.any_value(),
                    }
                )
            },
        },
    )
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Handler": "bgstats_nfc.handlers.title_worker_handler.handler",
            "Timeout": 90,
            "Environment": {
                "Variables": Match.object_like(
                    {
                        "AI_TITLES_ENABLED": "true",
                    }
                )
            },
        },
    )
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Handler": "bgstats_nfc.handlers.stream_handler.handler",
        },
    )

    # Stream EventSourceMapping + SQS DLQ
    template.resource_count_is("AWS::SQS::Queue", 1)
    template.has_resource_properties(
        "AWS::Lambda::EventSourceMapping",
        {
            "BatchSize": 25,
            "BisectBatchOnFunctionError": True,
            "MaximumRetryAttempts": 3,
            "StartingPosition": "LATEST",
        },
    )

    # SSM least-privilege policy
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {
                                "Action": ["ssm:GetParameter", "ssm:GetParameters"],
                                "Effect": "Allow",
                            }
                        )
                    ]
                )
            }
        },
    )

    # No IAM policy grants bedrock:InvokeModel
    policies = template.find_resources("AWS::IAM::Policy")
    for policy in policies.values():
        statements = policy["Properties"]["PolicyDocument"]["Statement"]
        for stmt in statements:
            action = stmt.get("Action")
            if isinstance(action, str):
                assert action != "bedrock:InvokeModel"
            elif isinstance(action, list):
                assert "bedrock:InvokeModel" not in action

    # HTTP API + ACM Certificate + API Gateway Custom Domain + Route53 A Record
    template.resource_count_is("AWS::ApiGatewayV2::Api", 1)
    template.has_resource_properties(
        "AWS::CertificateManager::Certificate",
        {"DomainName": "nfc.example.com"},
    )
    template.has_resource_properties(
        "AWS::ApiGatewayV2::DomainName",
        {"DomainName": "nfc.example.com"},
    )
    template.has_resource_properties(
        "AWS::Route53::RecordSet",
        {"Name": "nfc.example.com.", "Type": "A"},
    )


def test_cdk_stack_requires_domain_when_custom_domain_enabled() -> None:
    app = cdk.App()
    with pytest.raises(ValueError, match="domain_name and hosted_zone_name"):
        NfcControlStack(
            app,
            "TestMissingDomainStack",
            enable_custom_domain=True,
            allow_source_fallback=True,
            env=cdk.Environment(account="123456789012", region="us-east-1"),
        )


def test_cdk_stack_without_custom_domain_synthesizes_cleanly() -> None:
    app = cdk.App()
    stack = NfcControlStack(
        app,
        "TestNoDomainStack",
        enable_custom_domain=False,
        allow_source_fallback=True,
        env=cdk.Environment(account="123456789012", region="us-east-1"),
    )
    template = Template.from_stack(stack)
    template.resource_count_is("AWS::ApiGatewayV2::Api", 1)
    template.resource_count_is("AWS::CertificateManager::Certificate", 0)
    template.resource_count_is("AWS::ApiGatewayV2::DomainName", 0)
    template.resource_count_is("AWS::Route53::RecordSet", 0)


def test_cdk_stack_with_ai_titles_disabled() -> None:
    app = cdk.App()
    stack = NfcControlStack(
        app,
        "TestNoAiTitlesStack",
        enable_custom_domain=False,
        enable_ai_titles=False,
        allow_source_fallback=True,
        env=cdk.Environment(account="123456789012", region="us-east-1"),
    )
    template = Template.from_stack(stack)
    template.resource_count_is("AWS::Lambda::Function", 2)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Handler": "bgstats_nfc.handlers.web_handler.handler",
            "Environment": {
                "Variables": Match.object_like({"AI_TITLES_ENABLED": "false"}),
            },
        },
    )
    policies = template.find_resources("AWS::IAM::Policy")
    for policy in policies.values():
        statements = policy["Properties"]["PolicyDocument"]["Statement"]
        for stmt in statements:
            action = stmt.get("Action")
            if isinstance(action, str):
                assert action != "bedrock:InvokeModel"
            elif isinstance(action, list):
                assert "bedrock:InvokeModel" not in action
