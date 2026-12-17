"""Unit tests for the private endpoints feature.

Implements the test matrix in ``docs/design/private-endpoints.md`` section 12
without any live AWS or TiDB: the endpoint worker runs against a stubbed
``AwsClient`` and an in-memory meta store, and the admin service against an
in-memory store.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

REPO_ROOT = Path(__file__).resolve().parents[1]
ENDPOINT_WORKER = REPO_ROOT / "endpoint-worker"
ADMIN_BACKEND = REPO_ROOT / "admin-web" / "backend"

sys.path.insert(0, str(ENDPOINT_WORKER))
try:
    from endpoint_worker.aws import (
        MANAGED_BY_TAG,
        MANAGED_BY_VALUE,
        REQUEST_ID_TAG,
        AwsClient,
        EndpointServiceInfo,
        VpcEndpointDeleteError,
        VpcEndpointState,
    )
    from endpoint_worker.config import Settings, load_settings
    from endpoint_worker.worker import EndpointWorker
finally:
    sys.path.remove(str(ENDPOINT_WORKER))


SERVICE = "com.amazonaws.vpce.us-east-1.vpce-svc-0123456789abcdef0"
OWNER = "123456789012"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeMeta:
    """In-memory stand-in for the worker's slice of ``MetaStore``."""

    def __init__(self, rows=None, *, plan=None, dedicated=0, pending=0, conns=None):
        self.rows: dict[int, dict] = {int(r["id"]): dict(r) for r in (rows or [])}
        self.events: list[dict] = []
        self._plan = plan or {"code": "pro", "max_private_endpoints": 3}
        self._dedicated = dedicated
        self._pending = pending
        self._conns = {int(k): v for k, v in (conns or {}).items()}

    def list_actionable_private_endpoints(self):
        return [
            dict(r)
            for r in sorted(self.rows.values(), key=lambda r: int(r["id"]))
            if r["state"] not in ("deleted", "ready", "rejected", "failed", "expired")
        ]

    def claim_private_endpoint_lease(
        self, endpoint_id, state, lease_owner, ttl_seconds=60
    ):
        row = self.rows[int(endpoint_id)]
        if row["state"] != state:
            return False
        now = datetime.now(timezone.utc)
        until = row.get("lease_until")
        if until is not None and until > now:
            return False
        row["lease_owner"] = lease_owner
        row["lease_until"] = now + timedelta(seconds=ttl_seconds)
        return True

    def set_private_endpoint_state(
        self, endpoint_id, state, *, expected=None, lease_owner=None, error_message=None
    ):
        row = self.rows[int(endpoint_id)]
        if expected is not None and row["state"] != expected:
            return False
        if lease_owner is not None and row.get("lease_owner") != lease_owner:
            return False
        row["state"] = state
        row["error_message"] = error_message
        return True

    def get_plan(self, sub, default_plan="free"):
        return dict(self._plan)

    def count_dedicated_endpoints(self, sub):
        return self._dedicated

    def count_pending_private_endpoints(self, sub):
        return self._pending

    def count_connections_using_endpoint(self, endpoint_id):
        return self._conns.get(int(endpoint_id), 0)

    def find_private_endpoint_for_service(self, service_name):
        for r in sorted(self.rows.values(), key=lambda r: int(r["id"])):
            if (
                r.get("service_name") == service_name
                and r.get("vpce_id")
                and r["state"] == "ready"
            ):
                return dict(r)
        return None

    def find_competing_endpoint_for_service(self, service_name, exclude_id):
        # Only an *older* in-flight row competes (PE16), so the oldest request
        # proceeds and the newer waits instead of both waiting forever.
        for r in sorted(self.rows.values(), key=lambda r: int(r["id"])):
            if (
                r.get("service_name") == service_name
                and int(r["id"]) < int(exclude_id)
                and r["state"]
                not in ("deleted", "ready", "rejected", "failed", "expired")
            ):
                return dict(r)
        return None

    def list_active_private_endpoints(self):
        return [
            dict(r)
            for r in sorted(self.rows.values(), key=lambda r: int(r["id"]))
            if r["state"] != "deleted"
        ]

    def count_private_endpoints_by_vpce(self, vpce_id):
        return sum(
            1
            for r in self.rows.values()
            if r.get("vpce_id") == vpce_id and r["state"] != "deleted"
        )

    def update_private_endpoint_aws(
        self, endpoint_id, *, vpce_id=None, private_dns_names=None, az_count=None
    ):
        row = self.rows[int(endpoint_id)]
        if vpce_id is not None:
            row["vpce_id"] = vpce_id
        if private_dns_names is not None:
            row["private_dns_names"] = list(private_dns_names)
        if az_count is not None:
            row["az_count"] = az_count

    def mark_private_endpoint_ready(
        self,
        endpoint_id,
        *,
        vpce_id,
        private_dns_names,
        az_count,
        expected=None,
        lease_owner=None,
    ):
        row = self.rows[int(endpoint_id)]
        if expected is not None and row["state"] != expected:
            return False
        if lease_owner is not None and row.get("lease_owner") != lease_owner:
            return False
        row.update(
            state="ready",
            vpce_id=vpce_id,
            private_dns_names=list(private_dns_names),
            az_count=az_count,
            error_message=None,
        )
        return True

    def mark_private_endpoint_deleted(
        self, endpoint_id, *, expected=None, lease_owner=None
    ):
        row = self.rows[int(endpoint_id)]
        if expected is not None and row["state"] != expected:
            return False
        if lease_owner is not None and row.get("lease_owner") != lease_owner:
            return False
        row["state"] = "deleted"
        return True

    def release_private_endpoint_lease(self, endpoint_id, lease_owner):
        row = self.rows[int(endpoint_id)]
        if row.get("lease_owner") != lease_owner:
            return False
        row["lease_owner"] = None
        row["lease_until"] = None
        return True

    def insert_private_endpoint_event(self, *, endpoint_id, actor, action, detail=None):
        self.events.append(
            {
                "endpoint_id": int(endpoint_id),
                "actor": actor,
                "action": action,
                "detail": detail,
            }
        )


class _FakeAws:
    """Stubbed ``AwsClient``: no network, everything recorded."""

    def __init__(self, *, services=None, endpoints=None):
        self.services = dict(services or {})
        self.endpoints = dict(endpoints or {})
        self.by_request: dict[str, str] = {}
        self.calls: list[tuple] = []
        self.deleted: list[str] = []

    def describe_service(self, service_name):
        self.calls.append(("describe_service", service_name))
        return self.services.get(service_name)

    def create_vpc_endpoint(
        self, *, service_name, vpc_id, subnet_ids, security_group_ids, client_token
    ):
        self.calls.append(("create", service_name, client_token))
        vpce_id = f"vpce-{len(self.endpoints) + 1:05d}"
        ep = VpcEndpointState(
            vpce_id=vpce_id,
            state="pendingAcceptance",
            service_name=service_name,
            tags={
                MANAGED_BY_TAG: MANAGED_BY_VALUE,
                REQUEST_ID_TAG: client_token,
            },
        )
        self.endpoints[vpce_id] = ep
        self.by_request[client_token] = vpce_id
        return ep

    def describe_vpc_endpoint(self, vpce_id):
        self.calls.append(("describe_vpc_endpoint", vpce_id))
        return self.endpoints.get(vpce_id)

    def find_endpoint_by_request_id(self, request_id):
        self.calls.append(("find_by_request", request_id))
        vpce_id = self.by_request.get(request_id)
        return self.endpoints.get(vpce_id) if vpce_id else None

    def list_managed_endpoints(self):
        self.calls.append(("list_managed",))
        return [
            ep
            for ep in self.endpoints.values()
            if ep.tags.get(MANAGED_BY_TAG) == MANAGED_BY_VALUE
        ]

    def modify_private_dns(self, vpce_id, enabled):
        self.calls.append(("modify_dns", vpce_id, enabled))

    def delete_vpc_endpoint(self, vpce_id):
        self.calls.append(("delete", vpce_id))
        self.deleted.append(vpce_id)
        ep = self.endpoints.get(vpce_id)
        if ep is not None:
            ep.state = "deleted"

    def called(self, name):
        return [c for c in self.calls if c[0] == name]


def _settings(**overrides):
    base = dict(
        region="us-east-1",
        vpc_id="vpc-1",
        endpoint_subnets_by_az={"us-east-1a": "subnet-a", "us-east-1b": "subnet-b"},
        endpoint_security_group_id="sg-1",
        tidb_host="host",
        tidb_port=4000,
        tidb_username="u",
        tidb_password="p",
        tidb_database="d",
        allowed_service_owners=[OWNER],
        worker_id="worker-1",
    )
    base.update(overrides)
    return Settings(**base)


def _service_info(owner=OWNER, azs=("us-east-1a",), dns=("dns.tidbcloud.com",)):
    return EndpointServiceInfo(
        service_name=SERVICE,
        owner=owner,
        availability_zones=list(azs),
        private_dns_names=list(dns),
    )


def _row(
    id,
    *,
    state="requested",
    service_name=SERVICE,
    sub="user-1",
    kind="dedicated",
    vpce_id=None,
    request_uuid=None,
    requested_at=None,
    az_count=None,
    private_dns_names=None,
):
    return {
        "id": id,
        "state": state,
        "service_name": service_name,
        "sub": sub,
        "kind": kind,
        "cluster_type": "dedicated",
        "display_name": f"ep-{id}",
        "region": "us-east-1",
        "vpce_id": vpce_id,
        "request_uuid": request_uuid or f"req-{id}",
        "requested_at": requested_at,
        "az_count": az_count,
        "private_dns_names": private_dns_names,
        "error_message": None,
    }


def _worker(meta, aws, **overrides):
    return EndpointWorker(settings=_settings(**overrides), meta=meta, aws=aws)


def _vpc_endpoint(vpce_id, state="available", service_name=SERVICE, tags=None):
    return VpcEndpointState(
        vpce_id=vpce_id,
        state=state,
        service_name=service_name,
        tags=dict(tags or {}),
    )


# ---------------------------------------------------------------------------
# Worker state machine
# ---------------------------------------------------------------------------


def test_requested_creates_endpoint():
    meta = _FakeMeta([_row(1)])
    aws = _FakeAws(services={SERVICE: _service_info()})
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "pending_acceptance"
    assert meta.rows[1]["vpce_id"] == "vpce-00001"
    assert len(aws.called("create")) == 1


def test_requested_region_mismatch_rejected():
    row = _row(1, service_name="com.amazonaws.vpce.eu-west-1.vpce-svc-x")
    meta = _FakeMeta([row])
    aws = _FakeAws(services={})
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "rejected"
    assert aws.called("describe_service") == []
    assert aws.called("create") == []


def test_requested_unknown_service_rejected():
    meta = _FakeMeta([_row(1)])
    aws = _FakeAws(services={})  # describe_service -> None
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "rejected"
    assert aws.called("create") == []


def test_requested_owner_not_allowlisted_rejected():
    meta = _FakeMeta([_row(1)])
    aws = _FakeAws(services={SERVICE: _service_info(owner="999999999999")})
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "rejected"
    assert "not a TiDB Cloud" in meta.rows[1]["error_message"]
    assert aws.called("create") == []


def test_requested_no_az_overlap_rejected():
    meta = _FakeMeta([_row(1)])
    aws = _FakeAws(services={SERVICE: _service_info(azs=("us-east-1c",))})
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "rejected"
    assert "overlapping" in meta.rows[1]["error_message"]
    assert aws.called("create") == []


def test_requested_plan_limit_rejected():
    # The requested row itself already counts as a dedicated endpoint.
    meta = _FakeMeta(
        [_row(1)], plan={"code": "free", "max_private_endpoints": 0}, dedicated=1
    )
    aws = _FakeAws(services={SERVICE: _service_info()})
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "rejected"
    assert aws.called("create") == []


def test_requested_reuses_existing_ready_endpoint():
    shared = _row(
        1,
        state="ready",
        kind="shared_starter",
        sub="__system__",
        vpce_id="vpce-existing",
        private_dns_names=["shared.tidbcloud.com"],
    )
    meta = _FakeMeta([shared, _row(2)])
    aws = _FakeAws(services={SERVICE: _service_info()})
    _worker(meta, aws)._process_row(meta.rows[2])

    assert meta.rows[2]["state"] == "ready"
    assert meta.rows[2]["vpce_id"] == "vpce-existing"
    assert meta.rows[2]["private_dns_names"] == ["shared.tidbcloud.com"]
    assert aws.called("create") == []
    assert any(e["action"] == "reused_existing" for e in meta.events)


def test_creating_recovers_after_crash():
    row = _row(1, state="creating", request_uuid="req-crash")
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-recovered"] = _vpc_endpoint(
        "vpce-recovered", state="pendingAcceptance"
    )
    aws.by_request["req-crash"] = "vpce-recovered"
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["vpce_id"] == "vpce-recovered"
    assert meta.rows[1]["state"] == "pending_acceptance"
    assert aws.called("create") == []


def test_pending_acceptance_available_enables_dns():
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="available")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "enabling_dns"
    assert aws.called("modify_dns") == [("modify_dns", "vpce-a", True)]


def test_enabling_dns_available_marks_ready():
    row = _row(1, state="enabling_dns", vpce_id="vpce-a")
    meta = _FakeMeta([row])
    aws = _FakeAws(services={SERVICE: _service_info(dns=("dns.tidbcloud.com",))})
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="available")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "ready"
    assert meta.rows[1]["private_dns_names"] == ["dns.tidbcloud.com"]


def test_pending_acceptance_timeout_expires_and_deletes():
    old = datetime.now(timezone.utc) - timedelta(days=8)
    row = _row(1, state="pending_acceptance", vpce_id="vpce-a", requested_at=old)
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="pendingAcceptance")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "expired"
    assert "vpce-a" in aws.deleted
    assert aws.called("describe_vpc_endpoint") == []


def test_in_progress_endpoint_vanished_from_aws_fails():
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()  # endpoint not present
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "failed"


def test_delete_requested_blocked_by_connection():
    row = _row(1, state="delete_requested", vpce_id="vpce-a")
    meta = _FakeMeta([row], conns={1: 1})
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "failed"
    assert "used by a connection" in meta.rows[1]["error_message"]
    assert aws.called("delete") == []


def test_delete_requested_deletes_when_unused():
    row = _row(1, state="delete_requested", vpce_id="vpce-a")
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert aws.called("delete") == [("delete", "vpce-a")]
    assert meta.rows[1]["state"] == "deleting"


def test_delete_keeps_shared_vpce_referenced_by_another_row():
    ready = _row(1, state="ready", vpce_id="vpce-shared")
    deleting = _row(2, state="delete_requested", vpce_id="vpce-shared")
    meta = _FakeMeta([ready, deleting])
    aws = _FakeAws()
    aws.endpoints["vpce-shared"] = _vpc_endpoint("vpce-shared")
    _worker(meta, aws)._process_row(meta.rows[2])

    assert meta.rows[2]["state"] == "deleted"
    assert aws.called("delete") == []


def test_deleting_marks_deleted_when_endpoint_gone():
    row = _row(1, state="deleting", vpce_id="vpce-a")
    meta = _FakeMeta([row])
    aws = _FakeAws()  # describe_vpc_endpoint -> None
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "deleted"


def test_two_workers_compare_and_set_allows_one_transition():
    # Both workers hold the same snapshot and the endpoint is available, so the
    # first moves the row to enabling_dns. The lease is released after each step
    # (PE12), so it is the compare-and-set -- not a held lease -- that stops the
    # second worker from transitioning the row a second time.
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="available")
    w1 = _worker(meta, aws, worker_id="w1")
    w2 = _worker(meta, aws, worker_id="w2")

    snapshot = dict(meta.rows[1])
    w1._process_row(snapshot)
    w2._process_row(snapshot)

    assert meta.rows[1]["state"] == "enabling_dns"
    assert len(aws.called("modify_dns")) == 1


def test_reconcile_marks_vanished_failed_and_counts_orphans(caplog):
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-gone",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()
    # Tagged endpoint with no DB row: an orphan.
    aws.endpoints["vpce-orphan"] = _vpc_endpoint(
        "vpce-orphan", tags={MANAGED_BY_TAG: MANAGED_BY_VALUE}
    )

    worker = _worker(meta, aws)
    with caplog.at_level("WARNING"):
        worker._reconcile()

    assert meta.rows[1]["state"] == "failed"
    assert "vpce-orphan" not in aws.deleted
    assert any("OrphanEndpoints" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Regression tests for the review (PE1-PE8, probe cases P1-P5)
# ---------------------------------------------------------------------------


def test_requested_does_not_reuse_in_flight_endpoint():
    """P1/PE3: a row is reused only when it is *ready*, never while in flight."""
    pending = _row(1, state="pending_acceptance", vpce_id="vpce-a", sub="alice")
    meta = _FakeMeta([pending, _row(2, sub="bob")])
    aws = _FakeAws(services={SERVICE: _service_info()})
    _worker(meta, aws)._process_row(meta.rows[2])

    # bob must wait for alice's endpoint instead of adopting it as his own.
    assert meta.rows[2]["state"] == "requested"
    assert meta.rows[2]["vpce_id"] is None
    assert aws.called("create") == []


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("expired", "pending_acceptance"),
        ("failed", "pending_acceptance"),
        ("rejected", "pending_acceptance"),
        ("deleting", "requested"),
        ("delete_requested", "requested"),
    ],
)
def test_requested_reuse_only_for_ready_rows(state, expected):
    """P1b/PE3: terminal rows allow a fresh create; in-flight deletes block it."""
    other = _row(1, state=state, vpce_id="vpce-a", sub="alice")
    meta = _FakeMeta([other, _row(2, sub="bob")])
    aws = _FakeAws(services={SERVICE: _service_info()})
    _worker(meta, aws)._process_row(meta.rows[2])

    assert meta.rows[2]["state"] == expected


def test_expire_keeps_endpoint_referenced_by_another_row():
    """P2/PE4: expiring a pending row must not delete a shared endpoint."""
    old = datetime.now(timezone.utc) - timedelta(days=8)
    pending = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        sub="alice",
        requested_at=old,
    )
    ready = _row(2, state="ready", vpce_id="vpce-a", sub="bob")
    meta = _FakeMeta([pending, ready])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="pendingAcceptance")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "expired"
    assert "vpce-a" not in aws.deleted
    assert meta.rows[2]["state"] == "ready"


def test_reconcile_notices_vanished_ready_endpoint(caplog):
    """P3/PE6: reconciliation covers ready rows and emits numeric EMF metrics."""
    meta = _FakeMeta(
        [
            _row(1, state="ready", vpce_id="vpce-a"),
            _row(2, state="ready", vpce_id="vpce-gone"),
        ]
    )
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint(
        "vpce-a", tags={MANAGED_BY_TAG: MANAGED_BY_VALUE}
    )
    worker = _worker(meta, aws)
    with caplog.at_level("INFO"):
        worker._reconcile()

    # The ready endpoint that vanished from AWS is noticed and marked failed.
    assert meta.rows[2]["state"] == "failed"
    # The live ready endpoint is counted as ours, so it is not a false orphan.
    assert not any("OrphanEndpoints count=1" in r.getMessage() for r in caplog.records)
    # EMF carries one metric per state, each with a numeric value (not a dict).
    metrics = [
        json.loads(r.getMessage())
        for r in caplog.records
        if "EndpointsByState" in r.getMessage()
    ]
    assert metrics
    assert all(isinstance(m["EndpointsByState"], int) for m in metrics)
    assert len(metrics) == len({m["state"] for m in metrics})


def test_requested_delete_landing_mid_create_is_not_overwritten():
    """P4/PE5: a user DELETE during a create is never overwritten by the worker."""
    meta = _FakeMeta([_row(1, sub="alice")])
    aws = _FakeAws(services={SERVICE: _service_info()})
    create = aws.create_vpc_endpoint

    def create_then_user_deletes(**kwargs):
        endpoint = create(**kwargs)
        meta.rows[1]["state"] = "delete_requested"  # admin DELETE lands mid-call
        return endpoint

    aws.create_vpc_endpoint = create_then_user_deletes
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "delete_requested"


def test_aws_client_treats_missing_resources_and_partial_delete():
    """P5/PE7: a not-found describe returns None; a partial delete raises."""
    ec2 = boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="x",
        aws_secret_access_key="x",
    )
    stubber = Stubber(ec2)
    stubber.add_client_error(
        "describe_vpc_endpoint_services", "InvalidServiceName", "missing"
    )
    stubber.add_client_error(
        "describe_vpc_endpoints", "InvalidVpcEndpointId.NotFound", "missing"
    )
    stubber.add_response(
        "delete_vpc_endpoints",
        {
            "Unsuccessful": [
                {
                    "Error": {"Code": "InvalidVpcEndpoint.NotFound", "Message": "x"},
                    "ResourceId": "vpce-1",
                }
            ]
        },
    )
    stubber.activate()
    client = AwsClient(ec2)

    assert client.describe_service("x") is None
    assert client.describe_vpc_endpoint("vpce-1") is None
    with pytest.raises(VpcEndpointDeleteError):
        client.delete_vpc_endpoint("vpce-1")


def test_worker_refuses_root_or_mcp_db_user(monkeypatch):
    """PE8: the worker refuses to run as root or as the MCP server's DB user."""
    monkeypatch.setenv("REGION", "us-east-1")
    monkeypatch.setenv("ENDPOINT_SUBNETS_BY_AZ", "{}")

    monkeypatch.setenv("TIDB_USERNAME", "root")
    with pytest.raises(RuntimeError, match="root"):
        load_settings()

    monkeypatch.setenv("TIDB_USERNAME", "prefix.mcp_meta")
    monkeypatch.setenv("MCP_DB_USERNAME", "prefix.mcp_meta")
    with pytest.raises(RuntimeError, match="MCP server"):
        load_settings()

    monkeypatch.setenv("TIDB_USERNAME", "mcp_endpoint_worker")
    assert load_settings().tidb_username == "mcp_endpoint_worker"


def test_task_iam_policy_scopes_every_write():
    """PE1/PE2: the worker's task policy is least-privilege and tag-scoped."""
    text = (
        REPO_ROOT
        / "deploy"
        / "terraform"
        / "modules"
        / "mcp-endpoint-worker"
        / "main.tf"
    ).read_text()
    # The tag the policy keys on matches what endpoint_worker/aws.py writes.
    assert "managed_by_tag" in text
    assert '"managed-by"' in text
    assert "managed_by_value" in text
    assert '"mcp-endpoint-worker"' in text
    # Create is limited to allowlisted service owners and to our request tag.
    assert "ec2:VpceServiceOwner" in text
    assert "aws:RequestTag/${local.managed_by_tag}" in text
    # CreateTags may run only as part of CreateVpcEndpoint.
    assert "ec2:CreateAction" in text
    # Modify/delete only touch endpoints that carry our resource tag.
    assert "aws:ResourceTag/${local.managed_by_tag}" in text
    # TiDB Cloud accepts the connection: the worker must not be able to accept
    # connections, nor to act on any endpoint that is not tagged as ours.
    assert "ec2:AcceptVpcEndpointConnections" not in text


# ---------------------------------------------------------------------------
# Round-2 regression tests (PE16-PE20; probe cases R2-1 / R2-2)
# ---------------------------------------------------------------------------


def test_same_service_requests_do_not_deadlock():
    """PE16/R2-1: two same-service requests must not wait on each other forever."""
    meta = _FakeMeta([_row(1, sub="alice"), _row(2, sub="bob")])
    aws = _FakeAws(services={SERVICE: _service_info()})
    worker = _worker(meta, aws)
    # Five polls, exactly as the probe does.
    for _ in range(5):
        for r in meta.list_actionable_private_endpoints():
            worker._process_row(dict(r))

    # The oldest request proceeds and creates the endpoint; the newer one waits
    # instead of both waiting for each other (the bug left both ``requested``).
    assert meta.rows[1]["state"] == "pending_acceptance"
    assert meta.rows[1]["vpce_id"] is not None
    assert meta.rows[2]["state"] == "requested"
    assert len(aws.called("create")) == 1


def test_same_service_waiter_reuses_endpoint_once_ready():
    """PE16: the newer same-service request reuses the endpoint once it is ready."""
    meta = _FakeMeta([_row(1, sub="alice"), _row(2, sub="bob")])
    aws = _FakeAws(services={SERVICE: _service_info()})
    worker = _worker(meta, aws)

    worker._process_row(meta.rows[1])  # alice creates -> pending_acceptance
    vpce_id = meta.rows[1]["vpce_id"]
    assert vpce_id is not None
    aws.endpoints[vpce_id].state = "available"
    worker._process_row(meta.rows[1])  # -> enabling_dns
    worker._process_row(meta.rows[1])  # -> ready
    assert meta.rows[1]["state"] == "ready"

    # bob now reuses alice's endpoint instead of creating a duplicate.
    worker._process_row(meta.rows[2])
    assert meta.rows[2]["state"] == "ready"
    assert meta.rows[2]["vpce_id"] == vpce_id
    assert len(aws.called("create")) == 1


def test_reconcile_keeps_shared_starter_and_reusers_ready():
    """PE17/R2-2: reconcile must not fail the untagged meta DB endpoint."""
    shared = _row(
        1, state="ready", vpce_id="vpce-META", sub="__system__", kind="shared_starter"
    )
    reuser = _row(2, state="ready", vpce_id="vpce-META", sub="bob")
    ours = _row(3, state="ready", vpce_id="vpce-OURS", sub="carol")
    meta = _FakeMeta([shared, reuser, ours])
    aws = _FakeAws(
        endpoints={
            # The meta DB endpoint exists but carries no managed-by tag.
            "vpce-META": _vpc_endpoint("vpce-META"),
            "vpce-OURS": _vpc_endpoint(
                "vpce-OURS", tags={MANAGED_BY_TAG: MANAGED_BY_VALUE}
            ),
        }
    )
    _worker(meta, aws)._reconcile()

    assert meta.rows[1]["state"] == "ready"
    assert meta.rows[2]["state"] == "ready"
    assert meta.rows[3]["state"] == "ready"


def test_reconcile_fails_untagged_endpoint_confirmed_gone():
    """PE17: an untagged endpoint that describe confirms is gone still fails."""
    meta = _FakeMeta([_row(2, state="ready", vpce_id="vpce-GONE", sub="bob")])
    aws = _FakeAws()  # describe_vpc_endpoint -> None
    _worker(meta, aws)._reconcile()

    assert meta.rows[2]["state"] == "failed"


def test_reconcile_keeps_row_when_describe_is_transient(caplog):
    """PE17: a transient describe failure during reconcile does not fail a row."""
    meta = _FakeMeta([_row(2, state="ready", vpce_id="vpce-x", sub="bob")])
    aws = _FakeAws()

    def throttled(vpce_id):
        raise RuntimeError("Throttling")

    aws.describe_vpc_endpoint = throttled
    with caplog.at_level("ERROR"):
        _worker(meta, aws)._reconcile()

    assert meta.rows[2]["state"] == "ready"


def test_transient_describe_service_error_keeps_requested():
    """PE18: a throttled describe_service must not terminalize a request."""
    meta = _FakeMeta([_row(1)])
    aws = _FakeAws()

    def throttled(service_name):
        raise RuntimeError("Throttling")

    aws.describe_service = throttled
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "requested"


def test_transient_describe_vpc_endpoint_error_keeps_state():
    """PE18: a throttled describe_vpc_endpoint leaves the row for the next poll."""
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()

    def throttled(vpce_id):
        raise RuntimeError("Throttling")

    aws.describe_vpc_endpoint = throttled
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "pending_acceptance"


def test_transient_modify_dns_error_keeps_pending_acceptance():
    """PE18: a throttled modify_private_dns leaves the row for the next poll."""
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="available")

    def throttled(vpce_id, enabled):
        raise RuntimeError("Throttling")

    aws.modify_private_dns = throttled
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "pending_acceptance"


def test_transient_delete_error_keeps_delete_requested():
    """PE18: a throttled delete leaves the row for the next poll."""
    row = _row(1, state="delete_requested", vpce_id="vpce-a")
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a")

    def throttled(vpce_id):
        raise RuntimeError("Throttling")

    aws.delete_vpc_endpoint = throttled
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "delete_requested"


def test_failed_row_deletes_live_endpoint():
    """PE18: a row that goes to ``failed`` must not orphan a live AWS endpoint."""
    row = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        requested_at=datetime.now(timezone.utc),
    )
    meta = _FakeMeta([row])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="failed")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "failed"
    assert "vpce-a" in aws.deleted


def test_failed_row_keeps_shared_endpoint():
    """PE18/PE4: a failed row must not delete an endpoint another row uses."""
    failing = _row(
        1,
        state="pending_acceptance",
        vpce_id="vpce-a",
        sub="alice",
        requested_at=datetime.now(timezone.utc),
    )
    other = _row(2, state="ready", vpce_id="vpce-a", sub="bob")
    meta = _FakeMeta([failing, other])
    aws = _FakeAws()
    aws.endpoints["vpce-a"] = _vpc_endpoint("vpce-a", state="failed")
    _worker(meta, aws)._process_row(meta.rows[1])

    assert meta.rows[1]["state"] == "failed"
    assert "vpce-a" not in aws.deleted


def test_worker_refuses_prefixed_root(monkeypatch):
    """PE19: a TiDB Cloud "<prefix>.root" user is refused, not just bare "root"."""
    monkeypatch.setenv("REGION", "us-east-1")
    monkeypatch.setenv("ENDPOINT_SUBNETS_BY_AZ", "{}")
    monkeypatch.delenv("MCP_DB_USERNAME", raising=False)
    monkeypatch.setenv("TIDB_USERNAME", "12abcd.root")
    with pytest.raises(RuntimeError, match="root"):
        load_settings()


def test_endpoint_worker_db_user_is_wired_and_prefixed():
    """PE19: the worker DB user is configurable in Terraform, and MCP_DB_USERNAME
    (the name the worker must refuse to run as) is actually set at deploy time."""
    for env in ("us-east-1", "ap-northeast-1"):
        env_dir = REPO_ROOT / "deploy" / "terraform" / "envs" / env
        variables_tf = (env_dir / "variables.tf").read_text()
        main_tf = (env_dir / "main.tf").read_text()
        assert 'variable "endpoint_worker_db_username"' in variables_tf
        assert "var.endpoint_worker_db_username" in main_tf
        assert "MCP_DB_USERNAME" in main_tf


def test_endpoint_worker_pytidb_source_points_at_repo_root():
    """PE20: the uv source path is the repo root (one level up), not above it."""
    text = (ENDPOINT_WORKER / "pyproject.toml").read_text()
    assert 'pytidb = { path = "..", editable = true }' in text
    assert '"../.."' not in text


# ---------------------------------------------------------------------------
# Admin service
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def admin_service():
    sys.path.insert(0, str(ADMIN_BACKEND))
    try:
        import app.service as service  # noqa: PLC0415 - path set above

        return service
    finally:
        sys.path.remove(str(ADMIN_BACKEND))


class _AdminMeta:
    """In-memory stand-in for the admin backend's slice of ``MetaStore``."""

    def __init__(
        self,
        rows=None,
        *,
        region="us-east-1",
        plan=None,
        dedicated=0,
        pending=0,
        conns=None,
    ):
        self.region = region
        self.rows = {int(r["id"]): dict(r) for r in (rows or [])}
        self.events: list[dict] = []
        self._plan = plan or {"code": "pro", "max_private_endpoints": 3}
        self._dedicated = dedicated
        self._pending = pending
        self._conns = {int(k): v for k, v in (conns or {}).items()}
        self._next = max(self.rows) + 1 if self.rows else 1

    def _out(self, row):
        out = dict(row)
        out["used_by"] = self._conns.get(int(row["id"]), 0)
        return out

    def get_private_endpoint(self, endpoint_id, sub=None):
        row = self.rows.get(int(endpoint_id))
        if row is None or row["region"] != self.region:
            return None
        if sub is not None and not (
            row["sub"] == sub or row["kind"] == "shared_starter"
        ):
            return None
        return self._out(row)

    def list_private_endpoints(self, sub):
        return [
            self._out(r)
            for r in sorted(self.rows.values(), key=lambda r: int(r["id"]))
            if r["region"] == self.region
            and (r["sub"] == sub or r["kind"] == "shared_starter")
            and r["state"] != "deleted"
        ]

    def get_plan(self, sub, default_plan="free"):
        return dict(self._plan)

    def count_dedicated_endpoints(self, sub):
        return self._dedicated

    def count_pending_private_endpoints(self, sub):
        return self._pending

    def count_connections_using_endpoint(self, endpoint_id):
        return self._conns.get(int(endpoint_id), 0)

    def insert_private_endpoint(
        self, *, sub, region, kind, cluster_type, display_name, service_name
    ):
        eid = self._next
        self._next += 1
        self.rows[eid] = {
            "id": eid,
            "sub": sub,
            "region": region,
            "kind": kind,
            "cluster_type": cluster_type,
            "display_name": display_name,
            "service_name": service_name,
            "state": "requested",
            "vpce_id": None,
            "private_dns_names": None,
            "az_count": None,
            "error_message": None,
            "requested_at": None,
            "ready_at": None,
        }
        return eid

    def insert_private_endpoint_event(self, *, endpoint_id, actor, action, detail=None):
        self.events.append(
            {
                "endpoint_id": int(endpoint_id),
                "actor": actor,
                "action": action,
                "detail": detail,
            }
        )

    def set_private_endpoint_state(
        self, endpoint_id, state, *, expected=None, lease_owner=None, error_message=None
    ):
        row = self.rows[int(endpoint_id)]
        if expected is not None and row["state"] != expected:
            return False
        if lease_owner is not None and row.get("lease_owner") != lease_owner:
            return False
        row["state"] = state
        row["error_message"] = error_message
        return True


def _admin_svc(service, meta):
    svc = service.AdminService.__new__(service.AdminService)
    svc._client = None
    svc._meta = meta
    svc.mcp_server_url = None
    svc.region = meta.region
    svc.private_endpoints_enabled = True
    svc.default_plan = "free"
    return svc


def _admin_row(
    id,
    *,
    sub="me",
    kind="dedicated",
    state="ready",
    region="us-east-1",
    dns=("dns.tidbcloud.com",),
    vpce_id="vpce-a",
):
    return {
        "id": id,
        "sub": sub,
        "region": region,
        "kind": kind,
        "cluster_type": "dedicated",
        "display_name": f"ep-{id}",
        "service_name": SERVICE,
        "state": state,
        "vpce_id": vpce_id,
        "private_dns_names": list(dns) if dns else None,
        "az_count": None,
        "error_message": None,
        "requested_at": None,
        "ready_at": None,
    }


def test_admin_list_includes_shared_starter(admin_service):
    meta = _AdminMeta(
        [
            _admin_row(1, sub="me"),
            _admin_row(2, sub="__system__", kind="shared_starter"),
        ]
    )
    svc = _admin_svc(admin_service, meta)
    assert {r["id"] for r in svc.list_private_endpoints("me")} == {1, 2}


def test_admin_foreign_endpoint_is_404(admin_service):
    meta = _AdminMeta([_admin_row(1, sub="someone-else")])
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.NotFoundError):
        svc.get_private_endpoint("me", 1)


def test_admin_shared_starter_is_visible(admin_service):
    meta = _AdminMeta([_admin_row(2, sub="__system__", kind="shared_starter")])
    svc = _admin_svc(admin_service, meta)
    assert svc.get_private_endpoint("me", 2)["id"] == 2


def test_admin_create_refuses_starter_cluster_type(admin_service):
    svc = _admin_svc(admin_service, _AdminMeta())
    with pytest.raises(admin_service.ForbiddenError):
        svc.create_private_endpoint(
            "me", display_name="x", cluster_type="starter", service_name=SERVICE
        )


def test_admin_create_plan_limit(admin_service):
    meta = _AdminMeta(plan={"code": "free", "max_private_endpoints": 0})
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.ForbiddenError):
        svc.create_private_endpoint(
            "me", display_name="x", cluster_type="dedicated", service_name=SERVICE
        )


def test_admin_create_pending_request_limit(admin_service):
    meta = _AdminMeta(
        plan={"code": "pro", "max_private_endpoints": 5}, dedicated=0, pending=2
    )
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.ForbiddenError):
        svc.create_private_endpoint(
            "me", display_name="x", cluster_type="dedicated", service_name=SERVICE
        )


def test_admin_create_success(admin_service):
    meta = _AdminMeta(
        plan={"code": "pro", "max_private_endpoints": 5}, dedicated=1, pending=0
    )
    svc = _admin_svc(admin_service, meta)
    out = svc.create_private_endpoint(
        "me", display_name="x", cluster_type="dedicated", service_name=SERVICE
    )
    assert out["state"] == "requested"
    assert out["kind"] == "dedicated"
    assert meta.events and meta.events[-1]["action"] == "requested"


def test_admin_shared_starter_not_deletable(admin_service):
    meta = _AdminMeta([_admin_row(2, sub="__system__", kind="shared_starter")])
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.ForbiddenError):
        svc.delete_private_endpoint("me", 2)


def test_admin_delete_in_use_conflict(admin_service):
    meta = _AdminMeta([_admin_row(1)], conns={1: 1})
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.ConflictError):
        svc.delete_private_endpoint("me", 1)


def test_admin_delete_marks_delete_requested(admin_service):
    meta = _AdminMeta([_admin_row(1)])
    svc = _admin_svc(admin_service, meta)
    svc.delete_private_endpoint("me", 1)
    assert meta.rows[1]["state"] == "delete_requested"
    assert meta.events[-1]["action"] == "delete_requested"


def test_admin_delete_foreign_endpoint_is_404(admin_service):
    meta = _AdminMeta([_admin_row(1, sub="someone-else")])
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.NotFoundError):
        svc.delete_private_endpoint("me", 1)


def test_connection_requires_ready_endpoint(admin_service):
    meta = _AdminMeta([_admin_row(1, state="pending_acceptance")])
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.ForbiddenError):
        svc._validate_private_endpoint_for_connection("me", 1, "dns.tidbcloud.com")


def test_connection_requires_matching_host(admin_service):
    meta = _AdminMeta([_admin_row(1)])
    svc = _admin_svc(admin_service, meta)
    with pytest.raises(admin_service.ForbiddenError):
        svc._validate_private_endpoint_for_connection("me", 1, "other.example.com")


def test_connection_accepts_exact_and_suffix_host(admin_service):
    meta = _AdminMeta([_admin_row(1, dns=("dns.tidbcloud.com",))])
    svc = _admin_svc(admin_service, meta)
    svc._validate_private_endpoint_for_connection("me", 1, "dns.tidbcloud.com")
    svc._validate_private_endpoint_for_connection("me", 1, "svc.dns.tidbcloud.com")


def test_connection_rejects_wrong_region(admin_service):
    meta = _AdminMeta([_admin_row(1, region="eu-west-1")])
    svc = _admin_svc(admin_service, meta)  # svc.region stays us-east-1
    with pytest.raises(admin_service.NotFoundError):
        svc._validate_private_endpoint_for_connection("me", 1, "dns.tidbcloud.com")


def test_admin_delete_is_compare_and_set(admin_service):
    """PE21: a DELETE that loses the race returns 409 instead of clobbering the
    row (which could orphan a live endpoint if the worker advanced it first)."""
    meta = _AdminMeta([_admin_row(1)])
    svc = _admin_svc(admin_service, meta)
    original = meta.set_private_endpoint_state

    def worker_advances_first(endpoint_id, state, *, expected=None, **kwargs):
        # The worker moved the row on between the admin's read and its write.
        meta.rows[int(endpoint_id)]["state"] = "creating"
        return original(endpoint_id, state, expected=expected, **kwargs)

    meta.set_private_endpoint_state = worker_advances_first

    with pytest.raises(admin_service.ConflictError):
        svc.delete_private_endpoint("me", 1)
    assert meta.rows[1]["state"] == "creating"
    assert not any(e["action"] == "delete_requested" for e in meta.events)


def test_aws_client_returns_private_dns_names_as_strings():
    """The real API returns PrivateDnsNames as objects, not strings."""
    ec2 = boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="x",
        aws_secret_access_key="x",
    )
    stubber = Stubber(ec2)
    name = "privatelink-1.abc.clusters.tidb-cloud.com"
    stubber.add_response(
        "describe_vpc_endpoint_services",
        {
            "ServiceDetails": [
                {
                    "ServiceName": "com.amazonaws.vpce.us-east-1.vpce-svc-1",
                    "Owner": "143458967504",
                    "AvailabilityZones": ["us-east-1a"],
                    "PrivateDnsName": name,
                    "PrivateDnsNames": [{"PrivateDnsName": name}],
                }
            ]
        },
    )
    stubber.activate()

    svc = AwsClient(ec2).describe_service("com.amazonaws.vpce.us-east-1.vpce-svc-1")

    assert svc.private_dns_names == [name]


@pytest.mark.parametrize(
    "stored",
    [
        '["a.example.com"]',
        '[{"PrivateDnsName": "a.example.com"}]',
        [{"PrivateDnsName": "a.example.com"}],
        ["a.example.com", "a.example.com"],
    ],
)
def test_store_normalizes_private_dns_names(stored):
    """Rows written before the worker fix hold raw AWS objects."""
    from pytidb.ext.mcp.store import MetaStore

    assert MetaStore._parse_private_dns_names(None, stored) == ["a.example.com"]


@pytest.mark.parametrize("stored", [None, "", "not json", "{}", [None, 3]])
def test_store_private_dns_names_ignores_garbage(stored):
    from pytidb.ext.mcp.store import MetaStore

    assert MetaStore._parse_private_dns_names(None, stored) == []
