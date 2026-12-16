"""Endpoint worker: poll the meta DB and drive AWS VPC endpoints.

The worker never trusts the admin backend's validation (design principle P4):
every request is re-checked for region, service owner, AZ overlap, plan limits
and private-DNS clashes before any AWS call.
"""

from __future__ import annotations

import json
import logging
import signal
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .aws import AwsClient
from .config import Settings

log = logging.getLogger("endpoint_worker.worker")

# State machine: requested -> validating -> creating -> pending_acceptance ->
# enabling_dns -> ready. Terminal failure states: rejected, failed, expired.
# Delete path: ready/failed/rejected/expired -> delete_requested -> deleting ->
# deleted.
ACTIONABLE_STATES = frozenset(
    {
        "requested",
        "validating",
        "creating",
        "pending_acceptance",
        "enabling_dns",
        "delete_requested",
        "deleting",
    }
)
TERMINAL_STATES = frozenset({"ready", "rejected", "failed", "expired", "deleted"})

# Fixed, user-safe ``error_message`` values.  The raw AWS text is written to the
# events table instead: ``error_message`` is shown in the UI, so it must never
# echo an AWS response (which can carry request ids or infrastructure details).
MSG_DESCRIBE_FAILED = "Could not validate the endpoint service. See the events log."
MSG_CREATE_FAILED = "Could not create the VPC endpoint. See the events log."
MSG_VANISHED = "The VPC endpoint no longer exists."
MSG_ENABLE_DNS_FAILED = "Could not enable private DNS. See the events log."
MSG_DELETE_FAILED = "Could not delete the VPC endpoint. See the events log."
MSG_PENDING_TIMEOUT = "TiDB Cloud did not accept the connection in time."
MSG_AWS_ERROR = "AWS reported an error for this endpoint. See the events log."


class EndpointWorker:
    """Polls actionable rows and drives the AWS lifecycle."""

    def __init__(
        self,
        *,
        settings: Settings,
        meta,
        aws: AwsClient,
    ) -> None:
        self._settings = settings
        self._meta = meta
        self._aws = aws
        self._stop = False
        self._last_reconcile = 0.0

    def request_stop(self) -> None:
        self._stop = True

    # -- main loop -----------------------------------------------------------

    def run(self) -> None:
        log.info(
            "endpoint worker starting region=%s worker_id=%s",
            self._settings.region,
            self._settings.worker_id,
        )
        while not self._stop:
            try:
                self._tick()
            except Exception:  # noqa: BLE001 - log and continue
                log.exception("worker tick failed")
            self._touch_heartbeat()
            # Sleep in small increments so SIGTERM is honoured promptly.
            for _ in range(self._settings.poll_seconds):
                if self._stop:
                    break
                time.sleep(1)
        log.info("endpoint worker stopped")

    def _touch_heartbeat(self) -> None:
        try:
            with open("/tmp/heartbeat", "w") as fh:
                fh.write(str(time.time()))
        except OSError:
            pass

    def _tick(self) -> None:
        rows = self._meta.list_actionable_private_endpoints()
        for row in rows:
            if self._stop:
                return
            try:
                self._process_row(row)
            except Exception:  # noqa: BLE001
                log.exception("failed to process endpoint id=%s", row.get("id"))
        if (
            time.monotonic() - self._last_reconcile
            >= self._settings.reconcile_interval_seconds
        ):
            self._reconcile()
            self._last_reconcile = time.monotonic()

    # -- per-row state machine -----------------------------------------------

    def _process_row(self, row: dict[str, Any]) -> None:
        state = row["state"]
        endpoint_id = int(row["id"])
        # Claim the lease so two workers (if any) don't act on the same row.
        if not self._meta.claim_private_endpoint_lease(
            endpoint_id,
            state,
            self._settings.worker_id,
            self._settings.lease_ttl_seconds,
        ):
            return
        try:
            if state == "requested":
                self._handle_requested(row)
            elif state in (
                "validating",
                "creating",
                "pending_acceptance",
                "enabling_dns",
            ):
                self._handle_in_progress(row)
            elif state == "delete_requested":
                self._handle_delete_requested(row)
            elif state == "deleting":
                self._handle_deleting(row)
        finally:
            # Release the lease so the next transition runs on the next poll
            # instead of waiting out the TTL.  Every transition is a
            # compare-and-set, so a second worker can never double-write.
            self._meta.release_private_endpoint_lease(
                endpoint_id, self._settings.worker_id
            )

    def _handle_requested(self, row: dict[str, Any]) -> None:
        endpoint_id = int(row["id"])
        service_name = row["service_name"]

        # 1. Region check.
        if not service_name.startswith(f"com.amazonaws.vpce.{self._settings.region}."):
            self._reject(
                endpoint_id,
                "requested",
                f"Service name must be in region {self._settings.region}",
            )
            return

        # 2. Service exists + owner allowlist.
        try:
            svc = self._aws.describe_service(service_name)
        except Exception as exc:  # noqa: BLE001 - transient; retry next poll (PE18)
            log.warning(
                "%s id=%s service=%s: %s",
                MSG_DESCRIBE_FAILED,
                endpoint_id,
                service_name,
                exc,
            )
            return
        if svc is None:
            self._reject(endpoint_id, "requested", "Endpoint service does not exist.")
            return
        if svc.owner not in self._settings.allowed_service_owners:
            self._reject(
                endpoint_id,
                "requested",
                "This service is not a TiDB Cloud endpoint service.",
            )
            return

        # 3. AZ overlap.
        common_azs = [
            az
            for az in svc.availability_zones
            if az in self._settings.endpoint_subnets_by_az
        ]
        if not common_azs:
            supported = ", ".join(sorted(self._settings.endpoint_subnets_by_az))
            self._reject(
                endpoint_id,
                "requested",
                f"No overlapping availability zone. Supported AZs: {supported}",
            )
            return

        # 4. Plan limit (live rows only -- failed/rejected/expired do not count).
        plan = self._meta.get_plan(row["sub"], default_plan="free")
        used = self._meta.count_dedicated_endpoints(row["sub"])
        if used > int(plan["max_private_endpoints"]):
            # The user's plan may have been downgraded; reject rather than
            # create an endpoint they shouldn't have.
            self._reject(
                endpoint_id,
                "requested",
                f"Plan '{plan['code']}' does not allow additional endpoints.",
            )
            return

        # 5. Private-DNS clash: reuse a *ready* endpoint for the same service
        # (creating a duplicate would clash on private DNS); otherwise, if a
        # same-service row is still in flight, wait for it to settle instead of
        # creating a second endpoint.
        existing = self._meta.find_private_endpoint_for_service(service_name)
        if existing is not None and int(existing["id"]) != endpoint_id:
            reused = self._meta.mark_private_endpoint_ready(
                endpoint_id,
                vpce_id=existing["vpce_id"],
                private_dns_names=existing.get("private_dns_names")
                or svc.private_dns_names,
                az_count=int(existing.get("az_count") or len(common_azs)),
                expected="requested",
                lease_owner=self._settings.worker_id,
            )
            if reused:
                self._event(endpoint_id, "reused_existing")
            return
        competing = self._meta.find_competing_endpoint_for_service(
            service_name, endpoint_id
        )
        if competing is not None:
            log.info(
                "endpoint id=%s waiting for competing endpoint id=%s on service=%s",
                endpoint_id,
                competing["id"],
                service_name,
            )
            return

        # 6. Create the endpoint. The compare-and-set means a user DELETE that
        # lands while we are between steps is never overwritten.
        if not self._set_state(endpoint_id, "creating", expected="requested"):
            return
        self._create_endpoint(row, endpoint_id, svc, expected="creating")

    def _create_endpoint(
        self, row: dict[str, Any], endpoint_id: int, svc, *, expected: str
    ) -> None:
        common_azs = [
            az
            for az in svc.availability_zones
            if az in self._settings.endpoint_subnets_by_az
        ]
        subnet_ids = [self._settings.endpoint_subnets_by_az[az] for az in common_azs]
        try:
            ep = self._aws.create_vpc_endpoint(
                service_name=row["service_name"],
                vpc_id=self._settings.vpc_id,
                subnet_ids=subnet_ids,
                security_group_ids=[self._settings.endpoint_security_group_id],
                client_token=row["request_uuid"],
            )
        except Exception as exc:  # noqa: BLE001
            self._fail(endpoint_id, expected, MSG_CREATE_FAILED, detail=str(exc))
            return
        self._meta.update_private_endpoint_aws(
            endpoint_id, vpce_id=ep.vpce_id, az_count=len(common_azs)
        )
        if self._set_state(endpoint_id, "pending_acceptance", expected=expected):
            self._event(endpoint_id, f"state:{expected}->pending_acceptance")

    def _handle_in_progress(self, row: dict[str, Any]) -> None:
        endpoint_id = int(row["id"])
        state = row["state"]
        vpce_id = row.get("vpce_id")
        if not vpce_id:
            if state == "creating":
                # Crash recovery: the create may have landed but we lost the id.
                recovered = self._aws.find_endpoint_by_request_id(row["request_uuid"])
                if recovered is not None:
                    vpce_id = recovered.vpce_id
                    self._meta.update_private_endpoint_aws(endpoint_id, vpce_id=vpce_id)
                else:
                    # No endpoint for our ClientToken: retrying the create with
                    # the same token is idempotent and safe (PE12).
                    self._retry_create(row, endpoint_id)
                    return
            else:
                self._fail(endpoint_id, state, MSG_VANISHED)
                return

        if state == "creating":
            if self._set_state(endpoint_id, "pending_acceptance", expected="creating"):
                self._event(endpoint_id, "state:creating->pending_acceptance")
            return

        # Acceptance timeout: TiDB Cloud never accepted the connection.
        if state == "pending_acceptance" and self._past_acceptance_timeout(row):
            self._expire(endpoint_id, vpce_id, expected="pending_acceptance")
            return

        # Poll AWS.
        try:
            ep = self._aws.describe_vpc_endpoint(vpce_id)
        except Exception as exc:  # noqa: BLE001 - transient; retry next poll (PE18)
            log.warning(
                "%s id=%s vpce=%s: %s", MSG_AWS_ERROR, endpoint_id, vpce_id, exc
            )
            return
        if ep is None:
            self._fail(endpoint_id, state, MSG_VANISHED)
            return
        if ep.state == "available":
            if state == "pending_acceptance":
                # Enable private DNS.
                try:
                    self._aws.modify_private_dns(vpce_id, True)
                except Exception as exc:  # noqa: BLE001 - transient; retry (PE18)
                    log.warning(
                        "%s id=%s vpce=%s: %s",
                        MSG_ENABLE_DNS_FAILED,
                        endpoint_id,
                        vpce_id,
                        exc,
                    )
                    return
                if self._set_state(
                    endpoint_id, "enabling_dns", expected="pending_acceptance"
                ):
                    self._event(endpoint_id, "state:pending_acceptance->enabling_dns")
                return
            if state == "enabling_dns":
                try:
                    svc = self._aws.describe_service(row["service_name"])
                except Exception as exc:  # noqa: BLE001 - transient; retry (PE18)
                    log.warning(
                        "%s id=%s service=%s: %s",
                        MSG_DESCRIBE_FAILED,
                        endpoint_id,
                        row["service_name"],
                        exc,
                    )
                    return
                dns_names = svc.private_dns_names if svc else []
                if self._meta.mark_private_endpoint_ready(
                    endpoint_id,
                    vpce_id=vpce_id,
                    private_dns_names=dns_names,
                    az_count=int(row.get("az_count") or 0),
                    expected="enabling_dns",
                    lease_owner=self._settings.worker_id,
                ):
                    self._event(endpoint_id, "state:enabling_dns->ready")
        elif ep.state == "rejected":
            self._reject(
                endpoint_id, state, "TiDB Cloud rejected the connection request."
            )
        elif ep.state in ("deleted", "deleting"):
            self._fail(
                endpoint_id, state, f"AWS endpoint is {ep.state}.", vpce_id=vpce_id
            )
        elif ep.state == "failed":
            self._fail(
                endpoint_id, state, "AWS endpoint creation failed.", vpce_id=vpce_id
            )

    def _retry_create(self, row: dict[str, Any], endpoint_id: int) -> None:
        """Re-issue ``CreateVpcEndpoint`` with the same ``ClientToken`` (PE12)."""
        try:
            svc = self._aws.describe_service(row["service_name"])
        except Exception as exc:  # noqa: BLE001 - transient; retry next poll (PE18)
            log.warning(
                "%s id=%s service=%s: %s",
                MSG_DESCRIBE_FAILED,
                endpoint_id,
                row["service_name"],
                exc,
            )
            return
        if svc is None:
            self._reject(endpoint_id, "creating", "Endpoint service does not exist.")
            return
        if not any(
            az in self._settings.endpoint_subnets_by_az for az in svc.availability_zones
        ):
            supported = ", ".join(sorted(self._settings.endpoint_subnets_by_az))
            self._reject(
                endpoint_id,
                "creating",
                f"No overlapping availability zone. Supported AZs: {supported}",
            )
            return
        self._create_endpoint(row, endpoint_id, svc, expected="creating")

    def _handle_delete_requested(self, row: dict[str, Any]) -> None:
        endpoint_id = int(row["id"])
        # Defense in depth (P4): never delete an endpoint a connection uses,
        # even if the admin backend's check were bypassed.
        if self._meta.count_connections_using_endpoint(endpoint_id) > 0:
            self._fail(
                endpoint_id,
                "delete_requested",
                "This private endpoint is still used by a connection; "
                "refusing to delete it.",
            )
            return
        vpce_id = row.get("vpce_id")
        if not vpce_id:
            self._meta.mark_private_endpoint_deleted(
                endpoint_id,
                expected="delete_requested",
                lease_owner=self._settings.worker_id,
            )
            return
        # Reference count: never delete an endpoint another row still uses (PE4).
        try:
            deleted = self._delete_endpoint_if_unreferenced(endpoint_id, vpce_id)
        except Exception as exc:  # noqa: BLE001 - transient; retry next poll (PE18)
            log.warning(
                "%s id=%s vpce=%s: %s", MSG_DELETE_FAILED, endpoint_id, vpce_id, exc
            )
            return
        if not deleted:
            # A different row still references the endpoint: drop only this row.
            self._meta.mark_private_endpoint_deleted(
                endpoint_id,
                expected="delete_requested",
                lease_owner=self._settings.worker_id,
            )
            return
        if self._set_state(endpoint_id, "deleting", expected="delete_requested"):
            self._event(endpoint_id, "state:delete_requested->deleting")

    def _handle_deleting(self, row: dict[str, Any]) -> None:
        endpoint_id = int(row["id"])
        vpce_id = row.get("vpce_id")
        if not vpce_id:
            self._meta.mark_private_endpoint_deleted(
                endpoint_id,
                expected="deleting",
                lease_owner=self._settings.worker_id,
            )
            return
        try:
            ep = self._aws.describe_vpc_endpoint(vpce_id)
        except Exception as exc:  # noqa: BLE001 - transient; retry next poll (PE18)
            log.warning(
                "%s id=%s vpce=%s: %s", MSG_AWS_ERROR, endpoint_id, vpce_id, exc
            )
            return
        if ep is None or ep.state == "deleted":
            self._meta.mark_private_endpoint_deleted(
                endpoint_id,
                expected="deleting",
                lease_owner=self._settings.worker_id,
            )

    # -- reconciliation ------------------------------------------------------

    def _reconcile(self) -> None:
        """Detect vanished endpoints and orphan tagged endpoints."""
        try:
            managed = self._aws.list_managed_endpoints()
        except Exception:  # noqa: BLE001
            log.exception("reconciliation: list_managed_endpoints failed")
            return
        managed_ids = {ep.vpce_id for ep in managed}
        db_vpce_ids: set[str] = set()
        # Compare against *all* non-deleted rows (including ready), so a ready
        # endpoint that vanished from AWS is noticed too (PE6).
        for row in self._meta.list_active_private_endpoints():
            vpce_id = row.get("vpce_id")
            if not vpce_id:
                continue
            db_vpce_ids.add(vpce_id)
            if vpce_id in managed_ids:
                continue
            # The seeded shared_starter row points at the Terraform-created meta
            # DB endpoint, which is not tagged managed-by, so it is never in the
            # managed list. It is not ours to reconcile: leave it ready (PE17).
            if row.get("kind") == "shared_starter":
                continue
            # Not in the tagged list. It may still exist and simply be untagged
            # (a reused endpoint), or DescribeVpcEndpoints may be eventually
            # consistent right after a create. Confirm with a direct describe
            # before treating it as vanished (PE17).
            try:
                ep = self._aws.describe_vpc_endpoint(vpce_id)
            except Exception:  # noqa: BLE001 - transient; retry next reconcile
                log.exception(
                    "reconciliation: describe vpce=%s failed; skipping", vpce_id
                )
                continue
            if ep is not None and ep.state != "deleted":
                continue
            # The row references an endpoint that no longer exists in AWS.
            state = row["state"]
            if state == "deleting":
                log.warning(
                    "endpoint id=%s vpce=%s is gone; marking deleted",
                    row["id"],
                    vpce_id,
                )
                self._meta.mark_private_endpoint_deleted(
                    int(row["id"]), expected="deleting"
                )
            else:
                log.warning(
                    "endpoint id=%s references vanished vpce=%s; marking failed",
                    row["id"],
                    vpce_id,
                )
                # Reconciliation holds no lease, so it must not check one (PE5).
                self._meta.set_private_endpoint_state(
                    int(row["id"]), "failed", expected=state, error_message=MSG_VANISHED
                )
                self._event(
                    int(row["id"]), "reconcile", f"vpce {vpce_id} vanished from AWS"
                )
        # Orphan endpoints: tagged but no DB row. Log + metric, do NOT delete.
        orphans = managed_ids - db_vpce_ids
        if orphans:
            log.warning(
                "OrphanEndpoints count=%d vpce_ids=%s",
                len(orphans),
                ",".join(sorted(orphans)),
            )
        # EMF needs one numeric value per metric, so emit one metric per state.
        for state, count in sorted(self._count_by_state().items()):
            self._emit_metrics(
                {"EndpointsByState": count},
                {"region": self._settings.region, "state": state},
            )
        self._emit_metrics({"OrphanEndpoints": len(orphans), "WorkerLoopErrors": 0})

    # -- helpers -------------------------------------------------------------

    def _count_by_state(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self._meta.list_active_private_endpoints():
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        return counts

    def _emit_metrics(
        self, metrics: dict[str, int], dimensions: dict[str, str] | None = None
    ) -> None:
        dims = dict(dimensions or {"region": self._settings.region})
        log.info(
            json.dumps(
                {
                    "_aws": {
                        "Timestamp": int(time.time() * 1000),
                        "CloudWatchMetrics": [
                            {
                                "Namespace": "mcp/endpoint-worker",
                                "Dimensions": [list(dims)],
                                "Metrics": [
                                    {"Name": name, "Unit": "Count"} for name in metrics
                                ],
                            }
                        ],
                    },
                    **dims,
                    **metrics,
                }
            )
        )

    def _past_acceptance_timeout(self, row: dict[str, Any]) -> bool:
        requested_at = row.get("requested_at")
        if not isinstance(requested_at, datetime):
            return False
        if requested_at.tzinfo is None:
            # ``requested_at`` is stored as UTC; assume UTC when tz-naive (PE14).
            requested_at = requested_at.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - requested_at
        return age > timedelta(seconds=self._settings.acceptance_timeout_seconds)

    def _delete_endpoint_if_unreferenced(self, endpoint_id: int, vpce_id: str) -> bool:
        """Delete an AWS endpoint only when this is the last row using it (PE4).

        Returns ``True`` when the delete was issued, ``False`` when another row
        still references the endpoint (so it must not be deleted).
        """
        if self._count_rows_for_vpce(vpce_id) > 1:
            return False
        self._aws.delete_vpc_endpoint(vpce_id)
        return True

    def _count_rows_for_vpce(self, vpce_id: str) -> int:
        return self._meta.count_private_endpoints_by_vpce(vpce_id)

    def _set_state(
        self,
        endpoint_id: int,
        state: str,
        *,
        expected: str,
        error_message: str | None = None,
    ) -> bool:
        """Compare-and-set ``expected`` -> ``state`` while holding our lease."""
        return self._meta.set_private_endpoint_state(
            endpoint_id,
            state,
            expected=expected,
            lease_owner=self._settings.worker_id,
            error_message=error_message,
        )

    def _reject(
        self, endpoint_id: int, expected: str, message: str, detail: str | None = None
    ) -> bool:
        changed = self._set_state(
            endpoint_id, "rejected", expected=expected, error_message=message
        )
        self._event(endpoint_id, "rejected", detail or message)
        return changed

    def _fail(
        self,
        endpoint_id: int,
        expected: str,
        message: str,
        detail: str | None = None,
        *,
        vpce_id: str | None = None,
    ) -> bool:
        changed = self._set_state(
            endpoint_id, "failed", expected=expected, error_message=message
        )
        self._event(endpoint_id, "failed", detail or message)
        if changed and vpce_id:
            # A failed row no longer counts against the plan, so an AWS endpoint
            # it still references would keep costing money outside the quota and
            # hold private DNS for the service. Delete it unless another row
            # still uses it (PE18, PE4).
            try:
                self._delete_endpoint_if_unreferenced(endpoint_id, vpce_id)
            except Exception:  # noqa: BLE001 - best effort
                log.exception(
                    "failed to delete endpoint id=%s vpce=%s after failure",
                    endpoint_id,
                    vpce_id,
                )
        return changed

    def _expire(
        self, endpoint_id: int, vpce_id: str | None = None, *, expected: str
    ) -> None:
        # Delete the AWS endpoint to stop the cost, then mark expired. The delete
        # goes through the same reference-count check as a user delete (PE4).
        if vpce_id:
            try:
                self._delete_endpoint_if_unreferenced(endpoint_id, vpce_id)
            except Exception:  # noqa: BLE001 - best effort; still expire the row
                log.exception(
                    "failed to delete expired endpoint id=%s vpce=%s",
                    endpoint_id,
                    vpce_id,
                )
        if self._set_state(
            endpoint_id, "expired", expected=expected, error_message=MSG_PENDING_TIMEOUT
        ):
            self._event(endpoint_id, "expired")

    def _event(self, endpoint_id: int, action: str, detail: str | None = None) -> None:
        self._meta.insert_private_endpoint_event(
            endpoint_id=endpoint_id,
            actor=f"worker:{self._settings.worker_id}",
            action=action,
            detail=detail,
        )


def install_signal_handlers(worker: EndpointWorker) -> None:
    """Stop the worker on SIGTERM/SIGINT after finishing the current step."""
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.request_stop())
