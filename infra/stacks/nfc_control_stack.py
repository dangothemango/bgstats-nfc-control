"""CDK Stack for BG Stats NFC Control."""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_apigatewayv2_integrations as apigwv2_integrations
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as lambda_event_sources
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as route53_targets
from aws_cdk import aws_sqs as sqs
from constructs import Construct

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class NfcControlStack(cdk.Stack):
    """Single-table DynamoDB, FastAPI/Mangum Lambda, Sheets Stream Sync, and HTTP API."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        domain_name: str | None = None,
        hosted_zone_name: str | None = None,
        hosted_zone_id: str | None = None,
        enable_custom_domain: bool = True,
        ssm_prefix: str = "/bgstats-nfc",
        shelf_mode_timeout_seconds: int = 300,
        enable_ai_titles: bool = True,
        code_asset_path: str | None = None,
        allow_source_fallback: bool = False,
        **kwargs: object,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)  # type: ignore[arg-type]

        if enable_custom_domain and (not domain_name or not hosted_zone_name):
            raise ValueError(
                "domain_name and hosted_zone_name are required when enable_custom_domain is True."
            )

        resolved_code_path = self._resolve_code_path(
            code_asset_path=code_asset_path,
            allow_source_fallback=allow_source_fallback,
        )
        lambda_code = lambda_.Code.from_asset(resolved_code_path)

        # ------------------------------------------------------------------
        # DynamoDB Single-Table + Stream
        # ------------------------------------------------------------------
        table = ddb.Table(
            self,
            "NfcControlTable",
            partition_key=ddb.Attribute(name="PK", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="SK", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",
            stream=ddb.StreamViewType.NEW_AND_OLD_IMAGES,
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        table.add_global_secondary_index(
            index_name="GSI1",
            partition_key=ddb.Attribute(name="GSI1PK", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="GSI1SK", type=ddb.AttributeType.STRING),
            projection_type=ddb.ProjectionType.ALL,
        )

        # ------------------------------------------------------------------
        # Web / API Lambda (FastAPI + Mangum)
        # ------------------------------------------------------------------
        base_url = f"https://{domain_name}" if enable_custom_domain else "https://localhost"
        web_fn = lambda_.Function(
            self,
            "WebFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="bgstats_nfc.handlers.web_handler.handler",
            code=lambda_code,
            memory_size=512,
            timeout=cdk.Duration.seconds(29),
            environment={
                "TABLE_NAME": table.table_name,
                "SSM_PREFIX": ssm_prefix,
                "BASE_URL": base_url,
                "SHELF_MODE_TIMEOUT_SECONDS": str(shelf_mode_timeout_seconds),
                "AI_TITLES_ENABLED": "true" if enable_ai_titles else "false",
            },
        )
        table.grant_read_write_data(web_fn)

        # ------------------------------------------------------------------
        # DynamoDB Stream -> Google Sheets Sync Lambda + DLQ
        # ------------------------------------------------------------------
        sheets_dlq = sqs.Queue(
            self,
            "SheetsSyncDlq",
            retention_period=cdk.Duration.days(14),
        )
        sheets_fn = lambda_.Function(
            self,
            "SheetsSyncFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="bgstats_nfc.handlers.stream_handler.handler",
            code=lambda_code,
            memory_size=256,
            timeout=cdk.Duration.seconds(30),
            environment={
                "TABLE_NAME": table.table_name,
                "SSM_PREFIX": ssm_prefix,
            },
        )
        table.grant_read_data(sheets_fn)
        sheets_fn.add_event_source(
            lambda_event_sources.DynamoEventSource(
                table,
                starting_position=lambda_.StartingPosition.LATEST,
                batch_size=25,
                max_batching_window=cdk.Duration.seconds(3),
                bisect_batch_on_error=True,
                retry_attempts=3,
                on_failure=lambda_event_sources.SqsDlq(sheets_dlq),
            )
        )

        # ------------------------------------------------------------------
        # Least-Privilege SSM Parameter Store Read Access
        # ------------------------------------------------------------------
        clean_prefix = ssm_prefix.strip("/")
        ssm_arn = self.format_arn(
            service="ssm",
            resource="parameter",
            resource_name=f"{clean_prefix}/*",
        )
        ssm_policy = iam.PolicyStatement(
            actions=["ssm:GetParameter", "ssm:GetParameters"],
            resources=[ssm_arn],
        )
        web_fn.add_to_role_policy(ssm_policy)
        sheets_fn.add_to_role_policy(ssm_policy)

        if enable_ai_titles:
            title_worker_fn = lambda_.Function(
                self,
                "TitleWorkerFunction",
                runtime=lambda_.Runtime.PYTHON_3_12,
                handler="bgstats_nfc.handlers.title_worker_handler.handler",
                code=lambda_code,
                memory_size=512,
                timeout=cdk.Duration.seconds(90),
                environment={
                    "TABLE_NAME": table.table_name,
                    "SSM_PREFIX": ssm_prefix,
                    "AI_TITLES_ENABLED": "true",
                },
            )
            table.grant_read_write_data(title_worker_fn)
            title_worker_fn.add_to_role_policy(ssm_policy)
            title_worker_fn.grant_invoke(web_fn)
            web_fn.add_environment(
                "TITLE_WORKER_FUNCTION_NAME",
                title_worker_fn.function_name,
            )

        # ------------------------------------------------------------------
        # API Gateway HTTP API + Optional Custom Domain (Route 53 + ACM)
        # ------------------------------------------------------------------
        http_api = apigwv2.HttpApi(
            self,
            "HttpApi",
            default_integration=apigwv2_integrations.HttpLambdaIntegration(
                "WebIntegration",
                web_fn,
            ),
        )

        if enable_custom_domain:
            assert domain_name is not None and hosted_zone_name is not None
            if hosted_zone_id:
                zone = route53.HostedZone.from_hosted_zone_attributes(
                    self,
                    "HostedZone",
                    hosted_zone_id=hosted_zone_id,
                    zone_name=hosted_zone_name,
                )
            else:
                zone = route53.HostedZone.from_lookup(
                    self,
                    "HostedZone",
                    domain_name=hosted_zone_name,
                )

            cert = acm.Certificate(
                self,
                "CustomDomainCert",
                domain_name=domain_name,
                validation=acm.CertificateValidation.from_dns(zone),
            )

            apigw_domain = apigwv2.DomainName(
                self,
                "CustomDomain",
                domain_name=domain_name,
                certificate=cert,
            )

            apigwv2.ApiMapping(
                self,
                "ApiMapping",
                api=http_api,
                domain_name=apigw_domain,
            )

            route53.ARecord(
                self,
                "CustomDomainAliasRecord",
                zone=zone,
                record_name=domain_name,
                target=route53.RecordTarget.from_alias(
                    route53_targets.ApiGatewayv2DomainProperties(
                        apigw_domain.regional_domain_name,
                        apigw_domain.regional_hosted_zone_id,
                    )
                ),
            )

            cdk.CfnOutput(
                self,
                "CustomDomainUrl",
                value=f"https://{domain_name}",
            )

        cdk.CfnOutput(self, "ApiEndpoint", value=http_api.api_endpoint)
        cdk.CfnOutput(self, "TableName", value=table.table_name)
        cdk.CfnOutput(self, "SsmPrefix", value=ssm_prefix)

    @staticmethod
    def _resolve_code_path(
        *,
        code_asset_path: str | None,
        allow_source_fallback: bool,
    ) -> str:
        if code_asset_path:
            return code_asset_path
        bundle = _REPO_ROOT / "dist" / "lambda_bundle"
        if bundle.exists():
            return str(bundle)
        if allow_source_fallback:
            return str(_REPO_ROOT / "src")
        raise FileNotFoundError(
            "Lambda bundle not found at dist/lambda_bundle. "
            "Run `uv run python scripts/build_lambda.py` before synthesizing/deploying."
        )
