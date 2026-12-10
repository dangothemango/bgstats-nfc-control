"""Build the AWS Lambda deployment bundle in dist/lambda_bundle."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLE_DIR = ROOT / "dist" / "lambda_bundle"
SRC_PKG = ROOT / "src" / "bgstats_nfc"


def _run_pip_install(use_platform_flags: bool) -> subprocess.CompletedProcess[str]:
    cmd = [
        "uv",
        "pip",
        "install",
        "--target",
        str(BUNDLE_DIR),
        "--upgrade",
    ]
    if use_platform_flags:
        cmd.extend(
            [
                "--python-platform",
                "x86_64-manylinux2014",
                "--python-version",
                "3.12",
            ]
        )
    cmd.append(str(ROOT))
    return subprocess.run(cmd, cwd=ROOT, text=True)


def build_bundle() -> Path:
    """Create dist/lambda_bundle with Linux Python 3.12 runtime dependencies and package code."""
    if BUNDLE_DIR.exists():
        shutil.rmtree(BUNDLE_DIR)
    BUNDLE_DIR.mkdir(parents=True, exist_ok=True)

    result = _run_pip_install(use_platform_flags=True)
    if result.returncode != 0:
        print(
            "Platform-targeted uv pip install failed; retrying with native environment flags...",
            file=sys.stderr,
        )
        shutil.rmtree(BUNDLE_DIR)
        BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
        result = _run_pip_install(use_platform_flags=False)
        if result.returncode != 0:
            raise SystemExit(result.returncode)

    target_pkg = BUNDLE_DIR / "bgstats_nfc"
    if target_pkg.exists():
        shutil.rmtree(target_pkg)
    shutil.copytree(
        SRC_PKG,
        target_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    print(f"Lambda bundle built at: {BUNDLE_DIR}")
    return BUNDLE_DIR


if __name__ == "__main__":
    build_bundle()
