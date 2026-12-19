# Evaluation Sets

This directory contains evaluation sets for testing FinSavant's multi-agent behaviour using `adk eval`.

## Running Evaluations

```bash
# Run default FinOps scenarios evalset (with detailed per-case output)
make eval

# Run a specific evalset
make eval EVALSET=tests/eval/evalsets/finops_scenarios.evalset.json

# Run a single eval case (ADK colon-suffix selector)
make eval EVALSET=tests/eval/evalsets/finops_scenarios.evalset.json:spend_30d_and_forecast

# Run all evalsets
make eval-all
```

> **Note:** `make eval` invokes `adk eval` against the eval-only shim [`tests/eval/finops_eval_agent/__init__.py`](../finops_eval_agent/__init__.py), which exposes `finops_agent.agent.root_agent` without altering production `agent/finops_agent/__init__.py`.

## Included Evalsets

- **`finops_scenarios.evalset.json`**: Default FinOps suite covering all 5 specialist subagents (`billing_explorer`, `root_cause_analyst`, `infrastructure_auditor`, `cloud_advisor`, `knowledge_assistant`) plus a selective-routing check (`selective_routing_no_fanout`). Uses `"user_id": "test_user"` so [`project_discovery.py`](../../../agent/finops_agent/app_utils/project_discovery.py) maps to `LOCAL_DEVELOPER_EMAIL` from your `.env`.
- **`basic.evalset.json`**: Original scaffold smoke-test evalset retained for reference.

## Evaluation Metrics

Configured in [`tests/eval/eval_config.json`](../eval_config.json):

- **`rubric_based_tool_use_quality_v1`** (`threshold: 0.8`, judge: `gemini-helium`): Evaluates subagent delegation and tool selection using per-case `TOOL_USE_QUALITY` rubrics without brittle exact-dict `args` matching (required because `mode="task"` subagents take free-text `request` prompts).
- **`rubric_based_final_response_quality_v1`** (`threshold: 0.8`, judge: `gemini-helium`): Evaluates final response quality, FinOps grounding, latency disclosure, citations, concise Markdown structure, and `json+a2ui` block preservation.

## Adding Custom Eval Cases

1. Add a new entry to `finops_scenarios.evalset.json` (or copy it to a new `*.evalset.json` file).
2. Set `"app_name": "finops_eval_agent"` and `"user_id": "test_user"` inside `session_input`.
3. Define case-specific `rubrics` with unique `rubric_id` values (never duplicate an ID from `eval_config.json`) and `"type"` set to `"TOOL_USE_QUALITY"` or `"FINAL_RESPONSE_QUALITY"`.
4. Avoid hardcoding personal emails, credentials, or GCP project IDs in tracked eval files.
5. Run `make eval EVALSET=tests/eval/evalsets/<file>.evalset.json`.

See [docs/testing.md](../../../docs/testing.md) and [docs/RUBRIC.md](../../../docs/RUBRIC.md) for the broader testing and 3-tier rubric verification strategy.
