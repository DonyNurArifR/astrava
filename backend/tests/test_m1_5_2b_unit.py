"""M1.5-2b unit tests: no Docker daemon. Golden body, lock/seccomp validation, allowlist,
snapshot parsing of hostile archives (synthetic tar via a mock transport) and error mapping."""

import hashlib
import io
import json
import tarfile
import uuid
from pathlib import Path

import httpx
import pytest

from astrava_broker.backend import BackendRefused, BackendUnavailable
from astrava_broker.docker_backend import (
    DOCKER_MAX_JOB_BYTES,
    DockerBackend,
    _demux,
    build_create_body,
    build_volume_body,
    load_image_lock,
    load_seccomp,
)
from astrava_broker.docker_engine import OPS, Engine
from astrava_broker.profiles import PROFILES, Profile

REPO = Path(__file__).resolve().parents[2]
SECCOMP = REPO / "worker_images" / "seccomp-worker.json"
GOLDEN = Path(__file__).parent / "golden" / "worker_create_body.json"
IMAGE = "sha256:" + "ab" * 32
WID = "11111111-2222-3333-4444-555555555555"
EXEC = "66666666-7777-8888-9999-000000000000"
INSTANCE = "deadbeef" * 4


def _seccomp_compact() -> str:
    return json.dumps(json.loads(SECCOMP.read_bytes()), separators=(",", ":"))


def _body(**over) -> dict:
    args = dict(
        worker_run_id=WID,
        execution_id=EXEC,
        lease_epoch=3,
        profile=Profile.AGENT_STANDARD,
        image_id=IMAGE,
        job='{"a":1}',
        instance_id=INSTANCE,
        seccomp_json=_seccomp_compact(),
    )
    args.update(over)
    return build_create_body(**args)


# ---- golden contract for the container body ------------------------------------------------
def test_create_body_matches_golden_file():
    body = _body()
    if not GOLDEN.exists():  # first run only; the file is then reviewed and committed
        GOLDEN.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
    assert json.loads(GOLDEN.read_text()) == body


def test_create_body_security_invariants():
    hc = _body()["HostConfig"]
    assert hc["NetworkMode"] == "none" and hc["ReadonlyRootfs"] is True
    assert hc["Privileged"] is False and hc["CapAdd"] is None and hc["CapDrop"] == ["ALL"]
    assert hc["Binds"] is None and hc["Devices"] is None and hc["PortBindings"] is None
    assert hc["ExtraHosts"] is None and hc["Dns"] is None
    assert hc["IpcMode"] == "private" and hc["CgroupnsMode"] == "private"
    assert hc["Runtime"] == "runc" and hc["Init"] is True
    assert "no-new-privileges:true" in hc["SecurityOpt"]
    assert any(o.startswith("seccomp=") for o in hc["SecurityOpt"])
    assert [m["Type"] for m in hc["Mounts"]] == ["volume"]  # the only mount is the workspace
    assert hc["Mounts"][0]["Target"] == "/work"
    assert _body()["User"] == "10001:10001"
    assert "Cmd" not in _body() and "Entrypoint" not in _body()  # the image decides, not the caller


def test_create_body_uses_profile_limits_only():
    p = PROFILES[Profile.AGENT_STANDARD]
    hc = _body()["HostConfig"]
    assert hc["Memory"] == p.memory_mb * 1024 * 1024 == hc["MemorySwap"]
    assert hc["PidsLimit"] == p.pids
    assert hc["NanoCpus"] == int(p.cpus * 1e9)
    vb = build_volume_body(worker_run_id=WID, profile=Profile.VERIFY_STANDARD, instance_id=INSTANCE)
    assert vb["DriverOpts"]["type"] == "tmpfs" and "noexec" in vb["DriverOpts"]["o"]
    assert f"size={PROFILES[Profile.VERIFY_STANDARD].disk_mb}m" in vb["DriverOpts"]["o"]


def test_job_travels_as_base64_env_not_as_command():
    body = _body(job='{"x": "y"}')
    assert body["Env"] == [
        "ASTRAVA_JOB_B64=" + __import__("base64").b64encode(b'{"x": "y"}').decode()
    ]


# ---- image lock and seccomp validation -------------------------------------------------------
def _lock(tmp: Path, **over) -> Path:
    data = {
        "schema": 1,
        "aliases": {"agent-base": IMAGE, "verify-base": IMAGE},
        "seccomp_sha256": hashlib.sha256(SECCOMP.read_bytes()).hexdigest(),
    }
    data.update(over)
    p = tmp / "images.lock"
    p.write_text(json.dumps(data))
    return p


def test_image_lock_accepts_exact_schema(tmp_path):
    aliases, sha = load_image_lock(_lock(tmp_path))
    assert aliases == {"agent-base": IMAGE, "verify-base": IMAGE}
    assert len(sha) == 64


@pytest.mark.parametrize(
    "over",
    [
        {"schema": 2},
        {"aliases": {"agent-base": IMAGE}},
        {"aliases": {"agent-base": "python:3.12", "verify-base": IMAGE}},
        {"aliases": {"agent-base": IMAGE, "verify-base": IMAGE, "extra": IMAGE}},
        {"seccomp_sha256": "nothex"},
    ],
)
def test_image_lock_refuses_anything_else(tmp_path, over):
    with pytest.raises(BackendUnavailable):
        load_image_lock(_lock(tmp_path, **over))


def test_seccomp_hash_must_match(tmp_path):
    good = hashlib.sha256(SECCOMP.read_bytes()).hexdigest()
    assert json.loads(load_seccomp(SECCOMP, good))["defaultAction"] == "SCMP_ACT_ALLOW"
    with pytest.raises(BackendUnavailable):
        load_seccomp(SECCOMP, "0" * 64)


def test_seccomp_profile_denies_the_dangerous_set():
    prof = json.loads(SECCOMP.read_text())
    denied = {n for r in prof["syscalls"] for n in r["names"]}
    for name in (
        "mount",
        "unshare",
        "ptrace",
        "setns",
        "bpf",
        "keyctl",
        "mknod",
        "clone3",
        "pivot_root",
    ):
        assert name in denied, name
    flags = [a["value"] for r in prof["syscalls"] if r["names"] == ["clone"] for a in r["args"]]
    assert 0x10000000 in flags  # CLONE_NEWUSER filtered on clone


# ---- engine allowlist ------------------------------------------------------------------------
def test_engine_is_an_allowlist_not_a_proxy():
    allowed_methods = {m for m, _ in OPS.values()}
    assert allowed_methods <= {"GET", "POST", "DELETE"}
    assert not any("exec" in t or "build" in t or "images/create" in t for _, t in OPS.values())
    e = Engine(Path("/nonexistent"))
    with pytest.raises(KeyError):
        e._path("images_pull", {})  # not an operation at all


@pytest.mark.parametrize("name", ["../../etc", "astrava-w-x", "astrava-w-1111", "docker", ""])
def test_engine_refuses_unexpected_names(name):
    e = Engine(Path("/nonexistent"))
    with pytest.raises(ValueError):
        e._path("container_inspect", {"name": name})


def test_engine_refuses_unexpected_image_refs():
    e = Engine(Path("/nonexistent"))
    with pytest.raises(ValueError):
        e._path("image_inspect", {"ref": "python:latest"})
    method, url = e._path("image_inspect", {"ref": IMAGE})
    assert method == "GET" and url.endswith(f"/images/{IMAGE}/json")


def test_demux_parses_docker_log_frames():
    frame = lambda stream, data: bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data  # noqa: E731
    assert _demux(frame(1, b"out\n") + frame(2, b"err\n")) == b"out\nerr\n"
    assert _demux(b"") == b""


# ---- snapshot parsing of hostile archives (synthetic, via a mock transport) -------------------
def _tar(members: list[tuple[str, bytes | None, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data, kind in members:
            ti = tarfile.TarInfo(name)
            if kind == "file":
                ti.size = len(data or b"")
                t.addfile(ti, io.BytesIO(data or b""))
            elif kind == "dir":
                ti.type = tarfile.DIRTYPE
                t.addfile(ti)
            elif kind == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                t.addfile(ti)
            elif kind == "hardlink":
                ti.type = tarfile.LNKTYPE
                ti.linkname = data.decode()
                t.addfile(ti)
            elif kind == "fifo":
                ti.type = tarfile.FIFOTYPE
                t.addfile(ti)
    return buf.getvalue()


class _Body(httpx.SyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    def __iter__(self):
        for i in range(0, len(self._data), 512):
            yield self._data[i : i + 512]


def _backend_with_archive(tmp_path: Path, archive: bytes) -> DockerBackend:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=_Body(archive), headers={"content-type": "application/x-tar"}
        )

    engine = Engine(Path("/nonexistent"), transport=httpx.MockTransport(handler))
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    return DockerBackend(state, engine, {"agent-base": IMAGE, "verify-base": IMAGE}, "{}")


def test_snapshot_exports_only_regular_files_and_resolves_hardlinks(tmp_path):
    archive = _tar(
        [
            ("work", None, "dir"),
            ("work/ok.txt", b"hello", "file"),
            ("work/alias.txt", b"work/ok.txt", "hardlink"),
            ("work/link", None, "symlink"),
            ("work/pipe", None, "fifo"),
            ("work/out-of-root.txt", b"work/nowhere", "hardlink"),  # target not in the workspace
            ("work/result.json", b'{"ok": true}', "file"),
            ("work/.astrava-exit.json", b'{"exit_code": 0}', "file"),
        ]
    )
    b = _backend_with_archive(tmp_path, archive)
    snap = b._snapshot(WID, 0)
    paths = {e["path"] for e in snap["entries"]}
    assert paths == {"ok.txt", "alias.txt"}
    digests = {e["sha256"] for e in snap["entries"]}
    assert digests == {hashlib.sha256(b"hello").hexdigest()}
    assert snap["rejected"] == 3  # symlink, fifo, dangling hardlink (counted, never exported)
    assert snap["result"] == '{"ok": true}'
    assert snap["exit_code"] == 0


def test_snapshot_refuses_bad_names_and_duplicates(tmp_path):
    archive = _tar(
        [
            ("work/good.txt", b"1", "file"),
            ("work/GOOD.txt", b"2", "file"),  # case-fold duplicate
            ("work/evil‮gnp.txt", b"3", "file"),  # bidi control
            ("work/sub/../escape.txt", b"4", "file"),
            ("elsewhere/x.txt", b"5", "file"),
        ]
    )
    snap = _backend_with_archive(tmp_path, archive)._snapshot(WID, None)
    assert [e["path"] for e in snap["entries"]] == ["good.txt"]
    assert snap["rejected"] == 4


def test_snapshot_caps_are_enforced(tmp_path, monkeypatch):
    import astrava_broker.docker_backend as mod

    monkeypatch.setattr(mod, "MAX_EXPORT_FILES", 2)
    archive = _tar([(f"work/f{i}", b"x", "file") for i in range(5)])
    snap = _backend_with_archive(tmp_path, archive)._snapshot(WID, None)
    assert len(snap["entries"]) == 2 and snap["truncated"] is True


def test_result_is_capped(tmp_path):
    from astrava_broker.contract import MAX_RESULT_BYTES

    archive = _tar([("work/result.json", b"x" * (MAX_RESULT_BYTES + 10), "file")])
    snap = _backend_with_archive(tmp_path, archive)._snapshot(WID, None)
    assert snap["result_truncated"] is True and len(snap["result"]) == MAX_RESULT_BYTES


# ---- create-time refusals never reach the runtime --------------------------------------------
def test_refusals_happen_before_any_runtime_call(tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    engine = Engine(Path("/nonexistent"), transport=httpx.MockTransport(handler))
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    b = DockerBackend(state, engine, {"agent-base": IMAGE, "verify-base": IMAGE}, "{}")
    from astrava_broker.backend import WorkerRecord

    rec = WorkerRecord(
        worker_run_id=WID,
        execution_id=EXEC,
        lease_epoch=1,
        task_id=str(uuid.uuid4()),
        attempt=0,
        kind="agent",
        profile="agent-standard",
        image_alias="agent-base",
        repo_id="r",
        base_ref="a" * 40,
        wall_timeout_s=5,
        job_sha256="x",
        input_ref=str(uuid.uuid4()),
        worker_id="w",
    )
    with pytest.raises(BackendRefused):
        b.create(rec, "{}")
    rec.input_ref = None
    with pytest.raises(BackendRefused):
        b.create(rec, "x" * (DOCKER_MAX_JOB_BYTES + 1))
    assert calls == []  # nothing was sent to the runtime


def test_unreachable_transport_is_unavailable_not_a_crash(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    engine = Engine(Path("/nonexistent"), transport=httpx.MockTransport(handler))
    with pytest.raises(BackendUnavailable):
        engine.call("ping")


def test_config_docker_requires_its_three_paths(tmp_path):
    from astrava_broker.config import BrokerConfig, BrokerConfigError

    base = {
        "ASTRAVA_BROKER_SOCKET": "s",
        "ASTRAVA_BROKER_KEY_FILE": "k",
        "ASTRAVA_BROKER_STATE_DIR": "st",
        "ASTRAVA_BROKER_BACKEND": "docker",
    }
    with pytest.raises(BrokerConfigError):
        BrokerConfig.from_env(base)
    cfg = BrokerConfig.from_env(
        {
            **base,
            "ASTRAVA_BROKER_DOCKER_SOCKET": "d",
            "ASTRAVA_BROKER_IMAGE_LOCK": "l",
            "ASTRAVA_BROKER_SECCOMP_PROFILE": "p",
        }
    )
    assert cfg.docker_socket == Path("d") and cfg.image_lock == Path("l")


def test_image_identity_is_checked_against_the_runtime_answer(tmp_path):
    """A runtime that answers an inspect with a DIFFERENT image id must be refused (fail closed)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"Id": "sha256:" + "cd" * 32})

    engine = Engine(Path("/nonexistent"), transport=httpx.MockTransport(handler))
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    b = DockerBackend(state, engine, {"agent-base": IMAGE, "verify-base": IMAGE}, "{}")
    with pytest.raises(BackendUnavailable, match="identity mismatch"):
        b._verify_image(IMAGE)


def test_export_honours_its_own_file_and_byte_caps(tmp_path):
    """export() applies the caller's max_files / max_bytes to the stored manifest."""
    archive = _tar([(f"work/f{i}", b"abcd", "file") for i in range(4)])
    b = _backend_with_archive(tmp_path, archive)
    b._snapshot(WID, None)
    by_files = b.export(WID, max_files=2, max_bytes=1 << 20)
    assert len(by_files.entries) == 2 and by_files.truncated is True
    by_bytes = b.export(WID, max_files=100, max_bytes=6)
    assert len(by_bytes.entries) == 1 and by_bytes.total_bytes == 4 and by_bytes.truncated is True
    full = b.export(WID, max_files=100, max_bytes=1 << 20)
    assert len(full.entries) == 4 and full.truncated is False
