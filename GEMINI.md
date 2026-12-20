# FinSavant

## Project Goals and Requirements

Refer to [docs/PRODUCT.md](docs/PRODUCT.md) for the complete Product Requirement Document containing the product vision, functional specifications, target audience, and success metrics.

## Tool Use: Skills, MCP Servers, and ADK

Use the active MCP servers and skills rather than relying on pre-training:

- **Docs MCP servers**: `google-developer-knowledge-wrapper` (or `google-cloud-developer_developer-knowledge`) for Google Cloud docs and `gemini-api_gemini-api-docs` for Gemini API / SDK docs.
- **Core active skills**:
  - `google-agents-cli-workflow`: Entrypoint for building, evaluating, deploying, and observing ADK agents.
  - `finding-google-skills`: Locate specialised Google Cloud / ADK catalog skills on demand.
  - `gemini-api-dev`: Current `google-genai` SDK patterns (Interactions API, thinking config, media, transcription).
  - `tiered-rubric-loop`: 3-tier verification gate against [docs/RUBRIC.md](docs/RUBRIC.md) (`B1`–`B14`).

## ADK + React UI Best Practices

- **Backend for Frontend (BFF)**: Use FastAPI as a thin layer to serve static React assets and provide a robust API for the ADK agent.
- **Rich UI (A2UI)**: Leverage the **Agent-to-UI (A2UI)** protocol for structured data outputs. The agent should return `application/json+a2ui` payloads for complex components like tables, charts, and cards.
- **UI Acceleration**: Use **Stitch with MCP** to rapidly build and iterate on information-dense dashboards.

## Key Internal Documentation

- [README.md](README.md) — Project README; the developer's front door
- [TODO.md](TODO.md) — High-level plan and backlog
- [docs/PRODUCT.md](docs/PRODUCT.md) — Product specification
- [docs/architecture-and-walkthrough.md](docs/architecture-and-walkthrough.md) — Main architecture and design decisions
- [docs/spec_multiagent_split.md](docs/spec_multiagent_split.md) — Technical specification for the multi-agent split
- [docs/DESIGN.md](docs/DESIGN.md) — UI design notes
- [docs/testing.md](docs/testing.md) — Test strategy, summary, and instructions
- [docs/RUBRIC.md](docs/RUBRIC.md) — Permanent 3-tier verification rubric (`B1`–`B14`) for `tiered-rubric-loop`
- [docs/JOURNEY-RUBRIC-AND-EVALS.md](docs/JOURNEY-RUBRIC-AND-EVALS.md) — Journey log, ADK eval gotchas, verification receipts, and baseline eval scores (`make eval`, [tests/eval/evalsets/finops_scenarios.evalset.json](tests/eval/evalsets/finops_scenarios.evalset.json))
- [docs/blog/README.md](docs/blog/README.md) — Planned multi-part blog series outline and notes
- [deployment/README.md](deployment/README.md) — Deployment and CI/CD documentation

## Essential Reading

| Resource | Description and Relevance |
| :--- | :--- |
| https://docs.cloud.google.com/bigquery/docs/use-bigquery-mcp | Use the BigQuery MCP server |
| https://adk.dev/integrations/bigquery/ | BigQuery tool for ADK |
| https://adk.dev/deploy/agent-runtime | ADK with Agent Runtime |
| https://adk.dev/deploy/agent-runtime/deploy/ | Deploying ADK agents to Agent Runtime |
| https://docs.cloud.google.com/asset-inventory/docs/asset-inventory-overview | Google Cloud Asset Inventory overview |
| https://docs.cloud.google.com/asset-inventory/docs/list-assets | Listing assets with Google Cloud Asset Inventory |

## Naming & Platform Notes

- Use **Gemini Platform** (or **Agent Platform** in Cloud Console / agent-building contexts), **Agent Runtime**, and **Gemini Enterprise** (for the end-user workspace app) in all documentation and prose. Do not use retired names (*Vertex AI*, *Vertex AI Agent Builder*, *Agent Engine*, or *Gemini Enterprise Agent Platform*), except when referencing literal legacy API paths, env vars (e.g. `GOOGLE_GENAI_USE_VERTEXAI`), or resource names (e.g. `reasoningEngine`).

## Operational & Deployment Gotchas

- **Standalone `agent/uv.lock` vs root `[tool.uv.workspace]`**: Root `pyproject.toml` lists `members = ["agent"]`, so `uv lock --directory agent` updates root `uv.lock` instead of `agent/uv.lock`. However, `agents-cli deploy` pre-flight and `agent/Dockerfile` (`uv sync --frozen`) require a standalone `agent/uv.lock` matching `agent/pyproject.toml`. When updating agent dependencies, regenerate `agent/uv.lock` in an isolated scratch directory (outside the workspace) and verify `uv lock --check` before copying it back.
- **Model & Env Synchronisation**: Keep `MODEL` / `FAST_MODEL` aligned across `.env.enc`, `agent/.env.enc`, and `deployment/terraform/vars/env.tfvars.enc` (plus their local untracked copies). Because Terraform is manual, run `make tf-plan` and `make tf-apply` after `env.tfvars` changes to propagate `vars.MODEL` and `vars.FAST_MODEL` to GitHub Actions before deploying.
- **Active-Project Filtering, Fail-Closed Auth & Cross-Tenant Caching**: Always union Cloud Asset Inventory `searchAllResources(..., query="state:ACTIVE")` (Org-level `roles/cloudasset.viewer`) with Cloud Resource Manager `projects.list` so the Staging/Prod app service account (which lacks Org-level `roles/browser`) does not silently drop accessible org projects. Always resolve and enforce `allowed_projects` (failing closed with HTTP `401` on missing remote IAP headers and handling tool limits gracefully via `before_tool_check_limit`) **before** checking any global in-memory cache (`_ZOMBIE_CACHE`, `_DASHBOARD_QUERY_CACHE`, `_IN_MEMORY_BQ_CACHE`, `_AGENT_QUERY_CACHE`).

## Blog

Capture significant investigations, architecture notes, and lessons learned as you go under `docs/blog/` (outline and series structure in [docs/blog/README.md](docs/blog/README.md)). Draft in Dazbo's style — subtle, practical, and experience-led.
