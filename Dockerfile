# customer-integration-agent-kit: one small image for the kit, its CLIs and the mock CRM.
#   docker build -t agentkit .
#   docker run --rm agentkit python -m agentkit.scenarios.acme_support
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY agentkit ./agentkit
RUN pip install --no-compile ".[sql]" \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin agentkit \
    && mkdir -p /data && chown agentkit:agentkit /data

# never run customer integrations as root
USER agentkit
WORKDIR /data
EXPOSE 8080

CMD ["python", "-m", "agentkit.scenarios.acme_support", "--help"]
