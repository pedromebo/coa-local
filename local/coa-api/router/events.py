"""Local event plumbing: EventBridge rules and SQS event source mappings.

Floci keeps the queues, but it cannot run the Lambda functions their event source
mappings feed, nor deliver EventBridge events to them (both would need the Docker
socket). coa-api does it instead, from the mappings and rules bootstrap copied into
plan.json:

* ``SqsPollers`` long-polls each mapped queue whose function runs locally and invokes the
  function with the same ``Records`` event Lambda builds. A message is deleted when the
  function succeeds (or, with ReportBatchItemFailures, when it is not listed as failed);
  otherwise it becomes visible again and the queue's redrive policy applies.
* ``EventBus`` matches events the local services publish (Step Functions status changes)
  against the rules and invokes their Lambda targets.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import Any

import boto3

from .functions import FunctionUnavailable, Registry

log = logging.getLogger("coa-api.events")


# -- EventBridge pattern matching (the subset COA's rules use) --
def _match_value(rule: Any, value: Any) -> bool:
    if isinstance(rule, dict):
        if "prefix" in rule:
            return isinstance(value, str) and value.startswith(rule["prefix"])
        if "wildcard" in rule:
            import fnmatch

            return isinstance(value, str) and fnmatch.fnmatchcase(value, rule["wildcard"])
        if "exists" in rule:
            return (value is not None) == bool(rule["exists"])
        if "anything-but" in rule:
            excluded = rule["anything-but"]
            return value not in (excluded if isinstance(excluded, list) else [excluded])
        return False
    return value == rule


def matches(pattern: dict[str, Any], event: dict[str, Any]) -> bool:
    for key, rule in pattern.items():
        if key == "$or":
            if not any(matches(alt, event) for alt in rule):
                return False
            continue
        value = event.get(key) if isinstance(event, dict) else None
        if isinstance(rule, dict):
            if not isinstance(value, dict) or not matches(rule, value):
                return False
            continue
        values = value if isinstance(value, list) else [value]
        if not any(_match_value(r, v) for r in rule for v in values):
            return False
    return True


class EventBus:
    def __init__(self, rules: list[dict[str, Any]], registry: Registry, account: str, region: str) -> None:
        self.rules = rules
        self.registry = registry
        self.account = account
        self.region = region
        self._tasks: set[asyncio.Task[None]] = set()

    def publish(self, source: str, detail_type: str, detail: dict[str, Any], resources: list[str] | None = None) -> None:
        event = {
            "version": "0",
            "id": str(uuid.uuid4()),
            "detail-type": detail_type,
            "source": source,
            "account": self.account,
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "region": self.region,
            "resources": resources or [],
            "detail": detail,
        }
        for rule in self.rules:
            if not matches(rule["pattern"], event):
                continue
            for target in rule["targets"]:
                if target["kind"] != "lambda":
                    continue
                payload = json.loads(target["input"]) if target.get("input") else event
                task = asyncio.create_task(self._deliver(rule["id"], target["name"], payload))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def _deliver(self, rule_id: str, function: str, payload: dict[str, Any]) -> None:
        try:
            outcome = await self.registry.get(function).invoke(payload)
        except FunctionUnavailable:
            log.info("rule %s: target %s does not run locally; event dropped", rule_id, function)
            return
        except Exception:
            log.exception("rule %s: target %s crashed", rule_id, function)
            return
        if "error" in outcome:
            log.warning("rule %s: target %s failed: %s", rule_id, function, outcome["error"])
        else:
            log.info("rule %s: delivered to %s", rule_id, function)


class SqsPollers:
    """One long-poll loop per (mapping, concurrency slot) for functions that run locally."""

    WAIT_SECONDS = 10

    def __init__(self, mappings: list[dict[str, Any]], registry: Registry, region: str, concurrency: int = 2) -> None:
        self.registry = registry
        self.region = region
        self.mappings = [m for m in mappings if m["kind"] == "sqs" and m["function"] in registry.functions]
        self.concurrency = concurrency
        self._sqs = boto3.client("sqs")
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        for mapping in self.mappings:
            for _ in range(max(1, min(mapping["maxConcurrency"], self.concurrency))):
                self._tasks.append(asyncio.create_task(self._loop(mapping)))
            log.info("polling %s -> %s", mapping["queueUrl"].rsplit("/", 1)[-1], mapping["function"])

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _loop(self, mapping: dict[str, Any]) -> None:
        url = mapping["queueUrl"]
        queue_arn = f"arn:aws:sqs:{self.region}:000000000000:{url.rsplit('/', 1)[-1]}"
        while True:
            try:
                response = await asyncio.to_thread(
                    self._sqs.receive_message,
                    QueueUrl=url,
                    MaxNumberOfMessages=min(10, mapping["batchSize"]),
                    WaitTimeSeconds=self.WAIT_SECONDS,
                    AttributeNames=["All"],
                    MessageAttributeNames=["All"],
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # queue not there yet, Floci restarting...
                log.warning("receive from %s failed: %s", url, exc)
                await asyncio.sleep(5)
                continue
            messages = response.get("Messages") or []
            if messages:
                await self._dispatch(mapping, queue_arn, url, messages)

    async def _dispatch(self, mapping: dict[str, Any], queue_arn: str, url: str, messages: list[dict[str, Any]]) -> None:
        records = [
            {
                "messageId": m["MessageId"],
                "receiptHandle": m["ReceiptHandle"],
                "body": m["Body"],
                "attributes": m.get("Attributes", {}),
                "messageAttributes": m.get("MessageAttributes", {}),
                "md5OfBody": m.get("MD5OfBody") or hashlib.md5(m["Body"].encode()).hexdigest(),
                "eventSource": "aws:sqs",
                "eventSourceARN": queue_arn,
                "awsRegion": self.region,
            }
            for m in messages
        ]
        function = mapping["function"]
        try:
            outcome = await self.registry.get(function).invoke({"Records": records})
        except Exception as exc:
            log.warning("%s: invocation failed (%s); messages return to the queue", function, exc)
            return
        if "error" in outcome:
            log.warning("%s failed: %s; messages return to the queue", function, outcome["error"])
            return
        failed: set[str] = set()
        result = outcome["ok"]
        if mapping["reportBatchItemFailures"] and isinstance(result, dict):
            failed = {f.get("itemIdentifier") for f in result.get("batchItemFailures") or []}
        done = [m for m in messages if m["MessageId"] not in failed]
        if done:
            await asyncio.to_thread(
                self._sqs.delete_message_batch,
                QueueUrl=url,
                Entries=[{"Id": str(i), "ReceiptHandle": m["ReceiptHandle"]} for i, m in enumerate(done)],
            )
        log.info("%s: %d message(s) processed, %d failed", function, len(done), len(failed))
