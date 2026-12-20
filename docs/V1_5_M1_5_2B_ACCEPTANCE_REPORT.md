# V1.5 M1.5-2b Acceptance Report — Docker worker runtime behind the broker

Status: **IMPLEMENTED AND VERIFIED ON A REAL DOCKER DAEMON. Pending operator acceptance.**
Scope: Docker Engine backend for the privilege-separated broker, hardened worker container, production worker image, process-level crash recovery. No API-process Docker access, no M1.5-2c content transfer, no H1 change, no Tier B.

## 1. What was built
- `backend/astrava_broker/docker_engine.py`: Docker Engine API client over a Unix socket. Closed operation allowlist; name and image-ID validation; `Accept-Encoding: identity`.
- `backend/astrava_broker/docker_backend.py`: the only module that calls the Engine. Hardened create body (see §3), job passed as base64 env (cap 90,000 bytes), output snapshot from a tmpfs-backed named volume while RUNNING, export filter, deadline/terminate/cleanup, startup reconciliation of labelled objects.
- `worker_images/`: `Dockerfile` (targets `worker` and test-only `probe`), `worker_stub.py`, `probe_stub.py` (test-only), `seccomp-worker.json` (denylist), `images.lock`, `sbom-worker.cdx.json`, `README.md`.
- `backend/astrava_broker/profiles.py`: limits aligned to the design (AGENT_STANDARD 4096 MB / 2 CPU / 256 PIDs / 1800 s; VERIFY_STANDARD 2048 MB / 2 CPU / 128 PIDs / 900 s).
- `docs/V1_5_M1_5_2B_PREPARATION.md` (section 8) remains the design record.

## 2. Evidence (this session)
| Check | Result |
|---|---|
| Full backend suite (`uv run pytest`) | **1128 passed, 0 failed**, 0 skipped; no leftover test containers |
| 2b Docker integration (real daemon, 16) | pass |
| 2b unit (no daemon, 29 incl. 2 added after mutation) | pass |
| 2b static guards (7) | pass |
| 2b process-level: real broker, SIGKILL mid-run, restart, adopt same container, finish, cleanup | pass |
| ruff check / format | clean |
| mypy (new and changed broker/runtime modules) | clean (3 real errors found and fixed) |
| Mutation testing (20 guards: noexec, caps, seccomp, network, rootfs, memory, PIDs, disk, collect-before-kill, hardlinks, symlinks, path validation, image identity, job cap, reconcile, deadline reason, log bound, export caps, marker, result export) | **20/20 killed** after adding 2 tests (image identity mismatch; export caps) |
| Trivy 0.77.0 on `astrava-worker:2b` | 105 packages scanned; **0 fixable CRITICAL/HIGH → gate PASS** |

Worker image ID at acceptance: `sha256:08121a1692a678af73c00e0a217a374c1ad4c09d35c2c03a2f3d297664207564` (`docker build --target worker`, Dockerfile sha256 in `images.lock`).

## 3. Hardened container (verified against the real daemon)
User 10001:10001; `NetworkMode none`; `ReadonlyRootfs`; only mount is the tmpfs-backed volume at `/work` (`noexec,nosuid,nodev`); `/tmp` tmpfs 64 MB `noexec`; `CapDrop ALL`; `no-new-privileges`; explicit seccomp profile; memory with no swap; NanoCpus; PidsLimit; nofile 1024, core 0; no devices, binds, port bindings, extra hosts, DNS overrides; `Privileged false`; `runc`; `IpcMode private`; `CgroupnsMode private`; json-file log 1 MB × 1. Probe evidence: cap_eff 0, NoNewPrivs 1, seccomp mode 2, EROFS on rootfs, EPERM for mount/unshare/ptrace/mknod, `exec_from_work` refused, DNS and host gateway unreachable, loopback host service refused.

## 4. Limitations (must be carried into any claim)
- **Seccomp is a denylist with default ALLOW**, not an allowlist. It blocks the listed syscalls and CLONE_NEW* flags only.
- Tmpfs workspace is charged to the memory cgroup; profile memory must exceed disk.
- Content is **not** exported; only a manifest and the result. Content transfer is M1.5-2c.
- A completed worker stays alive until the broker snapshots and kills it; leak window is bounded by deadline and reaper.
- Tier A is the operator's own macOS user with Docker Desktop: **development-only, not a security boundary**. Docker Desktop's VM runs as the operator. Tier B (dedicated Linux host, own daemon and identity) is not built.
- Probe image is test-only but built from the same Dockerfile.
- Log driver ring is 1 MB; no input snapshot (`input_ref` refused); job cap 90 KB.
- Reconcile removes only labelled objects of this broker instance.
- The docker tests need the daemon and the `:2b` tags; they fail (not skip) without them.

## 5. Open decisions for the operator
1. **Accept or remediate two unfixed CRITICAL findings** in the worker base (no fixed version in bookworm): `CVE-2025-7458` (libsqlite3-0 3.40.1-2+deb12u2) and `CVE-2023-45853` (zlib1g 1:1.2.13.dfsg-1+deb12u1). The worker never parses sqlite or untrusted compressed input, but this is a risk acceptance and is recorded as **pending**, not accepted by Claude. 15 distinct packages also carry unfixed HIGH findings.
2. Independent review: **not done**. Agy/Herdr review was used for earlier milestones and is not claimed for 2b.
3. Accept the seccomp denylist limitation for this milestone, or require an allowlist before M1.5-2c.

## 6. Not done in this milestone
- M1.5-2c (content transfer), H1 (Docker Desktop file sharing; unchanged), Tier B, provider or credential work.
- Process-level test of Docker-stopped daemon mid-run beyond the unit transport-failure cases.
