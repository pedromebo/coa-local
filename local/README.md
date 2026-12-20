# COA on your own machine

A local port of [aws/context-ontology-accelerator](https://github.com/aws/context-ontology-accelerator)
that runs without an AWS account. COA's own code is unchanged: the AWS services it calls are replaced by
emulators and containers, and its Bedrock calls go to Claude or to local models through a gateway.
[ANALYSIS.md](ANALYSIS.md) explains each substitution and the phased plan.

## Status

| Phase | Status |
|---|---|
| 0. Infrastructure, LLM gateway, Claude Code plugin | Done |
| 1. Control plane, login, web app, COA MCP | Done |
| 2. Structured sources (JDBC, enrichment, review) on Pagila | Done |
| 3. Ontologies: induction, review, deployment to Fuseki, VKG (Ontop) | Done |
| 4. Serve and MCP: natural-language questions from the web app, the API and Claude Code | Done |
| 5. Documents: ingestion, knowledge graph (Neo4j), tier 3 questions, `rag_retrieval` on EnterpriseRAG-Bench | Done |
| 6. Governed metrics (Serve tier 1) and SHACL rules on Pagila | Done |
| 7. Synthetic IFRS 9 case (tables + documents) with the ontology grounded on FIBO | Done |
| 8. Cloud profile: Docker and a Claude seat, no GPU | Done |

## Requirements

- Docker with Compose v2: Docker Desktop on Windows (WSL2 backend) or macOS, Docker Engine on Linux.
  Give Docker at least 12 GB of memory: the stack runs about 20 containers and uses some 7 GB
  without local models.
- One of:
  - **Cloud profile:** a Claude seat (Pro, Max, Team or Enterprise) and Claude Code on the host to create
    its token. No GPU. This is the option for macOS and for laptops.
  - **Local profile:** an NVIDIA GPU visible to Docker (Windows with WSL2, or Linux with the NVIDIA
    Container Toolkit). The models take about 25 GB of disk and fit in 24–32 GB of VRAM. Optionally an
    Anthropic API key, so the steps where quality matters most use Claude.
- A shell: bash on Linux and macOS (Git Bash also works on Windows), or PowerShell on Windows.
  Nothing else on the host: everything is built and run in containers.

Every helper script exists as `.sh` and `.ps1` with the same arguments. The examples below use the bash
form; on Windows PowerShell write `.\local\coa.ps1` for `./local/coa.sh`, `.\local\scripts\x.ps1` for
`./local/scripts/x.sh`, and `-Reset`, `-Data` for `--reset`, `--data`. Plain `docker run` lines use
`"${PWD}/local/..."`, which works in both shells; run everything from the repository root.

## Quick start

```bash
./local/scripts/init-priv.sh       # creates priv/.env with generated passwords (or adds missing keys)
# Smithy code and CDK templates, generated in Docker (repeat after updating COA)
docker build -f local/buildenv/codegen.Dockerfile --target out --output type=local,dest=smithy-generated .
docker build -f local/buildenv/codegen.Dockerfile --target synth-out --output type=local,dest=local/buildenv/cdk.out .
```

Pick a profile (next two sections), then:

```bash
./local/coa.sh up -d --build       # the whole stack; "bootstrap" provisions the emulators and exits
./local/coa.sh ps                  # everything "healthy" after a few minutes
```

The web app is at http://localhost:8080 (`WEB_PORT` in `priv/.env` moves it). Log in with
`COA_ADMIN_EMAIL` and `COA_ADMIN_PASSWORD` from `priv/.env`.

`priv/` is git-ignored and holds everything private (API keys, tokens, passwords).
[.env.example](.env.example) lists the keys it expects.

### Local profile: GPU and local models

```bash
./local/coa.sh run --rm ollama-init    # once: downloads the models (~25 GB)
```

With no key, every model call is served by Ollama. To use Claude where quality matters most (Serve,
induction, rules), put `ANTHROPIC_API_KEY=...` in `priv/.env` and restart the gateway:
`./local/coa.sh up -d bedrock-gateway`.

### Cloud profile: Docker and a Claude seat

For machines without a GPU: no Ollama and no local chat model. Every chat call COA makes goes to Claude
through Claude Code in headless mode (`claude -p`), with the token of a Claude seat; no API key is needed.
Embeddings are bge-m3 on the CPU, in their own image.

```bash
claude setup-token                 # once, on the host: copy the token it prints
```

In `priv/.env` set `COA_PROFILE=cloud` and `CLAUDE_CODE_OAUTH_TOKEN=<token>`, then start as usual
(`./local/coa.sh up -d --build`).

| Piece | What it does |
|---|---|
| [docker-compose.cloud.yml](docker-compose.cloud.yml) | Added to `docker-compose.yml` when `COA_PROFILE=cloud`: drops `ollama` and `ollama-init`, adds `embeddings` and builds the gateway with Claude Code |
| [bedrock-gateway/routes-cloud.yaml](bedrock-gateway/routes-cloud.yaml) | `bulk` and `vision` → Haiku (lighter on the seat's limit); everything else, the model COA asks for (Opus, Sonnet or Haiku) |
| [bedrock-gateway/app/claude_code_backend.py](bedrock-gateway/app/claude_code_backend.py) | Converse → an isolated `claude -p` (no tools, no MCP, no settings, empty folder). Converse tools are emulated with `--json-schema`; images and PDFs go as content blocks. At most `CLAUDE_CODE_MAX_PARALLEL` processes at once (4) |
| [embeddings/Dockerfile](embeddings/Dockerfile) | Ollama on the CPU with bge-m3 baked in (1024 dimensions, as on AWS) |

Limits: each call is a Claude Code process (a few seconds to start) and counts against the seat's usage
limit, the same limit the person has in Claude. When it runs out, the gateway answers
`ThrottlingException` and botocore retries. Bulk document ingestion uses the most: a run of 500 document
questions used it up after 93.

Results (December 2026): the Pagila end-to-end tests pass 73/73 and the IFRS 9 golden set scores 87/100
(the tuned local model on the same layer: 83).

## Services

| Service | Host | Replaces |
|---|---|---|
| web | 127.0.0.1:8080 | CloudFront + S3 (React web app on nginx; `/oidc/` forwards OIDC discovery to Floci) |
| coa-api | 127.0.0.1:8081 | API Gateway + Lambdas + Step Functions + SQS pollers + event bus + ECS tasks (control plane, sources, documents, ontologies and data layer; the rest answers 501); the AgentCore data plane (`/runtimes/<ARN>/invocations`, validates the JWT), Neptune's SPARQL dialect (`/_neptune/sparql`) and Neptune openCypher on Neo4j (`/_neptune/opencypher`) |
| coa-mcp | 127.0.0.1:8095 | The workflow-agents MCP without an LLM: Claude Code is the agent (`/mcp`); COA's query MCP with a signed-in session (`/serve/mcp`), instead of `mcp-proxy` |
| serve | (internal) | AgentCore runtime for Serve (context-manager): questions → metrics, SQL or SPARQL, documents |
| mcp-server | (internal) | AgentCore runtime for COA's MCP server (`packages/mcp-server`) |
| doc-preprocessing | (internal) | Document preprocessing ECS task: the original image with `ecs-agent/agent.py`, which runs each task coa-api forwards to it |
| doc-kg-build | (internal) | Document graph build ECS task (graphrag-toolkit), same pattern; real-time extraction (`ECS_AGENT_PINNED_ENV=USE_BATCH_INFERENCE`) |
| ontology-engine | 127.0.0.1:8001 | Ontology engine ECS service (Cloud Map alias `ontology-engine.coa-dev-services.local`) |
| vkg | 127.0.0.1:8085 | Per-namespace VKG ECS services: one Ontop instance per deployed namespace (`vkg-manager/manager.py`) |
| tls-proxy | (internal) | HTTPS endpoints for OpenSearch Serverless (`https://aoss`), Neptune (`https://neptune:8182`: `/sparql` → coa-api → Fuseki, `/opencypher` → coa-api → Neo4j) and AgentCore (`https://bedrock-agentcore.us-east-1.amazonaws.com` → coa-api) |
| datazone-emu | (internal) | DataZone / SMUS |
| bootstrap | (once) | `cdk deploy`: creates tables, queues, buckets, SSM, Cognito and seeds in Floci from `buildenv/cdk.out` |
| floci | 127.0.0.1:4566 | DynamoDB, S3, SQS, SSM, Secrets Manager, STS, IAM, EventBridge, Scheduler, Glue, Athena, Cognito, CloudWatch |
| bedrock-gateway | 127.0.0.1:8090 | Bedrock Runtime → Claude (Anthropic API or Claude Code), an OpenAI-compatible server or Ollama |
| ollama | 127.0.0.1:11434 | Local models (bge-m3, qwen3:30b-a3b-instruct-2507-q4_K_M, qwen2.5vl:7b); 8-bit KV cache for the 64k context. Local profile only |
| embeddings | (internal) | bge-m3 on the CPU. Cloud profile only |
| fuseki | 127.0.0.1:3030 | Neptune (SPARQL); dataset `ds` on TDB2 (`fuseki/assembler.ttl`) |
| neo4j | 127.0.0.1:7474 / 7687 | Neptune (openCypher): document lexical graph, through coa-api |
| opensearch | 127.0.0.1:9200 | OpenSearch Serverless |
| sample-db | 127.0.0.1:5433 | Postgres 18 + pgvector with TLS; databases `pagila` and `ifrs9` |

## Which model answers each call

[bedrock-gateway/routes.yaml](bedrock-gateway/routes.yaml) decides from the Bedrock model id and the
*profile* each service puts as a path prefix
(`AWS_ENDPOINT_URL_BEDROCK_RUNTIME=http://bedrock-gateway:8080/p/<profile>`):

| Profile | Used by | Backend (local profile) |
|---|---|---|
| `default` | Serve (NL→SQL/SPARQL, synthesis), induction, rules, Ontology Studio | Claude (Opus/Sonnet/Haiku as requested) if there is an API key; otherwise the OpenAI-compatible server if configured; otherwise Ollama `qwen3:30b-a3b-instruct-2507-q4_K_M` |
| `bulk` | Table enrichment, document graph extraction | The OpenAI-compatible server if configured; otherwise Ollama `qwen3:30b-a3b-instruct-2507-q4_K_M` |
| `vision` | PDF reading by vision | Ollama `qwen2.5vl:7b` |
| (any) | Cohere/Titan embeddings | Ollama `bge-m3` (1024 dims) |

```bash
curl -s http://127.0.0.1:8090/health
curl -s "http://127.0.0.1:8090/resolve?model=us.anthropic.claude-haiku-4-5-20251001-v1:0&profile=bulk"
```

### OpenAI-compatible model server

The gateway can use any server with the OpenAI chat API (vLLM, llama.cpp, SGLang…) instead of qwen3 on
Ollama ([openai_backend.py](bedrock-gateway/app/openai_backend.py)). It was developed against a
Qwen-family model (35B, 3B active) served on the host. Enable it with variables in `priv/.env`:

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL` | (unset: disabled) | e.g. `http://127.0.0.1:8080/v1`; inside the container `127.0.0.1` becomes `host.docker.internal` |
| `LLM_MODEL` | `qwen4-35b-a3b` | the id `GET /v1/models` lists |
| `LLM_API_KEY` | `local` | any non-empty value |
| `LLM_TIMEOUT` | `120` (compose sets `600`) | seconds per call; tier 3 sends about 45,000 tokens plus the reasoning |
| `LLM_MAX_CONCURRENCY` | `1` | calls at a time; a single-GPU server processes them one after another |
| `WEB_PORT` | `8080` | COA's web port; move it (e.g. to `8082`) if the model server uses 8080 (8081 is the API) |

- **Check:** at start-up the gateway calls `GET /v1/models`. If it does not answer or does not list the model, the gateway carries on with Ollama and `/health` shows why under `local_llm`. If you start the server later, restart the gateway.
- **Messages:** the gateway sends `messages[]` with their roles (`system`, `user`, `assistant`).
- **Tools:** sent in the Qwen chat-template style: described in the `system` message and declared in `<tools>`; results come back as `<tool_response>`. Models do not always write the call the same way, so the gateway accepts JSON inside `<tool_call>` (even without the closing tag), an array inside `<tool_calls>`, the XML form `<function=...><parameter=...>`, and the name between special tokens followed by JSON. In 5 test rounds with boto3, 10 of 10 calls were parsed.
- **Reasoning per route:** the `think` option in [routes.yaml](bedrock-gateway/routes.yaml) is sent as `chat_template_kwargs.enable_thinking` (and as `enable_thinking`, for older servers). It is on for Serve, induction and rules, and off for the `bulk` profile (enrichment and the document graph), where reasoning would multiply the time by 3 to 5.
- **Reasoning output:** a `<think>` block goes to `reasoningContent` and is kept out of the answer.
- **Vision:** images still go to Ollama.
- **GPU memory:** with a 65,536-token context, a 35B model with 3B active parameters takes about 29 GB. Ollama's qwen3 only loads when that server is down, because both do not fit together. bge-m3 runs on the CPU; qwen2.5vl uses whatever VRAM is left, and Ollama moves the layers that do not fit to the CPU.

```bash
python local/scripts/check_local_llm.py            # /v1/models and three chats: reasoning, no reasoning, streaming
./local/coa.sh up -d bootstrap web bedrock-gateway  # applies the priv/.env changes
python local/scripts/check_local_llm.py --gateway  # a Converse call through the gateway
```

## Running scripts against the stack

`scripts/coa-py.sh` (or `.ps1`) runs a script from `local/scripts` inside the coa-api image, on the
stack's network, with `priv/.env`, the emulator settings and the usual mounts (`/scripts`, `/runtime`,
`/certs`, `/fibo`, and `/data` from `local/data/<NAME>` with `--data NAME`). `--detach NAME` runs it in
the background (`docker logs -f NAME`).

`scripts/coa-call.sh` calls the API as the admin user (`METHOD PATH [JSON]`):

```bash
./local/scripts/coa-call.sh GET /namespaces
```

## Sample data: Pagila

```bash
./local/scripts/load-pagila.sh             # pinned download + SHA-256, load into sample-db, read-only login coa_reader
./local/scripts/coa-py.sh register_pagila.py
```

The second command creates the `pagila` namespace, the tagged secret in Floci and the JDBC source, and
follows the scan until `PENDING_REVIEW` (about 2 minutes of enrichment on a local model).

### Pagila ontology

```bash
./local/scripts/coa-call.sh POST /namespaces/<ns>/sources/<source>/approve '{}'
./local/scripts/coa-call.sh POST /namespaces/<ns>/induce '{"datasource_ids":["<source>"],"ontology_uri_prefix":"http://coa.amazon.com/namespace/<ns>/ontology/induced#"}'
./local/scripts/coa-call.sh GET /namespaces/<ns>/proposals
./local/scripts/coa-call.sh POST /namespaces/<ns>/proposals/<proposal>/accept '{"deploy": true}'
```

Accepting creates and deploys the version: graph in Fuseki, files in S3 and an `ontology.deployed`
event, which starts the namespace's VKG instance (`http://127.0.0.1:8085/_local/instances`).

### Questions about Pagila

In the web app, *Playground*. Through the API:

```bash
./local/scripts/coa-call.sh POST /namespaces/<ns>/query '{"query":"How many rentals were made in total?"}'
./local/scripts/coa-call.sh POST /namespaces/<ns>/translate '{"query":"List 5 film titles"}'
```

From Claude Code, with the plugin's `coa-serve` server. AgentCore Memory is not emulated: there is no
session history.

## Metrics and rules

Six governed metrics on Pagila (`total_revenue`, `revenue_by_store`, `average_payment`, `rental_count`,
`open_rentals`, `active_customers`) and two rules (non-negative payment amount, rental rate ≤ 4),
published as SHACL:

```bash
./local/scripts/coa-py.sh register_metrics.py
./local/scripts/coa-py.sh register_rules.py
```

Serve answers questions that name a metric (or a full-phrase synonym) at tier 1, with no LLM, and checks
every answer against the SHACL shapes (the `shacl_validate` step in the trace). Serve caches metrics for
5 minutes and shapes for about 2: wait after changing them. Any word in the question that is not filler
sends it to tier 2 (`residual_qualifier_bypass`). Locally, bge-m3 runs on the CPU (`num_gpu: 0`) and
`METRIC_PUBLISH_BUDGET_S=10`.

## IFRS 9 case with FIBO

A fictional bank (Aldervale Bank) with 9 IFRS 9 credit-risk tables (counterparties, facilities,
collateral, ratings, scenarios, quarterly exposure snapshots with stage, PD, LGD, EAD and ECL, stage
transfers, overlays) and 18 documents that explain them (risk policy, methodology note, quarterly
committee minutes, contracts, watchlist, scenarios). All synthetic and reproducible (fixed seed):

```bash
docker run --rm -v "${PWD}/local:/w" -w /w python:3.12-slim python scripts/generate_ifrs9.py   # writes local/data/ifrs9
./local/scripts/load-ifrs9.sh                                                                  # ifrs9 database in sample-db
./local/scripts/coa-py.sh --data ifrs9 register_ifrs9.py
./local/scripts/coa-py.sh register_ifrs9_extras.py
```

`register_ifrs9.py` creates the `ifrs9` namespace and the JDBC source, loads FIBO modules (Contracts from
COA's catalogue; Debt, CreditRatings, Guaranty and Loans uploaded with `load_fibo.py`), induces the
ontology grounded on them (`groundingOntologyIds`), deploys it and ingests the documents (about 15
minutes in all). Order matters: FIBO has to be loaded before the first induction, because COA discards
an induction over the same tables as an already accepted proposal. `register_ifrs9_extras.py` adds five
metrics (`expected_credit_loss`, `ecl_by_stage`, `ecl_coverage_ratio`, `stage_2_facilities`,
`npl_ratio`) and four data quality rules (LGD ≤ 1, 0 ≤ PD ≤ 1, stage ≤ 3). The generator plants three
LGDs above 100% (ticket DQ-311 in the Q3 minutes), which Serve flags with SHACL.

### Golden set: 100 questions

`golden_ifrs9.py` writes `data/ifrs9/golden.jsonl`: 100 questions with the expected answer computed from
Postgres or from the documents and frozen in the file. There are 10 metric questions, 18 SQL, 18
document, 14 mixed (table and document), 20 multi-hop (one lookup's answer is the next one's key:
minutes → facility → table → counterparty) and 15 reasoning (calculations, quarter-on-quarter
comparisons and counterfactuals about the policy), plus 5 rule questions. `eval_ifrs9.py` asks Serve,
saves each answer as it arrives (an interrupted run resumes) and writes accuracy per kind with its 95%
confidence interval to `data/ifrs9/eval/<label>-summary.json`. `--label` separates runs (one model per
label); `--kinds` and `--ids` pick a subset; `--rescore` scores the saved answers again after a golden
set fix, without asking again. With a local model it takes about 30 minutes.

```bash
./local/scripts/coa-py.sh --data ifrs9 golden_ifrs9.py
./local/scripts/coa-py.sh --data ifrs9 eval_ifrs9.py --label <run>
```

| Semantic layer | Model | Score (95% CI) |
|---|---|---|
| Base | qwen3 30B-A3B (local) | 75/100 (66–82%) |
| Tuned | qwen3 30B-A3B (local) | 83/100 (74–89%) |
| Tuned | Claude (cloud profile) | 87/100 (79–92%) |

The tuned layer is [scripts/semantic_ifrs9.py](scripts/semantic_ifrs9.py): domain vocabulary for each
metric (glossary × scope), per-stage metrics, EAD, quarterly history and macro scenarios, and
instructions for the SQL. It was tuned on a separate dev set of 40 questions (`dev_ifrs9.py`,
`eval_ifrs9.py --set dev`) without looking at the golden set, which was measured once, as a test set.
`register_ifrs9_extras.py --layer tuned|base` picks the layer. After registering metrics, restart
`coa-api` and `serve` (`docker restart coa-local-coa-api-1 coa-local-serve-1`): Serve keeps metrics in
memory for up to an hour.

## Documents: EnterpriseRAG-Bench

A fixed subset of [EnterpriseRAG-Bench](https://huggingface.co/datasets/SJChen02/EnterpriseRAG-Bench)
(MIT): 84 documents and 37 questions with reference answers, in `local/data/enterprise-rag/`
(git-ignored).

```bash
# download (0.5 MB)
docker run --rm -v "${PWD}/local/data/enterprise-rag:/out" -v "${PWD}/local/scripts:/s:ro" python:3.12-slim sh -c "pip install -q pyarrow fsspec aiohttp && python /s/fetch_enterprise_rag.py"
# enterprise-rag namespace, upload and full ingestion (~100 min on a local model; --limit N for fewer, --rescan to repeat)
./local/scripts/coa-py.sh --data enterprise-rag register_documents.py
```

Serve only sees the documents once the source reaches `COMPLETED`. Tier 3 questions take 20–50 s on a
local model: use the web app or the streaming endpoint, because `POST /query` keeps API Gateway's 29 s
limit. `POST /namespaces/<ns>/kb/search` and the MCP tool `rag_retrieval` return the chunks with their
document.

### Extended benchmark: all 500 questions

The full benchmark has 511,962 documents. On a single GPU, ingesting all of them would take months: the
84 documents of the subset took about 100 minutes. The extended set uses **all 500 questions**, all their
reference documents and 5,000 random distractors from the same parquet groups. It lives in its own
folder and in the `enterprise-rag-500` namespace, so the subset does not change.

With fewer distractors than the real corpus, retrieval does better than it would among half a million
documents. The result is not directly comparable with published figures.

```bash
# download: reads up to 1.4 GB of parquet through HTTP ranges
docker run --rm -v "${PWD}/local/data/enterprise-rag-500:/out" -v "${PWD}/local/scripts:/s:ro" python:3.12-slim sh -c "pip install -q pyarrow fsspec aiohttp && python -u /s/fetch_enterprise_rag.py --all --distractors 5000"
# upload and ingestion (hours; --timeout in seconds; if the wait stops, ingestion carries on)
./local/scripts/coa-py.sh --data enterprise-rag-500 register_documents.py --namespace enterprise-rag-500 --source EnterpriseRAG-Bench-500 --timeout 172800
# evaluation, resumable: --limit N for a trial, --rejudge to judge again without asking Serve,
# --loaded-only <source> to evaluate mid-ingestion only the questions whose documents are loaded,
# --traces to save Serve's trace, exact tokens and retrieved chunks to eval/<label>-traces.jsonl,
# --only-misses <label> to ask only the questions that run got wrong
./local/scripts/coa-py.sh --data enterprise-rag-500 eval_enterprise_rag.py --namespace enterprise-rag-500 --label <run>
```

[eval_enterprise_rag.py](scripts/eval_enterprise_rag.py) scores each question three ways:

- **Retrieval:** whether any of its reference documents is among the top 8 chunks of `kbSearch`.
- **Citation:** whether the tier 3 answer cites the reference document.
- **Facts:** a judge model marks which of the benchmark's `answer_facts` the answer covers. By default it is the local model without reasoning, through the gateway's `bulk` profile. A question is correct if it covers all its facts.

`info_not_found` questions have a single fact: saying the corpus does not have the answer. The judge's
verdict is stored with the answer. Since the judge is another model, review a sample by hand.

**Judging with Claude.** [judge_claude.py](scripts/judge_claude.py) judges a saved run with Claude
through the Claude Code CLI on the host (`claude -p`, your own Claude session):
`python local/scripts/judge_claude.py --label <run>`.

**Comparing changes.** [make_split.py](scripts/make_split.py) splits the 500 questions by kind into a
tuning half (train) and a held-out half (test) in `data/enterprise-rag-500/splits.json`; `--split train`
asks only the first. Choose changes by reading train traces only, change one thing per run, and keep it
only if train and test both improve by more than a repeat run with no change does. The method follows
[Automating eval design and hillclimbing](https://claude.dev/blog/automating-eval-design-and-hillclimbing/).

**Progress page.** [progress_ui.py](scripts/progress_ui.py) serves ingestion and evaluation progress at
<http://localhost:8096>: documents processed out of 5,723, completed sources, speed and estimated end
time, the current source, the telemetry of an OpenAI-compatible model server, and a table of the 58
batches. It warns when a source has not moved for 10 minutes, when none is ingesting and documents are
missing, or when the model server does not answer. It reads COA's API every 15 s without changing
anything and keeps its history in `local/data/enterprise-rag-500/progress/`.

```bash
./local/scripts/coa-py.sh --data enterprise-rag-500 --env PROGRESS_STATE=/data/progress --detach coa-erag-progress --port 8096 progress_ui.py
```

The **Machines** section shows each container's state, CPU, memory and network, and the host's GPU,
VRAM, CPU and RAM over the last 30 minutes. The container has neither the Docker socket nor the GPU, so
those figures come from [host_metrics.py](scripts/host_metrics.py), which runs on the host every 5 s
(Python, plus `psutil` for host CPU and RAM) and writes `progress/machines.json`:
`python local/scripts/host_metrics.py`.

**Tuning for local models** (not needed with Claude): a 64k context in `bedrock-gateway/routes.yaml` and
20 s for Serve's router (`COA_KWDEFAULTS` in the compose file, applied by
`launcher/pyhooks/sitecustomize.py`).

**Tuning for Neo4j:** graphrag-toolkit looks nodes up by id without a label, which is direct on Neptune
but scans the whole database on Neo4j, so ingestion slows down as the graph grows. The `doc-kg-build`
container adds the labels when the code is imported (`COA_SOURCE_PATCHES=neo4j-entity-labels`, defined
in `launcher/pyhooks/source_patches.py`), and `router/opencypher.py` creates an index on `search_str`
for the entity labels.

## Claude Code plugin

In Claude Code, from the repository root:

```
/plugin marketplace add ./local/claude-plugin
/plugin install coa-local@coa-local
```

It brings the `coa-local-stack` skill (operating the stack), the `coa-workflows` skill (COA's workflow
rules), the `coa-local` MCP server (`http://localhost:8095/mcp`) with the 106 workflow-agent tools, and
the `coa-serve` MCP server (`http://localhost:8095/serve/mcp`) with COA's 15 query tools (`query`,
`translate_sparql`, `describe_schema`, metrics…). Restart the Claude Code session after installing it,
with the stack running.

## Tests

```bash
# Gateway unit tests (real boto3 against mocked backends)
docker run --rm -v "${PWD}/local/bedrock-gateway:/src" -w /src python:3.12-slim sh -c "pip install -q -r requirements.txt boto3 pytest && python -m pytest -q tests"
# Floci: the AWS APIs COA uses
docker run --rm --network coa-local_default -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1 -e AWS_ENDPOINT_URL=http://floci:4566 -v "${PWD}/local/scripts:/s:ro" python:3.12-slim sh -c "pip install -q boto3 && python /s/smoke_floci.py"
# Gateway against the real models
docker run --rm --network coa-local_default -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1 -e AWS_ENDPOINT_URL_BEDROCK_RUNTIME=http://bedrock-gateway:8080 -v "${PWD}/local/scripts:/s:ro" python:3.12-slim sh -c "pip install -q boto3 && python /s/smoke_gateway.py"
# Cloud profile gateway (Claude Code backend and CPU embeddings)
docker run --rm --network coa-local_default -v "${PWD}/local/scripts:/s:ro" python:3.12-slim sh -c "pip install -q boto3 && python /s/smoke_cloud_gateway.py http://bedrock-gateway:8080"
# MCP server with a real MCP client
docker run --rm --network coa-local_default -v "${PWD}/local/scripts:/scripts:ro" --entrypoint python coa-local-coa-mcp /scripts/smoke_mcp.py
# End to end: control plane (login, Cedar, namespaces, grants, deletion pipeline)
./local/scripts/coa-py.sh e2e_api.py
# Sources (register, scan, review, approve, delete); needs Pagila loaded
./local/scripts/coa-py.sh e2e_sources.py
# Ontologies (engine, Neptune, deployment, S3, events, VKG, SQL on Pagila); needs the Pagila ontology deployed
./local/scripts/coa-py.sh e2e_ontology.py
# Serve and MCP (AgentCore front, Neptune dialect, questions over web, REST, TLS and MCP checked against Postgres)
./local/scripts/coa-py.sh e2e_serve.py
# Documents (openCypher, kbSearch recall, tier 3, MCP, REST); needs EnterpriseRAG-Bench ingested
./local/scripts/coa-py.sh --data enterprise-rag e2e_documents.py
# Metrics and rules (metric API, tier 1 against Postgres, MCP, rules, SHACL in Serve); needs register_metrics.py and register_rules.py
./local/scripts/coa-py.sh e2e_metrics.py
# IFRS 9 (data, sources, FIBO grounding and the questions in data/ifrs9/questions.jsonl; --kinds metric rule ... for a subset)
./local/scripts/coa-py.sh --data ifrs9 e2e_ifrs9.py
```
