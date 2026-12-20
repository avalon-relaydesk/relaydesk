# Avalon Official Rendezvous & E2EE Blind Relay Server
# Self-hostable zero-knowledge pairing broker and outbound-only ciphertext mailbox.
# Pinned multi-arch OCI manifest digest for python:3.12-slim (verified against Docker Hub registry-1.docker.io).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /app

# Create a dedicated non-root runtime user (UID/GID 10001) and writable state directory.
RUN groupadd --gid 10001 avalon \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin avalon \
    && mkdir -p /data \
    && chown -R avalon:avalon /app /data

COPY requirements-binding.txt /app/requirements-binding.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /app/requirements-binding.txt

COPY desk/ /app/desk/
COPY packages/avalon-plugin-sdk/avalon_plugin_sdk/ /app/packages/avalon-plugin-sdk/avalon_plugin_sdk/
COPY packages/avalon-plugin-sdk/LICENSE /app/packages/avalon-plugin-sdk/LICENSE
RUN chown -R avalon:avalon /app/desk && chmod -R a-w /app/desk

USER 10001:10001

EXPOSE 8790
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-I", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=3).read()"]

ENTRYPOINT ["python3", "-m", "desk.edge_relay", "serve", "--host", "0.0.0.0", "--port", "8790", "--state", "/data"]
