# Worker images (M1.5-2b)

Two targets from one `Dockerfile`, base pinned by digest (`python:3.12-slim-bookworm@sha256:632b142d…`).

| Target | Tag | Use |
|---|---|---|
| `worker` | `astrava-worker:2b` | production stub. Only target referenced by `images.lock`. |
| `probe` | `astrava-probe:2b` | **TEST ONLY.** Hostile probes for the integration tests. Never referenced by the production lock. |

Build (operator-run, network needed only for the base pull):

    docker build --target worker -t astrava-worker:2b worker_images

`images.lock` binds both aliases (`agent-base`, `verify-base`) to the exact local image ID, plus the seccomp profile sha256 and the Dockerfile sha256. At start the broker validates the lock's shape and seccomp hash. At each worker `create` it inspects the tag and refuses (503, fail closed) if the runtime's image ID differs from the lock.

## What the production image contains
- Debian bookworm base; `pip`, `setuptools`, `wheel` removed; `apt`/`dpkg` binaries removed (package database `/var/lib/dpkg` is kept so scanners can read it); setuid/setgid bits stripped.
- `worker_stub.py` (stdlib only). It reads its job from env `ASTRAVA_JOB_B64`, writes `/work/result.json`, and writes `/work/.astrava-exit.json` LAST. It does not interpret the job.
- User `10001`, workspace `/work` owned by `10001`.

## Scan and SBOM
- `trivy image` 0.77.0 on `astrava-worker:2b`: 105 packages scanned. Gate "no fixable CRITICAL/HIGH" passes.
- Unfixed (no fixed version in bookworm), recorded for operator decision: CRITICAL `CVE-2025-7458` (libsqlite3-0), CRITICAL `CVE-2023-45853` (zlib1g); 15 distinct packages with unfixed HIGH.
- SBOM: `sbom-worker.cdx.json` (CycloneDX, sha256 in `images.lock`).

## Rebuild checklist
1. Rebuild with the command above; take the new `docker image inspect -f '{{.Id}}'`.
2. Update `images.lock` aliases and `dockerfile_sha256`; re-run `trivy image --skip-db-update`; re-export the SBOM.
3. Run `uv run pytest tests/test_m1_5_2b_*.py` from `backend/` (the Docker tests need the daemon and the `:2b` tags).
