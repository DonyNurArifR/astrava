"""M1.5-2b process level: a REAL broker process on the Docker backend, the API's own client, and a
SIGKILL of the broker while a worker container runs. The restarted broker must adopt the container
(same container, no recreate), finish it and clean it up. No skips; needs the daemon and images."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from app.worker_runtime.base import CreateWorkerRequest, WorkerRef
from app.worker_runtime.broker import BrokerWorkerRuntime
from astrava_broker.profiles import ImageAlias, Profile, WorkerKind
from tests.m152a_support import KEY
from tests.m152b_support import (
    PROBE_TAG,
    SECCOMP,
    SOCKET,
    image_id,
    leftovers,
    require_daemon,
    write_lock,
)

BACKEND = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.docker


def _env(d: Path, lock: Path) -> dict:
    env = dict(os.environ)
    env.update(
        PYTHONPATH=str(BACKEND),
        ASTRAVA_BROKER_SOCKET=str(d / "run" / "s"),
        ASTRAVA_BROKER_KEY_FILE=str(d / "key"),
        ASTRAVA_BROKER_STATE_DIR=str(d / "state"),
        ASTRAVA_BROKER_BACKEND="docker",
        ASTRAVA_BROKER_DOCKER_SOCKET=str(SOCKET),
        ASTRAVA_BROKER_IMAGE_LOCK=str(lock),
        ASTRAVA_BROKER_SECCOMP_PROFILE=str(SECCOMP),
    )
    return env


def _spawn(d: Path, lock: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "astrava_broker"],
        cwd=BACKEND,
        env=_env(d, lock),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _wait_socket(d: Path, p: subprocess.Popen) -> Path:
    """Ready means a real health answer: the socket file appears at bind(), before listen()."""
    sock = d / "run" / "s"
    for _ in range(300):
        assert p.poll() is None, p.stdout.read().decode()
        if sock.exists():
            try:
                asyncio.run(_health(sock))
                return sock
            except Exception:  # noqa: BLE001 - not listening yet
                pass
        time.sleep(0.1)
    raise TimeoutError("broker never became ready")


async def _health(sock: Path) -> None:
    rt = BrokerWorkerRuntime(key=KEY, socket_path=sock)
    try:
        await rt.health()
    finally:
        await rt.aclose()


def _container_id(name: str) -> str:
    out = subprocess.run(
        ["docker", "inspect", "--format", "{{.Id}}", name],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.strip() if out.returncode == 0 else ""


def test_broker_sigkill_and_restart_adopts_the_running_worker():
    require_daemon()
    d = Path(tempfile.mkdtemp(prefix="m152b-proc-"))
    try:
        (d / "key").write_bytes(KEY)
        (d / "key").chmod(0o600)
        lock = write_lock(d, agent_id=image_id(PROBE_TAG))
        ex, wid = uuid.uuid4(), uuid.uuid4()
        job = json.dumps({"probe": "sleep", "seconds": 8})

        async def create_and_start(sock: Path) -> None:
            rt = BrokerWorkerRuntime(key=KEY, socket_path=sock)
            try:
                ref = WorkerRef(worker_run_id=wid, execution_id=ex, lease_epoch=1)
                await rt.create_worker(
                    CreateWorkerRequest(
                        ref=ref,
                        task_id=uuid.uuid4(),
                        attempt=0,
                        kind=WorkerKind.AGENT,
                        profile=Profile.AGENT_STANDARD,
                        image_alias=ImageAlias.AGENT_BASE,
                        repo_id="repo-one",
                        base_ref="a" * 40,
                        wall_timeout_s=120,
                        job=job,
                    )
                )
                await rt.start_worker(ref)
            finally:
                await rt.aclose()

        async def status(sock: Path):
            rt = BrokerWorkerRuntime(key=KEY, socket_path=sock)
            try:
                return await rt.get_status(
                    WorkerRef(worker_run_id=wid, execution_id=ex, lease_epoch=1)
                )
            finally:
                await rt.aclose()

        async def cleanup(sock: Path):
            rt = BrokerWorkerRuntime(key=KEY, socket_path=sock)
            try:
                return await rt.cleanup_worker(
                    WorkerRef(worker_run_id=wid, execution_id=ex, lease_epoch=1)
                )
            finally:
                await rt.aclose()

        name = f"astrava-w-{wid}"
        p = _spawn(d, lock)
        try:
            sock = _wait_socket(d, p)
            asyncio.run(create_and_start(sock))
            before = _container_id(name)
            assert before, "container must exist after start"
            # crash the broker while the worker runs; the container keeps going
            p.send_signal(signal.SIGKILL)
            p.wait()
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        assert _container_id(name) == before  # no reconcile on the way down

        # restart on the same state: startup reconciliation must keep the ledgered container
        p2 = _spawn(d, lock)
        try:
            sock = _wait_socket(d, p2)
            deadline = time.time() + 60
            summary = None
            while time.time() < deadline:
                summary = asyncio.run(status(sock))
                if summary.state.value in ("exited", "killed", "timed_out", "lost"):
                    break
                time.sleep(0.5)
            assert summary is not None and summary.state.value == "exited", summary
            assert summary.exit_code == 0
            assert _container_id(name) == before  # adopted, never recreated
            asyncio.run(cleanup(sock))
        finally:
            p2.send_signal(signal.SIGTERM)
            try:
                p2.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p2.kill()
                p2.wait()
        names, vols = leftovers()
        assert name not in names
        assert f"astrava-v-{wid}" not in vols
    finally:
        import shutil

        shutil.rmtree(d, ignore_errors=True)
