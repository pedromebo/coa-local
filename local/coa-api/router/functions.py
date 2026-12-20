"""Registry of the Lambda functions the local API can run, built from /runtime/plan.json."""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from typing import Any

from . import worker

log = logging.getLogger("coa-api")

# Per-function settings the deployed stack gets elsewhere (or that only make sense locally).
LOCAL_ENV: dict[str, dict[str, str]] = {
    "coa-dev-authorizer": {
        # Tokens say iss=http://localhost:4566/<pool> (the browser's URL); fetch keys over the
        # compose network instead.
        "JWKS_URI": "{jwksUri}",
        # No DynamoDB-stream consumer runs locally yet, so keep the role cache short.
        "ROLES_CACHE_TTL_SECONDS": "5",
    },
    # Embedding a metric for search gets 3 s by default; bge-m3 in Ollama needs ~4 s when
    # it has to be loaded next to the chat model. 10 s is the most the code accepts.
    "coa-dev-metric-api": {"METRIC_PUBLISH_BUDGET_S": "10"},
    "coa-dev-metric-import-worker": {"METRIC_PUBLISH_BUDGET_S": "10"},
}


# Functions whose CDK code asset is a directory with an index.py shim (handler "index.handler"):
# the image copies those directories here, and the worker puts the right one on sys.path.
LOCAL_CODE: dict[str, str] = {
    "coa-dev-sources-db-scan-trigger": "/opt/coa/lambda/sources-db-trigger",
    "coa-dev-sources-bulk-review-worker": "/opt/coa/lambda/sources-bulk-review-worker",
    "coa-dev-ontology-api-proxy": "/opt/coa/lambda/ontology-api-proxy",
    "coa-dev-aoss-search-proxy": "/opt/coa/lambda/aoss-search-proxy",
    "coa-dev-sources-doc-ingestion-trigger": "/opt/coa/lambda/sources-doc-trigger",
    "coa-dev-sources-doc-ingestion-dlq-recovery": "/opt/coa/lambda/sources-doc-ingestion-dlq",
    "coa-dev-sources-doc-deletion-cleanup": "/opt/coa/lambda/sources-doc-deletion",
}

# Functions replaced by a local implementation (see the module docstrings for why).
LOCAL_HANDLERS: dict[str, str] = {
    "coa-dev-sources-federation-provisioner": "local_lambdas.federation.handler",
    "coa-dev-vkg-reload": "local_lambdas.vkg_reload.handler",
}


class FunctionUnavailable(Exception):
    pass


class Function:
    def __init__(self, name: str, spec: dict[str, Any], extra_env: dict[str, str], concurrency: int) -> None:
        self.name = name
        self.spec = spec
        self.env = {**spec["env"], **extra_env}
        self.handler = LOCAL_HANDLERS.get(name, spec["handler"])
        self.code_path = LOCAL_CODE.get(name)
        self.timeout = int(spec.get("timeout", 30))
        self._concurrency = concurrency
        self._pool: ProcessPoolExecutor | None = None
        self._lock = asyncio.Lock()

    async def _ensure_pool(self) -> ProcessPoolExecutor:
        async with self._lock:
            if self._pool is None:
                pool = ProcessPoolExecutor(
                    max_workers=self._concurrency,
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=worker.init,
                    initargs=(self.name, self.handler, self.env, self.timeout, int(self.spec.get("memory", 128)), self.code_path),
                )
                try:
                    await asyncio.wrap_future(pool.submit(worker.ping))
                except Exception as exc:  # import error in the handler module
                    pool.shutdown(cancel_futures=True)
                    raise FunctionUnavailable(f"{self.name}: handler failed to load ({exc})") from exc
                self._pool = pool
                log.info("function %s ready (%s)", self.name, self.handler)
            return self._pool

    async def invoke(self, event: dict[str, Any]) -> dict[str, Any]:
        pool = await self._ensure_pool()
        try:
            return await asyncio.wait_for(asyncio.wrap_future(pool.submit(worker.invoke, event)), timeout=self.timeout + 5)
        except Exception:
            # A dead or hung worker: start a fresh pool next time, like a new Lambda container.
            async with self._lock:
                if self._pool is pool:
                    pool.shutdown(wait=False, cancel_futures=True)
                    self._pool = None
            raise

    def close(self) -> None:
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)


class Registry:
    def __init__(self, plan: dict[str, Any], enabled: list[str], concurrency: int = 2) -> None:
        self.plan = plan
        values = {"jwksUri": plan["cognito"]["jwksUri"]}
        self.functions: dict[str, Function] = {}
        for name in enabled:
            spec = plan["functions"].get(name)
            if spec is None:
                log.warning("function %s is not in the plan; skipped", name)
                continue
            extra = {k: v.format(**values) for k, v in LOCAL_ENV.get(name, {}).items()}
            extra.update(_endpoint_env())
            self.functions[name] = Function(name, spec, extra, concurrency)

    def get(self, name: str) -> Function:
        fn = self.functions.get(name)
        if fn is None:
            raise FunctionUnavailable(f"{name} is not available in the local stack yet")
        return fn

    def close(self) -> None:
        for fn in self.functions.values():
            fn.close()


def _endpoint_env() -> dict[str, str]:
    # Service endpoints the router itself was given (AWS_ENDPOINT_URL_*) reach every function.
    return {k: v for k, v in os.environ.items() if k.startswith("AWS_ENDPOINT_URL")}
