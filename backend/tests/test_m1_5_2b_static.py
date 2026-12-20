"""M1.5-2b static guards: where Docker may appear, what the API may touch, what the image may do."""

import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
APP = BACKEND / "app"
BROKER = BACKEND / "astrava_broker"
ENGINE = BROKER / "docker_engine.py"
DBACKEND = BROKER / "docker_backend.py"


def _py(root: Path):
    for p in root.rglob("*.py"):
        if "__pycache__" not in p.parts:
            yield p


def test_no_docker_sdk_anywhere_in_the_backend():
    for p in _py(BACKEND):
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from)\s+docker\b", text, re.M), p


def test_api_has_no_docker_path_at_all():
    forbidden = (
        "docker_engine",
        "docker_backend",
        "docker.sock",
        "/containers/",
        "/volumes",
        "astrava_broker.docker",
    )
    for p in _py(APP):
        text = p.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{token!r} found in {p}"


def test_engine_literals_live_only_in_the_engine_module():
    for p in _py(BROKER):
        text = p.read_text(encoding="utf-8")
        if p == ENGINE:
            continue
        assert "/containers/" not in text, p
        assert "/_ping" not in text, p
        assert not re.search(r"['\"]/v1\.", text), p


def test_backend_never_spawns_a_process():
    for p in (DBACKEND, ENGINE):
        code = "\n".join(
            line
            for line in p.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith(("#", '"""'))
        )
        assert not re.search(r"\bimport subprocess\b|\bos\.system\b|\bPopen\b", code), p
        assert not re.search(r"""["']docker["']\s*,""", code), p  # no `docker` CLI argv


def test_privileged_and_host_access_options_are_never_enabled():
    text = DBACKEND.read_text(encoding="utf-8")
    assert '"Privileged": False' in text
    for key in ("Devices", "Binds", "PortBindings", "ExtraHosts", "Dns", "CapAdd"):
        assert f'"{key}": None' in text, key
    assert "network_mode=host" not in text and '"NetworkMode": "host"' not in text
    assert "docker.sock" not in text


def test_image_build_directives_are_pinned_and_quiet():
    df = (REPO / "worker_images" / "Dockerfile").read_text(encoding="utf-8")
    base_line = [line for line in df.splitlines() if line.startswith("ARG BASE=")][0]
    assert "@sha256:" in base_line and ":latest" not in base_line
    assert "pip install" not in df and "apt-get install" not in df
    assert "ADD http" not in df and "curl" not in df and "wget" not in df
    assert df.count("USER 10001:10001") >= 2  # worker and probe targets
    assert "--privileged" not in df


def test_worker_stub_and_probe_are_stdlib_only():
    allowed = {
        "base64",
        "binascii",
        "hashlib",
        "json",
        "os",
        "sys",
        "time",
        "ctypes",
        "errno",
        "platform",
        "socket",
    }
    for name in ("worker_stub.py", "probe_stub.py"):
        text = (REPO / "worker_images" / name).read_text(encoding="utf-8")
        for mod in re.findall(r"^import (\w+)|^from (\w+)", text, re.M):
            m = mod[0] or mod[1]
            assert m in allowed, f"{name} imports {m}"
