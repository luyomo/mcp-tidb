"""Round-2 probes: new regressions (run from repo root, PYTHONPATH=endpoint-worker)."""

import sys

sys.path.insert(0, "tests")
import test_private_endpoints as t  # noqa: E402

S = t.SERVICE


def show(name, bug, detail):
    print(f"{'BUG ' if bug else 'ok  '} {name}: {detail}")


# R2-1: two requests for the same service at once wait for each other forever
meta = t._FakeMeta([t._row(1, sub="alice"), t._row(2, sub="bob")])
aws = t._FakeAws(services={S: t._service_info()})
w = t._worker(meta, aws)
for _ in range(5):  # five polls
    for r in meta.list_actionable_private_endpoints():
        w._process_row(dict(r))
show(
    "R2-1 same-service deadlock",
    meta.rows[1]["state"] == "requested" and meta.rows[2]["state"] == "requested",
    f"after 5 polls: row1={meta.rows[1]['state']} row2={meta.rows[2]['state']}, "
    f"creates={len(aws.called('create'))}",
)

# R2-2: reconcile marks the shared_starter row (Terraform endpoint, not tagged
# managed-by) and anyone reusing it as failed
shared = t._row(1, state="ready", vpce_id="vpce-META", sub="__system__",
                kind="shared_starter")
reuser = t._row(2, state="ready", vpce_id="vpce-META", sub="bob")
ours = t._row(3, state="ready", vpce_id="vpce-OURS", sub="carol")
meta = t._FakeMeta([shared, reuser, ours])
aws = t._FakeAws(endpoints={
    # The meta DB endpoint exists and is available, but has no managed-by tag.
    "vpce-META": t._vpc_endpoint("vpce-META"),
    "vpce-OURS": t._vpc_endpoint("vpce-OURS", tags={t.MANAGED_BY_TAG: t.MANAGED_BY_VALUE}),
})
w = t._worker(meta, aws)
w._reconcile()
show(
    "R2-2 reconcile fails shared_starter",
    meta.rows[1]["state"] == "failed",
    f"shared_starter={meta.rows[1]['state']} reuser={meta.rows[2]['state']} "
    f"ours={meta.rows[3]['state']}",
)
