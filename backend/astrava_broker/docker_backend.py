"""Docker backend for the broker (M1.5-2b). The ONLY module that speaks to the Docker Engine.

Implements the same ``WorkerBackend`` protocol as the fake backend. Inputs are the validated
``WorkerRecord`` and the opaque job text; nothing caller-supplied reaches Image, Cmd, Mounts,
HostConfig or the network. Every container is built by ``build_create_body`` from profile
constants, the image identity from the image lock, and the seccomp profile from disk (hash-checked).

Lifecycle and output (verified on Docker Desktop 29.8):
  * A ``Tmpfs`` HostConfig mount is invisible to the archive API. The workspace is therefore a
    named local volume backed by tmpfs (``type=tmpfs``), whose content the archive API reads only
    while the container is RUNNING.
  * The stub writes a completion marker last. When the broker sees the marker it snapshots the
    workspace (manifest + result, not file content) and then kills the container.
  * Container state is mutable but labels are not, so the mutable record lives in SQLite and the
    labels carry identity only (used by startup reconciliation).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tarfile
import threading
import uuid
from pathlib import Path
from typing import Any

from astrava_broker.backend import (
    BackendConflict,
    BackendRefused,
    BackendUnavailable,
    WorkerRecord,
)
from astrava_broker.contract import (
    MAX_EXPORT_BYTES,
    MAX_EXPORT_FILES,
    MAX_RESULT_BYTES,
    ExportEntry,
    ExportManifest,
    StopReason,
    WorkerState,
    validate_relative_path,
)
from astrava_broker.docker_engine import Engine, EngineError
from astrava_broker.profiles import PROFILES, Profile

# The job travels in an environment variable (no writable path exists before start: a tmpfs
# mount is created only at start). Linux limits one env string to 128 KiB; base64 adds 1/3.
DOCKER_MAX_JOB_BYTES = 90_000
MARKER = ".astrava-exit.json"
WORK_PREFIX = "work/"
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_ALIASES = ("agent-base", "verify-base")
_SECCOMP_TMP_LIMIT = 256 * 1024


def container_name(worker_run_id: str) -> str:
    return f"astrava-w-{worker_run_id}"


def volume_name(worker_run_id: str) -> str:
    return f"astrava-v-{worker_run_id}"


def build_create_body(
    *,
    worker_run_id: str,
    execution_id: str,
    lease_epoch: int,
    profile: Profile,
    image_id: str,
    job: str,
    instance_id: str,
    seccomp_json: str,
) -> dict[str, Any]:
    """Pure function: the complete container body. Golden-tested; no caller input beyond ids/job."""
    limits = PROFILES[profile]
    mem = limits.memory_mb * 1024 * 1024
    labels = {
        "astrava.broker": instance_id,
        "astrava.worker_run_id": worker_run_id,
        "astrava.execution_id": execution_id,
        "astrava.lease_epoch": str(lease_epoch),
        "astrava.profile": profile.value,
    }
    return {
        "Image": image_id,
        "User": "10001:10001",
        "Env": ["ASTRAVA_JOB_B64=" + base64.b64encode(job.encode("utf-8")).decode("ascii")],
        "Labels": labels,
        "NetworkDisabled": True,
        "AttachStdin": False,
        "AttachStdout": False,
        "AttachStderr": False,
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Mounts": [{"Type": "volume", "Source": volume_name(worker_run_id), "Target": "/work"}],
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=64m,mode=1777"},
            "Binds": None,
            "Devices": None,
            "PortBindings": None,
            "ExtraHosts": None,
            "Dns": None,
            "Privileged": False,
            "CapAdd": None,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true", "seccomp=" + seccomp_json],
            "Memory": mem,
            "MemorySwap": mem,
            "NanoCpus": int(limits.cpus * 1_000_000_000),
            "PidsLimit": limits.pids,
            "Ulimits": [
                {"Name": "nofile", "Soft": 1024, "Hard": 1024},
                {"Name": "core", "Soft": 0, "Hard": 0},
            ],
            "Init": True,
            "IpcMode": "private",
            "CgroupnsMode": "private",
            "Runtime": "runc",
            "AutoRemove": False,
            "RestartPolicy": {"Name": "no"},
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}},
        },
    }


def build_volume_body(*, worker_run_id: str, profile: Profile, instance_id: str) -> dict[str, Any]:
    limits = PROFILES[profile]
    return {
        "Name": volume_name(worker_run_id),
        "Driver": "local",
        "Labels": {"astrava.broker": instance_id, "astrava.worker_run_id": worker_run_id},
        "DriverOpts": {
            "type": "tmpfs",
            "device": "tmpfs",
            "o": f"size={limits.disk_mb}m,uid=10001,gid=10001,mode=0700,noexec,nosuid,nodev",
        },
    }


def load_image_lock(path: Path) -> tuple[dict[str, str], str]:
    """Returns ({alias: image_id}, seccomp_sha256). Refuses anything but the exact schema."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise BackendUnavailable("image lock: unsupported schema")
    aliases = data.get("aliases")
    if not isinstance(aliases, dict) or set(aliases) != set(_ALIASES):
        raise BackendUnavailable("image lock: aliases must be exactly agent-base and verify-base")
    for ref in aliases.values():
        if not isinstance(ref, str) or not _IMAGE_ID.match(ref):
            raise BackendUnavailable("image lock: image ids must be sha256 image ids")
    seccomp_sha = data.get("seccomp_sha256")
    if not isinstance(seccomp_sha, str) or not re.match(r"^[0-9a-f]{64}$", seccomp_sha):
        raise BackendUnavailable("image lock: seccomp_sha256 missing")
    return dict(aliases), seccomp_sha


def load_seccomp(path: Path, expected_sha: str) -> str:
    raw = path.read_bytes()
    if len(raw) > _SECCOMP_TMP_LIMIT or hashlib.sha256(raw).hexdigest() != expected_sha:
        raise BackendUnavailable("seccomp profile does not match the image lock")
    compact = json.dumps(json.loads(raw), separators=(",", ":"))
    return compact


def _demux(raw: bytes) -> bytes:
    """Docker multiplexed log stream: 8-byte header (stream, 0,0,0, big-endian size)."""
    out: list[bytes] = []
    i = 0
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4 : i + 8], "big")
        out.append(raw[i + 8 : i + 8 + size])
        i += 8 + size
    return b"".join(out)


class _ChunkReader(io.RawIOBase):
    def __init__(self, chunks) -> None:  # noqa: ANN001
        self._it = iter(chunks)
        self._buf = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:  # noqa: ANN001
        while not self._buf:
            try:
                self._buf = next(self._it)
            except StopIteration:
                return 0
        n = min(len(buf), len(self._buf))
        buf[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n


def _state_from_row(data: str) -> WorkerRecord:
    return WorkerRecord(**json.loads(data))


class DockerBackend:
    name = "docker"

    def __init__(
        self,
        state_dir: Path,
        engine: Engine,
        images: dict[str, str],
        seccomp_json: str,
    ) -> None:
        self._engine = engine
        self._images = dict(images)
        self._seccomp = seccomp_json
        self._state_dir = state_dir
        self._lock = threading.Lock()
        self._db = sqlite3.connect(state_dir / "docker_workers.sqlite3", check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS workers (id TEXT PRIMARY KEY, execution_id TEXT NOT NULL, "
            "data TEXT NOT NULL)"
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        self._db.commit()
        row = self._db.execute("SELECT v FROM meta WHERE k = 'instance_id'").fetchone()
        if row is None:
            self.instance_id = uuid.uuid4().hex
            with self._db:
                self._db.execute(
                    "INSERT INTO meta(k, v) VALUES ('instance_id', ?)", (self.instance_id,)
                )
        else:
            self.instance_id = row[0]
        (state_dir / "snapshots").mkdir(mode=0o700, exist_ok=True)

    # ---- persistence ------------------------------------------------------------------------
    def _save(self, rec: WorkerRecord) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO workers(id, execution_id, data) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (rec.worker_run_id, rec.execution_id, json.dumps(rec.__dict__)),
            )

    def _load(self, wid: str) -> WorkerRecord:
        row = self._db.execute("SELECT data FROM workers WHERE id = ?", (wid,)).fetchone()
        if row is None:
            raise KeyError(wid)
        return _state_from_row(row[0])

    def get(self, worker_run_id: str) -> WorkerRecord | None:
        with self._lock:
            row = self._db.execute(
                "SELECT data FROM workers WHERE id = ?", (worker_run_id,)
            ).fetchone()
        return _state_from_row(row[0]) if row else None

    def list_for_execution(self, execution_id: str) -> list[WorkerRecord]:
        with self._lock:
            rows = self._db.execute(
                "SELECT data FROM workers WHERE execution_id = ?", (execution_id,)
            ).fetchall()
        return [_state_from_row(r[0]) for r in rows]

    def list_active(self) -> list[WorkerRecord]:
        with self._lock:
            rows = self._db.execute("SELECT data FROM workers").fetchall()
        recs = [_state_from_row(r[0]) for r in rows]
        return [
            r for r in recs if r.state in (WorkerState.CREATED.value, WorkerState.RUNNING.value)
        ]

    # ---- engine helpers ---------------------------------------------------------------------
    def _inspect(self, wid: str) -> dict | None:
        try:
            return self._engine.call("container_inspect", path={"name": container_name(wid)})
        except EngineError as exc:
            if exc.status == 404:
                return None
            raise BackendUnavailable("container inspect failed") from exc

    def _verify_image(self, image_id: str) -> None:
        try:
            info = self._engine.call("image_inspect", path={"ref": image_id})
        except EngineError as exc:
            raise BackendUnavailable("pinned worker image is not present locally") from exc
        if not isinstance(info, dict) or info.get("Id") != image_id:
            raise BackendUnavailable("worker image identity mismatch")

    def _read_marker(self, wid: str) -> int | None:
        """Exit code from the completion marker, or None if the stub has not finished."""
        try:
            with self._engine.stream(
                "container_archive",
                path={"name": container_name(wid)},
                query={"path": f"/work/{MARKER}"},
            ) as resp:
                tf = tarfile.open(
                    fileobj=io.BufferedReader(_ChunkReader(resp.iter_raw())), mode="r|"
                )
                for member in tf:
                    if member.isreg() and member.name.endswith(MARKER) and member.size <= 4096:
                        handle = tf.extractfile(member)
                        assert handle is not None
                        data = json.loads(handle.read().decode("utf-8"))
                        code = data.get("exit_code")
                        if isinstance(code, int) and 0 <= code <= 255:
                            return code
                        return None
        except EngineError as exc:
            if exc.status == 404:
                return None
            raise BackendUnavailable("marker read failed") from exc
        except (tarfile.TarError, ValueError, json.JSONDecodeError):
            return None
        return None

    def _snapshot(self, wid: str, exit_code: int | None) -> dict:
        """Manifest + result from the RUNNING container's workspace. Content is not kept (2c)."""
        manifest: dict[str, Any] = {
            "exit_code": exit_code,
            "result": None,
            "result_truncated": False,
            "entries": [],
            "truncated": False,
            "rejected": 0,
        }
        total = 0
        seen: set[str] = set()
        try:
            with self._engine.stream(
                "container_archive", path={"name": container_name(wid)}, query={"path": "/work/"}
            ) as resp:
                tf = tarfile.open(
                    fileobj=io.BufferedReader(_ChunkReader(resp.iter_raw())), mode="r|"
                )
                by_name: dict[str, tuple[int, str]] = {}
                for member in tf:
                    if member.name in ("work", "work/") or member.isdir():
                        continue
                    if not member.name.startswith(WORK_PREFIX) or not (
                        member.isreg() or member.islnk()
                    ):
                        manifest["rejected"] += 1  # symlinks, devices, fifos, odd roots
                        continue
                    rel = member.name[len(WORK_PREFIX) :]
                    if rel == MARKER:
                        continue
                    if rel == "result.json" and member.isreg():
                        handle = tf.extractfile(member)
                        assert handle is not None
                        data = handle.read(MAX_RESULT_BYTES + 1)
                        manifest["result_truncated"] = len(data) > MAX_RESULT_BYTES
                        manifest["result"] = data[:MAX_RESULT_BYTES].decode("utf-8", "replace")
                        continue
                    try:
                        validate_relative_path(rel)
                    except ValueError:
                        manifest["rejected"] += 1
                        continue
                    if rel.casefold() in seen:
                        manifest["rejected"] += 1
                        continue
                    seen.add(rel.casefold())
                    if member.islnk():
                        # Docker stores a hardlink's data once. Only a link to content already
                        # accepted in this same workspace is exported (same bytes, same digest).
                        target = by_name.get(member.linkname)
                        if target is None:
                            manifest["rejected"] += 1
                            continue
                        size, digest_hex = target
                    else:
                        if (
                            len(manifest["entries"]) >= MAX_EXPORT_FILES
                            or total + member.size > MAX_EXPORT_BYTES
                        ):
                            manifest["truncated"] = True
                            continue
                        digest = hashlib.sha256()
                        handle = tf.extractfile(member)
                        assert handle is not None
                        while chunk := handle.read(1 << 20):
                            digest.update(chunk)
                        size, digest_hex = member.size, digest.hexdigest()
                        by_name[member.name] = (size, digest_hex)
                    if (
                        len(manifest["entries"]) >= MAX_EXPORT_FILES
                        or total + size > MAX_EXPORT_BYTES
                    ):
                        manifest["truncated"] = True
                        continue
                    manifest["entries"].append({"path": rel, "size": size, "sha256": digest_hex})
                    total += size
        except EngineError as exc:
            if exc.status != 404:
                raise BackendUnavailable("snapshot failed") from exc
        except (tarfile.TarError, OSError) as exc:
            raise BackendUnavailable("snapshot stream invalid") from exc
        manifest["total_bytes"] = total
        self._write_snapshot(wid, manifest)
        return manifest

    def _snap_dir(self, wid: str) -> Path:
        return self._state_dir / "snapshots" / wid

    def _write_snapshot(self, wid: str, manifest: dict) -> None:
        d = self._snap_dir(wid)
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            d / "manifest.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(manifest))

    def _read_snapshot(self, wid: str) -> dict | None:
        path = self._snap_dir(wid) / "manifest.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _kill_quiet(self, wid: str) -> None:
        try:
            self._engine.call("container_kill", path={"name": container_name(wid)})
        except EngineError as exc:
            if exc.status not in (404, 409):
                raise BackendUnavailable("kill failed") from exc

    # ---- lifecycle --------------------------------------------------------------------------
    def create(self, rec: WorkerRecord, job: str) -> None:
        if rec.input_ref is not None:
            raise BackendRefused(
                "input snapshots are not supported by the docker backend in M1.5-2b"
            )
        if len(job.encode("utf-8")) > DOCKER_MAX_JOB_BYTES:
            raise BackendRefused("job exceeds the docker backend transport limit")
        image_id = self._images.get(rec.image_alias)
        if image_id is None:
            raise BackendUnavailable("no image mapped for alias")
        self._verify_image(image_id)
        profile = Profile(rec.profile)
        cname, vname = container_name(rec.worker_run_id), volume_name(rec.worker_run_id)
        # No DB row exists for this id (the service checked): anything carrying our name is an
        # orphan from an interrupted create. Remove it before creating a fresh one.
        self._delete_quiet(cname, vname)
        try:
            self._engine.call(
                "volume_create",
                body=build_volume_body(
                    worker_run_id=rec.worker_run_id, profile=profile, instance_id=self.instance_id
                ),
            )
        except EngineError as exc:
            raise BackendUnavailable("volume create failed") from exc
        body = build_create_body(
            worker_run_id=rec.worker_run_id,
            execution_id=rec.execution_id,
            lease_epoch=rec.lease_epoch,
            profile=profile,
            image_id=image_id,
            job=job,
            instance_id=self.instance_id,
            seccomp_json=self._seccomp,
        )
        try:
            self._engine.call("container_create", query={"name": cname}, body=body)
        except EngineError as exc:
            self._delete_quiet(cname, vname)
            if exc.status == 409:
                raise BackendConflict("runtime name already in use") from exc
            raise BackendUnavailable("container create refused by runtime") from exc
        rec.state = WorkerState.CREATED.value
        self._save(rec)

    def start(self, worker_run_id: str, now: float) -> WorkerRecord:
        rec = self._load(worker_run_id)
        try:
            self._engine.call("container_start", path={"name": container_name(worker_run_id)})
        except EngineError as exc:
            if exc.status == 404:
                rec.state = WorkerState.LOST.value
                rec.reason = StopReason.LOST.value
                rec.finished_at = now
                self._save(rec)
                raise BackendConflict("worker container is gone") from exc
            raise BackendUnavailable("container start failed") from exc
        rec.state = WorkerState.RUNNING.value
        rec.started_at = now
        rec.deadline = now + rec.wall_timeout_s
        self._save(rec)
        return rec

    def resolve(self, worker_run_id: str, now: float) -> WorkerRecord | None:
        try:
            rec = self._load(worker_run_id)
        except KeyError:
            return None
        if rec.state != WorkerState.RUNNING.value:
            return rec
        info = self._inspect(worker_run_id)
        if info is None:
            rec.state = WorkerState.LOST.value
            rec.reason = StopReason.LOST.value
            rec.finished_at = now
            self._save(rec)
            return rec
        state = info.get("State") or {}
        if state.get("Running"):
            code = self._read_marker(worker_run_id)
            if code is not None:
                self._snapshot(worker_run_id, code)  # collect while the workspace is readable
                self._kill_quiet(worker_run_id)
                rec.state = WorkerState.EXITED.value
                rec.reason = StopReason.EXITED.value
                rec.exit_code = code
                rec.finished_at = now
                self._save(rec)
            return rec
        # Stopped by Docker itself (crash, OOM, runtime error): no workspace is readable any more.
        rec.state = WorkerState.EXITED.value
        rec.reason = StopReason.EXITED.value
        rec.exit_code = int(state.get("ExitCode") or 0)
        rec.finished_at = now
        self._save(rec)
        if self._read_snapshot(worker_run_id) is None:
            self._write_snapshot(
                worker_run_id,
                {
                    "exit_code": None,
                    "result": None,
                    "result_truncated": False,
                    "entries": [],
                    "truncated": False,
                    "rejected": 0,
                    "total_bytes": 0,
                },
            )
        return rec

    def kill(self, worker_run_id: str, reason: StopReason, now: float) -> WorkerRecord:
        rec = self._load(worker_run_id)
        if rec.state in (WorkerState.CREATED.value, WorkerState.RUNNING.value):
            if rec.state == WorkerState.RUNNING.value:
                # Best effort: keep whatever the workspace holds before it disappears.
                try:
                    if self._read_snapshot(worker_run_id) is None:
                        self._snapshot(worker_run_id, None)
                except BackendUnavailable:
                    pass
            self._kill_quiet(worker_run_id)
            rec.state = (
                WorkerState.TIMED_OUT.value
                if reason == StopReason.DEADLINE
                else WorkerState.KILLED.value
            )
            rec.reason = reason.value
            rec.finished_at = now
            self._save(rec)
        return rec

    def _delete_quiet(self, cname: str, vname: str) -> None:
        for op, path in (
            ("container_delete", {"name": cname}),
            ("volume_delete", {"name": vname}),
        ):
            try:
                if op == "container_delete":
                    self._engine.call(op, path=path, query={"force": "1", "v": "1"})
                else:
                    self._engine.call(op, path=path)
            except EngineError as exc:
                if exc.status != 404:
                    raise BackendUnavailable("cleanup failed") from exc

    def remove(self, worker_run_id: str) -> WorkerRecord:
        rec = self._load(worker_run_id)
        self._delete_quiet(container_name(worker_run_id), volume_name(worker_run_id))
        shutil.rmtree(self._snap_dir(worker_run_id), ignore_errors=True)
        rec.state = WorkerState.CLEANED.value
        self._save(rec)
        return rec

    def read_output(self, worker_run_id: str, max_bytes: int) -> tuple[str, bool, str | None, bool]:
        try:
            raw = self._engine.call(
                "container_logs",
                path={"name": container_name(worker_run_id)},
                query={"stdout": "1", "stderr": "1"},
                raw=True,
            )
        except EngineError as exc:
            if exc.status != 404:
                raise BackendUnavailable("log read failed") from exc
            raw = b""
        text = _demux(raw)
        truncated = len(text) > max_bytes
        log = text[:max_bytes].decode("utf-8", errors="ignore")
        snap = self._read_snapshot(worker_run_id) or {}
        return log, truncated, snap.get("result"), bool(snap.get("result_truncated"))

    def export(self, worker_run_id: str, max_files: int, max_bytes: int) -> ExportManifest:
        snap = self._read_snapshot(worker_run_id) or {"entries": [], "truncated": False}
        entries: list[ExportEntry] = []
        total = 0
        truncated = bool(snap.get("truncated"))
        for item in snap.get("entries", []):
            if len(entries) >= max_files or total + item["size"] > max_bytes:
                truncated = True
                break
            entries.append(ExportEntry(path=item["path"], size=item["size"], sha256=item["sha256"]))
            total += item["size"]
        return ExportManifest(entries=entries, total_bytes=total, truncated=truncated)

    # ---- startup reconciliation ---------------------------------------------------------------
    def reconcile(self) -> int:
        """Remove containers and volumes labelled with this broker instance but absent from the
        ledger (a crash between runtime create and the ledger write). Foreign objects are never
        touched. Returns the number of objects removed."""
        removed = 0
        label = json.dumps({"label": [f"astrava.broker={self.instance_id}"]})
        try:
            containers = (
                self._engine.call("containers_list", query={"all": "1", "filters": label}) or []
            )
            volumes = (self._engine.call("volumes_list", query={"filters": label}) or {}).get(
                "Volumes"
            ) or []
        except EngineError as exc:
            raise BackendUnavailable("reconcile listing failed") from exc
        known = {r[0] for r in self._db.execute("SELECT id FROM workers").fetchall()}
        for c in containers:
            for raw in c.get("Names", []):
                wid = raw.lstrip("/").removeprefix("astrava-w-")
                if wid not in known:
                    self._delete_quiet(container_name(wid), volume_name(wid))
                    removed += 1
        for v in volumes:
            name = str(v.get("Name", ""))
            if name.startswith("astrava-v-"):
                wid = name.removeprefix("astrava-v-")
                if wid not in known:
                    self._delete_quiet(container_name(wid), volume_name(wid))
                    removed += 1
        return removed


__all__ = [
    "DOCKER_MAX_JOB_BYTES",
    "DockerBackend",
    "build_create_body",
    "build_volume_body",
    "load_image_lock",
    "load_seccomp",
]
