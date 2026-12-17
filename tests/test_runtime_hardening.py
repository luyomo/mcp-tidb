"""Runtime hardening and security alerting (deployment guards).

These are static checks of the Dockerfiles and Terraform: they keep the
hardening from being dropped by a later edit.  The behaviour itself (the
images start and serve with a read-only root filesystem, as uid 10001, with no
capabilities and no core dumps, and /tmp writable) was verified by running the
images under exactly those restrictions; see the "How the service is
protected" section of README.md.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TF = REPO_ROOT / "deploy" / "terraform"
MODULES = TF / "modules"

DOCKERFILES = {
    "mcp": REPO_ROOT / "Dockerfile",
    "admin": REPO_ROOT / "admin-web" / "Dockerfile",
    "worker": REPO_ROOT / "endpoint-worker" / "Dockerfile",
}


def _read(path: Path) -> str:
    return path.read_text()


# --- images ----------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(DOCKERFILES))
def test_image_runs_as_non_root(name):
    text = _read(DOCKERFILES[name])
    users = re.findall(r"^USER\s+(\S+)", text, flags=re.MULTILINE)
    assert users, f"{name}: no USER instruction"
    assert users[-1] == "10001:10001", f"{name}: final USER is {users[-1]}"


@pytest.mark.parametrize("name", sorted(DOCKERFILES))
def test_image_declares_writable_tmp_volume(name):
    """Fargate copies the ownership of a VOLUME path into the task's scratch
    volume; without this, /tmp would be root-owned 0755 and unwritable for
    uid 10001 once the root filesystem is read-only."""
    text = _read(DOCKERFILES[name])
    assert "chown 10001:10001 /tmp" in text
    assert 'VOLUME ["/tmp"]' in text
    # The chown must happen before USER drops root.
    assert text.index("chown 10001:10001 /tmp") < text.rindex("USER 10001:10001")


# --- task definitions --------------------------------------------------------


@pytest.mark.parametrize("module", ["mcp-service", "mcp-endpoint-worker"])
def test_app_task_definitions_are_hardened(module):
    text = _read(MODULES / module / "main.tf")
    variables = _read(MODULES / module / "variables.tf")
    assert "readonlyRootFilesystem = true" in text
    assert 'drop = ["ALL"]' in text
    assert 'name = "core", softLimit = 0, hardLimit = 0' in text
    assert 'containerPath = "/tmp"' in text
    assert "local.hardening" in text
    assert "user                   = var.run_as_user" in text
    # On by default.
    hardened = re.search(
        r'variable "hardened_runtime" \{.*?default\s*=\s*(\w+)', variables, re.S
    )
    assert hardened and hardened.group(1) == "true"
    assert '"10001:10001"' in variables


def test_cloudflared_task_definition_is_hardened():
    text = _read(MODULES / "mcp-cloudflared" / "main.tf")
    assert "readonlyRootFilesystem = true" in text
    assert 'drop = ["ALL"]' in text
    assert "local.hardening" in text
    # A connector that cannot start must roll back, not leave the tunnel empty.
    breaker = re.search(r"deployment_circuit_breaker \{(.*?)\}", text, re.S)
    assert breaker and "rollback = true" in breaker.group(1)


def test_worker_heartbeat_lives_on_the_writable_volume():
    text = _read(MODULES / "mcp-endpoint-worker" / "main.tf")
    assert "/tmp/heartbeat" in text
    assert 'containerPath = "/tmp"' in text


# --- no ECS Exec -------------------------------------------------------------


@pytest.mark.parametrize(
    "module", ["mcp-service", "mcp-endpoint-worker", "mcp-cloudflared"]
)
def test_services_disable_ecs_exec(module):
    text = _read(MODULES / module / "main.tf")
    assert "enable_execute_command = false" in text


@pytest.mark.parametrize(
    "path",
    [
        MODULES / "mcp-service" / "main.tf",
        MODULES / "mcp-endpoint-worker" / "main.tf",
        MODULES / "mcp-region" / "main.tf",  # cloudflared task role
    ],
)
def test_task_roles_deny_the_ecs_exec_channel(path):
    text = _read(path)
    assert '"deny-ecs-exec"' in text
    deny = re.search(
        r'Effect\s*=\s*"Deny"\s*\n\s*Action\s*=\s*\["ssmmessages:\*"\]', text
    )
    assert deny, f"{path}: no explicit Deny on ssmmessages:*"


# --- network regression (61cbaf2) ---------------------------------------------


def test_worker_is_allowed_into_the_meta_db_endpoint():
    text = _read(MODULES / "mcp-endpoint-worker" / "main.tf")
    rule = re.search(
        r'resource "aws_vpc_security_group_ingress_rule" "meta_db_from_worker" \{(.*?)\n\}',
        text,
        re.S,
    )
    assert rule, "the meta DB endpoint SG must accept the worker SG"
    body = rule.group(1)
    assert "var.meta_db_endpoint_security_group_id" in body
    assert "aws_security_group.worker.id" in body
    assert "from_port                    = 4000" in body


# --- security alerts -----------------------------------------------------------


def test_security_alert_rules_cover_the_risky_calls():
    text = _read(MODULES / "mcp-security-alerts" / "main.tf")
    for event in (
        '"ExecuteCommand"',
        '"UpdateService"',
        '"RunTask"',
        '"RegisterTaskDefinition"',
        '"PutRolePolicy"',
        '"AttachRolePolicy"',
        '"UpdateAssumeRolePolicy"',
        '"GetSecretValue"',
        '"PutSecretValue"',
    ):
        assert event in text, f"no alert on {event}"
    # GetSecretValue is a read-only management event: only delivered to rules
    # in this state.
    assert '"ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"' in text
    # The ECS execution roles read secrets at every start: excluded.
    assert '"anything-but"' in text
    # IAM is global; its rule exists only where watch_iam is on.
    assert "var.watch_iam ?" in text
    # Only EventBridge (from our own rules) may publish to the topic.
    assert '"events.amazonaws.com"' in text
    assert "aws:SourceArn" in text


@pytest.mark.parametrize(
    "env, watch_iam", [("us-east-1", "true"), ("ap-northeast-1", "false")]
)
def test_environments_wire_security_alerts(env, watch_iam):
    main = _read(TF / "envs" / env / "main.tf")
    variables = _read(TF / "envs" / env / "variables.tf")
    assert 'source = "../../modules/mcp-security-alerts"' in main
    assert re.search(rf"watch_iam\s*=\s*{watch_iam}\b", main)
    assert "alert_emails = var.security_alert_emails" in main
    assert 'variable "security_alert_emails"' in variables


def test_worker_may_associate_vpc_for_private_dns():
    tf = (
        REPO_ROOT / "deploy/terraform/modules/mcp-endpoint-worker/main.tf"
    ).read_text()
    block = tf.split('sid       = "AssociateVpcForPrivateDns"')[1].split("statement {")[
        0
    ]
    assert '"route53:AssociateVPCWithHostedZone"' in block
    # Only this one Route 53 action: no zone or record management.
    assert block.count("route53:") == 1


def test_worker_ddl_grants_table_level_select_on_connections():
    ddl = (REPO_ROOT / "docs/ddl/yomo_mcp_meta.sql").read_text()
    assert (
        "GRANT SELECT ON yomo_mcp_meta.connections TO '<PREFIX>.mcp_endpoint_worker'"
        in ddl
    )
    assert "GRANT SELECT (id, private_endpoint_id)" not in ddl
