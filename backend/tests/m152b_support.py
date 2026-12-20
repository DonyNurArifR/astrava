"""Shared helpers for the M1.5-2b tests: real Docker daemon, real images, real broker service.

The integration tests REQUIRE a reachable daemon and the built images. They fail loudly when those
are missing (they are never silently skipped). Build the images with worker_images/ first.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from astrava_broker.backend import WorkerRecord
from astrava_broker.config import BrokerConfig
from astrava_broker.docker_backend import DockerBackend, load_seccomp
from astrava_broker.docker_engine import Engine
from astrava_broker.service import BrokerService
from astrava_broker.state import BrokerState
from tests.m152a_support import KEY, create_args, envelope

REPO = Path(__file__).resolve().parents[2]
WORKER_IMAGES = REPO / "worker_images"
SECCOMP = WORKER_IMAGES / "seccomp-worker.json"
WORKER_TAG = "astrava-worker:2b"
PROBE_TAG = "astrava-probe:2b"
SOCKET = Path(os.environ.get("ASTRAVA_TEST_DOCKER_SOCKET", Path.home() / ".docker/run/docker.sock"))


def require_daemon() -> None:
    try:
        from httpx import Client, HTTPTransport

        with Client(transport=HTTPTransport(uds=str(SOCKET)), timeout=5) as c:
            r = c.get("http://docker/v1.47/_ping")
            assert r.status_code == 200
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"Docker daemon not reachable at {SOCKET}: {exc}. M1.5-2b tests require it.")


def image_id(tag: str) -> str:
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0 or not out.stdout.strip():
        pytest.fail(f"image {tag} is not built; run the worker_images build first")
    return out.stdout.strip()


def write_lock(tmp: Path, *, agent_id: str, verify_id: str | None = None) -> Path:
    import hashlib

    lock = tmp / "images.lock"
    lock.write_text(
        json.dumps(
            {
                "schema": 1,
                "aliases": {"agent-base": agent_id, "verify-base": verify_id or agent_id},
                "seccomp_sha256": hashlib.sha256(SECCOMP.read_bytes()).hexdigest(),
            }
        )
    )
    return lock


def make_docker_service(tmp: Path, *, image: str = "worker", lock_id: str | None = None):
    """Service on the real Docker backend. image: 'worker' (production stub) or 'probe' (tests)."""
    tag = WORKER_TAG if image == "worker" else PROBE_TAG
    agent_id = lock_id or image_id(tag)
    state_dir = tmp / "state"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_file = tmp / "key"
    key_file.write_bytes(KEY)
    key_file.chmod(0o600)
    cfg = BrokerConfig(
        socket_path=tmp / "run" / "s", key_file=key_file, state_dir=state_dir, backend="docker"
    )
    lock = write_lock(tmp, agent_id=agent_id)
    images = {"agent-base": agent_id, "verify-base": agent_id}
    import hashlib

    seccomp_json = load_seccomp(SECCOMP, hashlib.sha256(SECCOMP.read_bytes()).hexdigest())
    assert lock.exists()
    backend = DockerBackend(state_dir, Engine(SOCKET), images, seccomp_json)
    return BrokerService(cfg, KEY, backend, BrokerState(state_dir), clock=time.time)


def call(
    service: BrokerService,
    op: str,
    *,
    execution_id=None,
    lease_epoch=None,
    worker_run_id=None,
    args=None,
) -> tuple[int, dict]:
    env = envelope(
        op,
        execution_id=str(execution_id) if execution_id else None,
        lease_epoch=lease_epoch,
        worker_run_id=str(worker_run_id) if worker_run_id else None,
        args=args or {},
    )
    status, raw = asyncio.run(service.handle(json.dumps(env).encode()))
    return status, json.loads(raw)


def new_ids() -> tuple[str, str, str]:
    return str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())


def create_worker(
    service: BrokerService,
    job: str,
    *,
    epoch: int = 1,
    timeout: int = 60,
    profile: str = "agent-standard",
    execution=None,
    worker=None,
):
    ex = execution or str(uuid.uuid4())
    wid = worker or str(uuid.uuid4())
    args = create_args(job=job, wall_timeout_s=timeout, profile=profile)
    args["task_id"] = str(uuid.uuid4())
    status, body = call(
        service, "create_worker", execution_id=ex, lease_epoch=epoch, worker_run_id=wid, args=args
    )
    assert status == 200, body
    return ex, wid


def wait_state(service: BrokerService, ex, epoch, wid, states, timeout=60.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        _, last = call(service, "get_status", execution_id=ex, lease_epoch=epoch, worker_run_id=wid)
        if last.get("ok") and last["worker"]["state"] in states:
            return last["worker"]
        time.sleep(0.25)
    raise AssertionError(f"worker did not reach {states}: {last}")


def docker_names(prefix: str) -> list[str]:
    out = subprocess.run(
        ["docker", "ps", "-a", "--filter", f"name={prefix}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [n for n in out.stdout.split() if n]


def docker_volumes(prefix: str) -> list[str]:
    out = subprocess.run(
        ["docker", "volume", "ls", "--filter", f"name={prefix}", "--format", "{{.Name}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [n for n in out.stdout.split() if n]


def leftovers() -> tuple[list[str], list[str]]:
    return docker_names("astrava-w-"), docker_volumes("astrava-v-")


def record_for(wid: str, ex: str, epoch: int = 1) -> WorkerRecord:
    return WorkerRecord(
        worker_run_id=wid,
        execution_id=ex,
        lease_epoch=epoch,
        task_id=str(uuid.uuid4()),
        attempt=0,
        kind="agent",
        profile="agent-standard",
        image_alias="agent-base",
        repo_id="repo-one",
        base_ref="a" * 40,
        wall_timeout_s=60,
        job_sha256="x",
        input_ref=None,
        worker_id="docker-x",
    )
