"""Endpoint worker configuration.

All settings come from the environment. The worker is deployed as a single
Fargate task (desired_count=1) with its own task role and security group. It
exposes no network port: state changes are pulled from the meta DB.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


def _csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("true", "1", "yes", "on")


@dataclass(frozen=True)
class Settings:
    region: str
    vpc_id: str
    endpoint_subnets_by_az: dict[str, str]
    endpoint_security_group_id: str
    # Meta DB connection (worker DB user -- NOT the admin user).
    tidb_host: str
    tidb_port: int
    tidb_username: str
    tidb_password: str
    tidb_database: str
    allowed_service_owners: list[str] = field(default_factory=list)
    acceptance_timeout_days: int = 7
    poll_seconds: int = 10
    reconcile_interval_seconds: int = 600
    lease_ttl_seconds: int = 60
    # Task identity (for lease_owner). Falls back to hostname.
    worker_id: str = ""

    @property
    def acceptance_timeout_seconds(self) -> int:
        return self.acceptance_timeout_days * 24 * 3600


def _refuse_unsafe_db_user(username: str) -> None:
    """Refuse to start as ``root`` or as the MCP server's own DB user (PE8).

    The worker must connect as the least-privilege ``<prefix>.mcp_endpoint_worker``
    user that the DDL grants ``SELECT, UPDATE`` on ``private_endpoints`` only;
    running as ``root`` (or a TiDB Cloud ``<prefix>.root`` -- the name part after
    the last ``.`` is what matters, PE19) or as the MCP server's
    ``<prefix>.mcp_meta`` user would grant far more than the worker needs.
    """
    if username.rsplit(".", 1)[-1] == "root":
        raise RuntimeError(
            "TIDB_USERNAME must not be 'root' (or '<prefix>.root'); use the "
            "least-privilege '<prefix>.mcp_endpoint_worker' user "
            "(see docs/ddl/yomo_mcp_meta.sql)."
        )
    mcp_username = os.getenv("MCP_DB_USERNAME", "")
    if mcp_username and username == mcp_username:
        raise RuntimeError(
            "TIDB_USERNAME must not be the MCP server's DB user; use the "
            "least-privilege '<prefix>.mcp_endpoint_worker' user."
        )


def load_settings() -> Settings:
    raw_subnets = os.getenv("ENDPOINT_SUBNETS_BY_AZ", "{}")
    try:
        subnets = json.loads(raw_subnets)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"ENDPOINT_SUBNETS_BY_AZ must be a JSON object (AZ -> subnet id): {exc}"
        ) from exc
    if not isinstance(subnets, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in subnets.items()
    ):
        raise RuntimeError(
            "ENDPOINT_SUBNETS_BY_AZ must be a JSON object mapping AZ names to subnet ids"
        )
    region = os.getenv("REGION") or os.getenv("AWS_REGION") or ""
    if not region:
        raise RuntimeError("REGION is required")
    settings = Settings(
        region=region,
        vpc_id=os.getenv("VPC_ID", ""),
        endpoint_subnets_by_az=subnets,
        endpoint_security_group_id=os.getenv("ENDPOINT_SECURITY_GROUP_ID", ""),
        allowed_service_owners=_csv(os.getenv("ENDPOINT_ALLOWED_SERVICE_OWNERS")),
        acceptance_timeout_days=int(os.getenv("ENDPOINT_ACCEPTANCE_TIMEOUT_DAYS", "7")),
        poll_seconds=int(os.getenv("ENDPOINT_POLL_SECONDS", "10")),
        reconcile_interval_seconds=int(
            os.getenv("ENDPOINT_RECONCILE_INTERVAL_SECONDS", "600")
        ),
        lease_ttl_seconds=int(os.getenv("ENDPOINT_LEASE_TTL_SECONDS", "60")),
        tidb_host=os.getenv("TIDB_HOST", ""),
        tidb_port=int(os.getenv("TIDB_PORT", "4000")),
        tidb_username=os.getenv("TIDB_USERNAME", "mcp_endpoint_worker"),
        tidb_password=os.getenv("TIDB_PASSWORD", ""),
        tidb_database=os.getenv("YOMO_MCP_META_DATABASE", "yomo_mcp_meta"),
        worker_id=os.getenv("WORKER_ID") or os.uname().nodename,
    )
    _refuse_unsafe_db_user(settings.tidb_username)
    return settings
