"""Read the synthesised CDK templates and resolve CloudFormation intrinsics to local values.

The local stack replays what `cdk deploy` would create, from the same templates, so table
names, queue names, SSM parameters and every Lambda's environment match the AWS build
exactly. Physical ids follow the names the templates set; resources without one get
`<stack>-<logicalId>`, which is all a reference needs to be consistent locally.
"""

from __future__ import annotations

import glob
import json
import os
import re
from typing import Any

ACCOUNT = "000000000000"
REGION = os.environ.get("AWS_REGION", "us-east-1")
FLOCI = os.environ.get("AWS_ENDPOINT_URL", "http://floci:4566").rstrip("/")

_DYNAMIC_SSM = re.compile(r"\{\{resolve:ssm:([^}:]+)(?::\d+)?\}\}")
_SUB_VAR = re.compile(r"\$\{([^}!][^}]*)\}")


class Unresolved(str):
    """A value with no local meaning (e.g. a VPC id). Kept as a readable marker."""


class Templates:
    def __init__(self, cdk_out: str, overrides: dict[str, Any] | None = None) -> None:
        self.stacks: dict[str, dict[str, Any]] = {}
        for path in sorted(glob.glob(os.path.join(cdk_out, "*.template.json"))):
            name = os.path.basename(path).removesuffix(".template.json")
            with open(path, encoding="utf-8") as fh:
                self.stacks[name] = json.load(fh)
        # overrides: "ssm:/name" -> value, "physical:<stack>/<logical>" -> value,
        # "attr:<stack>/<logical>.<Attr>" -> value
        self.overrides = dict(overrides or {})
        self._exports: dict[str, tuple[str, Any]] = {}
        for stack, tpl in self.stacks.items():
            for out in (tpl.get("Outputs") or {}).values():
                export = out.get("Export")
                if export:
                    name = self.resolve(stack, export["Name"])
                    self._exports[name] = (stack, out["Value"])
        self._ssm_resources: dict[str, tuple[str, Any]] = {}
        for stack, logical, res in self.resources("AWS::SSM::Parameter"):
            name = self.resolve(stack, res["Properties"]["Name"])
            self._ssm_resources[name] = (stack, res["Properties"]["Value"])
        self._resolving: set[str] = set()

    # ---- iteration ---------------------------------------------------------------
    def resources(self, rtype: str | None = None):
        for stack, tpl in self.stacks.items():
            for logical, res in (tpl.get("Resources") or {}).items():
                if rtype is None or res["Type"] == rtype:
                    yield stack, logical, res

    # ---- SSM ---------------------------------------------------------------------
    def ssm(self, name: str) -> Any:
        key = f"ssm:{name}"
        if key in self.overrides:
            return self.overrides[key]
        if name in self._ssm_resources:
            if key in self._resolving:
                return Unresolved(f"<cycle:{name}>")
            self._resolving.add(key)
            try:
                stack, value = self._ssm_resources[name]
                return self.resolve(stack, value)
            finally:
                self._resolving.discard(key)
        return Unresolved(f"<ssm:{name}>")

    def all_ssm(self) -> dict[str, Any]:
        names = set(self._ssm_resources) | {k[4:] for k in self.overrides if k.startswith("ssm:")}
        return {n: self.ssm(n) for n in sorted(names)}

    # ---- physical ids and attributes -----------------------------------------------
    def physical(self, stack: str, logical: str) -> Any:
        key = f"physical:{stack}/{logical}"
        if key in self.overrides:
            return self.overrides[key]
        tpl = self.stacks[stack]
        params = tpl.get("Parameters") or {}
        if logical in params:
            p = params[logical]
            if str(p.get("Type", "")).startswith("AWS::SSM::Parameter::Value"):
                return self.ssm(p["Default"])
            return p.get("Default", Unresolved(f"<param:{logical}>"))
        res = (tpl.get("Resources") or {}).get(logical)
        if res is None:
            return Unresolved(f"<ref:{stack}/{logical}>")
        props = res.get("Properties") or {}
        rtype = res["Type"]
        name_prop = {
            "AWS::DynamoDB::Table": "TableName",
            "AWS::SQS::Queue": "QueueName",
            "AWS::S3::Bucket": "BucketName",
            "AWS::Lambda::Function": "FunctionName",
            "AWS::SSM::Parameter": "Name",
            "AWS::StepFunctions::StateMachine": "StateMachineName",
            "AWS::IAM::Role": "RoleName",
            "AWS::Events::EventBus": "Name",
            "AWS::ECS::Cluster": "ClusterName",
            "AWS::BedrockAgentCore::Runtime": "AgentRuntimeName",
            "AWS::BedrockAgentCore::Memory": "Name",
        }.get(rtype)
        name = self.resolve(stack, props[name_prop]) if name_prop and name_prop in props else f"{stack}-{logical}"[:64]
        if rtype == "AWS::SQS::Queue":
            return f"{FLOCI}/{ACCOUNT}/{name}"
        if rtype == "AWS::StepFunctions::StateMachine":
            return f"arn:aws:states:{REGION}:{ACCOUNT}:stateMachine:{name}"
        return name

    def attr(self, stack: str, logical: str, attribute: str) -> Any:
        key = f"attr:{stack}/{logical}.{attribute}"
        if key in self.overrides:
            return self.overrides[key]
        res = (self.stacks[stack].get("Resources") or {}).get(logical)
        if res is None:
            return Unresolved(f"<getatt:{stack}/{logical}.{attribute}>")
        rtype = res["Type"]
        ref = self.physical(stack, logical)
        if rtype == "AWS::DynamoDB::Table":
            arn = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{ref}"
            return {"Arn": arn, "StreamArn": f"{arn}/stream/local"}.get(attribute, Unresolved(key))
        if rtype == "AWS::SQS::Queue":
            name = ref.rsplit("/", 1)[-1]
            return {"Arn": f"arn:aws:sqs:{REGION}:{ACCOUNT}:{name}", "QueueName": name, "QueueUrl": ref}.get(
                attribute, Unresolved(key)
            )
        if rtype == "AWS::S3::Bucket":
            return {
                "Arn": f"arn:aws:s3:::{ref}",
                "DomainName": f"{ref}.s3.amazonaws.com",
                "RegionalDomainName": f"{ref}.s3.{REGION}.amazonaws.com",
            }.get(attribute, Unresolved(key))
        if rtype == "AWS::Lambda::Function" and attribute == "Arn":
            return f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{ref}"
        if rtype == "AWS::IAM::Role" and attribute == "Arn":
            return f"arn:aws:iam::{ACCOUNT}:role/{ref}"
        if rtype == "AWS::StepFunctions::StateMachine" and attribute in ("Arn", "Name"):
            return ref if attribute == "Arn" else ref.rsplit(":", 1)[-1]
        if rtype == "AWS::ECS::Cluster" and attribute == "Arn":
            return f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/{ref}"
        if rtype == "AWS::BedrockAgentCore::Runtime":
            # Served by coa-api's AgentCore front (router/agentcore.py), keyed by this ARN.
            runtime_id = f"{ref}-local"
            return {
                "AgentRuntimeArn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{runtime_id}",
                "AgentRuntimeId": runtime_id,
                "AgentRuntimeVersion": "1",
            }.get(attribute, Unresolved(key))
        return Unresolved(f"<getatt:{stack}/{logical}.{attribute}>")

    # ---- intrinsic functions ------------------------------------------------------------
    def _pseudo(self, stack: str, name: str) -> Any:
        return {
            "AWS::AccountId": ACCOUNT,
            "AWS::Region": REGION,
            "AWS::Partition": "aws",
            "AWS::URLSuffix": "amazonaws.com",
            "AWS::StackName": stack,
            "AWS::NoValue": None,
            "AWS::StackId": f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/{stack}/local",
        }.get(name)

    def _condition(self, stack: str, name: str) -> bool:
        cond = (self.stacks[stack].get("Conditions") or {}).get(name)
        return bool(self._eval_cond(stack, cond)) if cond is not None else False

    def _eval_cond(self, stack: str, node: Any) -> Any:
        if isinstance(node, dict) and len(node) == 1:
            (fn, arg), = node.items()
            if fn == "Fn::Equals":
                a, b = (self.resolve(stack, x) for x in arg)
                return str(a) == str(b)
            if fn == "Fn::Not":
                return not self._eval_cond(stack, arg[0])
            if fn == "Fn::And":
                return all(self._eval_cond(stack, x) for x in arg)
            if fn == "Fn::Or":
                return any(self._eval_cond(stack, x) for x in arg)
            if fn == "Condition":
                return self._condition(stack, arg)
        return self.resolve(stack, node)

    def resolve(self, stack: str, node: Any) -> Any:
        if isinstance(node, str):
            return _DYNAMIC_SSM.sub(lambda m: str(self.ssm(m.group(1))), node)
        if isinstance(node, list):
            return [self.resolve(stack, x) for x in node]
        if not isinstance(node, dict):
            return node
        if len(node) != 1:
            return {k: self.resolve(stack, v) for k, v in node.items()}
        (fn, arg), = node.items()
        if fn == "Ref":
            pseudo = self._pseudo(stack, arg)
            return pseudo if arg.startswith("AWS::") else self.physical(stack, arg)
        if fn == "Fn::GetAtt":
            logical, attribute = arg if isinstance(arg, list) else arg.split(".", 1)
            return self.attr(stack, logical, attribute)
        if fn == "Fn::Join":
            sep, parts = arg
            return str(sep).join(str(self.resolve(stack, p)) for p in self.resolve(stack, parts))
        if fn == "Fn::Sub":
            template, variables = (arg, {}) if isinstance(arg, str) else (arg[0], arg[1])
            values = {k: self.resolve(stack, v) for k, v in variables.items()}

            def repl(m: re.Match[str]) -> str:
                var = m.group(1)
                if var in values:
                    return str(values[var])
                if var.startswith("AWS::"):
                    return str(self._pseudo(stack, var))
                if "." in var:
                    logical, attribute = var.split(".", 1)
                    return str(self.attr(stack, logical, attribute))
                return str(self.physical(stack, var))

            return _DYNAMIC_SSM.sub(lambda m: str(self.ssm(m.group(1))), _SUB_VAR.sub(repl, template))
        if fn == "Fn::Select":
            index, items = arg
            items = self.resolve(stack, items)
            return items[int(self.resolve(stack, index))] if isinstance(items, list) else Unresolved("<select>")
        if fn == "Fn::Split":
            sep, value = arg
            return str(self.resolve(stack, value)).split(sep)
        if fn == "Fn::ImportValue":
            name = self.resolve(stack, arg)
            if name in self._exports:
                src_stack, value = self._exports[name]
                return self.resolve(src_stack, value)
            return Unresolved(f"<import:{name}>")
        if fn == "Fn::If":
            cond, yes, no = arg
            return self.resolve(stack, yes if self._condition(stack, cond) else no)
        if fn == "Fn::GetAZs":
            return [f"{REGION}a", f"{REGION}b"]
        if fn == "Fn::Base64":
            return self.resolve(stack, arg)
        if fn.startswith("Fn::") or fn == "Condition":
            return Unresolved(f"<{fn}>")
        return {fn: self.resolve(stack, arg)}
