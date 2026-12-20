---
name: coa-local-stack
description: Operate the local Docker stack of the Context Ontology Accelerator (COA) fork - start, stop, check health, see which model serves each Bedrock call, pull Ollama models, and troubleshoot Floci, the Bedrock gateway, Fuseki, Neo4j and OpenSearch. Use when running COA locally, when a COA container fails, or when changing which LLM (Claude or Ollama) handles a use case.
---

# COA local stack

The repository is a local fork of `aws/context-ontology-accelerator`. Everything that runs on
AWS in the upstream project runs here in Docker; `local/ANALYSIS.md` explains each substitution.

## Rules

- Run every command from the repository root, through `local/coa.sh` (it adds `--env-file priv/.env`).
  Every helper has a PowerShell twin with the same arguments: on Windows PowerShell use
  `.\local\coa.ps1` and `.\local\scripts\<name>.ps1` instead of the `.sh` forms shown here.
- Never read, print or copy values from `priv/`: it holds the Anthropic API key and passwords.
  To check whether the key is set, call the gateway's `/health` and look at `backends`.
- Never add a bind mount from outside the repository, and never mount the Docker socket.
- Publish ports on `127.0.0.1` only.

## Commands

```powershell
./local/coa.sh up -d                     # whole stack
./local/coa.sh up -d floci bedrock-gateway ollama   # just some services
./local/coa.sh run --rm ollama-init      # pull the Ollama models (first run: ~25 GB)
./local/coa.sh ps
./local/coa.sh logs -f bedrock-gateway
./local/coa.sh down                      # stop; add -v to also delete the volumes (all data)
```

## Endpoints (host)

| Service | URL | Stands in for |
|---|---|---|
| Web | http://localhost:8080 | the COA web app (user and password: COA_ADMIN_EMAIL / COA_ADMIN_PASSWORD in priv/.env; ask the user, never read them) |
| coa-api | http://localhost:8081/prod/ | API Gateway + Lambdas + Step Functions; `/_local/health` lists the functions that run locally (others answer 501) |
| coa-mcp | http://localhost:8095/mcp | COA workflow tools for Claude Code (see skill coa-workflows) |
| coa-mcp | http://localhost:8095/serve/mcp | the COA MCP server (query, translate_sparql, describe_schema, rag_retrieval, graph_traversal, metric tools), signed in as the local admin; localhost Host/Origin only |
| Floci | http://127.0.0.1:4566 | DynamoDB, S3, SQS, SSM, Secrets Manager, STS, IAM, EventBridge, Scheduler, Glue, Athena, Cognito, CloudWatch |
| Bedrock gateway | http://127.0.0.1:8090 | Bedrock Runtime (Converse, ConverseStream, InvokeModel, ApplyGuardrail) |
| Ollama | http://127.0.0.1:11434 | local models |
| Fuseki | http://127.0.0.1:3030 | Neptune SPARQL (dataset `ds`, TDB2; COA reaches it as `https://neptune:8182`) |
| ontology-engine | http://127.0.0.1:8001 | ontology engine ECS service (`/docs`, `/readiness`); the API routes reach it through the api-proxy Lambda |
| VKG | http://127.0.0.1:8085 | per-namespace VKG (Ontop): `/_local/instances`, `/ns/<namespace id>/sparql/translate` |
| Neo4j | http://127.0.0.1:7474, bolt://127.0.0.1:7687 | Neptune openCypher (document graph); COA reaches it as `https://neptune:8182/opencypher` through coa-api's openCypher front |
| OpenSearch | http://127.0.0.1:9200 | OpenSearch Serverless |
| sample-db | 127.0.0.1:5433 | Postgres 18 with TLS; database `pagila` (read-only login `coa_reader`); `sample-db:5432` inside the stack |

Inside the compose network use the service names (`http://floci:4566`, `http://bedrock-gateway:8080`).

## Which model answers a call

`local/bedrock-gateway/routes.yaml` maps a Bedrock model id, plus the profile a service sends
as a path prefix (`AWS_ENDPOINT_URL_BEDROCK_RUNTIME=http://bedrock-gateway:8080/p/<profile>`),
to a backend. Profiles: `default` (Claude first, for quality-critical calls), `bulk`
(Ollama only: enrichment, KG extraction), `vision` (Ollama vision model). Without
`ANTHROPIC_API_KEY` every route falls back to its Ollama target.

```powershell
curl.exe -s http://127.0.0.1:8090/health                                    # backends and routes
curl.exe -s "http://127.0.0.1:8090/resolve?model=us.anthropic.claude-haiku-4-5-20251001-v1:0&profile=bulk"
```

After editing `routes.yaml`, restart the gateway: `./local/coa.sh restart bedrock-gateway`.
If you route to a new Ollama model, pull it first:
`./local/coa.sh run --rm -e OLLAMA_MODELS="<model>" ollama-init`.

## Rebuilding after COA code changes

The local services read the synthesised CDK templates. After pulling upstream changes:

```powershell
docker build -f local/buildenv/codegen.Dockerfile --target out --output type=local,dest=smithy-generated .
docker build -f local/buildenv/codegen.Dockerfile --target synth-out --output type=local,dest=local/buildenv/cdk.out .
./local/coa.sh up -d --build
```

`bootstrap` (one-shot) re-applies tables, queues, buckets, SSM and seeds without deleting data and
rewrites `/runtime/plan.json`, which `coa-api`, `coa-mcp`, `web` and the services started by
`launcher/launch.py` (`ontology-engine`, `vkg`, `serve`, `mcp-server`, `doc-preprocessing`, `doc-kg-build`) read.

## Documents

Document sources run the original pipeline: SQS → trigger Lambda → state machine → two ECS tasks.
The tasks run in the compose services `doc-preprocessing` and `doc-kg-build` (original images plus
`ecs-agent/agent.py`); coa-api forwards each task to them. The KG build calls qwen3 in real time
(no Bedrock batch inference) and takes about 100 minutes for the 84-document EnterpriseRAG-Bench
subset. Serve sees a source's chunks only once it is `COMPLETED`.

- Sample data: `scripts/fetch_enterprise_rag.py` then `scripts/register_documents.py` (commands in
  local/README.md, "Documentos"); namespace `enterprise-rag`.
- Tier-3 questions take 20-50 s with qwen3: use the streaming endpoint (web, MCP `query`), not REST
  `POST /query`, which keeps API Gateway's 29 s limit.
- Local-model settings: 64k context in `routes.yaml` (Ollama with a q8_0 KV cache) and a 20 s router
  budget in Serve (`COA_KWDEFAULTS` in the compose, applied by `launcher/pyhooks/sitecustomize.py`).

Serve (`serve`) and the COA MCP server (`mcp-server`) are AgentCore runtimes with no host port. Every
caller reaches them through `coa-api` (`/runtimes/<url-encoded ARN>/invocations`), which checks the
Cognito JWT like AgentCore would. The web goes through `/agentcore/` on its own origin; the data-layer
Lambda and the MCP server use `https://bedrock-agentcore.us-east-1.amazonaws.com` (a tls-proxy alias).

## Metrics and rules

Governed metrics run in the metric Lambdas on coa-api (`coa-dev-metric-api`, import worker, DLQ
recovery); definitions go to Fuseki, their bge-m3 embedding to OpenSearch. Serve answers a question
that names a metric (name or literal synonym) in tier 1, with the metric's own SQL and no LLM. Rules go
through the ontology engine; publishing writes `ontologies/<ns>/latest/constraints_shacl.ttl` to S3 and
Serve checks every answer against it (`shacl_validate` trace step).

- Sample metrics and rules on Pagila: `scripts/register_metrics.py`, `scripts/register_rules.py`
  (commands in local/README.md, "Metrics and rules"). `register_rules.py --draft "..." --draft-class
  Customer` shows an LLM draft without storing it; check its property IRI.
- Serve caches metrics for 5 minutes and shapes for about 2: wait after changing them.
- Any non-filler word left after the match sends the question to tier 2 (`residual_qualifier_bypass`,
  `unhandledQualifier` names the words); two matching metrics also bypass (`multi_metric_bypass`).
  Write synonyms as the whole phrase people use, never shared by two metrics.
- Local settings: bge-m3 on the CPU (`num_gpu: 0`, so qwen3 stays on the GPU) and
  `METRIC_PUBLISH_BUDGET_S=10` (`coa-api/router/functions.py`); without them a saved metric may not be
  published for search.

## IFRS 9 case with FIBO

A synthetic bank (`scripts/generate_ifrs9.py`, fixed seed, writes local/data/ifrs9): 9 IFRS 9 tables
(database `ifrs9` on sample-db, `scripts/load-ifrs9.sh`) and 18 Markdown documents that explain them
(policy, methodology, quarterly committee minutes, credit agreements), plus `questions.jsonl` with the
expected answers. `scripts/register_ifrs9.py` builds namespace `ifrs9`: JDBC source, FIBO modules,
grounded induction, deploy, documents; `scripts/register_ifrs9_extras.py` adds 5 metrics and 4 rules.

- Grounding on an existing ontology: load it into the namespace first (curated key via
  `POST /ontology/foundational/{key}/load`, any other file via `POST /ontologies/upload-url`, PUT,
  `POST /ontologies/{id}/ingest-from-s3`), then induce with `groundingOntologyIds` listing it. Without
  that list nothing grounds. Matches become `rdfs:subClassOf` + `skos:exactMatch` (or `relatedMatch`)
  with `matchConfidence`.
- Load reference ontologies BEFORE the first induction: an induction whose tables equal an accepted
  proposal's (structural fingerprint) is skipped, so re-inducing later changes nothing. To redo, archive
  the namespace (`PATCH /namespaces/{id}/status {"status":"ARCHIVED"}`), delete it, and rebuild.
- Give uploaded ontologies a `urn:` registry id: an IRI with `/` in `/ontologies/{id}/...` does not
  route ("Missing Authentication Token"); the classes keep the IRIs of the file.
- When documents are relevant too, the router may answer a metric question with the agentic tier-3
  plan; it still reads the governed metric (`prefetch_metric` trace step).
- End to end: `scripts/e2e_ifrs9.py` (`--kinds metric rule` for the fast part).
- Golden set: `scripts/golden_ifrs9.py` writes `data/ifrs9/golden.jsonl` (100 questions with frozen
  expected values, incl. 20 multihop and 15 reasoning); `scripts/eval_ifrs9.py --label <model>`
  asks them and writes `data/ifrs9/eval/<label>.jsonl` and `-summary.json` (accuracy per kind with
  95% Wilson interval). Resumes when re-run; `--rescore` re-scores stored answers. qwen3: 75/100; 83/100 with the tuned semantic layer (scripts/semantic_ifrs9.py, register_ifrs9_extras.py --layer tuned), tuned on the separate dev set (dev_ifrs9.py, eval_ifrs9.py --set dev) and never on golden.jsonl. After registering metrics, restart coa-api and serve: Serve caches metrics for up to an hour.

## Troubleshooting

- Gateway answers `ValidationException ... is not pulled`: run `ollama-init`.
- Gateway answers `ThrottlingException`/`ServiceUnavailableException` from `anthropic`: Anthropic
  rate limit or overload; the COA code retries these the same way it retries Bedrock.
- Slow first answer from Ollama: the model is loading into GPU memory (`./local/coa.sh logs ollama`).
- A question answers 401: the AgentCore front on coa-api rejected the token (missing, expired, or a
  Cognito client the runtime does not allow); `./local/coa.sh logs coa-api` names the reason.
- Serve finds "0 classes" or no context: the namespace has no deployed ontology, or Serve cannot reach
  the graph. Check `./local/coa.sh logs serve` (neptune, vkg errors) and `logs fuseki`.
- No session history in the Playground: AgentCore Memory is not emulated (`MEMORY_ID` is empty).
- Ingestion ends in `SCAN_FAILED`: `./local/coa.sh logs doc-kg-build` (or `doc-preprocessing`),
  look for `"level": "error"`. `CreateModelInvocationJob` means the worker lost
  `ECS_AGENT_PINNED_ENV`.
- A document question answers empty: in the gateway logs, `exceeds the available context size` means
  Ollama runs with less than the 64k context; a `router-error` step means the router timed out
  (check `COA_KWDEFAULTS` on `serve`). openCypher rejections show in coa-api logs as `opencypher: rejected:`.
- Phase 4 end to end: `scripts/e2e_serve.py` (18 checks; command in local/README.md).
- Phase 5 end to end: `scripts/e2e_documents.py` (15 checks; needs the EnterpriseRAG-Bench source COMPLETED).
- Phase 6 end to end: `scripts/e2e_metrics.py` (21 checks; needs register_metrics.py and register_rules.py).
- `POST /rules` answers 422 "spec is not valid": the rule `spec` needs `description` and `source` too.
- Induction fails with "No tables found in datasources" right after approving a source: approval
  publishes the tables asynchronously; wait ~30 s and induce again.
- `POST /sources/{id}/stop` needs `expectedRunId` (`currentRunId`), `expectedGeneration`
  (`ingestionGeneration`) and a `clientRequestToken`.
- Gateway tests: `docker run --rm -v "${PWD}/local/bedrock-gateway:/src" -w /src python:3.12-slim sh -c "pip install -q -r requirements.txt boto3 pytest && python -m pytest -q tests"`.
