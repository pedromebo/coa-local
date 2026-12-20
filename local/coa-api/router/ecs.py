"""Local ECS: runs a task definition's container as a process inside coa-api.

The deployed pipelines start Fargate tasks (``ecs:runTask.sync``) from images built from
this repository. Running containers would need the Docker socket, so coa-api runs the
image's entry point instead: its image ships the same Python packages. The container's
environment is the task definition's, then the local overrides below, then the
``ContainerOverrides`` the state machine passed. The result mimics the ``Task`` object
``runTask.sync`` returns; a non-zero exit fails the state with ``States.TaskFailed``.

Images whose dependencies coa-api does not ship (document preprocessing and kg-build)
run as compose services of their own image with ``ecs-agent/agent.py``: for a family in
``ECS_TASK_TARGETS`` ("family=url,...") the task is posted to that worker, which already
has the task definition's environment (launcher/launch.py); only the overrides travel.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import uuid
from typing import Any

import httpx

log = logging.getLogger("coa-api.ecs")

# Entry point of each image, by task family (the Dockerfile ENTRYPOINTs).
TASK_COMMANDS: dict[str, list[str]] = {
    "coa-dev-sources-db-enrichment-agent": [sys.executable, "-m", "coa_sources.database.pipeline.enrichment_handler"],
    # Run by the worker of their own image (ECS_TASK_TARGETS)
    "coa-dev-sources-doc-preprocessing": ["python", "-m", "coa_sources.documents.preprocessing.handler"],
    "coa-dev-sources-doc-kg-build": ["python", "-m", "coa_sources.documents.kg_build.graph_build"],
}
_EXIT_MARK = "\0EXIT "

# Local settings per family, on top of the task definition's environment.
TASK_ENV: dict[str, dict[str, str]] = {
    "coa-dev-sources-db-enrichment-agent": {
        # High-volume table enrichment goes to the gateway's "bulk" profile (local model).
        "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": "{bedrock}/p/bulk",
    },
}

# Variables passed from coa-api's own environment (endpoints, credentials, region).
_INHERITED = ("AWS_", "PATH", "HOME", "LANG", "PYTHON", "SSL_", "REQUESTS_CA_BUNDLE", "TZ")


class TaskFailed(Exception):
    def __init__(self, error: str, cause: str) -> None:
        super().__init__(f"{error}: {cause}")
        self.error = error
        self.cause = cause


class TaskRunner:
    def __init__(self, task_definitions: dict[str, Any], account: str, region: str) -> None:
        self.task_definitions = task_definitions
        self.account = account
        self.region = region
        self.bedrock = os.environ.get("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "http://bedrock-gateway:8080").rstrip("/")
        self.remote = dict(
            item.split("=", 1) for item in os.environ.get("ECS_TASK_TARGETS", "").split(",") if "=" in item
        )

    @staticmethod
    def _family(task_definition: str) -> str:
        # "family", "family:3" or "arn:aws:ecs:...:task-definition/family:3"
        return task_definition.rsplit("/", 1)[-1].split(":", 1)[0]

    async def run(self, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        family = self._family(str(params.get("TaskDefinition", "")))
        definition = self.task_definitions.get(family)
        command = TASK_COMMANDS.get(family)
        if definition is None or command is None:
            raise TaskFailed("States.TaskFailed", f"ECS task {family} does not run in the local stack yet")

        overrides = {o.get("Name"): o for o in (params.get("Overrides") or {}).get("ContainerOverrides") or []}
        (container_name, container), = definition["containers"].items()  # COA tasks have one container
        override = overrides.get(container_name) or {}
        override_env = {e["Name"]: str(e.get("Value", "")) for e in override.get("Environment") or []}
        if override.get("Command"):
            command = list(override["Command"])

        task_id = uuid.uuid4().hex
        cluster = str(params.get("Cluster", f"arn:aws:ecs:{self.region}:{self.account}:cluster/local"))
        task_arn = f"arn:aws:ecs:{self.region}:{self.account}:task/{cluster.rsplit('/', 1)[-1]}/{task_id}"
        started = time.time()
        tail: list[str] = []

        def record(line: str) -> None:
            log.info("[%s] %s", family.removeprefix("coa-dev-"), line)
            tail.append(line)
            del tail[:-20]

        if family in self.remote:
            log.info("task %s (%s) starting on %s", family, task_id, self.remote[family])
            run = self._run_remote(self.remote[family], task_id, command, override_env, record)
        else:
            env = {k: v for k, v in os.environ.items() if k.startswith(_INHERITED)}
            env.update(container["environment"])
            env.update({k: v.format(bedrock=self.bedrock) for k, v in TASK_ENV.get(family, {}).items()})
            env.update(override_env)
            log.info("task %s (%s) starting", family, task_id)
            run = self._run_local(command, env, record)
        try:
            exit_code = await asyncio.wait_for(run, timeout=timeout)
        except asyncio.TimeoutError:
            raise TaskFailed("States.Timeout", f"ECS task {family} exceeded {timeout}s") from None

        log.info("task %s (%s) exited %s after %.0fs", family, task_id, exit_code, time.time() - started)
        task = {
            "TaskArn": task_arn,
            "ClusterArn": cluster,
            "TaskDefinitionArn": f"arn:aws:ecs:{self.region}:{self.account}:task-definition/{family}:1",
            "LastStatus": "STOPPED",
            "DesiredStatus": "STOPPED",
            "StopCode": "EssentialContainerExited",
            "StoppedReason": "Essential container in task exited",
            "CreatedAt": started,
            "StartedAt": started,
            "StoppedAt": time.time(),
            "LaunchType": "FARGATE",
            "Containers": [{"Name": container_name, "ExitCode": exit_code, "LastStatus": "STOPPED", "TaskArn": task_arn}],
        }
        if exit_code != 0:
            raise TaskFailed("States.TaskFailed", json.dumps({**task, "LogTail": tail[-10:]}, default=str))
        return task

    @staticmethod
    async def _run_local(command: list[str], env: dict[str, str], record) -> int:
        proc = await asyncio.create_subprocess_exec(
            *command, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        try:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                record(raw.decode(errors="replace").rstrip())
            return await proc.wait()
        except BaseException:  # timeout or execution stopped: stop the task too
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

    @staticmethod
    async def _run_remote(url: str, task_id: str, command: list[str], env: dict[str, str], record) -> int:
        """Run the task on its image's worker (ecs-agent); closing the stream stops it."""
        body = {"taskId": task_id, "command": command, "env": env}
        timeout = httpx.Timeout(None, connect=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", url.rstrip("/") + "/run", json=body) as resp:
                    if resp.status_code != 200:
                        raise TaskFailed("States.TaskFailed", f"ECS worker {url} answered {resp.status_code}: "
                                         f"{(await resp.aread()).decode(errors='replace')[:300]}")
                    async for line in resp.aiter_lines():
                        if line.startswith(_EXIT_MARK):
                            return int(line[len(_EXIT_MARK):].strip())
                        record(line.rstrip())
        except httpx.HTTPError as exc:
            raise TaskFailed("ECS.AmazonECSException", f"ECS worker {url} unreachable: {exc}") from None
        raise TaskFailed("States.TaskFailed", f"ECS worker {url} closed the task stream without an exit code")
