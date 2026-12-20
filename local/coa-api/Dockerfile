# Local API Gateway + the COA Python Lambdas, installed from the repo's uv.lock.
# Build context: the repository root (see docker-compose.yml).
FROM ghcr.io/astral-sh/uv:latest AS uv

FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /src
# Every workspace member must be present for uv to read the lock.
COPY pyproject.toml uv.lock ./
COPY libs/common libs/common
COPY packages packages
COPY coa-ai/workflow-agents coa-ai/workflow-agents
COPY smithy-generated/control-plane-python-server smithy-generated/control-plane-python-server
COPY smithy-generated/data-layer-python-server smithy-generated/data-layer-python-server
# Python packages whose Lambdas this image serves; later phases add to the list.
ARG COA_PACKAGES="coa-control-plane coa-workflow-agents coa-sources coa-data-layer coa-metrics coa-metric-graph"
# pg8000 (PostgreSQL connector) is not in uv.lock: the deployment bundles it from
# packages/sources/requirements.lock.txt, whose pins are used here (scramp < 1.5, see there).
RUN --mount=type=cache,target=/root/.cache/uv \
    for p in $COA_PACKAGES; do uv sync --frozen --no-dev --no-editable --inexact --package "$p" || exit 1; done && \
    uv pip install --python /opt/venv/bin/python "fastapi==0.118.0" "uvicorn[standard]==0.37.0" \
        "pg8000==1.31.5" "scramp==1.4.18" "asn1crypto==1.5.1" "neo4j>=5.28,<6"
# Lambda code assets that are a directory with an index.py shim (router/functions.py LOCAL_CODE).
COPY packages/sources/database/trigger /opt/coa/lambda/sources-db-trigger
COPY packages/sources/database/bulk_review_worker /opt/coa/lambda/sources-bulk-review-worker
# The ontology API proxy's asset root is the engine's src/ (it imports coa_ontology.*).
COPY packages/ontology-engine/src /opt/coa/lambda/ontology-api-proxy
COPY packages/context-manager/lambda/aoss-search-proxy /opt/coa/lambda/aoss-search-proxy
COPY packages/sources/src/coa_sources/documents/trigger /opt/coa/lambda/sources-doc-trigger
COPY packages/sources/src/coa_sources/documents/ingestion_dlq /opt/coa/lambda/sources-doc-ingestion-dlq
COPY packages/sources/src/coa_sources/documents/deletion /opt/coa/lambda/sources-doc-deletion
RUN useradd -m -u 10001 app
WORKDIR /app
COPY local/coa-api/router router
COPY local/coa-api/mcp_bridge mcp_bridge
COPY local/coa-api/local_lambdas local_lambdas
USER app
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/_local/health')"
CMD ["uvicorn", "router.main:app", "--host", "0.0.0.0", "--port", "8080"]
