"""AWS CDK app entrypoint for BG Stats NFC Control."""

from __future__ import annotations

import os

import aws_cdk as cdk
from stacks.nfc_control_stack import NfcControlStack

app = cdk.App()

region = app.node.try_get_context("region") or "us-east-1"
domain_name = app.node.try_get_context("domain_name") or None
hosted_zone_name = app.node.try_get_context("hosted_zone_name") or None
hosted_zone_id = app.node.try_get_context("hosted_zone_id")
ssm_prefix = app.node.try_get_context("ssm_prefix") or "/bgstats-nfc"
shelf_timeout = int(app.node.try_get_context("shelf_mode_timeout_seconds") or 300)
enable_ai_titles_raw = app.node.try_get_context("enable_ai_titles")
enable_ai_titles = (
    True
    if enable_ai_titles_raw is None
    else str(enable_ai_titles_raw).lower() in {"true", "1", "yes"}
)

enable_custom_domain_raw = app.node.try_get_context("enable_custom_domain")
enable_custom_domain = (
    True
    if enable_custom_domain_raw is None
    else str(enable_custom_domain_raw).lower() in {"true", "1", "yes"}
)

if enable_custom_domain and (not domain_name or not hosted_zone_name):
    raise ValueError(
        "Both 'domain_name' and 'hosted_zone_name' CDK context values are required when "
        "enable_custom_domain is true. Pass `-c domain_name=nfc.example.com "
        "-c hosted_zone_name=example.com`, set them in gitignored `infra/cdk.context.json`, "
        "or pass `-c enable_custom_domain=false` to deploy with the default API Gateway URL."
    )

NfcControlStack(
    app,
    "BgStatsNfcControlStack",
    domain_name=domain_name,
    hosted_zone_name=hosted_zone_name,
    hosted_zone_id=hosted_zone_id,
    enable_custom_domain=enable_custom_domain,
    ssm_prefix=ssm_prefix,
    shelf_mode_timeout_seconds=shelf_timeout,
    enable_ai_titles=enable_ai_titles,
    env=cdk.Environment(
        account=os.getenv("CDK_DEFAULT_ACCOUNT"),
        region=region,
    ),
)

app.synth()
