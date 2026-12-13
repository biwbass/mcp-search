# Pinned by digest; Renovate bumps it. arm64 only: it runs on the cluster's
# Raspberry Pi workers, and the CI runners are arm64 too, so nothing is
# emulated.
FROM python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Every dependency pinned with its hash (uv export, see README).
COPY requirements.txt .
RUN pip install --no-cache-dir --no-deps --require-hashes -r requirements.txt

COPY src/ src/

# Any non-root UID works; the app writes nothing, so the root filesystem can
# be read-only.
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python", "-m", "mcp_search.server"]
