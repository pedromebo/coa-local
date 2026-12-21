# COA local

Run [aws/context-ontology-accelerator](https://github.com/aws/context-ontology-accelerator) (COA) on your own
machine, with no AWS account. AWS services are replaced by emulators and containers, and COA's model calls go
to Claude (a Claude seat through headless Claude Code, or an API key) or to local models. COA's own code is
unchanged: everything this fork adds lives in [`local/`](local/README.md).

This is an unofficial fork, not affiliated with or endorsed by AWS. Apache-2.0, like the original
([LICENSE](LICENSE), [NOTICE](NOTICE)).

## What works

The whole Scan → Model → Serve workflow, from the web app, the API and Claude Code:

- structured sources (JDBC scan, metadata enrichment, review) and documents (ingestion, knowledge graph);
- ontology induction, review and deployment (Fuseki, virtual knowledge graph with Ontop), optionally
  grounded on domain ontologies;
- natural-language questions (Serve tiers 1–3), governed metrics and SHACL data quality rules;
- COA's workflow and query tools as MCP servers, in a Claude Code plugin.

Results (December 2026): the Pagila end-to-end tests pass 73/73.

## Quick start (Docker and a Claude seat, no GPU)

Needs Docker with Compose v2 (12 GB of memory for Docker), Git, and Claude Code on the host. On Windows use
Git Bash, or the `.ps1` twin of each script in PowerShell.

```bash
git clone --branch local-v0.1.3 https://github.com/pedromebo/coa-local.git && cd coa-local
./local/scripts/init-priv.sh       # priv/.env with generated passwords (git-ignored)
docker build -f local/buildenv/codegen.Dockerfile --target out --output type=local,dest=smithy-generated .
docker build -f local/buildenv/codegen.Dockerfile --target synth-out --output type=local,dest=local/buildenv/cdk.out .
claude setup-token                 # then in priv/.env: COA_PROFILE=cloud and CLAUDE_CODE_OAUTH_TOKEN=<token>
./local/coa.sh up -d --build --wait
```

The web app is at http://localhost:8080 (use `localhost`, not `127.0.0.1`); log in with `COA_ADMIN_EMAIL` and
`COA_ADMIN_PASSWORD` from `priv/.env`. To drive COA from Claude Code:

```
/plugin marketplace add ./local/claude-plugin
/plugin install coa-local@coa-local
```

[local/README.md](local/README.md) has the rest: the local profile with a GPU and local models, services and
ports, which model answers each call, sample data, metrics
and rules, and tests. [local/ANALYSIS.md](local/ANALYSIS.md) explains each AWS substitution.

## Differences from upstream

Outside `local/`, only three files differ from aws/context-ontology-accelerator: this README (this section and
the ones above; the rest is upstream's, unchanged), `.gitignore`, and `.gitattributes` (keeps shell scripts and
Dockerfiles with LF endings when cloned on Windows).

---

*Everything below is the upstream README, unchanged.*

# ✦ Context Ontology Accelerator

An open-source semantic context layer for AWS that combines knowledge graphs, formal ontologies, and rule-based systems with modern AI — enabling agents to retrieve context, validate it against business logic, and determine correct actions.

## Architecture

The system follows a **Scan → Model → Serve** workflow:

- **Scan** — Connect data sources, discover schemas, enrich metadata, ingest unstructured documents
- **Model** — Induce and manage ontologies, define metrics, build a unified semantic graph
- **Serve** — Query via SPARQL federation (VKG), traverse the knowledge graph, serve context to AI agents via MCP

Access is governed by namespace isolation and role-based access control: namespace-scoped roles (owner, maintainer, data-steward, data-analyst) plus **platform-level roles** (`platform-admin`, `platform-viewer`) that apply across all namespaces. See the [control-plane docs](packages/control-plane/README.md) for the grants and authorization model.

## Quick Start

### Prerequisites

- Python 3.12, Node.js 24.24.0+, Docker
- [pnpm](https://pnpm.io/) (Node package manager — installed via `mise` or `npm install -g pnpm`)
- Java 17–24 (21 recommended) and Gradle (for Smithy codegen), plus Maven (for the
  Databricks connector `make deploy-dev` builds). JDK 25+ is not supported yet: the Athena
  Federation SDK the connector bundles fails its tests on it, and `make preflight` rejects it.
  **`brew install maven` also installs the newest OpenJDK and runs Maven on it** — after
  installing, check `mvn -v` and, if it shows Java 25+, point Maven at JDK 21:
  `export JAVA_HOME=$(/usr/libexec/java_home -v 21)` (`brew install --cask corretto@21` if
  you don't have it). `mise install` provides a supported JDK and Maven from `.mise.toml`.
- [uv](https://docs.astral.sh/uv/) (Python package manager)

### Setup

> **Use a release, not the tip of `main`.** We recommend starting from a tagged
> release — [github.com/aws/context-ontology-accelerator/releases](https://github.com/aws/context-ontology-accelerator/releases).
> `main` tracks ongoing development.

```bash
# Clone at the latest release tag (replace <tag> with a release from the link above)
git clone --branch <tag> https://github.com/aws/context-ontology-accelerator.git
cd context-ontology-accelerator

make setup      # install Python + CDK TypeScript dependencies
make format     # auto-format code
make lint       # check linting
make test       # run unit tests
```

**Full developer guide:** [external-docs/content/getting-started.md](external-docs/content/getting-started.md)

## Repository Structure

```
semantic-context/
├── models/              # Smithy API models (source of truth for API contracts)
├── smithy-generated/    # Auto-generated from Smithy (OpenAPI, Python interfaces, TS client)
├── infra/               # AWS CDK (TypeScript) — foundation + per-service stacks
├── packages/
│   ├── control-plane/           # Control Plane APIs
│   ├── data-layer/              # Data Layer APIs (query, retrieval, traversal)
│   ├── sources/                 # Unified data source ingestion (database + documents)
│   ├── ontology-engine/         # Ontology induction, reasoning (HermiT/ELK)
│   ├── metric-service/          # Metric authoring and resolution
│   ├── metric-graph/            # Parameterized graph (SPARQL) metrics: binding, fragment composition, export (graph sources)
│   ├── vkg/                     # Virtual Knowledge Graph (Ontop)
│   ├── mcp-server/              # MCP tools for AI agents
│   ├── mcp-proxy/               # Stdio bridge from local MCP clients to the MCP server on AgentCore Runtime
│   ├── context-manager/         # Serve layer Context Manager (query orchestration, upstream clients)
│   └── web-app/                 # React + Cloudscape frontend
├── libs/common/         # Shared Python config, logging, exceptions
├── libs/local-aws/      # Dev-only pytest plugin: integration tests with no AWS account
├── libs/ts-shared/      # Shared TypeScript interfaces and constants
├── connectors/          # Athena federation connectors: toolkit, reference connector, Databricks
├── coa-ai/skills/       # Agent skills for driving a deployed COA (control-plane)
├── coa-ai/workflow-agents/ # Self-hosted workflow-agents MCP server (Python)
├── scripts/             # CI-agnostic build/test/deploy scripts
└── external-docs/       # Published documentation (getting-started, deployment guides)
```

## Tech Stack

| Layer                  | Technology                                               |
| ---------------------- | -------------------------------------------------------- |
| Languages              | Python 3.12, TypeScript                                  |
| API Contracts          | Smithy → OpenAPI + Python interfaces + TypeScript client |
| IaC                    | AWS CDK (TypeScript)                                     |
| Frontend               | React + Cloudscape Design System                         |
| Package Management     | uv (Python), pnpm (TypeScript)                           |
| Monorepo Orchestration | Nx                                                       |
| Testing                | pytest (unit + integ)                                    |
| Linting                | ruff, mypy (strict)                                      |
| Codegen                | Smithy CLI (Java 17 + Gradle)                            |

## Contributing

This repository is published as a read-only mirror. We are not accepting pull requests at this time. You are welcome to report bugs and share feedback through GitHub Issues. See [CONTRIBUTING.md](CONTRIBUTING.md) for details including direction for Amazon employees.

## External Dependencies

This package depends on and may incorporate or retrieve a number of third-party
software packages (such as open source packages) at install-time or build-time
or run-time ("External Dependencies"). The External Dependencies are subject to
license terms that you must accept in order to use this package. If you do not
accept all of the applicable license terms, you should not use this package. We
recommend that you consult your company’s open source approval policy before
proceeding.

Provided below is a list of External Dependencies and the applicable license
identification as indicated by the documentation associated with the External
Dependencies as of Amazon's most recent review.

THIS INFORMATION IS PROVIDED FOR CONVENIENCE ONLY. AMAZON DOES NOT PROMISE THAT
THE LIST OR THE APPLICABLE TERMS AND CONDITIONS ARE COMPLETE, ACCURATE, OR
UP-TO-DATE, AND AMAZON WILL HAVE NO LIABILITY FOR ANY INACCURACIES. YOU SHOULD
CONSULT THE DOWNLOAD SITES FOR THE EXTERNAL DEPENDENCIES FOR THE MOST COMPLETE
AND UP-TO-DATE LICENSING INFORMATION.

YOUR USE OF THE EXTERNAL DEPENDENCIES IS AT YOUR SOLE RISK. IN NO EVENT WILL
AMAZON BE LIABLE FOR ANY DAMAGES, INCLUDING WITHOUT LIMITATION ANY DIRECT,
INDIRECT, CONSEQUENTIAL, SPECIAL, INCIDENTAL, OR PUNITIVE DAMAGES (INCLUDING
FOR ANY LOSS OF GOODWILL, BUSINESS INTERRUPTION, LOST PROFITS OR DATA, OR
COMPUTER FAILURE OR MALFUNCTION) ARISING FROM OR RELATING TO THE EXTERNAL
DEPENDENCIES, HOWEVER CAUSED AND REGARDLESS OF THE THEORY OF LIABILITY, EVEN
IF AMAZON HAS BEEN ADVISED OF THE POSSIBILITY OF SUCH DAMAGES. THESE LIMITATIONS
AND DISCLAIMERS APPLY EXCEPT TO THE EXTENT PROHIBITED BY APPLICABLE LAW.

| External Dependency | License | Source |
| ------------------- | ------- | ------ |
| owlready2 | LGPL-3.0 | https://pypi.org/project/owlready2/ |

## License

This project is licensed under the Apache License 2.0 — see [LICENSE](LICENSE) for details.
