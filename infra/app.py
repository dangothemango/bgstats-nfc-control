"""AWS CDK app entrypoint for BG Stats NFC Control."""

from __future__ import annotations

import os

import aws_cdk as cdk
from stacks.nfc_control_stack import NfcControlStack

app = cdk.App()

region = app.node.try_get_context("region") or "us-east-1"
domain_name = app.node.try_get_context("domain_name") or "nfc.dangorman.io"
hosted_zone_name = app.node.try_get_context("hosted_zone_name") or "dangorman.io"
hosted_zone_id = app.node.try_get_context("hosted_zone_id")
ssm_prefix = app.node.try_get_context("ssm_prefix") or "/bgstats-nfc"
shelf_timeout = int(app.node.try_get_context("shelf_mode_timeout_seconds") or 300)

enable_custom_domain_raw = app.node.try_get_context("enable_custom_domain")
enable_custom_domain = (
    True
    if enable_custom_domain_raw is None
    else str(enable_custom_domain_raw).lower() in {"true", "1", "yes"}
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
    env=cdk.Environment(
        account=os.getenv("CDK_DEFAULT_ACCOUNT"),
        region=region,
    ),
)

app.synth()
