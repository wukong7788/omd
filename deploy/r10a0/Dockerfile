FROM ghcr.io/astral-sh/uv:0.10.12 AS uv
FROM rclone/rclone:1.76.0 AS rclone
FROM python:3.12-slim-bookworm AS build

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /build
COPY pyproject.toml uv.lock README.md CHANGELOG.md ./
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable --extra yfinance --extra calendars --extra vintage-plane

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libstdc++6 tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /build/.venv /build/.venv
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
WORKDIR /app
COPY deploy/r10a0/delivery.py deploy/r10a0/estimates.py deploy/r10a0/local_delivery.py deploy/r10a0/stitching.py deploy/r10a0/sync.py deploy/r10a0/sync_massive.py deploy/r10a0/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    RCLONE_CONFIG_R2_TYPE=s3 RCLONE_CONFIG_R2_PROVIDER=Cloudflare \
    RCLONE_CONFIG_R2_REGION=auto RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
USER 65532:65532
ENTRYPOINT ["/build/.venv/bin/python", "-m", "deploy.r10a0.sync"]
