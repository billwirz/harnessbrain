"""
tools/aws_tools.py

AWS CDK deploy wrapper. Always does a dry-run (cdk diff) first.
Full deploy requires approval (enforced in agent_runner) and Phase 2+.
"""

import logging
import os
import subprocess

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", ".")


async def aws_deploy(stack: str, env: str, dry_run: bool = True) -> dict:
    phase = int(os.environ.get("PHASE", "1"))
    if phase < 2:
        return {"error": "AWS deploy is disabled in Phase 1"}

    if env not in ("staging", "production"):
        return {"error": f"Invalid env: {env!r}. Must be 'staging' or 'production'"}

    # Always run cdk diff first
    diff_result = _cdk("diff", "--app=python3 infra/app.py", stack)
    if not dry_run:
        if env == "production":
            return {
                "error": "Production deploys must be triggered via the staging-deploy workflow with an approval token"
            }
        deploy_result = _cdk(
            "deploy", "--app=python3 infra/app.py", "--require-approval=never", stack
        )
        return {"diff": diff_result, "deploy": deploy_result, "env": env}

    return {"diff": diff_result, "env": env, "dry_run": True}


def _cdk(*args, timeout: int = 300) -> dict:
    try:
        result = subprocess.run(
            ["cdk", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=PROJECT_ROOT,
        )
        return {
            "stdout": (result.stdout or "")[:8000],
            "stderr": (result.stderr or "")[:2000],
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"error": f"cdk {' '.join(args)} timed out after {timeout}s"}
    except FileNotFoundError:
        return {"error": "cdk CLI not found — install with: npm install -g aws-cdk"}
