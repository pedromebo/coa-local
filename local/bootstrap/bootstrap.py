"""Provision Floci from the synthesised CDK templates (local replacement for `cdk deploy`).

Runs as a one-shot compose service and is idempotent: every step looks for what exists
first, so restarting the stack keeps data. It writes two files to /runtime:

  plan.json            what the local services need: Lambda handlers with their resolved
                       environment, API routes, authorizer, Cognito ids, SSM values.
  runtime-config.json  the web app's config (same keys the web stack writes to S3).

Only secrets read from the environment (the admin password) are never written anywhere.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from typing import Any

import boto3
from botocore.exceptions import ClientError

from cfn import ACCOUNT, REGION, Templates, Unresolved

CDK_OUT = os.environ.get("CDK_OUT", "/cdk.out")
RUNTIME = os.environ.get("RUNTIME_DIR", "/runtime")
FLOCI = os.environ.get("AWS_ENDPOINT_URL", "http://floci:4566").rstrip("/")
FLOCI_PUBLIC = os.environ.get("FLOCI_PUBLIC_URL", "http://localhost:4566").rstrip("/")
WEB_ORIGIN = os.environ.get("WEB_ORIGIN", "http://localhost:8080").rstrip("/")
API_PUBLIC = os.environ.get("API_PUBLIC_URL", "http://localhost:8081/prod/")
API_INTERNAL = os.environ.get("API_INTERNAL_URL", "http://coa-api:8080/prod/")
DATAZONE_DOMAIN_ID = "dzd_coalocal"
DATAZONE_PROFILE_ID = "pp_coalocal"
DATAZONE_SYSTEM_PROJECT_ID = "prj_coasystem"

# Local stand-ins for attributes of resources that do not exist locally.
ATTR_OVERRIDES = {
    "Domain.Id": DATAZONE_DOMAIN_ID,
    "ProjectProfile.Id": DATAZONE_PROFILE_ID,
    "Project.Id": DATAZONE_SYSTEM_PROJECT_ID,
    "FormType.Revision": "1",
    "Guardrail.GuardrailId": "local-none",
    "Guardrail.Version": "DRAFT",
    "Collection.CollectionEndpoint": "https://aoss",
    "Collection.Arn": f"arn:aws:aoss:{REGION}:{ACCOUNT}:collection/local",
    "DBCluster.Endpoint": "neptune",  # tls-proxy -> Fuseki
    "DBCluster.Port": "3030",
}

ddb = boto3.client("dynamodb")
sqs = boto3.client("sqs")
s3 = boto3.client("s3")
ssm = boto3.client("ssm")
idp = boto3.client("cognito-idp")
iam = boto3.client("iam")


def log(msg: str) -> None:
    print(f"[bootstrap] {msg}", flush=True)


def wait_for_floci(timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{FLOCI}/_floci/health", timeout=3):
                return
        except Exception:
            try:
                ddb.list_tables(Limit=1)
                return
            except Exception:
                if time.time() > deadline:
                    raise SystemExit("Floci is not reachable")
                time.sleep(2)


def plain(value: Any) -> Any:
    """Make resolved values JSON-safe; unresolved markers become strings."""
    if isinstance(value, Unresolved):
        return str(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


# ---- Cognito -------------------------------------------------------------------------------
def provision_cognito(t: Templates) -> dict[str, str]:
    (stack, pool_logical, pool_res), = list(t.resources("AWS::Cognito::UserPool"))
    pool_props = t.resolve(stack, pool_res["Properties"])
    pool_name = pool_props["UserPoolName"]

    pools = [p for p in idp.list_user_pools(MaxResults=60)["UserPools"] if p["Name"] == pool_name]
    if pools:
        pool_id = pools[0]["Id"]
        log(f"cognito: pool {pool_name} exists ({pool_id})")
    else:
        pool_id = idp.create_user_pool(
            PoolName=pool_name,
            UsernameAttributes=pool_props.get("UsernameAttributes", ["email"]),
            AutoVerifiedAttributes=pool_props.get("AutoVerifiedAttributes", ["email"]),
            Policies=pool_props["Policies"],
            AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
        )["UserPool"]["Id"]
        log(f"cognito: created pool {pool_name} ({pool_id})")

    existing = {c["ClientName"]: c["ClientId"] for c in idp.list_user_pool_clients(UserPoolId=pool_id, MaxResults=60)["UserPoolClients"]}
    client_ids: dict[str, str] = {}
    for _, logical, res in t.resources("AWS::Cognito::UserPoolClient"):
        props = t.resolve(stack, res["Properties"])
        name = props["ClientName"]
        is_web = name.endswith("-client") and "mcp" not in name
        callbacks = [f"{WEB_ORIGIN}/authenticate/"] if is_web else props.get("CallbackURLs", [])
        logouts = [f"{WEB_ORIGIN}/"] if is_web else props.get("LogoutURLs", [])
        args = dict(
            UserPoolId=pool_id,
            ClientName=name,
            AllowedOAuthFlows=props.get("AllowedOAuthFlows", ["code"]),
            AllowedOAuthFlowsUserPoolClient=True,
            AllowedOAuthScopes=props.get("AllowedOAuthScopes", ["openid", "email", "profile"]),
            CallbackURLs=callbacks,
            LogoutURLs=logouts,
            ExplicitAuthFlows=props.get("ExplicitAuthFlows", []),
            SupportedIdentityProviders=["COGNITO"],
        )
        if name in existing:
            client_id = existing[name]
            idp.update_user_pool_client(ClientId=client_id, **{k: v for k, v in args.items() if k != "ClientName"}, ClientName=name)
        else:
            client_id = idp.create_user_pool_client(**args)["UserPoolClient"]["ClientId"]
            log(f"cognito: created client {name}")
        client_ids[logical] = client_id

    for _, _, res in t.resources("AWS::Cognito::UserPoolDomain"):
        domain = t.resolve(stack, res["Properties"]["Domain"])
        if not idp.describe_user_pool(UserPoolId=pool_id)["UserPool"].get("Domain"):
            idp.create_user_pool_domain(UserPoolId=pool_id, Domain=str(domain))

    # Group "Admin" and the first user, like the upstream AdminUser custom resource.
    group = "Admin"
    for _, _, res in t.resources("AWS::CloudFormation::CustomResource"):
        if "Group" in (res.get("Properties") or {}):
            group = res["Properties"]["Group"]
    try:
        idp.create_group(UserPoolId=pool_id, GroupName=group)
    except ClientError as err:
        if err.response["Error"]["Code"] not in ("GroupExistsException",):
            raise

    email = os.environ.get("COA_ADMIN_EMAIL", "").strip()
    password = os.environ.get("COA_ADMIN_PASSWORD", "")
    if email and password:
        try:
            idp.admin_get_user(UserPoolId=pool_id, Username=email)
        except ClientError:
            idp.admin_create_user(
                UserPoolId=pool_id,
                Username=email,
                UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}],
                MessageAction="SUPPRESS",
            )
            log(f"cognito: created user {email} (password in priv/.env)")
        # priv/.env is the source of truth: also on an existing user (a new priv/.env over old volumes)
        idp.admin_set_user_password(UserPoolId=pool_id, Username=email, Password=password, Permanent=True)
        idp.admin_add_user_to_group(UserPoolId=pool_id, Username=email, GroupName=group)
    else:
        log("cognito: COA_ADMIN_EMAIL/COA_ADMIN_PASSWORD not set; no user created")

    ids = {"stack": stack, "pool_logical": pool_logical, "pool_id": pool_id, "admin_group": group}
    for logical, cid in client_ids.items():
        ids["mcp_client_id" if "Mcp" in logical else "web_client_id"] = cid
        ids[f"client:{logical}"] = cid
    return ids


def overrides_for(t: Templates, cognito: dict[str, str]) -> dict[str, Any]:
    o: dict[str, Any] = {
        f"physical:{cognito['stack']}/{cognito['pool_logical']}": cognito["pool_id"],
        "ssm:/coa/issuer": f"{FLOCI_PUBLIC}/{cognito['pool_id']}",
        "ssm:/coa/userpool-id": cognito["pool_id"],
        "ssm:/coa/userpool-client-id": cognito["web_client_id"],
        "ssm:/coa/mcp-client-id": cognito["mcp_client_id"],
        "ssm:/coa/smus/domain-id": DATAZONE_DOMAIN_ID,
        "ssm:/coa/opensearch/endpoint": "https://aoss",
    }
    for key, value in cognito.items():
        if key.startswith("client:"):
            o[f"physical:{cognito['stack']}/{key[7:]}"] = value
    for stack, logical, res in t.resources():
        rtype = res["Type"].split("::")[-1]
        for attr_key, value in ATTR_OVERRIDES.items():
            res_kind, attribute = attr_key.split(".", 1)
            if rtype == res_kind:
                o[f"attr:{stack}/{logical}.{attribute}"] = value
        if res["Type"] == "AWS::DataZone::Domain":
            o[f"physical:{stack}/{logical}"] = DATAZONE_DOMAIN_ID
    return o


# ---- data stores -----------------------------------------------------------------------------
def provision_tables(t: Templates) -> list[str]:
    have = set()
    for page in ddb.get_paginator("list_tables").paginate():
        have.update(page["TableNames"])
    names = []
    for stack, _, res in t.resources("AWS::DynamoDB::Table"):
        p = t.resolve(stack, res["Properties"])
        name = p["TableName"]
        names.append(name)
        if name in have:
            continue
        args: dict[str, Any] = {
            "TableName": name,
            "KeySchema": p["KeySchema"],
            "AttributeDefinitions": p["AttributeDefinitions"],
            "BillingMode": "PAY_PER_REQUEST",
        }
        if p.get("GlobalSecondaryIndexes"):
            args["GlobalSecondaryIndexes"] = [
                {k: g[k] for k in ("IndexName", "KeySchema", "Projection")} for g in p["GlobalSecondaryIndexes"]
            ]
        if p.get("LocalSecondaryIndexes"):
            args["LocalSecondaryIndexes"] = [
                {k: g[k] for k in ("IndexName", "KeySchema", "Projection")} for g in p["LocalSecondaryIndexes"]
            ]
        if p.get("StreamSpecification"):
            args["StreamSpecification"] = {"StreamEnabled": True, "StreamViewType": p["StreamSpecification"]["StreamViewType"]}
        ddb.create_table(**args)
        ttl = p.get("TimeToLiveSpecification")
        if ttl and ttl.get("Enabled"):
            try:
                ddb.update_time_to_live(TableName=name, TimeToLiveSpecification={"Enabled": True, "AttributeName": ttl["AttributeName"]})
            except ClientError as err:
                log(f"dynamodb: TTL on {name} not applied ({err.response['Error']['Code']})")
        log(f"dynamodb: created {name}")
    return names


def provision_queues(t: Templates) -> list[str]:
    queues: list[tuple[str, dict[str, Any]]] = []
    for stack, logical, res in t.resources("AWS::SQS::Queue"):
        p = t.resolve(stack, res.get("Properties") or {})
        name = t.physical(stack, logical).rsplit("/", 1)[-1]
        queues.append((name, p))
    for name, p in queues:
        attrs = {}
        for key in ("VisibilityTimeout", "MessageRetentionPeriod", "DelaySeconds", "ReceiveMessageWaitTimeSeconds", "MaximumMessageSize"):
            if key in p:
                attrs[key] = str(p[key])
        if p.get("FifoQueue"):
            attrs["FifoQueue"] = "true"
            if p.get("ContentBasedDeduplication"):
                attrs["ContentBasedDeduplication"] = "true"
        sqs.create_queue(QueueName=name, Attributes=attrs)
    for name, p in queues:
        redrive = p.get("RedrivePolicy")
        if redrive:
            url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
            sqs.set_queue_attributes(QueueUrl=url, Attributes={"RedrivePolicy": json.dumps(redrive)})
    log(f"sqs: {len(queues)} queues ready")
    return [n for n, _ in queues]


def provision_buckets(t: Templates) -> list[str]:
    have = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    names = []
    for stack, logical, res in t.resources("AWS::S3::Bucket"):
        name = t.physical(stack, logical)
        if isinstance(name, Unresolved) or "-" not in name:
            continue
        name = name.lower()[:63]
        names.append(name)
        if name not in have:
            s3.create_bucket(Bucket=name)
        # Browsers upload with presigned URLs, so allow the local web origin.
        s3.put_bucket_cors(
            Bucket=name,
            CORSConfiguration={
                "CORSRules": [
                    {
                        "AllowedOrigins": [WEB_ORIGIN],
                        "AllowedMethods": ["GET", "PUT", "POST", "HEAD"],
                        "AllowedHeaders": ["*"],
                        "ExposeHeaders": ["ETag"],
                        "MaxAgeSeconds": 3000,
                    }
                ]
            },
        )
    log(f"s3: {len(names)} buckets ready")
    return names


ROLE_ARN = re.compile(r"arn:aws:iam::\d{12}:role/([\w+=,.@/-]+)")


def provision_roles(plan: dict[str, Any]) -> list[str]:
    """IAM roles the code assumes (any role ARN in the plan), so Floci's STS lets it.

    Floci checks the trust policy on AssumeRole but does not evaluate permission policies,
    so each role only needs to trust this account.
    """
    names = sorted({m.group(1).rsplit("/", 1)[-1] for m in ROLE_ARN.finditer(json.dumps(plan))})
    trust = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::{ACCOUNT}:root"},
                       "Action": ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]}],
    })
    created = 0
    for name in names:
        try:
            iam.create_role(RoleName=name, AssumeRolePolicyDocument=trust, Description="local stand-in (bootstrap)")
            created += 1
        except iam.exceptions.EntityAlreadyExistsException:
            iam.update_assume_role_policy(RoleName=name, PolicyDocument=trust)
    log(f"iam: {len(names)} roles referenced, {created} created")
    return names


def provision_ssm(t: Templates) -> dict[str, str]:
    values = {}
    for name, value in t.all_ssm().items():
        if isinstance(value, Unresolved) or value is None:
            continue
        values[name] = str(value)
        ssm.put_parameter(Name=name, Value=str(value), Type="String", Overwrite=True)
    log(f"ssm: {len(values)} parameters written")
    return values


def run_seeds(t: Templates) -> int:
    count = 0
    for stack, logical, res in t.resources("Custom::AWS"):
        raw = t.resolve(stack, (res.get("Properties") or {}).get("Create"))
        if not isinstance(raw, str):
            continue
        call = json.loads(raw)
        if call.get("service") == "DynamoDB" and call.get("action") == "putItem":
            ddb.put_item(**call["parameters"])
            count += 1
    log(f"dynamodb: {count} seed items written (roles and group mappings)")
    return count


# ---- plan for the local services ------------------------------------------------------------------
def lambda_plan(t: Templates) -> dict[str, Any]:
    functions = {}
    for stack, logical, res in t.resources("AWS::Lambda::Function"):
        p = res.get("Properties") or {}
        if not str(p.get("Runtime", "")).startswith("python"):
            continue
        name = t.physical(stack, logical)
        env = t.resolve(stack, ((p.get("Environment") or {}).get("Variables")) or {})
        functions[name] = {
            "stack": stack,
            "logical": logical,
            "handler": p.get("Handler"),
            "timeout": p.get("Timeout", 3),
            "memory": p.get("MemorySize", 128),
            "env": {k: str(plain(v)) for k, v in env.items()},
        }
    return functions


def api_plan(t: Templates) -> dict[str, Any]:
    (stack, _, res), = list(t.resources("AWS::ApiGateway::RestApi"))
    body = t.resolve(stack, res["Properties"]["Body"])
    routes, cors = [], {}
    authorizer = None
    for scheme in (body.get("components", {}).get("securitySchemes") or {}).values():
        uri = scheme.get("x-amazon-apigateway-authorizer", {}).get("authorizerUri", "")
        if "function:" in uri:
            authorizer = uri.split("function:")[1].split("/")[0]
    default_secured = bool(body.get("security"))
    for path, ops in body["paths"].items():
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            integ = op.get("x-amazon-apigateway-integration") or {}
            if integ.get("type") == "mock" and method == "options":
                params = ((integ.get("responses") or {}).get("default") or {}).get("responseParameters") or {}
                cors[path] = {k.rsplit(".", 1)[-1]: v.strip("'") for k, v in params.items()}
                continue
            uri = str(integ.get("uri", ""))
            function = uri.split("function:")[1].split("/")[0] if "function:" in uri else None
            secured = default_secured if op.get("security") is None else bool(op.get("security"))
            routes.append(
                {"path": path, "method": method.upper(), "operationId": op.get("operationId"), "function": function, "auth": secured}
            )
    gateway_responses = {
        k: (v.get("responseParameters") or {}) for k, v in (body.get("x-amazon-apigateway-gateway-responses") or {}).items()
    }
    return {"authorizer": authorizer, "routes": routes, "cors": cors, "gatewayResponses": gateway_responses}


def state_machines_plan(t: Templates) -> dict[str, Any]:
    """ASL definitions by ARN, run locally by coa-api (Floci cannot run their Lambda tasks)."""
    machines = {}
    for stack, logical, res in t.resources("AWS::StepFunctions::StateMachine"):
        definition = t.resolve(stack, (res.get("Properties") or {}).get("DefinitionString"))
        if isinstance(definition, str):
            machines[t.physical(stack, logical)] = json.loads(definition)
    return machines


def _arn_name(arn: Any) -> str:
    """Last segment of an ARN (function:<name>, :<queue>, stateMachine:<name>)."""
    return str(arn).rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def event_sources_plan(t: Templates) -> list[dict[str, Any]]:
    """Lambda event source mappings; coa-api polls the SQS ones (Floci cannot run Lambdas)."""
    mappings = []
    for stack, logical, res in t.resources("AWS::Lambda::EventSourceMapping"):
        p = res.get("Properties") or {}
        source = str(t.resolve(stack, p.get("EventSourceArn")))
        function = t.resolve(stack, p.get("FunctionName"))
        entry = {
            "id": f"{stack}/{logical}",
            "function": _arn_name(function) if str(function).startswith("arn:") else str(function),
            "batchSize": int(p.get("BatchSize", 10)),
            "maxConcurrency": int((p.get("ScalingConfig") or {}).get("MaximumConcurrency", 2)),
            "reportBatchItemFailures": "ReportBatchItemFailures" in (p.get("FunctionResponseTypes") or []),
        }
        if source.startswith("arn:aws:sqs:"):
            entry.update(kind="sqs", queueUrl=f"{FLOCI}/{ACCOUNT}/{_arn_name(source)}")
        else:
            entry.update(kind="stream", source=source)
        mappings.append(entry)
    return mappings


def event_rules_plan(t: Templates) -> list[dict[str, Any]]:
    """EventBridge rules with an event pattern (scheduled rules are skipped)."""
    rules = []
    for stack, logical, res in t.resources("AWS::Events::Rule"):
        p = res.get("Properties") or {}
        if "EventPattern" not in p or p.get("State", "ENABLED") != "ENABLED":
            continue
        targets = []
        for target in t.resolve(stack, p.get("Targets") or []):
            arn = str(target.get("Arn", ""))
            kind = "lambda" if ":lambda:" in arn else "states" if ":states:" in arn else "other"
            targets.append({"kind": kind, "arn": arn, "name": _arn_name(arn), "input": target.get("Input")})
        rules.append({"id": f"{stack}/{logical}", "pattern": t.resolve(stack, p["EventPattern"]), "targets": targets})
    return rules


def task_definitions_plan(t: Templates) -> dict[str, Any]:
    """ECS task definitions by family: container environment, run by coa-api as local processes."""
    families = {}
    for stack, logical, res in t.resources("AWS::ECS::TaskDefinition"):
        p = res.get("Properties") or {}
        family = t.resolve(stack, p.get("Family")) or logical
        containers = {}
        for c in t.resolve(stack, p.get("ContainerDefinitions") or []):
            containers[c["Name"]] = {
                "environment": {e["Name"]: str(plain(e.get("Value", ""))) for e in c.get("Environment") or []},
                "command": c.get("Command"),
            }
        families[str(family)] = {"stack": stack, "logical": logical, "containers": containers}
    return families


def agent_runtimes_plan(t: Templates) -> dict[str, Any]:
    """AgentCore runtimes by name: ARN, protocol, JWT authorizer and container environment.

    coa-api's AgentCore front (router/agentcore.py) serves them; the containers start with
    this environment through launcher/launch.py, as AgentCore would start them.
    """
    runtimes = {}
    for stack, logical, res in t.resources("AWS::BedrockAgentCore::Runtime"):
        p = res.get("Properties") or {}
        name = str(t.resolve(stack, p.get("AgentRuntimeName")))
        jwt = (t.resolve(stack, p.get("AuthorizerConfiguration")) or {}).get("CustomJWTAuthorizer") or {}
        headers = (t.resolve(stack, p.get("RequestHeaderConfiguration")) or {}).get("RequestHeaderAllowlist") or []
        runtimes[name] = {
            "stack": stack,
            "logical": logical,
            "arn": str(t.attr(stack, logical, "AgentRuntimeArn")),
            "protocol": str(p.get("ProtocolConfiguration", "HTTP")),
            "allowedAudience": [str(plain(a)) for a in jwt.get("AllowedAudience") or []],
            "allowedClients": [str(plain(a)) for a in jwt.get("AllowedClients") or []],
            "requestHeaderAllowlist": [str(h) for h in headers],
            "environment": {k: str(plain(v)) for k, v in (t.resolve(stack, p.get("EnvironmentVariables")) or {}).items()},
        }
    return runtimes


def main() -> None:
    wait_for_floci()
    os.makedirs(RUNTIME, exist_ok=True)
    t = Templates(CDK_OUT)
    log(f"loaded {len(t.stacks)} stacks from {CDK_OUT}")
    cognito = provision_cognito(t)
    t = Templates(CDK_OUT, overrides_for(t, cognito))

    tables = provision_tables(t)
    queues = provision_queues(t)
    buckets = provision_buckets(t)
    ssm_values = provision_ssm(t)
    run_seeds(t)

    issuer = ssm_values["/coa/issuer"]
    plan = {
        "account": ACCOUNT,
        "region": REGION,
        "cognito": {
            "poolId": cognito["pool_id"],
            "webClientId": cognito["web_client_id"],
            "mcpClientId": cognito["mcp_client_id"],
            "adminGroup": cognito["admin_group"],
            "issuer": issuer,
            # Containers reach Floci by service name; the token's issuer stays the public URL.
            "jwksUri": f"{FLOCI}/{cognito['pool_id']}/.well-known/jwks.json",
            "groupClaim": ssm_values.get("/coa/authentication-group-token-name", "cognito:groups"),
        },
        "datazone": {"domainId": DATAZONE_DOMAIN_ID, "projectProfileId": DATAZONE_PROFILE_ID},
        "apiPublicUrl": API_PUBLIC,
        "apiInternalUrl": API_INTERNAL,
        "tables": tables,
        "queues": queues,
        "buckets": buckets,
        "ssm": ssm_values,
        "functions": lambda_plan(t),
        "api": api_plan(t),
        "stateMachines": state_machines_plan(t),
        "eventSources": event_sources_plan(t),
        "eventRules": event_rules_plan(t),
        "taskDefinitions": task_definitions_plan(t),
        "agentRuntimes": agent_runtimes_plan(t),
    }
    plan["roles"] = provision_roles(plan)
    runtime_config = {
        "region": REGION,
        "stage": "local",
        # Same-origin proxy to Floci (nginx /oidc/), since Floci's discovery has no CORS.
        "authority": f"{WEB_ORIGIN}/oidc/{cognito['pool_id']}",
        "clientId": cognito["web_client_id"],
        "groupClaim": plan["cognito"]["groupClaim"],
        "scope": ssm_values.get("/coa/authentication-scopes", "openid email profile"),
        "apiEndpoint": API_PUBLIC,
        # The web reaches AgentCore through its own origin (nginx /agentcore/ -> coa-api), using
        # COA's private mode (web-app utils/agentcore-url.ts)
        "agentcoreBaseUrl": "/agentcore",
        **{key: plan["agentRuntimes"][name]["arn"] for key, name in (
            ("serveRuntimeArn", "coa_dev_context_manager"), ("mcpRuntimeArn", "coa_dev_mcp_server"))
           if name in plan["agentRuntimes"]},
        "version": open("/repo-version").read().strip() if os.path.exists("/repo-version") else "local",
    }
    for name, data in (("plan.json", plan), ("runtime-config.json", runtime_config)):
        tmp = os.path.join(RUNTIME, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, os.path.join(RUNTIME, name))
    log(f"wrote {RUNTIME}/plan.json ({len(plan['functions'])} functions, {len(plan['api']['routes'])} routes) and runtime-config.json")
    log("done")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - one-shot job: print and fail
        log(f"FAILED: {exc!r}")
        sys.exit(1)
