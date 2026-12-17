# Image the sandbox runs tests in. The container gets no network at run time,
# so the target project's test dependencies are installed here, at build time.
#
# The wheels are downloaded on the host first (greenlight.sandbox.ensure_image
# does this), and installed here with --no-index, so the build itself needs no
# network access and does not depend on the container trusting the network's
# TLS certificates.
FROM python:3.12-slim

COPY wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index --find-links /tmp/wheels \
        "pytest==9.2.0" "python-dateutil==4.0.0" \
    && rm -rf /tmp/wheels

# Tests run as an unprivileged user. /work is where the project gets copied.
RUN useradd --create-home --uid 10001 runner && mkdir /work && chown runner /work
USER runner
WORKDIR /work

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
