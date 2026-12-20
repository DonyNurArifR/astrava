# syntax=docker/dockerfile:1
# ASTRAVA worker image (M1.5-2b). Digest-pinned base; the runtime installs nothing.
# Targets: `worker` (production stub) and `probe` (TEST-ONLY hostile probes; never mapped in a
# production image lock). Build only through the explicit, operator-approved image step.
ARG BASE=python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

FROM ${BASE} AS base
# Remove package tooling and setuid/setgid bits: nothing is installed at runtime.
RUN set -eux; \
    rm -rf /usr/local/lib/python3.12/ensurepip \
           /usr/local/lib/python3.12/site-packages/pip \
           /usr/local/lib/python3.12/site-packages/pip-* \
           /usr/local/lib/python3.12/site-packages/setuptools \
           /usr/local/lib/python3.12/site-packages/setuptools-* \
           /usr/local/lib/python3.12/site-packages/wheel \
           /usr/local/lib/python3.12/site-packages/wheel-* \
           /usr/local/lib/python3.12/site-packages/_distutils_hack \
           /usr/local/bin/pip* /usr/local/bin/easy_install*; \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod ug-s {} + ; \
    rm -f /usr/bin/apt* /usr/bin/dpkg* /usr/sbin/dpkg* ; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/* /root/.cache
# Note: /var/lib/dpkg is KEPT on purpose: the package database is what vulnerability scanners read.
RUN groupadd --system --gid 10001 worker \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin worker \
 && mkdir -p /opt/astrava /work && chown 10001:10001 /work
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1
WORKDIR /

FROM base AS worker
COPY worker_stub.py /opt/astrava/worker_stub.py
RUN chmod 0444 /opt/astrava/worker_stub.py
USER 10001:10001
ENTRYPOINT ["python", "-I", "/opt/astrava/worker_stub.py"]

FROM base AS probe
COPY probe_stub.py /opt/astrava/probe_stub.py
RUN chmod 0444 /opt/astrava/probe_stub.py
USER 10001:10001
ENTRYPOINT ["python", "-I", "/opt/astrava/probe_stub.py"]
