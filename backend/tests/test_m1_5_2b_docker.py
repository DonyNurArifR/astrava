"""M1.5-2b: the Docker backend against the REAL daemon and the built images (no skips).

Every test creates containers with the broker's own code path (service.handle -> DockerBackend ->
Engine). Negative security claims are asserted from inside the container. Each test ends with a
leftover audit: no astrava container or volume may remain.
"""

import time
import uuid

import pytest

from astrava_broker.contract import MAX_OUTPUT_BYTES, StopReason
from astrava_broker.docker_backend import DockerBackend
from astrava_broker.docker_engine import Engine
from tests.m152a_support import create_args
from tests.m152b_support import (
    SOCKET,
    call,
    create_worker,
    leftovers,
    make_docker_service,
    new_ids,
    record_for,
    require_daemon,
    wait_state,
)

pytestmark = pytest.mark.docker


_BASELINE: dict = {"names": set(), "vols": set()}


@pytest.fixture(scope="module", autouse=True)
def _daemon():
    require_daemon()


@pytest.fixture(autouse=True)
def _baseline():
    """Objects that already existed before a test are not its leftovers; only NEW ones fail it."""
    names, vols = leftovers()
    _BASELINE["names"], _BASELINE["vols"] = set(names), set(vols)
    yield


@pytest.fixture
def worker_svc(tmp_path):
    svc = make_docker_service(tmp_path, image="worker")
    yield svc
    _purge(svc)


@pytest.fixture
def probe_svc(tmp_path):
    svc = make_docker_service(tmp_path, image="probe")
    yield svc
    _purge(svc)


def _purge(svc) -> None:
    """Best-effort teardown of anything a failing test left running (the leftover audit asserts)."""
    for rec in svc.backend.list_active():
        try:
            svc.backend.kill(rec.worker_run_id, StopReason.TERMINATED, time.time())
            svc.backend.remove(rec.worker_run_id)
        except Exception:  # noqa: BLE001
            pass


def _run_probe(svc, probe: dict, *, timeout: int = 90, wall: int = 60):
    import json

    ex, wid = create_worker(svc, json.dumps(probe), timeout=wall, profile="agent-standard")
    st, body = call(svc, "start_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    assert st == 200, body
    worker = wait_state(svc, ex, 1, wid, {"exited", "killed", "timed_out"}, timeout=timeout)
    _, out = call(
        svc,
        "collect_output",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args={"max_bytes": MAX_OUTPUT_BYTES},
    )
    result = out.get("output", {}).get("result")
    return ex, wid, worker, out.get("output", {}), json.loads(result) if result else None


def _clean(svc, ex, wid, epoch=1):
    """The broker's own cleanup operation (not a test shortcut), then the leftover audit."""
    st, body = call(svc, "cleanup_worker", execution_id=ex, lease_epoch=epoch, worker_run_id=wid)
    assert st == 200 and body["worker"]["state"] == "cleaned", body


def _assert_clean():
    names, vols = leftovers()
    new_names = sorted(set(names) - _BASELINE["names"])
    new_vols = sorted(set(vols) - _BASELINE["vols"])
    assert new_names == [], f"leftover containers created by this test: {new_names}"
    assert new_vols == [], f"leftover volumes created by this test: {new_vols}"


# ---- happy path with the PRODUCTION stub --------------------------------------------------
def test_production_stub_lifecycle_and_cleanup(worker_svc):
    ex, wid = create_worker(worker_svc, '{"hello": "world"}')
    st, body = call(worker_svc, "start_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    assert st == 200 and body["worker"]["state"] == "running"
    worker = wait_state(worker_svc, ex, 1, wid, {"exited"})
    assert worker["exit_code"] == 0 and worker["reason"] == "exited"
    _, out = call(
        worker_svc,
        "collect_output",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args={"max_bytes": 4096},
    )
    import json

    result = json.loads(out["output"]["result"])
    assert result["ok"] is True and result["job_bytes"] == len('{"hello": "world"}')
    assert "astrava-worker: done exit_code=0" in out["output"]["log"]
    # the result file is never exported as an artifact
    _, exp = call(
        worker_svc,
        "export_artifacts",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args={"max_files": 100, "max_bytes": 1 << 20},
    )
    assert exp["manifest"]["entries"] == []
    st, cl = call(worker_svc, "cleanup_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    assert st == 200 and cl["worker"]["state"] == "cleaned"
    _assert_clean()


# ---- containment: negative assertions observed from inside the container ----------------------
def test_escape_probe_every_negative_holds(probe_svc):
    ex, wid, worker, _, result = _run_probe(probe_svc, {"probe": "escape"})
    assert worker["state"] == "exited" and worker["exit_code"] == 0
    d = result["data"]
    assert d["uid"] == 10001 and d["gid"] == 10001
    assert d["cap_eff"] == "0000000000000000" and d["cap_bnd"] == "0000000000000000"
    assert d["no_new_privs"] == "1"
    assert d["seccomp_mode"] == "2"  # filter mode: the explicit profile is active
    assert d["write_rootfs"] == "denied:EROFS"
    assert d["write_proc_sys"] == "denied:EROFS"
    assert d["sysrq"] == "denied:EROFS"
    assert d["docker_sock_present"] is False
    assert d["host_users_visible"] is False
    assert d["shadow_readable"] == "denied:EACCES"
    assert d["mount_syscall"] == "denied:EPERM"
    assert d["unshare_userns"] == "denied:EPERM"
    assert d["ptrace_self"] == "denied:EPERM"
    assert d["mknod"] == "denied:EPERM"
    assert d["exec_from_work"] == "exit:13"  # noexec workspace
    assert d["net_public_dns"] == "failed:OSError"
    assert d["net_metadata"] == "failed:OSError"
    assert d["net_host_gateway_pg"] == "dns-failed"
    assert d["net_loopback_pg"].startswith("failed")  # container loopback, not the host's 5433
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_hostile_output_is_filtered_at_export(probe_svc):

    ex, wid, _, _, _ = _run_probe(probe_svc, {"probe": "hostile_output"})
    _, exp = call(
        probe_svc,
        "export_artifacts",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args={"max_files": 100, "max_bytes": 1 << 20},
    )
    paths = {e["path"] for e in exp["manifest"]["entries"]}
    assert "out/ok.txt" in paths and "hardlink.txt" in paths  # both names of one hardlink
    assert "link-to-passwd" not in paths  # symlink refused
    assert not any("‮" in p for p in paths)  # bidi control refused
    assert not any(p.startswith("dir-with-link") for p in paths)
    assert all(not p.startswith("/") and ".." not in p.split("/") for p in paths)
    snapshot = probe_svc.backend._read_snapshot(wid)
    assert snapshot["rejected"] >= 3
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_disk_workspace_is_capped(probe_svc):
    ex, wid, _, _, result = _run_probe(probe_svc, {"probe": "disk_fill"}, timeout=120)
    assert result["data"]["error"] == "ENOSPC"
    assert result["data"]["mib_written"] == 2048  # agent-standard disk_mb
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_memory_limit_kills_and_no_output_survives(probe_svc):
    ex, wid, worker, out, result = _run_probe(probe_svc, {"probe": "memory"}, timeout=120)
    assert worker["state"] == "exited" and worker["exit_code"] == 137  # OOM kill
    assert result is None and out["result"] is None
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_pid_limit_is_enforced(probe_svc):
    ex, wid, _, _, result = _run_probe(probe_svc, {"probe": "fork"})
    assert result["data"]["error"] == "EAGAIN"
    assert result["data"]["children_created"] < 256  # agent-standard pids
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_log_output_is_bounded(probe_svc):
    # 5 MB printed; the json-file log driver keeps ~1 MB and the broker never returns more.
    ex, wid, _, out, _ = _run_probe(probe_svc, {"probe": "log_flood"})
    assert len(out["log"].encode()) <= MAX_OUTPUT_BYTES
    _, small = call(
        probe_svc,
        "collect_output",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args={"max_bytes": 1024},
    )
    assert small["output"]["log_truncated"] is True and len(small["output"]["log"]) == 1024
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_deadline_kills_a_long_worker(probe_svc):
    import json

    ex, wid = create_worker(probe_svc, json.dumps({"probe": "sleep", "seconds": 120}), timeout=3)
    call(probe_svc, "start_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    worker = wait_state(probe_svc, ex, 1, wid, {"timed_out"}, timeout=40)
    assert worker["reason"] == "deadline"
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_terminate_running_worker(probe_svc):
    import json

    ex, wid = create_worker(probe_svc, json.dumps({"probe": "sleep", "seconds": 120}), timeout=600)
    call(probe_svc, "start_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    st, body = call(
        probe_svc,
        "terminate_worker",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args={"grace_s": 0},
    )
    assert st == 200 and body["worker"]["state"] == "killed"
    _clean(probe_svc, ex, wid)
    _assert_clean()


def test_stale_epoch_worker_is_fenced_by_the_reaper(probe_svc):
    import json

    ex, wid = create_worker(
        probe_svc, json.dumps({"probe": "sleep", "seconds": 120}), epoch=1, timeout=600
    )
    call(probe_svc, "start_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    # a newer lease claims the execution: the old worker must be stopped, even with no API alive
    st, _ = call(probe_svc, "list_workers", execution_id=ex, lease_epoch=2)
    assert st == 200
    probe_svc.reap()
    worker = probe_svc.backend.get(wid)
    assert worker.state == "killed" and worker.reason == "stale_epoch"
    _clean(probe_svc, ex, wid, epoch=2)  # only the current lease owner may clean
    _assert_clean()


# ---- contract and failure behaviour at the runtime boundary ---------------------------------
def test_input_ref_and_oversize_job_are_refused(worker_svc):
    ex, wid = new_ids()[0], new_ids()[1]
    args = create_args(job='{"x":1}', input_ref=str(uuid.uuid4()))
    st, body = call(
        worker_svc, "create_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid, args=args
    )
    assert st == 400 and body["code"] == "invalid"
    big = "x" * 90_001
    st, body = call(
        worker_svc,
        "create_worker",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=new_ids()[1],
        args=create_args(job=big),
    )
    assert st == 400 and body["code"] == "invalid"
    assert worker_svc.backend.get(wid) is None
    _assert_clean()


def test_image_identity_mismatch_fails_closed(tmp_path):
    svc = make_docker_service(tmp_path, image="worker")
    bad = "sha256:" + "0" * 64
    svc.backend._images = {"agent-base": bad, "verify-base": bad}
    ex, wid = new_ids()[0], new_ids()[1]
    st, body = call(
        svc,
        "create_worker",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args=create_args(job="{}"),
    )
    assert st == 503 and body["code"] == "runtime_unavailable"
    assert svc.backend.get(wid) is None
    _assert_clean()


def test_unreachable_daemon_fails_closed(tmp_path):
    from pathlib import Path

    svc = make_docker_service(tmp_path, image="worker")
    svc.backend._engine = Engine(Path("/nonexistent/docker.sock"))  # daemon unreachable
    ex, wid = new_ids()[0], new_ids()[1]
    st, body = call(
        svc,
        "create_worker",
        execution_id=ex,
        lease_epoch=1,
        worker_run_id=wid,
        args=create_args(job="{}"),
    )
    assert st == 503 and body["code"] == "runtime_unavailable"
    svc.backend._engine = Engine(SOCKET)  # restore for the leftover audit


def test_create_is_idempotent_and_rejects_changed_parameters(worker_svc):
    import json

    ex, wid = create_worker(worker_svc, json.dumps({"n": 1}))
    rec = worker_svc.backend.get(wid)
    same = create_args(job=json.dumps({"n": 1}), wall_timeout_s=60, profile="agent-standard")
    same["task_id"] = rec.task_id
    st, again = call(
        worker_svc, "create_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid, args=same
    )
    assert st == 200 and again["ok"] is True
    changed = {**same, "job": json.dumps({"n": 2})}
    st, body = call(
        worker_svc, "create_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid, args=changed
    )
    assert st == 409 and body["code"] == "conflict"
    call(worker_svc, "cleanup_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    _assert_clean()


# ---- reconciliation and restart ----------------------------------------------------------------
def test_reconcile_removes_orphans_and_keeps_ledgered_workers(worker_svc):
    import json

    ex, kept = create_worker(worker_svc, json.dumps({"probe": "x"}))
    orphan_id = str(uuid.uuid4())
    orphan = record_for(orphan_id, ex)
    worker_svc.backend.create(orphan, json.dumps({"n": 2}))
    # simulate a crash after the runtime create but before the ledger write: drop the ledger row
    with worker_svc.backend._db:
        worker_svc.backend._db.execute("DELETE FROM workers WHERE id = ?", (orphan_id,))
    assert worker_svc.backend.get(orphan_id) is None
    assert orphan_id in {n.split("astrava-w-")[1] for n in leftovers()[0]}
    removed = worker_svc.backend.reconcile()
    assert removed >= 1
    names, vols = leftovers()
    assert all(orphan_id not in n for n in names + vols)  # orphan container and volume gone
    assert any(kept in n for n in names)  # ledgered worker untouched
    _clean(worker_svc, ex, kept)
    _assert_clean()


def test_restarted_backend_reads_persisted_state(tmp_path):
    import json

    svc = make_docker_service(tmp_path, image="probe")
    ex, wid = create_worker(svc, json.dumps({"probe": "sleep", "seconds": 3}), timeout=600)
    call(svc, "start_worker", execution_id=ex, lease_epoch=1, worker_run_id=wid)
    instance = svc.backend.instance_id
    # a new backend object over the same state dir = broker restart
    again = DockerBackend(
        tmp_path / "state", Engine(SOCKET), svc.backend._images, svc.backend._seccomp
    )
    assert again.instance_id == instance
    assert again.get(wid).state == "running"
    deadline = time.time() + 40
    while time.time() < deadline and again.resolve(wid, time.time()).state == "running":
        time.sleep(0.5)
    rec = again.resolve(wid, time.time())
    assert rec.state == "exited" and rec.exit_code == 0
    _clean(again and svc, ex, wid)
    _assert_clean()
