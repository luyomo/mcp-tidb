"""AWS VPC endpoint operations, isolated behind a thin wrapper.

Keeping every EC2 call in one module makes the worker portable to EKS: the
module is the only thing that needs to change if boto3 is swapped for a
sidecar or a different SDK.

The worker's task role only allows creating endpoints for TiDB Cloud services
and only inside our VPC / SG / subnets, so these calls can never reach
unrelated infrastructure.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from botocore.exceptions import ClientError

log = logging.getLogger("endpoint_worker.aws")

MANAGED_BY_TAG = "managed-by"
MANAGED_BY_VALUE = "mcp-endpoint-worker"
REQUEST_ID_TAG = "mcp:request-id"

# EC2 raises these instead of returning an empty list; map them to ``None``
# so a missing service / endpoint is "not found" rather than a hard failure.
NOT_FOUND_CODES = frozenset({"InvalidServiceName", "InvalidVpcEndpointId.NotFound"})


def _client_error_code(exc: Exception) -> str | None:
    """Return the AWS error ``Code`` of a botocore ``ClientError``."""
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code")
    return None


class VpcEndpointDeleteError(RuntimeError):
    """``DeleteVpcEndpoints`` refused the request (reported in ``Unsuccessful``)."""

    def __init__(self, vpce_id: str, unsuccessful: list) -> None:
        self.vpce_id = vpce_id
        self.unsuccessful = unsuccessful
        super().__init__(f"DeleteVpcEndpoints refused {vpce_id}: {unsuccessful}")


@dataclass
class EndpointServiceInfo:
    service_name: str
    owner: str
    availability_zones: list[str]
    private_dns_names: list[str]


@dataclass
class VpcEndpointState:
    vpce_id: str
    state: str  # pendingAcceptance | available | deleted | deleting | failed | ...
    service_name: str
    tags: dict[str, str]


def dns_names_from_service(svc: dict) -> list[str]:
    """Return the service's private DNS names as plain strings.

    ``DescribeVpcEndpointServices`` returns ``PrivateDnsNames`` as a list of
    ``{"PrivateDnsName": ...}`` objects (plus a singular ``PrivateDnsName``).
    """
    names: list[str] = []
    for item in svc.get("PrivateDnsNames") or []:
        name = item.get("PrivateDnsName") if isinstance(item, dict) else item
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    single = svc.get("PrivateDnsName")
    if isinstance(single, str) and single and single not in names:
        names.append(single)
    return names


class AwsClient:
    """Thin wrapper around boto3 EC2 for VPC endpoint operations."""

    def __init__(self, ec2_client) -> None:
        self._ec2 = ec2_client

    # -- service lookup / validation -----------------------------------------

    def describe_service(self, service_name: str) -> EndpointServiceInfo | None:
        """Return service metadata, or ``None`` if the service does not exist."""
        try:
            resp = self._ec2.describe_vpc_endpoint_services(ServiceNames=[service_name])
        except ClientError as exc:
            if _client_error_code(exc) in NOT_FOUND_CODES:
                return None
            raise
        services = resp.get("ServiceDetails", [])
        if not services:
            return None
        svc = services[0]
        return EndpointServiceInfo(
            service_name=svc["ServiceName"],
            owner=svc.get("Owner", ""),
            availability_zones=list(svc.get("AvailabilityZones", [])),
            private_dns_names=dns_names_from_service(svc),
        )

    # -- endpoint lifecycle --------------------------------------------------

    def create_vpc_endpoint(
        self,
        *,
        service_name: str,
        vpc_id: str,
        subnet_ids: list[str],
        security_group_ids: list[str],
        client_token: str,
    ) -> VpcEndpointState:
        """Create an interface VPC endpoint. Idempotent via ``client_token``."""
        resp = self._ec2.create_vpc_endpoint(
            VpcEndpointType="Interface",
            VpcId=vpc_id,
            ServiceName=service_name,
            SubnetIds=subnet_ids,
            SecurityGroupIds=security_group_ids,
            ClientToken=client_token,
            PrivateDnsEnabled=False,  # enabled separately once accepted
            TagSpecifications=[
                {
                    "ResourceType": "vpc-endpoint",
                    "Tags": [
                        {"Key": MANAGED_BY_TAG, "Value": MANAGED_BY_VALUE},
                        {"Key": REQUEST_ID_TAG, "Value": client_token},
                    ],
                }
            ],
        )
        ep = resp["VpcEndpoint"]
        return self._to_state(ep)

    def describe_vpc_endpoint(self, vpce_id: str) -> VpcEndpointState | None:
        try:
            resp = self._ec2.describe_vpc_endpoints(VpcEndpointIds=[vpce_id])
        except ClientError as exc:
            if _client_error_code(exc) in NOT_FOUND_CODES:
                return None
            raise
        endpoints = resp.get("VpcEndpoints", [])
        if not endpoints:
            return None
        return self._to_state(endpoints[0])

    def find_endpoint_by_request_id(self, request_id: str) -> VpcEndpointState | None:
        """Recover an endpoint after a crash mid-create, using our tag."""
        resp = self._ec2.describe_vpc_endpoints(
            Filters=[
                {"Name": f"tag:{REQUEST_ID_TAG}", "Values": [request_id]},
            ]
        )
        endpoints = resp.get("VpcEndpoints", [])
        if not endpoints:
            return None
        return self._to_state(endpoints[0])

    def list_managed_endpoints(self) -> list[VpcEndpointState]:
        """All endpoints tagged as managed by this worker (for reconciliation)."""
        resp = self._ec2.describe_vpc_endpoints(
            Filters=[
                {"Name": f"tag:{MANAGED_BY_TAG}", "Values": [MANAGED_BY_VALUE]},
            ]
        )
        return [self._to_state(ep) for ep in resp.get("VpcEndpoints", [])]

    def modify_private_dns(self, vpce_id: str, enabled: bool) -> None:
        self._ec2.modify_vpc_endpoint(VpcEndpointId=vpce_id, PrivateDnsEnabled=enabled)

    def delete_vpc_endpoint(self, vpce_id: str) -> None:
        resp = self._ec2.delete_vpc_endpoints(VpcEndpointIds=[vpce_id])
        # ``DeleteVpcEndpoints`` reports per-id refusals in ``Unsuccessful``
        # without raising; surface them so the row does not move to ``deleting``
        # while the endpoint still exists.
        unsuccessful = resp.get("Unsuccessful") or []
        if unsuccessful:
            raise VpcEndpointDeleteError(vpce_id, unsuccessful)

    # -- helpers --------------------------------------------------------------

    @staticmethod
    def _to_state(ep: dict) -> VpcEndpointState:
        tags = {t["Key"]: t["Value"] for t in ep.get("Tags", [])}
        return VpcEndpointState(
            vpce_id=ep["VpcEndpointId"],
            state=ep.get("State", ""),
            service_name=ep.get("ServiceName", ""),
            tags=tags,
        )
