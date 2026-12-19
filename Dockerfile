# GreenLight app: API, console, agent loop and eval.
#
# Test runs still happen in separate sandbox containers (greenlight-sandbox:py3.12).
# The app starts them through the host's Docker, so docker-compose.yml mounts the
# Docker socket and this image carries the docker command-line client.
FROM docker:29-cli AS docker-cli

FROM python:3.12-slim

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app

# Wheels prepared on the host (scripts/prepare_docker.py) are used when present,
# so the build needs no network; otherwise packages come from PyPI.
COPY docker/app-wheels /tmp/wheels
COPY requirements.txt .
RUN if ls /tmp/wheels/*.whl >/dev/null 2>&1; then \
        pip install --no-cache-dir --no-index --find-links /tmp/wheels -r requirements.txt; \
    else \
        pip install --no-cache-dir -r requirements.txt; \
    fi && rm -rf /tmp/wheels

COPY greenlight greenlight
COPY cases cases
COPY drills drills
COPY target_shop target_shop
COPY scripts scripts
COPY tests tests
COPY docker/sandbox.Dockerfile docker/sandbox.Dockerfile
COPY eval.py pytest.ini ./

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GREENLIGHT_DB=/data/greenlight.db \
    GREENLIGHT_PR_DIR=/data/pull_requests
RUN mkdir -p /data

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=8).status == 200 else 1)"

CMD ["uvicorn", "greenlight.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
