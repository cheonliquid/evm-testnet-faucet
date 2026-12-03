# The faucet and its requirements, served by uvicorn as an unprivileged user under tini.
# Requirements are installed with uv from a BuildKit cache mount that stays outside the image, and uv is removed
# afterwards.
FROM docker.io/library/python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --create-home service
COPY pyproject.toml /app/pyproject.toml
COPY src /app/src
RUN --mount=type=cache,target=/root/.cache \
    python -m venv /opt/service \
 && /opt/service/bin/pip install "pip>=26.2" "uv==0.13.1" \
 && /opt/service/bin/uv pip install --python /opt/service/bin/python --compile-bytecode /app \
 && /opt/service/bin/pip uninstall -y uv \
 && /opt/service/bin/pip check
ENV PATH=/opt/service/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER service
WORKDIR /home/service
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "liquidfaucet"]
