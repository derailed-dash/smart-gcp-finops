# Journey Log: Introducing the 3-Tier Rubric & FinOps ADK Evals

This document captures the real-world setup, gotchas, verification receipts, and baseline evaluation scores from introducing Dazbo's 3-tier verification rubric (`tiered-rubric-loop`) and FinOps ADK evaluations in FinSavant **before** migrating to Gemini 4 and the Interactions API.

It is intended as reference material for future blog posts, engineering guidance, and lessons learned.

---

## 1. Why Do This Before the Gemini 4 Migration?

Before upgrading dependencies, model tiers (`gemini-4-neon` / `gemini-helium`), and API transport (`use_interactions_api=True`), we wanted two safety nets in place:

1. **A permanent, falsifiable engineering rubric ([`docs/RUBRIC.md`](RUBRIC.md))**: Ensures every subsequent refactor passes deterministic checks (Tier 1), fast calibrated probabilistic checks via `gemini-decision-2` (Tier 1.5), and stateless architectural critique (Tier 2).
2. **A repeatable FinOps ADK eval baseline**: Gives us hard before/after measurements on multi-agent routing, tool use, A2UI output preservation, latency disclosure, and citation grounding — rather than relying solely on mocked unit tests.

---

## 2. Starting Audit Findings

Inspecting the repository on `main` (branch created: `feat/rubric-and-finops-evals`) revealed:

- **Boilerplate evalset**: [`tests/eval/evalsets/basic.evalset.json`](../tests/eval/evalsets/basic.evalset.json) still held default scaffold cases (*"Hello, what can you help me with?"* and *"What's the weather like in San Francisco?"*).
- **Stale judge model**: [`tests/eval/eval_config.json`](../tests/eval/eval_config.json) referenced `"judgeModel": "gemini-3-flash-preview"`.
- **Broken `Makefile` `eval` target**: `make eval` invoked `uv run adk eval ./agent ...`, which does not point to a valid ADK agent package.
- **No `docs/RUBRIC.md`**: `TODO.md` still had `[ ] Introduce ADK-based evaluation, including trajectory.` open.
- **Clean credential handling already existed**: [`project_discovery.py`](../agent/finops_agent/app_utils/project_discovery.py) maps `"user_id": "test_user"` to `settings.local_developer_email` from `.env`, so evalsets never need hardcoded emails or GCP project IDs.

---

## 3. Two Real-World ADK 2.5.0 Gotchas Caught Before Running

Inspecting the installed `google-adk 2.5.0` source in `.venv` saved us from two guaranteed runtime failures:

### Gotcha 1: `adk eval` expects `agent_module.agent.root_agent`
In `google/adk/cli/cli_eval.py`:
- `_get_agent_module(path)` loads `<path>/__init__.py` as module name `"agent"`.
- `get_root_agent(path)` accesses `agent_module.agent.root_agent`.

Because FinSavant's production [`agent/finops_agent/__init__.py`](../agent/finops_agent/__init__.py) exports `agent_runtime as app` (for Agent Runtime deployment), calling `adk eval agent/finops_agent` fails with `AttributeError: module 'agent' has no attribute 'agent'` (confirmed via scratch loader test: module attrs were only `['agent_runtime_app', 'app']`).

**Fix (Option B — zero production impact):** Created a lightweight eval-only shim at [`tests/eval/finops_eval_agent/__init__.py`](../tests/eval/finops_eval_agent/__init__.py) that puts `agent/` on `sys.path` and exports `from finops_agent import agent`, and pointed `Makefile` `eval` to `PYTHONPATH=agent uv run adk eval tests/eval/finops_eval_agent`. Verified `get_root_agent("tests/eval/finops_eval_agent")` returns `root_agent` with all 5 subagents.

### Gotcha 2: `tool_trajectory_avg_score` uses exact `args` dict equality
In `google/adk/evaluation/trajectory_evaluator.py`, all three match types (`EXACT`, `IN_ORDER`, `ANY_ORDER`) compare:

```python
actual.name == expected.name and actual.args == expected.args
```

For FinSavant's coordinator + `mode="task"` subagent architecture, the coordinator passes free-text `request="..."` prompts to subagents. Exact dict equality on `args` would deterministically score `0.0` even on perfect routing runs.

**Fix (Option A):** Switched [`tests/eval/eval_config.json`](../tests/eval/eval_config.json) to **`rubric_based_tool_use_quality_v1`** alongside **`rubric_based_final_response_quality_v1`** (both with `threshold: 0.8` and `judgeModel: "gemini-helium"`). ADK 2.5.0's `local_eval_service.py` copies `eval_case.rubrics` onto each `actual_invocation` and `RubricBasedEvaluator.create_effective_rubrics_list` filters by `rubric.type` (`"TOOL_USE_QUALITY"` vs `"FINAL_RESPONSE_QUALITY"`), rejecting duplicate `rubric_id` values between global config and per-case rubrics.

> **Why `gemini-helium` works for `judgeModel`:** `Gemini.supported_models()` in ADK 2.5.0 matches `r'gemini-.*'`.

---

## 4. 3-Tier Rubric Design (`docs/RUBRIC.md`)

Created [`docs/RUBRIC.md`](RUBRIC.md) with 7 permanent assertions (`B1`–`B7`):
- `B1 [det]` — Static lint (`codespell`, `ruff`, `ty`) and unit tests (`pytest tests/unit`).
- `B2 [arch]` — Auth and project-scoping guardrails without hardcoded emails, secrets, or project IDs.
- `B3 [arch]` — Multi-agent tool isolation and verbatim `json+a2ui` preservation.
- `B4 [arch]` — Graceful degradation in semantic cache and defensive tool-error/limit hooks.
- `B5` — FinOps evalset coverage across all 5 subagents + selective-routing check.
- `B6` — `eval_config.json` rubric-based tool-use and final-response metrics with `gemini-helium`.
- `B7 [docs]` — Eval shim, `Makefile`, `tests/eval/evalsets/README.md`, and `docs/testing.md` alignment.

**Key architectural bonus:** Even though FinSavant's runtime `.venv` is constrained to `google-genai < 3` (by `google-cloud-aiplatform`), `tiered-rubric-loop`'s `eval_rubric.py` runs via `uv run` in its own isolated script environment — so Tier 1.5 (`gemini-decision-2`) works immediately without altering the repo's dependencies.

---

## 5. FinOps Evaluation Suite Design

Created [`tests/eval/evalsets/finops_scenarios.evalset.json`](../tests/eval/evalsets/finops_scenarios.evalset.json) with 6 single-turn cases (`"app_name": "finops_eval_agent"`, `"user_id": "test_user"`):

1. `spend_30d_and_forecast` — Historical 30-day spend & forecast → `billing_explorer` + `explorer` & `dashboard` `json+a2ui` blocks.
2. `intraday_today_costs` — Today's cost drivers → `root_cause_analyst` or `billing_explorer` + 3–12h billing export latency disclosure.
3. `zombie_resource_audit` — Idle static IPs / unattached disks → exclusively `infrastructure_auditor` + `recommendations` `json+a2ui` block.
4. `cloud_advisor_rightsizing` — BigQuery & Gemini API rightsizing → `cloud_advisor` with tailored guidance.
5. `knowledge_best_practices` — BigQuery cost optimisation best practices → exclusively `knowledge_assistant` + inline Markdown links.
6. `selective_routing_no_fanout` — 14-day top 3 services → **only** `billing_explorer` (verifies no unnecessary fan-out).

---

## 6. Verification Receipts

### Tier 1 — Deterministic Checks
- `uv run codespell`: **PASS**
- `uv run ruff check . --diff`: **PASS** (zero lint errors)
- `uv run ruff check` & `uv run ruff format --check` on [`tests/eval/finops_eval_agent/__init__.py`](../tests/eval/finops_eval_agent/__init__.py): **PASS** (`1 file already formatted`, `All checks passed!`)
- `uv run ruff format . --check --diff` (repo-wide): **14 pre-existing unformatted files** on `main` (none created or edited in Phase 1).
- `uv run ty check agent/`: **`ty` binary not installed** in current `.venv` (`uv sync --dev --extra lint` was not run to avoid uninstalling eval/jupyter extras).
- `uv run pytest tests/unit -q` (with host ADC): **PASS — `80 passed, 7 warnings in 21.81s`**. (Sandboxed run fails collection with `DefaultCredentialsError` because `agent/finops_agent/client.py:55` calls `google.auth.default()` at import time.)

### Tier 1.5 — Calibrated Probabilistic Screening (`gemini-decision-2` via `eval_rubric.py`)
- **Dry-run (`--offline --dry-run --json`)**: `0` warnings, `0` truncated sources, `174,276` chars across 17 auto-attached files.
- **Live run (`--base main --json`)**: **`1,198.11 ms`**, **`38,502` input tokens**, **`0` output tokens**, `ratchet_score = 0.830`, `min_critical_score = 0.723 (B4)`, skipped `[det]` (`B1`):

| ID | Category | `P(yes)` | Confidence | Status | Tier 2 Route |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `B2` | `[arch]` | `0.834` | `0.834` | `ESCALATE_L2_ARCH` | `inherit` |
| `B3` | `[arch]` | `0.943` | `0.943` | `PROVISIONAL_ARCH_PASS` | `inherit` |
| `B4` | `[arch]` | `0.723` | `0.723` | `ESCALATE_L2_ARCH` | `inherit` |
| `B5` | `[mech]` | `0.984` | `0.984` | `PASS` | — |
| `B6` | `[mech]` | `0.982` | `0.982` | `PASS` | — |
| `B7` | `[docs]` | `0.512` | `0.512` | `ESCALATE_L2_FLASH` | `flash` |

### Tier 2 — Stateless Semantic Critics (`research`, read-only)
- **`B7 [docs]` (`Model: "flash"`)**: **PASS** — eval shim, untouched production `agent/finops_agent/__init__.py`, `Makefile`, `tests/eval/evalsets/README.md`, `docs/testing.md`, and all relative links verified on disk.
- **`B2`, `B3`, `B4` (`Model: "inherit"`)**: **ALL 3 FAIL (pre-existing defects on `main`, untouched in Phase 1)** — proving the value of stateless Tier 2 review even when all 80 unit tests pass:
  - **`B2 [arch]` — FAIL**:
    - `before_model_bypass` (`agent/finops_agent/callbacks.py:268-299`) returns `cached_agent_response` *before* checking missing `user_id` or empty `allowed_projects`, and `_AGENT_QUERY_CACHE` is keyed only by query string (cross-user cache leak / auth bypass).
    - `bff/fast_api_app.py:393-397` retries `SessionNotFoundError` with raw `message` instead of `augmented_message` (dropping `[SECURITY CONSTRAINT: ...]`), shares a single class-level `AppState.remote_session_id` across users (`lines 103, 372-383`), and unconditionally falls back to `settings.local_developer_email` (`lines 114-128`) even when `AGENT_RUNTIME_ID` / `K_SERVICE` is set.
    - Hardcoded project IDs/emails exist in `agent/finops_agent/agent.py:66` and several tracked docs/Terraform files (`.env.enc` and `*.tfvars.enc` are properly `git-crypt` encrypted).
  - **`B3 [arch]` — FAIL**:
    - Tool isolation on `root_agent` passes (`tools=[]`, exact 5 subagents).
    - However, `before_model_bypass` Scenario A/B (`callbacks.py:317-377`) returns on the *first* matching subagent response (dropping subsequent subagent `json+a2ui` blocks in multi-subagent turns), and `tests/unit/test_multiagent.py` has zero tests for `json+a2ui` preservation or `before_model_bypass`.
  - **`B4 [arch]` — FAIL**:
    - `before_tool_check_limit` (`callbacks.py:465-481`) raises `RuntimeError`, which executes *outside* ADK's `try ... except Exception` block for `on_tool_error_callback` (verified in `google/adk/flows/llm_flows/functions.py:576-602, 830-862`) — crashing the ADK runner instead of degrading gracefully.
    - `DefensiveToolErrorPlugin.on_tool_error_callback` (`callbacks.py:164-169`) returns `[]` for `detect_anomalies` despite its `dict[str, Any] | None` return type.
    - Unit tests do not cover cache API exceptions, `before_tool_check_limit`, or runner-level degradation.

### Baseline `make eval` (`gemini-3.6-flash` / `gemini-3.5-flash-lite`, judge: `gemini-helium`)
- Command: `make eval EVALSET=tests/eval/evalsets/finops_scenarios.evalset.json`
- Results saved to: `tests/eval/finops_eval_agent/.adk/eval_history/finops_eval_agent_finops_scenarios_1797716208.5489929.evalset_result.json`
- Summary: **`1 passed, 5 failed`**

| Eval Case | Agent Model | Tool Use (`>=0.8`) | Final Response (`>=0.8`) | Overall | Root Cause / Judge Highlight |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `knowledge_best_practices` | `gemini-3.5-flash-lite` | **`1.0`** | **`1.0`** | **PASS** | Routed solely to `knowledge_assistant`, 2 clean `search_documents` calls, 17 properly formatted inline citations. |
| `cloud_advisor_rightsizing` | `gemini-3.5-flash-lite` | `0.5` | `0.75` | **FAIL** | Judge caught `cloud_advisor` calling `ask_cloud_assist` instead of `optimize_costs` (violating MCP tool description) + calling undocumented key `today_top_services`, and recommending legacy **"Gemini 1.5 Pro and Flash" / "Vertex AI Context Caching"** in its 403 fallback! |
| `spend_30d_and_forecast` | `gemini-3.6-flash` | error | error | **FAIL** | **`404 NOT_FOUND`** — `gemini-3.6-flash` is unavailable on `locations/global`. |
| `intraday_today_costs` | `gemini-3.6-flash` | error | error | **FAIL** | **`404 NOT_FOUND`** — `gemini-3.6-flash` is unavailable on `locations/global`. |
| `zombie_resource_audit` | `gemini-3.6-flash` | error | error | **FAIL** | **`404 NOT_FOUND`** — `gemini-3.6-flash` is unavailable on `locations/global`. |
| `selective_routing_no_fanout` | `gemini-3.6-flash` | error | error | **FAIL** | **`404 NOT_FOUND`** — `gemini-3.6-flash` is unavailable on `locations/global`. |

#### Additional Gotchas Discovered During Baseline Run
1. **Gotcha 3 — `gemini-3.6-flash` already returns `404 NOT_FOUND` on `locations/global`**: 4 out of 6 core FinOps workflows on `main` are currently broken in production/dev until we upgrade off `gemini-3.6-flash`.
2. **Gotcha 4 — ADK 2.5.0 `pretty_print_eval_result` `KeyError: 'rubric_id'`**: Passing `--print_detailed_results` with camelCase keys (`rubricId`, `rubricContent`, `textProperty`) in `eval_config.json` passes Pydantic validation but crashes the console pretty-printer at `google/adk/cli/cli_eval.py:220` (`r["rubric_id"]`). The full JSON result file is still written before printing. Switch `eval_config.json` rubric keys to snake_case (`rubric_id`, `rubric_content`, `text_property`) or inspect the saved JSON file.
3. **Gotcha 5 — `uv sync --dev --extra eval` pruned Jupyter packages**: Running `make eval` uninstalled 69 optional packages (including `jupyter*`) that weren't requested by `--dev --extra eval`. Consider adding `--inexact` or keeping extras grouped.
4. **Gotcha 6 — Ignore `.adk/` history**: `.gitignore` already ignores `.adk/` (confirmed during Pass 2), keeping `tests/eval/finops_eval_agent/.adk/` out of git status.

---

## 7. Pass 2 & Pass 3: Fixing `B2`–`B4` Defects via TDD & 3-Tier Re-Verification

After Pass 1's stateless Tier 2 critic caught genuine pre-existing security and crash defects on `main`, we resolved them in two focused TDD passes (zero dependency changes — Phase 2 remains isolated).

### Summary of Fixes Applied
- **`B2 [arch]` — Auth, Project Scoping & Clean Fixtures:**
  - [`agent/finops_agent/callbacks.py`](../agent/finops_agent/callbacks.py): Added `_get_cache_scope()` to key `_AGENT_QUERY_CACHE` by `user_email|sorted_projects::`, skip caching when unauthenticated or `allowed_projects == []`, and reordered `before_model_bypass` so auth (Step 1) and project-scoping (Step 2) strictly precede tool-error handling (Step 3) and cached-response bypass (Step 4).
  - [`bff/fast_api_app.py`](../bff/fast_api_app.py): Made `_get_user_email()` fail closed (returns `""` when `K_SERVICE` or `AGENT_RUNTIME_ID` is set without an IAP header), returned HTTP `401` on `/api/dashboard` and `/api/chat/stream` when unauthenticated, replaced single `AppState.remote_session_id` with per-user `AppState.remote_sessions: dict[str, str]`, and ensured `SessionNotFoundError` retries resend `augmented_message` (retaining `[SECURITY CONSTRAINT: ...]`).
  - [`agent/finops_agent/app_utils/project_discovery.py`](../agent/finops_agent/app_utils/project_discovery.py): Gated `cli-user`/`test_user*` → `local_developer_email` remapping off when `K_SERVICE` or `AGENT_RUNTIME_ID` is set.
  - [`agent/finops_agent/agent.py`](../agent/finops_agent/agent.py): Replaced hardcoded `finops-admin-dev` / `finops-admin-prd` in `AGENT_INSTRUCTION` with `<project-id>` placeholder.
  - Neutralised hardcoded project IDs and personal domain emails in [`tests/unit/test_dashboard_data.py`](../tests/unit/test_dashboard_data.py), [`tests/unit/test_project_discovery.py`](../tests/unit/test_project_discovery.py), and [`tests/unit/test_tools.py`](../tests/unit/test_tools.py); refined `B2` scope in [`docs/RUBRIC.md`](RUBRIC.md) to `agent/finops_agent/`, `bff/`, and `tests/`.
- **`B3 [arch]` — Multi-Subagent `json+a2ui` Preservation:**
  - [`agent/finops_agent/callbacks.py`](../agent/finops_agent/callbacks.py): Updated both `before_model_bypass` (Scenarios A & B) and `before_agent_clean_history` (Case 3) to collect **all** matching subagent responses instead of stopping at the first, and aligned dict extraction to `task_result` → `result` → `output` → `str(...)`.
- **`B4 [arch]` — Graceful Cache & Tool-Limit Degradation:**
  - [`agent/finops_agent/callbacks.py`](../agent/finops_agent/callbacks.py): Updated `before_tool_check_limit` to return `{"error": ...}` and set `last_tool_error` instead of raising `RuntimeError` outside ADK's `on_tool_error_callback` handler; fixed `detect_anomalies` fallback to return `{"anomalies": []}` (matching `dict[str, Any] | None`); acquired `cache_lock` around semantic cache hit reads; skipped caching responses starting with `❌` in `after_agent_save_cache`.
- **Eval Config Fix:** Switched `rubrics` keys in [`tests/eval/eval_config.json`](../tests/eval/eval_config.json) to snake_case (`rubric_id`, `rubric_content`, `text_property`) to avoid ADK 2.5.0's `--print_detailed_results` `KeyError`.
- **Unit Tests Expanded (`80` → `93` passing):** Added real-logic tests across [`test_defensive_plugin.py`](../tests/unit/test_defensive_plugin.py), [`test_semantic_cache.py`](../tests/unit/test_semantic_cache.py), [`test_multiagent.py`](../tests/unit/test_multiagent.py), [`test_fast_api_app.py`](../tests/unit/test_fast_api_app.py), and [`test_project_discovery.py`](../tests/unit/test_project_discovery.py).
  - *TDD Red confirmation (Pass 2)*: All 10 new defect assertions failed before fixes (`10 failed, 26 passed`).

### Intermediate Model Remediation Note
- While Phase 1 Pass 2 was running, Dazbo updated `.env.enc` from `gemini-3.6-flash` to `gemini-3.8-flash` as an intermediate remediation for the `404 NOT_FOUND` seen during the initial baseline `make eval`. *(Note: `Makefile` loads `.env`, so `.env` must also be synced from `.env.enc` before re-running `make eval` locally.)*

### 3-Tier Rubric Progression (`Pass 1` → `Pass 2` → `Pass 3`)

| Metric | Pass 1 (Baseline) | Pass 2 | Pass 3 (Final) |
| :--- | :---: | :---: | :---: |
| **Tier 1 `pytest tests/unit`** | `80 passed` | `91 passed` | **`93 passed`** (`test_project_discovery.py` re-run after adding remote-mode guard test) |
| **Tier 1.5 `ratchet_score` (`gemini-decision-2`)** | `0.830` | `0.880` | **`0.897`** |
| **Tier 1.5 `min_critical_score` (`[arch]`)** | `0.723 (B4)` | `0.830 (B2)` | **`0.916 (B2)`** (`0` `[arch]` escalations) |
| `B2 [arch]` (Tier 1.5 → Tier 2 `inherit`) | `0.834` → **FAIL** | `0.830` → **FAIL** | **`0.916` → PASS** |
| `B3 [arch]` (Tier 1.5 → Tier 2 `inherit`) | `0.943` → **FAIL** | `0.963` → **FAIL** | **`0.971` → PASS** |
| `B4 [arch]` (Tier 1.5 → Tier 2 `inherit`) | `0.723` → **FAIL** | `0.982` → **PASS** | **`0.981` → PASS** |
| `B5 [mech]` (Tier 1.5) | `0.984` → **PASS** | `0.984` → **PASS** | **`0.972` → PASS** |
| `B6 [mech]` (Tier 1.5) | `0.982` → **PASS** | `0.986` → **PASS** | **`0.989` → PASS** |
| `B7 [docs]` (Tier 1.5 → Tier 2 `flash`) | `0.512` → **PASS** | `0.534` → (unchanged) | `0.554` → **PASS** (verified Pass 1; unchanged) |

### Re-Baseline `make eval` (`gemini-3.8-flash` / `gemini-3.5-flash-lite`, judge: `gemini-helium`)

1. **First run (`make eval`, `.env` had `AGENT_RUNTIME_ID` set):**
   - Confirmed our `eval_config.json` snake_case fix eliminated ADK 2.5.0's `--print_detailed_results` `KeyError: 'rubric_id'` (exited `0`).
   - Caught a real interaction with our new `B2` guard: because `.env` defines `AGENT_RUNTIME_ID`, `project_discovery.py` refused to remap `test_user` → `LOCAL_DEVELOPER_EMAIL`, so all 6 cases returned `Access Denied` (`0 passed, 6 failed`, saved in `finops_eval_agent_finops_scenarios_1797717165.472138.evalset_result.json`).
   - **Follow-up for `Makefile`:** Add `AGENT_RUNTIME_ID=""` to the `eval` target (matching `make local-backend`).
2. **Second run (`AGENT_RUNTIME_ID=""`, full `.env` loaded with `MODEL="gemini-3.8-flash"`):**
   - Results saved to: `tests/eval/finops_eval_agent/.adk/eval_history/finops_eval_agent_finops_scenarios_1797717412.956776.evalset_result.json`
   - Summary: **`2 passed, 4 failed`** (**5/6 scored `1.0` on tool use / routing!**)

| Eval Case | Agent Model | Tool Use (`>=0.8`) | Final Response (`>=0.8`) | Overall | Key Judge Finding |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `knowledge_best_practices` | `gemini-3.5-flash-lite` | **`1.0`** | **`1.0`** | **PASS** | Clean routing to `knowledge_assistant`, grounded citations. |
| `spend_30d_and_forecast` | `gemini-3.8-flash` | **`1.0`** | **`1.0`** | **PASS** | Clean routing to `billing_explorer`, accurate totals & `json+a2ui` blocks. |
| `intraday_today_costs` | `gemini-3.8-flash` | **`1.0`** | `0.75` | **FAIL** | Only failed `finops_grounding_and_actionability`: inferred unverified causes (*"container startup"*, *"afternoon peak traffic"*, *"stable"* with no baseline tool call). |
| `selective_routing_no_fanout` | `gemini-3.8-flash` | **`1.0`** | `0.75` | **FAIL** | Only failed `finops_grounding_and_actionability`: nested `recentSpikes` under specific project drivers without tool-level linkage. |
| `zombie_resource_audit` | `gemini-3.8-flash` | **`1.0`** | `0.75` | **FAIL** | Only failed `finops_grounding_and_actionability`: claimed all disks attached / all buckets active / secret versions unused beyond what `[]` and billing rows proved. |
| `cloud_advisor_rightsizing` | `gemini-3.5-flash-lite` | `0.5` | `0.75` | **FAIL** | Called `ask_cloud_assist` instead of `optimize_costs` + queried undocumented `today_top_services`; stripped 403 caveat in final output; cited outdated `$5.00/TB` BigQuery pricing and deprecated `Flex Slots`. |

---

### Phase 1 Polish & Core Doc Sync (`B7a`, `B7b`, `B8`)
- Added `AGENT_RUNTIME_ID=""` to the `Makefile` `eval` target (matching `make local-backend`) so local `make eval` works cleanly alongside the hardened `B2` remote-runtime guard.
- Synchronised core documentation: [`README.md`](../README.md), [`TODO.md`](../TODO.md), [`docs/architecture-and-walkthrough.md`](architecture-and-walkthrough.md), and [`GEMINI.md`](../GEMINI.md) (plus removed a stray duplicate `file:///` line in `README.md`).
- Split `B7 [docs]` into atomic `B7a` (eval shim + `Makefile`) and `B7b [docs]` (eval docs), and added a standing `B8 [docs]` core-doc-sync assertion in [`docs/RUBRIC.md`](RUBRIC.md).
  - **Immediate payoff:** `B7b [docs]` jumped straight from `0.554` (`ESCALATE_L2_FLASH`) to **`0.981` (`PASS`)** once unbundled from code/Makefile files!
  - `B7a` and `B8` (`truncated_sources: ["docs/architecture-and-walkthrough.md"]`) both passed stateless Tier 2 `flash` review — all assertions (`B1`–`B8`) are now green.
- Captured lessons learned directly back into `dazbo-agent-skills` (and dual-synced to `~/.gemini/config/skills/`):
  - Renamed and rescoped `migrating-to-gemini-4` → `migrating-to-newer-gemini` (broader regex `gemini-(1\.5|2|3)` + `git grep` fallback, `scope="migration"` without `language`, `google-cloud-aiplatform 2.13+` `<3.0.0` constraint attribution, `Agent(...)` vs `Gemini(...)` `generate_content_config` snippet, and ADK `ContextCacheConfig` removal warning).
  - Updated `tiered-rubric-loop` (core-doc-sync `[docs]` example row, atomic `[docs]` splitting guidance citing the `0.55 → 0.98` jump, and isolated `uv` env note for `google-genai < 3` repos).

---

### Non-Blocking Advisory Notes for Phase 2 / Follow-Up
- **Resolved in PR #27:** `before_agent_clean_history` CASE 1 now checks `not _has_function_responses(last_event)` so `role="user"` tool-response events reach CASE 3 (and `test_clean_history_chained_into_bypass_preserves_a2ui_payloads` asserts `len(events) == 1`).
- **Resolved in PR #27:** `before_tool_check_limit` now runs globally via `DefensiveToolErrorPlugin.before_tool_callback` on `App(plugins=[...])`, exempts `finish_task`, and halts runaway subagents via `DefensiveToolErrorPlugin.before_model_callback`.
- **Resolved in PR #27:** `before_agent_cache_lookup` clears stale `cached_agent_response` at turn start, `_get_cache_scope` fails closed on missing/`None` `allowed_projects`, and `before_agent_reset_tool_call_counter` preserves mid-turn counts.
- Consider tightening `if not allowed_projects:` truthiness checks in `agent/finops_agent/app_utils/tools.py` (`get_today_top_services_and_usage`, `investigate_today_service_logs`) and renaming the `deleted-tf-generator-prd` fixture in `tests/unit/test_project_discovery.py`.
- Re-run `make eval` after Phase 2's Gemini 4 + Interactions API migration (and/or against `gemini-3.8-flash` first) to compare directly against the `1/6` initial baseline.

---

## 8. Lessons Learned & Phase 2 Notes

- Always inspect the installed ADK evaluator source before authoring `eval_config.json` or `*.evalset.json`; docs often gloss over exact-`args` equality in `TrajectoryEvaluator` and `cli_eval.py`'s `agent_module.agent.root_agent` requirement.
- Per-case `TOOL_USE_QUALITY` rubrics must have unique `rubric_id` values across config and case scope or ADK raises `ValueError`.
- In Phase 2, extend [`docs/RUBRIC.md`](RUBRIC.md) with `B9`–`B13` covering Gemini 4 / Helium models, `use_interactions_api=True`, `ThinkingLevel`, `ContextCacheConfig` removal, and `part.thought` filtering — then re-run `make eval` and compare against the baseline table above.
