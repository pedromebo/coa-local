# Smithy code generation (scripts/smithy-generate.sh) in a container: JDK 17, Node 22, pnpm, Python.
#   docker build -f local/buildenv/codegen.Dockerfile --target out --output type=local,dest=smithy-generated .
# Exports smithy-generated/ (OpenAPI specs, Python models, built TypeScript clients) to the repo.
FROM node:22-bookworm AS codegen
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-17-jdk-headless python3 curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g pnpm@10.34.5
WORKDIR /repo
COPY . .
# Gradle and Maven caches live in BuildKit cache mounts, so rebuilds do not re-download.
RUN --mount=type=cache,target=/root/.gradle \
    --mount=type=cache,target=/root/.local/share/pnpm/store \
    --mount=type=cache,target=/root/.local/share/openapi-generator \
    ./scripts/smithy-generate.sh \n    && rm -rf smithy-generated/*/node_modules

FROM scratch AS out
COPY --from=codegen /repo/smithy-generated/ /

# CloudFormation templates of the CDK app, synthesised without AWS credentials and without
# asset bundling. local/scripts read them to create the same tables, queues, buckets and
# SSM parameters in Floci, and to give each local service the environment its Lambda had.
#   docker build -f local/buildenv/codegen.Dockerfile --target synth-out --output type=local,dest=local/buildenv/cdk.out .
FROM codegen AS synth
# The CLI refuses user context keys under aws:, so run the app directly: CDK_CONTEXT_JSON
# carries cdk.json's context plus an empty bundling list (no Lambda asset is built).
RUN cd infra && CDK_OUTDIR=cdk.out     CDK_CONTEXT_JSON='{"env":"dev","@aws-cdk/core:suppressTemplateIndentation":true,"aws:cdk:bundling-stacks":[]}'     npx tsx bin/app.ts

FROM scratch AS synth-out
COPY --from=synth /repo/infra/cdk.out/ /

# ---- Web app: Vite build, served by unprivileged nginx ---------------------------------
FROM codegen AS webbuild
RUN --mount=type=cache,target=/root/.local/share/pnpm/store \
    pnpm install --frozen-lockfile --filter "coa-web-app..." && \
    pnpm --filter coa-web-app build

FROM nginxinc/nginx-unprivileged:1.29-alpine AS web
COPY --from=webbuild /repo/packages/web-app/dist /usr/share/nginx/html
# The bundle is used as built. AgentCore calls go to this origin's /agentcore/ (-> coa-api,
# router/agentcore.py) through COA's private mode: runtime-config.json sets agentcoreBaseUrl
# (bootstrap.py), and utils/agentcore-url.ts builds <origin>/agentcore/runtimes/... from it.
COPY <<'NGINX' /etc/nginx/conf.d/default.conf
server {
    listen 8080;
    server_name localhost;
    root /usr/share/nginx/html;
    server_tokens off;
    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
    # Upstreams resolved per request (Docker DNS), so a recreated container is found again.
    resolver 127.0.0.11 valid=10s ipv6=off;

    # Written by the bootstrap service (Cognito ids, API URL); never cached.
    location = /runtime-config.json {
        alias /runtime/runtime-config.json;
        default_type application/json;
        add_header Cache-Control "no-store" always;
    }
    location /assets/ {
        add_header Cache-Control "public, max-age=31536000, immutable";
        try_files $uri =404;
    }
    # OIDC discovery from Floci through this origin: Floci sends no CORS headers on it.
    # Tokens keep iss=http://localhost:4566/<pool>; the authorize/token endpoints the
    # discovery document names are still Floci's own URLs.
    location /oidc/ {
        set $floci floci:4566;
        rewrite ^/oidc/(.*)$ /$1 break;
        proxy_pass http://$floci;
        proxy_set_header Host localhost:4566;
    }
    # AgentCore Runtime data plane (Serve, MCP): see the bundle rewrite above.
    location /agentcore/ {
        set $coa_api coa-api:8080;
        rewrite ^/agentcore/(.*)$ /$1 break;
        proxy_pass http://$coa_api;
        proxy_http_version 1.1;
        proxy_buffering off;          # Serve answers as a stream (SSE)
        proxy_read_timeout 900s;
        client_max_body_size 20m;
    }
    # Single-page app: client-side routes such as /authenticate/ fall back to index.html.
    location / {
        add_header Cache-Control "no-cache";
        try_files $uri $uri/ /index.html;
    }
}
NGINX
