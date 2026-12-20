"""Local Step Functions: runs the COA state machines (ASL, JSONPath) inside coa-api.

Floci emulates the Step Functions API but runs Lambda tasks in Docker containers, which
needs the Docker socket this stack never mounts. The COA definitions only use Task, Pass,
Wait, Fail and Succeed with Parameters, ResultSelector, ResultPath, Retry, Catch and
States.Format, so a small interpreter covers them. Lambda tasks run in the local function
pools, DynamoDB tasks call Floci and ECS tasks run as local processes (ecs.py). When an
execution ends, a "Step Functions Execution Status Change" event goes to the local event
bus, which feeds the reaper rules.

Executions live in memory: a restart of coa-api forgets them (the namespace records in
DynamoDB keep their own status).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from typing import Any

import boto3

from . import ecs
from .events import EventBus
from .functions import FunctionUnavailable, Registry

log = logging.getLogger("coa-api.sfn")
# Local runs retry quickly: cap each wait so a failing pipeline ends in seconds, not minutes.
MAX_SLEEP_S = 2.0


def _iso(ts: float) -> str:
    """Context-object timestamps are ISO 8601 strings with milliseconds, as in Step Functions."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


class TaskFailed(Exception):
    def __init__(self, error: str, cause: str) -> None:
        super().__init__(f"{error}: {cause}")
        self.error, self.cause = error, cause


# ---- JSONPath (the subset ASL uses: $, $.a.b, $.a[0], $$.Execution.Id) -------------------------
_TOKEN = re.compile(r"\.([A-Za-z0-9_\-]+)|\[(\d+)\]|\['([^']+)'\]")


def _parts(path: str) -> list[str | int]:
    if path in ("$", "$$"):
        return []
    rest = path[2:] if path.startswith("$$") else path[1:]
    out: list[str | int] = []
    pos = 0
    for m in _TOKEN.finditer(rest):
        if m.start() != pos:
            raise TaskFailed("States.Runtime", f"Unsupported JSONPath {path}")
        out.append(int(m.group(2)) if m.group(2) else (m.group(1) or m.group(3)))
        pos = m.end()
    if pos != len(rest):
        raise TaskFailed("States.Runtime", f"Unsupported JSONPath {path}")
    return out


def get_path(data: Any, path: str, context: dict[str, Any]) -> Any:
    node = context if path.startswith("$$") else data
    for part in _parts(path):
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            raise TaskFailed("States.Runtime", f"The JSONPath {path} could not be found in the input") from None
    return node


def set_path(data: Any, path: str | None, value: Any) -> Any:
    if path is None:
        return data  # ResultPath null: keep the input
    parts = _parts(path)
    if not parts:
        return value
    data = copy.deepcopy(data) if isinstance(data, dict) else {}
    node = data
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
    return data


_FORMAT = re.compile(r"^States\.Format\((.*)\)$", re.S)


def _split_args(text: str) -> list[str]:
    args, buf, quote = [], "", False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote and i + 1 < len(text):
            buf += text[i : i + 2]
            i += 2
            continue
        if ch == "'":
            quote = not quote
        if ch == "," and not quote:
            args.append(buf.strip())
            buf = ""
        else:
            buf += ch
        i += 1
    if buf.strip():
        args.append(buf.strip())
    return args


def _intrinsic(expr: str, data: Any, context: dict[str, Any]) -> Any:
    m = _FORMAT.match(expr.strip())
    if not m:
        raise TaskFailed("States.Runtime", f"Unsupported intrinsic {expr[:60]}")
    args = _split_args(m.group(1))
    values = []
    for a in args:
        if a.startswith("'"):
            values.append(a[1:-1].replace("\\'", "'").replace("\\{", "{").replace("\\}", "}"))
        elif a.startswith("$"):
            values.append(get_path(data, a, context))
        else:
            values.append(json.loads(a))
    template, rest = str(values[0]), values[1:]
    out = ""
    for piece in re.split(r"(\{\})", template):
        out += str(rest.pop(0)) if piece == "{}" and rest else piece
    return out


def render(template: Any, data: Any, context: dict[str, Any]) -> Any:
    """Apply a Parameters/ResultSelector template ("key.$" entries read paths or intrinsics)."""
    if isinstance(template, dict):
        out = {}
        for key, value in template.items():
            if key.endswith(".$"):
                out[key[:-2]] = _intrinsic(value, data, context) if value.startswith("States.") else get_path(data, value, context)
            else:
                out[key] = render(value, data, context)
        return out
    if isinstance(template, list):
        return [render(v, data, context) for v in template]
    return template


def _matches(error: str, equals: list[str]) -> bool:
    return "States.ALL" in equals or error in equals or (error.startswith("States.") and "States.TaskFailed" in equals and error != "States.Timeout")


# ---- executions ---------------------------------------------------------------------------------
class Execution:
    def __init__(self, machine_arn: str, name: str, payload: Any) -> None:
        self.machine_arn = machine_arn
        self.name = name
        self.arn = machine_arn.replace(":stateMachine:", ":execution:") + f":{name}"
        self.input = payload
        self.status = "RUNNING"
        self.output: Any = None
        self.error: str | None = None
        self.cause: str | None = None
        self.start = time.time()
        self.stop: float | None = None
        self.task: asyncio.Task[None] | None = None

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "executionArn": self.arn,
            "stateMachineArn": self.machine_arn,
            "name": self.name,
            "status": self.status,
            "startDate": self.start,
            "input": json.dumps(self.input),
        }
        if self.stop:
            out["stopDate"] = self.stop
        if self.output is not None:
            out["output"] = json.dumps(self.output)
        if self.error:
            out["error"] = self.error
            out["cause"] = self.cause or ""
        return out


class StepFunctions:
    def __init__(
        self,
        machines: dict[str, dict[str, Any]],
        registry: Registry,
        tasks: ecs.TaskRunner | None = None,
        bus: EventBus | None = None,
    ) -> None:
        self.machines = machines
        self.registry = registry
        self.tasks = tasks
        self.bus = bus
        self.executions: dict[str, Execution] = {}
        self._ddb = boto3.client("dynamodb")

    # -- API (JSON 1.0, X-Amz-Target: AWSStepFunctions.<Op>) --
    async def handle(self, op: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if op == "StartExecution":
            arn = body["stateMachineArn"]
            if arn not in self.machines:
                return 400, {"__type": "StateMachineDoesNotExist", "message": f"State Machine Does Not Exist: '{arn}'"}
            name = body.get("name") or str(uuid.uuid4())
            execution = Execution(arn, name, json.loads(body.get("input") or "{}"))
            if execution.arn in self.executions:
                return 400, {"__type": "ExecutionAlreadyExists", "message": f"Execution Already Exists: '{execution.arn}'"}
            self.executions[execution.arn] = execution
            execution.task = asyncio.create_task(self._run(execution))
            return 200, {"executionArn": execution.arn, "startDate": execution.start}
        if op == "DescribeExecution":
            execution = self.executions.get(body["executionArn"])
            if not execution:
                return 400, {"__type": "ExecutionDoesNotExist", "message": f"Execution Does Not Exist: '{body['executionArn']}'"}
            return 200, execution.describe()
        if op == "StopExecution":
            execution = self.executions.get(body["executionArn"])
            if execution and execution.status == "RUNNING" and execution.task:
                execution.task.cancel()
                execution.status, execution.stop = "ABORTED", time.time()
                execution.error, execution.cause = body.get("error"), body.get("cause")
                self._announce(execution)
            return 200, {"stopDate": time.time()}
        if op == "ListExecutions":
            items = [e.describe() for e in self.executions.values() if e.machine_arn == body.get("stateMachineArn")]
            if body.get("statusFilter"):
                items = [i for i in items if i["status"] == body["statusFilter"]]
            return 200, {"executions": [{k: i[k] for k in ("executionArn", "stateMachineArn", "name", "status", "startDate") } for i in items]}
        return 400, {"__type": "UnknownOperationException", "message": f"Local Step Functions does not support {op}"}

    # -- interpreter --
    async def _run(self, execution: Execution) -> None:
        definition = self.machines[execution.machine_arn]
        context = {
            "Execution": {"Id": execution.arn, "Name": execution.name, "Input": execution.input, "StartTime": _iso(execution.start)},
            "StateMachine": {"Id": execution.machine_arn},
        }
        data = execution.input
        state_name = definition["StartAt"]
        try:
            while True:
                state = definition["States"][state_name]
                context["State"] = {"Name": state_name, "EnteredTime": _iso(time.time())}
                kind = state["Type"]
                if kind == "Fail":
                    execution.status, execution.error, execution.cause = "FAILED", state.get("Error"), state.get("Cause")
                    break
                if kind == "Succeed":
                    execution.status, execution.output = "SUCCEEDED", data
                    break
                try:
                    data = await self._step(state, data, context)
                except TaskFailed as exc:
                    handler = next((c for c in state.get("Catch", []) if _matches(exc.error, c["ErrorEquals"])), None)
                    if not handler:
                        execution.status, execution.error, execution.cause = "FAILED", exc.error, exc.cause
                        break
                    log.info("%s: %s caught %s -> %s", execution.name, state_name, exc.error, handler["Next"])
                    data = set_path(data, handler.get("ResultPath", "$"), {"Error": exc.error, "Cause": exc.cause})
                    state_name = handler["Next"]
                    continue
                if state.get("End"):
                    execution.status, execution.output = "SUCCEEDED", data
                    break
                state_name = state["Next"]
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # interpreter bug: fail the execution, keep the server up
            log.exception("execution %s crashed", execution.arn)
            execution.status, execution.error, execution.cause = "FAILED", "States.Runtime", str(exc)
        execution.stop = time.time()
        log.info("execution %s -> %s %s", execution.name, execution.status, execution.error or "")
        self._announce(execution)

    def _announce(self, execution: Execution) -> None:
        """Publish the status-change event EventBridge gets from Step Functions (times in ms)."""
        if not self.bus:
            return
        detail = {
            "executionArn": execution.arn,
            "stateMachineArn": execution.machine_arn,
            "name": execution.name,
            "status": execution.status,
            "startDate": int(execution.start * 1000),
            "stopDate": int((execution.stop or time.time()) * 1000),
            "input": json.dumps(execution.input),
            "output": json.dumps(execution.output) if execution.output is not None else None,
            "error": execution.error,
            "cause": execution.cause,
        }
        self.bus.publish("aws.states", "Step Functions Execution Status Change", detail, [execution.arn])

    async def _step(self, state: dict[str, Any], data: Any, context: dict[str, Any]) -> Any:
        kind = state["Type"]
        effective = get_path(data, state["InputPath"], context) if state.get("InputPath") else data
        if kind == "Wait":
            await asyncio.sleep(min(float(state.get("Seconds", 0)), MAX_SLEEP_S))
            return effective
        if "Parameters" in state:
            effective = render(state["Parameters"], effective, context)
        if kind == "Pass":
            result = state.get("Result", effective)
        elif kind == "Task":
            result = await self._task_with_retry(state, effective)
            if "ResultSelector" in state:
                result = render(state["ResultSelector"], result, context)
        else:
            raise TaskFailed("States.Runtime", f"State type {kind} is not supported locally")
        out = set_path(data, state["ResultPath"] if "ResultPath" in state else "$", result)
        return get_path(out, state["OutputPath"], context) if state.get("OutputPath") else out

    async def _task_with_retry(self, state: dict[str, Any], payload: Any) -> Any:
        attempts: dict[int, int] = {}
        while True:
            try:
                return await self._task(state["Resource"], payload, state.get("TimeoutSeconds"))
            except TaskFailed as exc:
                for i, rule in enumerate(state.get("Retry", [])):
                    if _matches(exc.error, rule["ErrorEquals"]):
                        attempts[i] = attempts.get(i, 0) + 1
                        if attempts[i] > rule.get("MaxAttempts", 3):
                            raise
                        delay = rule.get("IntervalSeconds", 1) * rule.get("BackoffRate", 2.0) ** (attempts[i] - 1)
                        await asyncio.sleep(min(delay, MAX_SLEEP_S))
                        break
                else:
                    raise

    async def _task(self, resource: str, payload: Any, timeout: float | None) -> Any:
        if ":function:" in resource:  # direct Lambda ARN: the result is the function's return value
            return await self.invoke_lambda(resource.split(":function:")[1].split(":")[0], payload)
        service = resource.split(":::", 1)[1] if ":::" in resource else resource
        if service in ("lambda:invoke", "lambda:invoke.waitForTaskToken"):
            fn = str(payload["FunctionName"]).split(":function:")[-1].split(":")[0]
            return {"StatusCode": 200, "Payload": await self.invoke_lambda(fn, payload.get("Payload", {}))}
        if service.startswith("dynamodb:"):
            op = service.split(":", 1)[1]
            method = re.sub(r"(?<!^)(?=[A-Z])", "_", op).lower()
            try:
                result = await asyncio.to_thread(getattr(self._ddb, method), **payload)
            except self._ddb.exceptions.ConditionalCheckFailedException as exc:
                raise TaskFailed("DynamoDB.ConditionalCheckFailedException", str(exc)) from exc
            except Exception as exc:
                raise TaskFailed(f"DynamoDB.{type(exc).__name__}", str(exc)) from exc
            result.pop("ResponseMetadata", None)
            return result
        if service in ("ecs:runTask", "ecs:runTask.sync") and self.tasks:
            try:
                task = await self.tasks.run(payload, timeout)
            except ecs.TaskFailed as exc:
                raise TaskFailed(exc.error, exc.cause) from exc
            return {"Tasks": [task]} if service == "ecs:runTask" else task
        raise TaskFailed("States.TaskFailed", f"{service} tasks do not run in the local stack yet")

    async def invoke_lambda(self, name: str, payload: Any) -> Any:
        try:
            outcome = await self.registry.get(name).invoke(payload)
        except FunctionUnavailable as exc:
            raise TaskFailed("Lambda.ResourceNotFoundException", str(exc)) from exc
        if "error" in outcome:
            error_type, _, message = outcome["error"].partition(": ")
            raise TaskFailed(error_type, json.dumps({"errorMessage": message, "errorType": error_type}))
        return outcome["ok"]
