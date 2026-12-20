"""ASTRAVA worker stub (M1.5-2b, production target). Standard library only.

Protocol with the broker (the only contract):
  * input: environment variable ASTRAVA_JOB_B64 (base64 of the opaque job bytes);
  * output: /work/result.json (<= 256 KiB, written by this stub only);
  * completion marker: /work/.astrava-exit.json, written LAST, in a finally block;
  * then the process stays alive until the broker snapshots /work and stops the container.
The stub never interprets the job. It is not an agent: real agent execution is a later milestone.
"""

import base64
import binascii
import hashlib
import json
import os
import sys
import time

WORK = "/work"
RESULT = os.path.join(WORK, "result.json")
MARKER = os.path.join(WORK, ".astrava-exit.json")


def _write(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def main() -> None:
    code = 0
    try:
        job = base64.b64decode(os.environ.get("ASTRAVA_JOB_B64", ""), validate=True)
        _write(RESULT, json.dumps({
            "ok": True,
            "job_bytes": len(job),
            "job_sha256": hashlib.sha256(job).hexdigest(),
        }))
    except (binascii.Error, ValueError, OSError):
        code = 2
    finally:
        _write(MARKER, json.dumps({"exit_code": code}))
    print(f"astrava-worker: done exit_code={code}", flush=True)
    while True:  # held alive for the broker's snapshot; the broker kills the container
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())
