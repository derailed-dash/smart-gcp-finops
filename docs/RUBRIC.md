# FinSavant Verification Rubric (`B1`–`B12`)

This rubric defines the falsifiable binary assertions used by the `tiered-rubric-loop` verification funnel:

- **Tier 1 (Deterministic):** Local linters, type-checking, and unit tests (`make lint`, `pytest tests/unit`).
- **Tier 1.5 (Calibrated Probabilistic):** `gemini-decision-2` via `eval_rubric.py` (out-of-band `uv` environment; works even while FinSavant's runtime `.venv` is constrained to `google-genai < 3`).
- **Tier 2 (Stateless Semantic Critic):** Fresh, read-only reviewer subagent for `[arch]` assertions and any Tier 1.5 grey-zone escalations.

| ID | Falsifiable Condition | Verification Target |
| :--- | :--- | :--- |
| `B1 [det]` | Static checks (`codespell`, `ruff`, `ty`) and unit tests (`pytest tests/unit`) exit `0` | `make lint`, `pytest tests/unit` |
| `B2 [arch]` | Authentication and project-scoping guardrails in `agent/finops_agent/`, `bff/`, and `tests/` block unauthenticated or zero-project users (including on cache hits and session retries) and never hardcode personal emails, secrets, or GCP project IDs in `agent/finops_agent/`, `bff/`, or `tests/` | `agent/finops_agent/callbacks.py`, `agent/finops_agent/agent.py`, `agent/finops_agent/app_utils/project_discovery.py`, `bff/fast_api_app.py`, `tests/unit/test_defensive_plugin.py`, `tests/unit/test_fast_api_app.py`, `tests/unit/test_dashboard_data.py`, `tests/unit/test_project_discovery.py`, `tests/unit/test_tools.py` |
| `B3 [arch]` | Multi-agent routing keeps domain tools isolated to the 5 specialist subagents (`billing_explorer`, `infrastructure_auditor`, `cloud_advisor`, `knowledge_assistant`, `root_cause_analyst`) and preserves `json+a2ui` payloads verbatim | `agent/finops_agent/agent.py`, `agent/finops_agent/agents/billing_explorer_agent.py`, `agent/finops_agent/agents/infrastructure_auditor_agent.py`, `tests/unit/test_multiagent.py` |
| `B4 [arch]` | Semantic cache lookup and defensive tool-error / tool-limit hooks degrade gracefully without crashing the ADK runner | `agent/finops_agent/callbacks.py`, `tests/unit/test_semantic_cache.py`, `tests/unit/test_defensive_plugin.py` |
| `B5` | `tests/eval/evalsets/finops_scenarios.evalset.json` covers all 5 specialist subagents (including a selective-routing check with no unnecessary fan-out) using `user_id="test_user"` and `app_name="finops_eval_agent"`, with per-case `TOOL_USE_QUALITY` and `FINAL_RESPONSE_QUALITY` rubrics and no hardcoded GCP project IDs or personal emails | `tests/eval/evalsets/finops_scenarios.evalset.json` |
| `B6` | `tests/eval/eval_config.json` configures `rubric_based_tool_use_quality_v1` and `rubric_based_final_response_quality_v1` with a current GA judge model (`gemini-helium`) | `tests/eval/eval_config.json` |
| `B7a` | `tests/eval/finops_eval_agent/__init__.py` exposes `finops_agent.agent` without altering production `agent/finops_agent/__init__.py`, and `Makefile` `eval` target runs with `AGENT_RUNTIME_ID=""` pointing to `tests/eval/finops_eval_agent` defaulting to `tests/eval/evalsets/finops_scenarios.evalset.json` | `tests/eval/finops_eval_agent/__init__.py`, `agent/finops_agent/__init__.py`, `Makefile` |
| `B7b [docs]` | `tests/eval/evalsets/README.md` and `docs/testing.md` document how to run FinOps ADK evals and the 3-tier rubric | `tests/eval/evalsets/README.md`, `docs/testing.md` |
| `B8 [docs]` | Core project documentation (`README.md`, `TODO.md`, `docs/architecture-and-walkthrough.md`, `GEMINI.md`) is synchronised with the 3-tier rubric, FinOps evals, and hardened auth/caching/tool-limit behaviour | `README.md`, `TODO.md`, `docs/architecture-and-walkthrough.md`, `GEMINI.md` |
| `B9` | Both `pyproject.toml` and `agent/pyproject.toml` declare `google-adk[a2a,mcp]>=2.17.1`, `google-genai>=2.34.0,<3.0.0`, `google-cloud-aiplatform>=2.13.0`, and `mcp>=2.4.0`, and standalone `agent/uv.lock` matches `agent/pyproject.toml` | `pyproject.toml`, `agent/pyproject.toml`, `agent/uv.lock` |
| `B10 [arch]` | `root_agent` and `knowledge_assistant` (`mode="single_turn"`) use `use_interactions_api=True` while the 4 `mode="task"` subagents temporarily use `use_interactions_api=False` (workaround for upstream `google-adk 2.17.1` `_get_current_turn_contents` + `isolation_scope` bug dropping tool results on turn 2+), all 6 agents attach externalised `ThinkingConfig` via `generate_content_config` on `Agent(...)`, explicit `ContextCacheConfig` is removed from `App(...)`, and `callbacks.py` uses stateless `client.interactions.create(..., store=False)` | `agent/finops_agent/agent.py`, `agent/finops_agent/agents/billing_explorer_agent.py`, `agent/finops_agent/agents/infrastructure_auditor_agent.py`, `agent/finops_agent/agents/cloud_advisor_agent.py`, `agent/finops_agent/agents/root_cause_analyst_agent.py`, `agent/finops_agent/agents/knowledge_assistant_agent.py`, `agent/finops_agent/client.py`, `agent/finops_agent/config.py`, `agent/finops_agent/callbacks.py`, `tests/unit/test_multiagent.py`, `tests/unit/test_semantic_cache.py` |
| `B11 [arch]` | Thought parts (`getattr(part, "thought", False) is True`) are filtered out of both cached responses (`callbacks.py`) and SSE streaming (`bff/fast_api_app.py`) | `agent/finops_agent/callbacks.py`, `bff/fast_api_app.py`, `tests/unit/test_semantic_cache.py` |
| `B12 [docs]` | `MODEL` (`gemini-4-neon`), `FAST_MODEL` (`gemini-helium`), `MODEL_THINKING_LEVEL` (`MEDIUM`), and `FAST_MODEL_THINKING_LEVEL` (`LOW`) are synchronised across config, Terraform, CI workflows, `Makefile`, `deployment/README.md`, and `docs/UPGRADING-GEMINI-AND-INTERACTIONS.md` | `agent/finops_agent/config.py`, `agent/.env.example`, `deployment/terraform/variables.tf`, `deployment/terraform/github.tf`, `deployment/terraform/service.tf`, `.github/workflows/staging.yaml`, `.github/workflows/deploy-to-prod.yaml`, `deployment/README.md`, `docs/UPGRADING-GEMINI-AND-INTERACTIONS.md` |

## Running the Rubric Loop

```bash
# Offline dry-run (checks rubric parsing, target auto-attachment, and truncation with zero API calls)
uv run --offline ~/.gemini/config/skills/tiered-rubric-loop/scripts/eval_rubric.py \
  --spec docs/RUBRIC.md --dry-run --json

# Live Tier 1.5 screening against main (requires GEMINI_API_KEY or GOOGLE_API_KEY)
uv run ~/.gemini/config/skills/tiered-rubric-loop/scripts/eval_rubric.py \
  --spec docs/RUBRIC.md --base main --json
```
