"""Runs inside a worker process: one Lambda function per process pool, like a warm container.

Each pool process gets the function's resolved environment before its handler module is
imported, so module-level configuration and caches behave as they do in Lambda and two
functions never share globals or environment variables.
"""

from __future__ import annotations

import importlib
import os
import sys
import time
import traceback
import uuid
from typing import Any, Callable

_handler: Callable[[dict[str, Any], Any], Any] | None = None
_meta: dict[str, Any] = {}


class LambdaContext:
    def __init__(self, request_id: str) -> None:
        name = _meta["name"]
        self.function_name = name
        self.function_version = "$LATEST"
        self.invoked_function_arn = f"arn:aws:lambda:{os.environ.get('AWS_REGION', 'us-east-1')}:000000000000:function:{name}"
        self.memory_limit_in_mb = int(_meta.get("memory", 128))
        self.aws_request_id = request_id
        self.log_group_name = f"/aws/lambda/{name}"
        self.log_stream_name = "local"
        self.identity = None
        self.client_context = None
        self._deadline = time.monotonic() + float(_meta.get("timeout", 30))

    def get_remaining_time_in_millis(self) -> int:
        return max(0, int((self._deadline - time.monotonic()) * 1000))


def init(name: str, handler_path: str, env: dict[str, str], timeout: int, memory: int, code_path: str | None = None) -> None:
    global _handler
    if code_path:  # the function's own code asset (e.g. an index.py shim) comes first, as in Lambda
        sys.path.insert(0, code_path)
    os.environ.update(env)
    os.environ["AWS_LAMBDA_FUNCTION_NAME"] = name
    os.environ["AWS_LAMBDA_FUNCTION_MEMORY_SIZE"] = str(memory)
    os.environ["AWS_LAMBDA_FUNCTION_VERSION"] = "$LATEST"
    os.environ.setdefault("AWS_LAMBDA_LOG_GROUP_NAME", f"/aws/lambda/{name}")
    _meta.update(name=name, timeout=timeout, memory=memory)
    module_name, func_name = handler_path.rsplit(".", 1)
    _handler = getattr(importlib.import_module(module_name), func_name)


def ping() -> bool:
    return _handler is not None


def invoke(event: dict[str, Any]) -> dict[str, Any]:
    """Returns {"ok": result} or {"error": text}; exceptions never cross the pool boundary."""
    assert _handler is not None
    try:
        return {"ok": _handler(event, LambdaContext(str(uuid.uuid4())))}
    except Exception as exc:  # noqa: BLE001 - reported like Lambda's errorMessage/errorType
        return {"error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()}
