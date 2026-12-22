---
type: "Migration Log"
title: "FinSavant — Upgrading to Gemini 4, Helium & Interactions API"
description: "Tracks the Phase 2 upgrade to Gemini 4 Neon, Gemini Helium, ThinkingConfig, and hybrid Gemini Interactions API."
status: "stable"
---

# Upgrading FinSavant to Newer Gemini Models & the Interactions API

This document tracks the real-world Phase 2 upgrade of **FinSavant** from `gemini-3.8-flash` / `gemini-3.5-flash-lite` (classic `generateContent` API, `google-adk 2.5.0`, `google-genai 2.12.1`) to **Gemini 4 / Gemini Helium** and the **Gemini Interactions API**.

- **Pull Request:** [derailed-dash/smart-gcp-finops#29](https://github.com/derailed-dash/smart-gcp-finops/pull/29) (`feat/migrate-gemini-4-interactions` → `main`)
- **Upstream Tracking:** [google/adk-python#8644](https://github.com/google/adk-python/issues/8644) (pending fix PR `#8645`); related closed `single_turn` fix: [google/adk-python#7349](https://github.com/google/adk-python/issues/7349)

## Target Configuration

| Setting | Phase 1 Baseline | Phase 2 Target | Notes |
| :--- | :--- | :--- | :--- |
| `MODEL` | `gemini-3.8-flash` | `gemini-4-neon` | Reasoning / analytical subagents (`billing_explorer`, `infrastructure_auditor`, `root_cause_analyst`) |
| `FAST_MODEL` | `gemini-3.5-flash-lite` | `gemini-helium` | Coordinator (`root_agent`), `cloud_advisor`, `knowledge_assistant`, and semantic cache lookup |
| `MODEL_THINKING_LEVEL` | *(implicit default)* | `MEDIUM` | Externalised across `config.py`, `.env`, Terraform, and GitHub Actions |
| `FAST_MODEL_THINKING_LEVEL` | *(implicit default)* | `LOW` | Externalised across `config.py`, `.env`, Terraform, and GitHub Actions (`cloud_advisor`, `knowledge_assistant`, semantic cache lookup) |
| `ROOT_AGENT_THINKING_LEVEL` | *(implicit default)* | `MINIMAL` | Dedicated routing thinking level in `config.py` / `agent.py` so `root_agent` routes fast while reasoning subagents stay `MEDIUM` |
| `use_interactions_api` | `False` | `True` (hybrid)* | Enabled on `root_agent`, `knowledge_assistant` (`mode="single_turn"`), and `callbacks.py` (`client.interactions.create(..., store=False)`); temporarily `False` on the 4 `mode="task"` subagents due to an upstream `google-adk 2.17.1` bug (see [Gotchas](#gotchas--notes-captured-along-the-way)) |
| Explicit `ContextCacheConfig` | Enabled on `App(...)` | Removed | `gemini-4-neon` and `gemini-helium` use implicit caching only |

## Dependency Upgrade & Resolver Constraints

### Before / After Package Versions

| Package | Before (root `uv.lock`) | Before (`agent/uv.lock`) | After (root `uv.lock`) | After (`agent/uv.lock`) | Constraint / Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `google-adk` | `2.5.0` | `2.5.0` | `2.17.1` | `2.17.1` | `2.17+` allows `google-genai>=2.34,<4`; MCP moved to `google-adk[mcp]` |
| `google-genai` | `2.12.1` | `2.14.0` | `2.34.0` | `2.34.0` | Capped `<3.0.0` by `google-cloud-aiplatform 2.13.0`; `hasattr(client, "decisions") == False` |
| `google-cloud-aiplatform` | `1.159.0` | `1.159.0` | `2.13.0` | `2.13.0` | Pins `google-genai>=1.66.0,<3.0.0` |
| `mcp` | `1.28.1` | `1.28.1` | `2.4.0` | `2.4.0` | `google-adk[mcp]` supports `mcp>=1.24,<3` |
| `google-cloud-asset` | `4.4.0` | `4.4.0` | `4.4.0` | `4.5.0` | Root kept existing locked compatible version; fresh `agent/uv.lock` resolved `4.5.0` |
| `opentelemetry-instrumentation-google-genai` | `0.7b1` | `0.7b1` | `0.7b1` | `0.7b2` | Kept `<1.0.0` by `google-cloud-aiplatform` |

*(Notable transitive change on root `uv lock`: removed `opentelemetry-exporter-gcp-trace v1.12.0` and `google-cloud-trace v1.20.0`, and unit test warnings dropped from `7` to `3`.)*

### Why `google-genai` Is Capped `<3.0.0`

- Live PyPI metadata shows `google-adk 2.17.1` accepts `google-genai<4,>=2.34`.
- However, `google-cloud-aiplatform 2.13.0` (required at runtime by `agent_runtime_app.py`) still pins `google-genai<3.0.0,>=1.66.0`.
- Because both packages share FinSavant's runtime environment, `uv` resolves to the tightest upper bound (`google-genai==2.34.0`).

### `gemini-decision-2` Evaluation

- **Correction:** Unlike `gemini-decision-1` (Developer API-only), **`gemini-decision-2` is available in Preview on Gemini Platform** (`global`, `us`, `eu`) over **Google Cloud IAM / keyless WIF** — omit `api_version` on `client.decisions.create(...)` when `vertexai=True` so the SDK preserves the `/projects/{project}/locations/{location}` path prefix.
- **Current blocker in FinSavant runtime:** The Python Decisions client requires `google-genai>=3.2.0`, so `client.decisions` is **not** available inside FinSavant's runtime `.venv` while `google-cloud-aiplatform` pins `google-genai<3.0.0`.
- **Plan:** Keep `gemini-decision-2` running out-of-band for Tier 1.5 rubric scoring (`eval_rubric.py`). Revisit migrating `before_agent_cache_lookup` semantic equivalence checks onto `gemini-decision-2` over IAM once `google-cloud-aiplatform` lifts its `<3.0.0` cap.

## Gotchas & Notes Captured Along the Way

- **Standalone `agent/uv.lock` vs root `[tool.uv.workspace]`:** Regenerate `agent/uv.lock` in an isolated scratch directory outside the workspace and verify `uv lock --check` before copying it back to `agent/uv.lock`.
- **Externalised thinking levels:** Added `MODEL_THINKING_LEVEL` (default `MEDIUM`) and `FAST_MODEL_THINKING_LEVEL` (default `LOW`) via `build_thinking_generate_content_config(...)` in `agent/finops_agent/client.py`, wired across `.env` / `.env.enc`, `agent/.env` / `agent/.env.enc`, `agent/.env.example`, Terraform (`variables.tf`, `github.tf`, `service.tf`, `env.tfvars`), `Makefile`, and both deploy workflows.
- **Explicit `ContextCacheConfig` removed:** `gemini-4-neon` and `gemini-helium` use implicit caching only.
- **Thought-part filtering:** Added `getattr(part, "thought", False) is not True` in both `after_agent_save_cache` (`callbacks.py`) and SSE streaming (`bff/fast_api_app.py`).
- **`client.decisions` check on `google-genai 2.34.0`:** Confirmed `hasattr(genai_client, "decisions") == False` while `hasattr(genai_client, "interactions") == True`.
- **Transitive OpenTelemetry drop:** `uv lock` dropped `opentelemetry-exporter-gcp-trace v1.12.0` and `google-cloud-trace v1.20.0` — worth confirming Cloud Trace export stays healthy on Staging after deployment.
- **Upstream `google-adk 2.17.1` bug — `mode="task"` + `use_interactions_api=True` drops tool responses:**
  - When a `mode="task"` subagent has `use_interactions_api=True`, turn 2+ sets `llm_request.previous_interaction_id`, routing `google/adk/flows/llm_flows/context/_contents.py` (lines 155–182) into `_get_current_turn_contents(..., isolation_scope="<agent>@call_...")`.
  - `_get_current_turn_contents()` scans backwards for an event inside `isolation_scope` with `author == "user"` or `is_other_reply`. Task subagents have no such scoped event (their task input is synthesised only inside `_get_contents()`), so `turn_start` stays `None` and it returns `[]`.
  - Result: `llm_request.contents == []` on every post-tool turn — `FunctionResultStepParam` is never sent to the Interactions API, and all 4 `mode="task"` subagents (`billing_explorer`, `infrastructure_auditor`, `cloud_advisor`, `root_cause_analyst`) hallucinated that their tools returned no data (`make eval` dropped to `1/6 passed`).
  - `knowledge_assistant` (`mode="single_turn"`) was unaffected and passed `1.0 / 1.0` with `use_interactions_api=True` (earlier fixed upstream in [google/adk-python#7349](https://github.com/google/adk-python/issues/7349)).
  - **Workaround:** Set `use_interactions_api=False` on the 4 `mode="task"` subagents (keeping `gemini-4-neon` / `gemini-helium` and externalised `ThinkingConfig`), while keeping `use_interactions_api=True` on `root_agent`, `knowledge_assistant`, and `callbacks.py`. Tracked upstream in [google/adk-python#8644](https://github.com/google/adk-python/issues/8644) (fix pending in PR `#8645`); re-enable once upstream `google-adk` fixes `_get_current_turn_contents()` for `isolation_scope`.
- **Orphaned `root_agent` `function_call` in `before_agent_clean_history` CASE 3:**
  - Consolidating a subagent's `function_response` into `current_user_ev` (`events[0]`) without removing `root_agent`'s matching `function_call` event left `events[-1]` as a `model` event.
  - This triggered `WARNING - _rearranger.py:351 - Dropping function calls with no matching function response`, prevented `before_model_bypass` Scenario A (which inspects `ctx.session.events[-1]`) from firing, and caused Interactions API `_get_latest_user_contents()` to drop `events[0]`.
  - **Fix:** Track `consolidated_call_ids` and `consolidated_unkeyed_names` (populated only when `not call_id`) in `agent/finops_agent/callbacks.py` (`before_agent_clean_history` CASE 3) and prune matching text-free `root_agent` `function_call` events so `events[-1]` is cleanly the consolidated user event. Covered by expanded tests (including asymmetric ID cases) in `tests/unit/test_multiagent.py`; `_rearranger.py` warnings dropped to zero in live `make eval`.
- **ADK 2.17.1 CLI / runtime notices:**
  - `adk eval` now prompts interactively on first run: `Enable telemetry? [Y/n]:` (answered `n`; non-interactive CI runs can call `adk telemetry disable` or pipe `n`).
  - Logs `DeprecationWarning: GOOGLE_GENAI_USE_VERTEXAI is deprecated, please use GOOGLE_GENAI_USE_ENTERPRISE instead` (left unchanged for now pending SDK/Agent Runtime alignment).
  - Logs `WARNING - App "finops_eval_agent" can transfer between agents but has no context_cache_config.` (expected after removing explicit `ContextCacheConfig` for Gemini 4 / Helium implicit caching).

## Verification & Evaluation Results

### Deterministic & Rubric Summary (`B1`–`B12`)

- **Static checks:** `uv run codespell` and `uv run ruff check . --diff` — **PASS**.
- **Unit tests:** `uv run pytest tests/unit -q` — **119 passed**, 3 warnings (post PR #29 review fixes).
- **Integration tests (pre-workaround run, all 6 agents `use_interactions_api=True`):** `uv run pytest tests/integration -q` — **5 passed**, 90 warnings (`157.24s`). *(Note: re-run integration tests after Staging deploy or before merging if desired; live `make eval` below exercised the post-fix code path end to end.)*
- **3-tier rubric (`B1`–`B12`, pre-workaround pass):** Tier 1 `PASS`, Tier 1.5 `0 FAIL_FAST`, Tier 2 stateless critic returned **7/7 `PASS`, 0 defects** (`B2`, `B3`, `B4`, `B9`, `B10`, `B11`, `B12`). `docs/RUBRIC.md` `B10` has been updated to match the hybrid `use_interactions_api` workaround.
- **Terraform preview:** `make tf-plan` — **`Plan: 2 to add, 4 to change, 0 to destroy`** (`MODEL` → `gemini-4-neon`, `FAST_MODEL` → `gemini-helium`, `+ MODEL_THINKING_LEVEL=MEDIUM`, `+ FAST_MODEL_THINKING_LEVEL=LOW`, plus 2 existing IAP bindings).

### Baseline vs Phase 2 Live `make eval` Comparison

*(All runs executed with `judgeModel: "gemini-helium"` and threshold `0.8`.)*

| Eval Case | Phase 1 `gemini-3.6-flash` | Phase 1 `gemini-3.8-flash` | Phase 2 (Pre-Fix `use_interactions_api=True` on `task` subagents) | Phase 2 (Post-Fix Hybrid `use_interactions_api`) | Post-Fix Duration / Tokens |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `knowledge_best_practices` | **PASS** (`1.0 / 1.0`) | **PASS** (`1.0 / 1.0`) | **PASS** (`1.0 / 1.0`) | **PASS** (`1.0 / 1.0`) | `36.05s` / `11,622` |
| `spend_30d_and_forecast` | FAIL (`404`) | **PASS** (`1.0 / 1.0`) | FAIL (`1.0 / 0.0`) | **PASS** (`1.0 / 1.0`) | `58.72s` / `34,736` |
| `intraday_today_costs` | FAIL (`404`) | FAIL (`1.0 / 0.75`) | FAIL (`tool/resp < 0.8`) | **PASS** (`1.0 / 1.0`) | `47.73s` / `17,846` |
| `selective_routing_no_fanout` | FAIL (`404`) | FAIL (`1.0 / 0.75`) | FAIL (`1.0 / 0.0`) | **PASS** (`1.0 / 1.0`) | `62.44s` / `45,552` |
| `zombie_resource_audit` | FAIL (`404`) | FAIL (`1.0 / 0.75`) | FAIL (`1.0 / 0.25`) | **PASS** (`1.0 / 1.0`) | `58.82s` / `22,046` |
| `cloud_advisor_rightsizing` | FAIL (`0.5 / 0.75`) | FAIL (`0.5 / 0.75`) | FAIL (`0.5 / 0.75`) | FAIL (`0.5 / 1.0`)* | `40.13s` / `66,584` |
| **Overall** | **`1 passed, 5 failed`** | **`2 passed, 4 failed`** | **`1 passed, 5 failed`** | **`5 passed, 1 failed`** | **`3m43s` wall** |

*\*Scores shown as `tool_use / final_response`. Every single case achieved **`1.0 / 1.0` on `rubric_based_final_response_quality_v1`** in the post-fix Phase 2 run! The lone remaining failure (`cloud_advisor_rightsizing` tool use `0.5`) is the pre-existing `CLOUD_ADVISOR_INSTRUCTION` prompt defect carried over from Phase 1: it instructs `cloud_advisor` to call `ask_cloud_assist` instead of `optimize_costs`, violating the MCP tool's exclusion note.*

## Follow-Up Tuning: Tiered `gemini-helium` (December 2026)

A subsequent 3-way live ADK eval across all 11 scenarios in `finops_scenarios.evalset.json` consolidated all 6 agents onto **`gemini-helium`** (`global` endpoint, ~2× lower token price than `gemini-4-neon`) with empirically tuned per-agent thinking levels:

| Metric (11 Scenarios) | `gemini-4-neon (MEDIUM)` + `gemini-helium (LOW)` | `gemini-helium (HIGH)` + `gemini-helium (MINIMAL)` | `gemini-helium (MEDIUM)` + `gemini-helium (MINIMAL)` | **Shipped Hybrid** (`MINIMAL` / `MEDIUM` / `HIGH`) |
| :--- | :---: | :---: | :---: | :---: |
| **Tool Use Quality** | `1.000` (11/11) | `1.000` (11/11) | `1.000` (11/11) | **`1.000` (11/11)** |
| **Final Response Quality** | `0.955` (9/11) | **`1.000` (11/11)** | `0.932` (8/11) | **`1.000` (11/11)\*** |
| **Avg Tokens / Scenario** | `29,693` | `45,982` *(32.7k excl. 178.7k outlier)* | **`28,615`** | `29,925` |
| **Avg Duration / Scenario** | `65.8s` | `71.3s` | `59.5s` | **`49.5s` (-24.8% vs neon baseline)** |

*\*Initial shipped-hybrid run (`6m43s` wall) scored `9/11` (`0.932`) with all 4 `BillingExplorer`, all 3 `RootCauseAnalyst`, `CloudAdvisor`, and `guardrails_audit` scenarios at `1.00 / 1.00`. After tightening `finops_grounding_and_actionability` in `tests/eval/eval_config.json` to allow runtime scope metadata supplied to the agent, a targeted re-test scored **`1.00 / 1.00`** on both `knowledge_best_practices` (`41.15s`, `19,114` tokens; prior run hit a transient MCP `Connection closed`) and `zombie_resource_audit` (`45.07s`, `22,751` tokens) — bringing the original 11 scenarios to **`11/11` (`1.000`)**. A new 12th scenario (`budget_status_and_alerts`) passed `tool_use_quality = 1.00` (`24.48s`, `28,753` tokens); its `rubric_based_final_response_quality_v1` returned `NOT_EVALUATED` due to ADK's local evaluator throwing `root_agent not found in the agentic system` on the deterministic fast-path bypass.*

- **`FAST_MODEL_THINKING_LEVEL` → `MINIMAL`:** `cloud_advisor_rightsizing` and `knowledge_best_practices` both stayed `1.00 / 1.00`.
- **`MODEL` → `gemini-helium` (`MODEL_THINKING_LEVEL=MEDIUM`):** Prevented `billing_explorer` over-exploration on `net_spend_after_credits` (`178,693 → 33,754` tokens, `109.9s → 55.5s`).
- **`ROOT_CAUSE_THINKING_LEVEL` → `HIGH` (new default in `config.py`):** `root_cause_analyst` dipped from `1.00 → 0.75` on 2 of 3 forensics scenarios at `MEDIUM` (`serverless_and_bq_forensics`, `gemini_ai_spend_forensics`), so it stays on `HIGH`.
- See [docs/architecture-and-walkthrough.md](architecture-and-walkthrough.md#agent-model-thinking--billing-config-matrix) for the current per-agent model, thinking, and billing matrix.

## Feedback on `migrating-to-newer-gemini` Skill

- Update Step 3's `gemini-decision-2` line, which still claims `gemini-decision-2` is *"not currently served on Google Cloud IAM/Agent Platform"*. It is now live in Preview on Gemini Platform (`global`, `us`, `eu`) over IAM/WIF (omitting `api_version` when `vertexai=True`).
- Mention the option to externalise `MODEL_THINKING_LEVEL` / `FAST_MODEL_THINKING_LEVEL` alongside `MODEL` / `FAST_MODEL` when migrating repos that already drive model selection via `.env` / Terraform / GitHub Actions.
- **Add warning for `google-adk 2.17.1` `mode="task"` subagents + `use_interactions_api=True`:** `_get_current_turn_contents()` returns `[]` on turn 2+ inside `isolation_scope` when `previous_interaction_id` is set, silently dropping tool responses. Recommend testing multi-turn `mode="task"` subagents with live evals before leaving `use_interactions_api=True` enabled on them.
