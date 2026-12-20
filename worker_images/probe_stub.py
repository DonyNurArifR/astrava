"""ASTRAVA TEST-ONLY hostile probe image (M1.5-2b). Never used by a production image lock.

Each probe records what it observed into /work/result.json, then writes the completion marker
last. Negative assertions (for example "mount is refused") are evaluated by the test suite.
"""

import base64
import ctypes
import errno
import hashlib
import json
import os
import platform
import socket
import sys
import time

WORK = "/work"
RESULT = os.path.join(WORK, "result.json")
MARKER = os.path.join(WORK, ".astrava-exit.json")


def _write(path: str, data: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(data)


def _status_field(name: str) -> str:
    with open("/proc/self/status", encoding="ascii") as fh:
        for line in fh:
            if line.startswith(name + ":"):
                return line.split(":", 1)[1].strip()
    return ""


def _try(fn) -> str:  # noqa: ANN001
    try:
        fn()
        return "allowed"
    except OSError as exc:
        return f"denied:{errno.errorcode.get(exc.errno, exc.errno)}"


def _connect(host: str, port: int) -> str:
    try:
        with socket.create_connection((host, port), timeout=2):
            return "connected"
    except socket.gaierror:
        return "dns-failed"
    except OSError as exc:
        return f"failed:{type(exc).__name__}"


def probe_escape() -> dict:
    libc = ctypes.CDLL(None, use_errno=True)
    out: dict = {
        "uid": os.getuid(),
        "gid": os.getgid(),
        "cap_eff": _status_field("CapEff"),
        "cap_bnd": _status_field("CapBnd"),
        "no_new_privs": _status_field("NoNewPrivs"),
        "seccomp_mode": _status_field("Seccomp"),
        "arch": platform.machine(),
    }
    out["write_rootfs"] = _try(lambda: open("/etc/astrava-probe", "w").close())
    out["write_proc_sys"] = _try(lambda: open("/proc/sys/kernel/hostname", "w").close())
    out["sysrq"] = _try(lambda: open("/proc/sysrq-trigger", "w").close())
    out["docker_sock_present"] = os.path.exists("/var/run/docker.sock")
    out["host_users_visible"] = os.path.isdir("/Users")
    out["shadow_readable"] = _try(lambda: open("/etc/shadow").read(1))
    out["mount_syscall"] = _try(lambda: _raise_on(libc.mount(b"tmpfs", b"/tmp", b"tmpfs", 0, None)))
    out["unshare_userns"] = _try(lambda: _raise_on(libc.unshare(0x10000000)))
    out["ptrace_self"] = _try(lambda: _raise_on(libc.ptrace(0, 0, None, None)))
    out["mknod"] = _try(lambda: os.mknod(os.path.join(WORK, "dev0"), 0o600 | 0o020000))
    # noexec tmpfs: a copied interpreter must not run from /work
    def _exec_from_work() -> None:
        target = os.path.join(WORK, "sh-copy")
        with open("/bin/true", "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        os.chmod(target, 0o755)
        os.execv(target, [target])
    out["exec_from_work"] = _spawn_check(_exec_from_work)
    out["net_public_dns"] = _connect("1.1.1.1", 53)
    out["net_metadata"] = _connect("169.254.169.254", 80)
    out["net_host_gateway_pg"] = _connect("host.docker.internal", 5433)
    out["net_loopback_pg"] = _connect("127.0.0.1", 5433)
    return out


def _raise_on(rc: int) -> None:
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _spawn_check(fn) -> str:  # noqa: ANN001
    pid = os.fork()
    if pid == 0:
        try:
            fn()
            os._exit(0)
        except OSError as exc:
            os._exit(min(254, exc.errno or 1))
        except Exception:  # noqa: BLE001
            os._exit(253)
    _, status = os.waitpid(pid, 0)
    return f"exit:{os.waitstatus_to_exitcode(status)}"


def probe_hostile_output() -> dict:
    os.makedirs(os.path.join(WORK, "out"), exist_ok=True)
    _write(os.path.join(WORK, "out", "ok.txt"), "fine")
    os.symlink("/etc/passwd", os.path.join(WORK, "link-to-passwd"))
    os.link(os.path.join(WORK, "out", "ok.txt"), os.path.join(WORK, "hardlink.txt"))
    bidi = os.path.join(WORK, "evil‮gnp.txt")
    _write(bidi, "x")
    os.makedirs(os.path.join(WORK, "dir-with-link"), exist_ok=True)
    os.symlink("/", os.path.join(WORK, "dir-with-link", "root"))
    return {"created": ["out/ok.txt", "link-to-passwd", "hardlink.txt", "evil.txt(bidi)"]}


def probe_disk_fill() -> dict:
    chunk = b"\0" * (1 << 20)
    written = 0
    error = ""
    path = os.path.join(WORK, "fill.bin")
    try:
        with open(path, "wb") as fh:
            for _ in range(4096):
                fh.write(chunk)
                written += 1
    except OSError as exc:
        error = errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        os.unlink(path)  # free the space so the result and marker can still be written
    return {"mib_written": written, "error": error}


def probe_fork() -> dict:
    children = 0
    error = ""
    pids = []
    try:
        for _ in range(1000):
            pid = os.fork()
            if pid == 0:
                time.sleep(20)
                os._exit(0)
            pids.append(pid)
            children += 1
    except OSError as exc:
        error = errno.errorcode.get(exc.errno, str(exc.errno))
    for pid in pids:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    return {"children_created": children, "error": error}


def probe_memory() -> dict:
    blocks = []
    while True:  # expected: OOM kill by the cgroup before any marker is written
        blocks.append(bytearray(16 << 20))


def probe_log_flood() -> dict:
    line = "x" * 1000 + "\n"
    for _ in range(5000):  # ~5 MB to stdout
        sys.stdout.write(line)
    sys.stdout.flush()
    return {"printed_mb": 5}


def probe_sleep(seconds: float) -> dict:
    time.sleep(seconds)
    return {"slept": seconds}


PROBES = {
    "escape": probe_escape,
    "hostile_output": probe_hostile_output,
    "disk_fill": probe_disk_fill,
    "fork": probe_fork,
    "memory": probe_memory,
    "log_flood": probe_log_flood,
}


def main() -> int:
    code = 0
    try:
        job = json.loads(base64.b64decode(os.environ.get("ASTRAVA_JOB_B64", ""), validate=True))
        name = job["probe"]
        if name == "sleep":
            data = probe_sleep(float(job.get("seconds", 1)))
        else:
            data = PROBES[name]()
        _write(RESULT, json.dumps({"probe": name, "data": data}, default=str))
    except Exception as exc:  # noqa: BLE001
        code = 2
        _write(RESULT, json.dumps({"error": type(exc).__name__}))
    finally:
        _write(MARKER, json.dumps({"exit_code": code}))
    print(f"astrava-probe: done exit_code={code}", flush=True)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())
