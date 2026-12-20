# Context Ontology Accelerator on a local machine: analysis

Local port of `aws/context-ontology-accelerator` (starting from commit `9318d98` on `main`).
Goal: run all of it locally. What needs an LLM is served by Claude (through a Claude Code plugin,
or headless Claude Code inside the stack) or by local models; everything else runs in Docker
containers.

## 1. What has to be adapted

The project is AWS-native: CDK, Lambda, Step Functions, ECS and AgentCore. It has no local mode.
The Python code that runs in production adds up to about 250,000 lines:

| Package | Lines (src) | How it runs on AWS |
|---|---:|---|
| context-manager (Serve) | 86,800 | Container on AgentCore Runtime (Starlette) |
| ontology-engine | 56,600 | FastAPI container on ECS |
| sources (scan) | 29,500 | Lambdas + Step Functions + ECS tasks |
| libs/common | 25,400 | Shared library |
| metric-service | 22,500 | Lambdas |
| workflow-agents | 13,800 | MCP server (Strands agents on Bedrock) |
| metric-graph | 8,200 | Library |
| control-plane | 5,400 | Lambdas |
| mcp-server | 4,200 | Container (same as context-manager) |
| data-layer | 1,200 | Lambda |
| vkg | (Java/Ontop) | Container on ECS |
| web-app | (React) | S3 + CloudFront |

AWS services the code calls (`boto3.client(...)` in `src`): dynamodb (57), s3 (16), sts (15),
ssm (11), sqs (9), glue, secretsmanager, lambda, athena, stepfunctions, events, datazone, neptune,
lakeformation, cloudwatch, ecs, textract, servicediscovery, scheduler, redshift-data,
opensearchserverless, neptunedata, logs, iam, ec2 and bedrock-runtime.

## 2. LLM use cases: Claude plugin or model endpoint?

Two kinds of use need to be told apart, because they decide what is possible:

- **Interactive, with a person driving the platform.** Here the LLM *is* the agent. Claude Code
  with a plugin (skills + MCP) can do this.
- **Calls a service makes from inside** (an enrichment Lambda, the induction pipeline, Serve
  writing SQL). A Claude Code plugin cannot receive calls from a server process: these cases need
  a model endpoint. To avoid touching hundreds of call sites, a **gateway compatible with the
  Bedrock Runtime API** (`Converse`, `ConverseStream`, `InvokeModel`) is put in front, and boto3
  is pointed at it with `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`. Behind it, the gateway routes each
  model to a backend according to a configuration table.

| # | Use case | Where | Volume / needs | Decision |
|---|---|---|---|---|
| 1 | Workflow agents (onboarding, induction, acceptance, metrics, rules, admin) | `coa-ai/workflow-agents` (Strands supervisor + 7 sub-agents) | Interactive, agentic, with confirmations | **Claude Code plugin.** Claude Code replaces the supervisor: the plugin exposes the same REST tools as an MCP server *with no LLM inside*, and the skills (`coa-ai/skills/*`) give the procedure. Best fit: fewer moving parts and the best model. |
| 2 | Control-plane skills | `coa-ai/skills/control-plane` | Already agent skills | **Claude Code plugin**, reused as they are, with local URLs. |
| 3 | Questions to the semantic layer from an assistant | `packages/mcp-server` | Interactive | **Claude Code plugin** as a client of the local MCP. The server still calls the LLM inside (cases 8–10). |
| 4 | Embeddings (concepts, metrics, chunks) | `libs/common/embeddings.py`, ontology-engine, kg-build | High volume, 1024 dims (Cohere Embed v4) | **Local model required**: Claude has no embeddings. `bge-m3` (1024 dims, multilingual) keeps the index dimension. On the CPU (`num_gpu: 0`), so it does not push the chat model out of the GPU (phase 6). |
| 5 | Entity and relation extraction for the document graph (GraphRAG) | `sources/documents/kg-build` | Thousands of calls per corpus, structured output | **Local model** by default (`qwen3:30b-a3b-instruct-2507-q4_K_M` on Ollama); Claude Haiku in the cloud profile. Real-time, without Bedrock batch inference: 84 documents take 99 minutes on a local model (phase 5). |
| 6 | Table and column enrichment (descriptions, synonyms, relations) | `sources/database/enrichment` | One call per table, structured JSON | **Local model** by default; Claude Haiku in the cloud profile. A steward reviews it afterwards, so it tolerates somewhat lower quality. |
| 7 | PDF extraction by vision, and OCR | `sources/documents/preprocessing` | One call per page | Vision: **local model** (`qwen2.5vl`) or Claude. Textract (not an LLM) is not emulated: scanned PDFs are untested (phase 5). |
| 8 | Ontology induction, grounding, class normalisation | `ontology-engine/inducer` | Few calls, complex reasoning | **Claude** through the gateway (quality matters most). Local model as fallback. |
| 9 | Drafting rules from natural language, SHACL NL, Ontology Studio | `ontology-engine` (`rules.py`, `studio/agent.py`) | Few calls; the code already asks for Opus | **Claude** through the gateway. The Studio is an agent inside the web app: it cannot be a plugin because the browser calls it through the backend. |
| 10 | Serve: classifier, metric extractor, agentic NL→SQL, NL→SPARQL, tier 3 synthesis | `context-manager` | Per-question latency, tool use, streaming | **Claude** through the gateway (reliable tool use and streaming). Local fallback with a tool-capable model (`qwen3`), a 64k context and 20 s for the router (phase 5). |
| 11 | Bedrock Guardrails | `coa_common/guardrail_*`, `context-manager` | Managed service | **Disabled** locally (the gateway always answers "no intervention"). Could later be replaced by a moderation model. |

Backends behind the gateway:

- **Anthropic API** (`ANTHROPIC_API_KEY`): the most direct option for cases 8–10.
- **Headless Claude Code** (`claude -p`, the cloud profile): uses the token of a Claude seat (Pro,
  Max, Team or Enterprise) instead of an API key. Each call starts a process (a few seconds), tool
  use is emulated with `--json-schema`, and every call counts against the seat's usage limit, so
  bulk document ingestion is what uses it up first.
- **Local models**: Ollama, or any OpenAI-compatible server (vLLM, llama.cpp, SGLang). Without
  Claude, the platform works the same, with lower quality in Serve and induction.

## 3. Everything else: Docker substitutes

The AWS emulator is **[Floci](https://github.com/floci-io/floci)** (`floci/floci`, MIT, no account
or token, a single port 4566, on-disk persistence with `FLOCI_STORAGE_MODE`). LocalStack requires
an account and token since March 2026 and its community edition is archived.

**Floci runs without the Docker socket.** Its "real" services (Lambda, ECS, RDS, Neptune,
OpenSearch) start sibling containers and need `/var/run/docker.sock` mounted for that. That socket
gives full control of the host's Docker, and with it access to any path on disk, which breaks the
isolation of the repository folder. So only the services Floci emulates in-process are used; the
Lambdas, ECS tasks and graph and vector stores are services declared in our `docker-compose`.

| AWS | Local substitute | Notes |
|---|---|---|
| DynamoDB (+ Streams), S3, SQS, SSM, Secrets Manager, STS, IAM, EventBridge, Scheduler, CloudWatch, Logs, Glue, Cloud Map | **Floci** (in-process) | `AWS_ENDPOINT_URL=http://floci:4566`. Tables, queues and buckets are created at start-up from the CDK output. |
| Athena | **Floci** (DuckDB) for Glue/S3; database queries go over JDBC directly, which the code already supports | Floci does not run federated queries against external databases; Trino can be added if a question has to cross sources. |
| Cognito | **Floci** (user pools, auth flows, JWKS and OIDC) | Avoids Keycloak. If the web login flow ever fails against Floci, the fallback is Keycloak as the OIDC provider, which the code supports. |
| Step Functions + Lambda (scan, deletion and import pipelines) | ASL interpreter inside `coa-api` (`router/sfn.py`) that runs the same definitions from the templates; the Lambdas run in `coa-api` process pools and call each other through the local Invoke API | Floci's Step Functions would invoke Lambdas in containers, which needs the Docker socket. (Phase 1.) |
| API Gateway + Lambda authorizer | `coa-api`: FastAPI serving the RestApi from the templates, running the original REQUEST authorizer and handing proxy events to the handlers, each Lambda in its own process pool | Same reason: Floci's API Gateway would proxy to Lambdas in Docker. (Phase 1.) |
| Bedrock Runtime | **Our own gateway** (section 2) | Floci's Bedrock only returns placeholder answers. |
| Textract | Not emulated | Floci's is a stub and the original image has no Tesseract. Text documents do not need it; scanned PDFs are untested. (Phase 5.) |
| Bedrock batch inference (`CreateModelInvocationJob`) | Not emulated: graph extraction runs in real time | The namespace configuration enables it by default and the state machine passes it as a variable; the local worker pins `USE_BATCH_INFERENCE=false` (`ECS_AGENT_PINNED_ENV`). (Phase 5.) |
| AgentCore Runtime | The Serve and MCP server containers as they are (`serve`, `mcp-server`), with the runtime environment from the plan; `coa-api` is the data plane (`router/agentcore.py`: JWT authorizer and streaming proxy). The host `bedrock-agentcore.us-east-1.amazonaws.com` is an alias of the TLS proxy; the web app uses `/agentcore/` on its own origin | `BedrockAgentCoreApp` is Starlette and starts without AWS. The AgentCore URL is fixed in the web app, the data-layer Lambda and the MCP server. AgentCore Memory is not emulated. (Phase 4.) |
| ECS (enrichment, preprocessing, kg-build, VKG) | Tasks (`ecs:runTask.sync`): processes inside `coa-api` with the environment of their task definition (`router/ecs.py`); the document tasks, whose images carry torch, unstructured or graphrag, run as compose services with the original image and `ecs-agent/agent.py`, and `coa-api` forwards each task to them (`ECS_TASK_TARGETS`). Long-running services (ontology-engine, VKG): compose containers | No Docker socket. The `coa-api` image carries the packages of the light tasks. (Enrichment task: phase 2. Services through `launcher/launch.py`, which gives them their task-definition environment: phase 3. Document tasks: phase 5.) |
| Neptune (RDF/SPARQL: ontologies, metrics, rules) | Apache Jena Fuseki (TDB2, union default graph) behind `https://neptune:8182` on the TLS proxy, through the Neptune dialect layer in `coa-api` (`router/neptune.py`) | One named graph per namespace, as in Neptune. TDB2 because deployment uses `MOVE GRAPH`, which TDB1 rejects. (Phase 3.) Serve relies on prefixes Neptune declares by default and on `hint:` clauses; the dialect layer adds the former and strips the latter. (Phase 4.) |
| Cloud Map | Compose network aliases (`ontology-engine.coa-dev-services.local`, `vkg.coa-dev-services.local`) | Per-namespace `vkg-<ns>.…` names are resolved by a launcher alias (`COA_HOST_ALIASES`, `pyhooks/sitecustomize.py`) and routed by the VKG manager on the Host header. (Phases 3 and 4.) |
| VKG: one ECS service per namespace (Lambda `vkg-reload`) | One container with the original image running one Ontop instance per namespace (`vkg-manager/manager.py`); `local_lambdas/vkg_reload.py` asks it to restart the namespace's instance | Same `entrypoint.sh`, copied with its own paths and ports. (Phase 3.) |
| Neptune (openCypher: document lexical graph) | Neo4j behind `https://neptune:8182/opencypher`, through the openCypher front in `coa-api` (`router/opencypher.py`) | COA's configuration fixes the `neptune-db://` graph store (`neptunedata` client) and Serve writes queries with `id(n)` as Neptune's `~id`. The front rewrites `id()` to the `` `~id` `` property, returns results in Neptune's shape and translates errors, so COA's code does not change. (Phase 5.) |
| OpenSearch Serverless | OpenSearch container behind the `aoss` TLS proxy (nginx, 443) | The shared client is fixed to `https://<host>:443` with SigV4; the proxy provides that with a certificate from the local CA, and OpenSearch, without the security plugin, ignores the signature. The client is unchanged. (Phase 2.) |
| DataZone / SMUS (metadata catalogue) | `datazone-emu`: an emulator of the DataZone REST API (projects, memberships, assets, search) on SQLite | Floci does not emulate it. Emulating the protocol avoids touching `metadata_store`. (Phase 1.) |
| Lake Formation | No equivalent | Skipped: permissions stay in Cedar and the SQL firewall. The JDBC federation step is replaced by `local_lambdas/federation.py`, which keeps the secret check and marks the source `queryable`. (Phase 2.) |
| Sample data sources | Pagila on PostgreSQL 18 + pgvector, with TLS from the local CA | COA's connector requires verified TLS. (Phase 2.) |
| Lambda event source mappings (SQS) and EventBridge rules | Pollers and an event bus inside `coa-api` (`router/events.py`), built from the templates; `PutEvents` reaches the local bus | Floci stores the queues but cannot run the Lambdas. (Phase 2; `PutEvents`: phase 3.) |
| Web (S3 + CloudFront) | Vite build served by nginx | |

## 4. Isolation

- Containers only mount paths inside the repository; state lives in named Docker volumes. No bind
  mount reaches outside the repository.
- Internet access is allowed (images, models and the Anthropic API).
- Ports are published on `127.0.0.1` only.
- Dummy AWS credentials (`test`/`test`) in every container, so no SDK can reach a real account;
  the `AWS_ENDPOINT_URL_*` endpoints point at the emulators.
- Local models run in Docker with the GPU (developed on a 32 GB NVIDIA card), or on the host as an
  OpenAI-compatible server.
- No container mounts the Docker socket.
- Private data (API keys, tokens, passwords) lives in `priv/`, which git ignores.

## 5. Phased plan

It is a large port; every phase leaves something usable and tested.

| Phase | Scope | Result |
|---|---|---|
| 0 ✓ | Infrastructure `docker-compose` (Floci, Fuseki, Neo4j, OpenSearch, Postgres, Ollama) + Bedrock gateway + Claude Code plugin | The base everything else runs on |
| 1 ✓ | Control plane (namespaces, roles, grants) + `coa-api` + Floci Cognito + web app + workflow-agents MCP | Log in, create namespaces and grant permissions from the web app and from Claude Code |
| 2 ✓ | Structured sources: JDBC discovery on Postgres, enrichment, local catalogue, review | Register a database and review its enriched tables |
| 3 ✓ | Ontology engine + Fuseki + VKG (Ontop) | Induce, review and publish an ontology |
| 4 ✓ | Serve (context-manager tiers 1–2) + MCP in the plugin | Natural-language questions answered with SQL from the web app and from Claude Code |
| 5 ✓ | Documents: preprocessing, graph build (Neo4j + OpenSearch), tier 3 | Questions about documents (EnterpriseRAG-Bench) answered with their source cited |
| 6 ✓ | Metrics (metric Lambdas, Serve tier 1) and rules (ontology-engine, SHACL on S3) | Exact governed metrics with no LLM, and SHACL rules checked on every answer |
| 7 ✓ | Synthetic IFRS 9 case with FIBO: tables + documents, induction grounded on FIBO (`groundingOntologyIds`), ECL metrics and data quality rules | Questions that cross tables and documents; COA classes as FIBO subclasses |
| 8 ✓ | Cloud profile: headless Claude Code in the gateway and CPU embeddings | The whole stack on a laptop with Docker and a Claude seat, no GPU |
