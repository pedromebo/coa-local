FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --no-create-home --shell /bin/false gateway
# Cloud profile (docker-compose.cloud.yml): Claude Code for the claude-code backend, installed
# with Anthropic's native installer and copied out of root's home so the gateway user can run it.
ARG WITH_CLAUDE_CODE=0
RUN if [ "$WITH_CLAUDE_CODE" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && \
      curl -fsSL https://claude.ai/install.sh | bash && \
      cp "$(readlink -f /root/.local/bin/claude)" /usr/local/bin/claude && rm -rf /root/.local /root/.claude* && \
      apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* && \
      claude --version; \
    fi
COPY app/ ./app/
COPY routes.yaml .
USER gateway
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=5 CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
