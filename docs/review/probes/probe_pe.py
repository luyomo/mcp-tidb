"""Probe private-endpoint worker bugs with trae's own fakes (no AWS, no DB)."""

import sys

sys.path.insert(0, "tests")
import test_private_endpoints as t  # noqa: E402

import boto3  # noqa: E402
from botocore.stub import Stubber  # noqa: E402
from endpoint_worker.aws import AwsClient  # noqa: E402

S = t.SERVICE


def show(name, ok, detail):
    print(f"{'BUG ' if ok else 'ok  '} {name}: {detail}")


# P1: reuse of a row that is only pending_acceptance (not accepted by TiDB Cloud)
meta = t._FakeMeta(
    [
        t._row(1, state="pending_acceptance", vpce_id="vpce-A", sub="alice"),
        t._row(2, state="requested", sub="bob"),
    ]
)
aws = t._FakeAws(services={S: t._service_info()})
w = t._worker(meta, aws)
w._process_row(dict(meta.rows[2]))
show(
    "P1 reuse pending",
    meta.rows[2]["state"] == "ready",
    f"bob row state={meta.rows[2]['state']} vpce={meta.rows[2].get('vpce_id')} "
    f"while alice row is {meta.rows[1]['state']}",
)

# P1b: reuse of an expired / failed row (AWS endpoint already deleted)
for st in ("expired", "failed", "rejected", "deleting", "delete_requested"):
    meta = t._FakeMeta(
        [
            t._row(1, state=st, vpce_id="vpce-A", sub="alice"),
            t._row(2, state="requested", sub="bob"),
        ]
    )
    w = t._worker(meta, t._FakeAws(services={S: t._service_info()}))
    w._process_row(dict(meta.rows[2]))
    show(
        f"P1b reuse {st}",
        meta.rows[2]["state"] == "ready",
        f"bob -> {meta.rows[2]['state']}",
    )

# P2: alice's pending row expires and deletes the vpce bob is 'ready' on
from datetime import datetime, timedelta  # noqa: E402

meta = t._FakeMeta(
    [
        t._row(
            1,
            state="pending_acceptance",
            vpce_id="vpce-A",
            sub="alice",
            requested_at=datetime.utcnow() - timedelta(days=8),
        ),
        t._row(2, state="ready", vpce_id="vpce-A", sub="bob"),
    ]
)
aws = t._FakeAws(
    services={S: t._service_info()},
    endpoints={"vpce-A": t._vpc_endpoint("vpce-A", "pendingAcceptance")},
)
w = t._worker(meta, aws)
w._process_row(dict(meta.rows[1]))
show(
    "P2 expire ignores refcount",
    "vpce-A" in aws.deleted,
    f"deleted={aws.deleted}, bob row still {meta.rows[2]['state']}",
)

# P3: reconcile ignores ready rows -> every ready endpoint is an 'orphan';
# a ready endpoint that vanished is never noticed
meta = t._FakeMeta(
    [
        t._row(1, state="ready", vpce_id="vpce-A"),
        t._row(2, state="ready", vpce_id="vpce-GONE"),
    ]
)
aws = t._FakeAws(
    endpoints={
        "vpce-A": t._vpc_endpoint("vpce-A", tags={t.MANAGED_BY_TAG: t.MANAGED_BY_VALUE})
    }
)
w = t._worker(meta, aws)
import logging  # noqa: E402

msgs = []
h = logging.Handler()
h.emit = lambda r: msgs.append(r.getMessage())
logging.getLogger("endpoint_worker.worker").addHandler(h)
logging.getLogger("endpoint_worker.worker").setLevel(logging.INFO)
w._reconcile()
show(
    "P3 reconcile",
    any("OrphanEndpoints count=1" in m for m in msgs)
    and meta.rows[2]["state"] == "ready",
    f"orphan log={[m for m in msgs if 'Orphan' in m]}, vanished row 2 state={meta.rows[2]['state']}",
)
show(
    "P3b EMF value",
    any('"EndpointsByState": {' in m for m in msgs),
    "EndpointsByState emitted as a dict (EMF needs numbers)",
)

# P4: lifecycle overwrite of a delete request (no compare-and-set)
meta = t._FakeMeta([t._row(1, state="requested", sub="alice")])
aws = t._FakeAws(services={S: t._service_info()})
orig = aws.create_vpc_endpoint


def create_and_user_deletes(**kw):
    ep = orig(**kw)
    meta.rows[1]["state"] = "delete_requested"  # admin DELETE lands mid-call
    return ep


aws.create_vpc_endpoint = create_and_user_deletes
w = t._worker(meta, aws)
w._process_row(dict(meta.rows[1]))
show(
    "P4 delete overwritten",
    meta.rows[1]["state"] == "pending_acceptance",
    f"after user's delete, row state={meta.rows[1]['state']}",
)

# P5: real AwsClient against botocore stubs
ec2 = boto3.client(
    "ec2", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"
)
st = Stubber(ec2)
st.add_client_error(
    "describe_vpc_endpoint_services",
    "InvalidServiceName",
    "The Vpc Endpoint Service 'x' does not exist",
)
st.add_client_error(
    "describe_vpc_endpoints",
    "InvalidVpcEndpointId.NotFound",
    "The Vpc Endpoint Id 'vpce-1' does not exist",
)
st.add_response(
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
st.activate()
c = AwsClient(ec2)
for name, fn in (
    ("describe_service(missing)", lambda: c.describe_service("x")),
    ("describe_vpc_endpoint(missing)", lambda: c.describe_vpc_endpoint("vpce-1")),
    ("delete_vpc_endpoint(unsuccessful)", lambda: c.delete_vpc_endpoint("vpce-1")),
):
    try:
        r = fn()
        # "delete" is the one call whose bug is *not raising*; the describe
        # calls are buggy when they *do* raise. So the expected-bug flag is
        # inverted between the two branches for the delete case.
        show(f"P5 {name}", name.startswith("delete"), f"returned {r!r} (no error)")
    except Exception as e:  # noqa: BLE001
        show(f"P5 {name}", not name.startswith("delete"), f"raises {type(e).__name__}")
