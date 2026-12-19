# FinSavant Blog Series Outline

This file tracks the planned multi-part blog series for Medium and Dev.to, written in Dazbo's style (subtle, practical, experience-led). Add notes, code snippets, and lessons learned as significant features and investigations land.

## Planned Series Structure

1. **Overall Series Goals & Design**
   - Project goals, overall architecture, technology stack, and design decisions
   - Which APIs and MCP servers we used (and why), plus alternatives considered

2. **Setting up Our Dev Environment**
   - Local dev environment, Antigravity IDE/CLI, MCPs, and skills
   - Bootstrapping with `agents-cli`, validation with ADK Web, and the `Makefile`

3. **Building the Agent and API**
   - Implementation, how the agent uses MCP and tools, and multi-agent patterns
   - Validating with ADK Web and testing the API

4. **Building the UI with Stitch and A2UI**
   - Designing with Stitch and integrating Stitch with MCP
   - A2UI for dynamic UI components rendered from React, and UI testing

5. **Deployment, Runtimes, Authentication**
   - Container images for the agent and UI/BFF
   - Deploying the agent to Agent Runtime (Agent Registry, Playground)
   - Deploying the UI/BFF to Cloud Run with built-in IAP and connecting both

6. **Setting up Terraform, GitOps and CI/CD**
   - Terraform for infrastructure, GitHub Actions CI/CD, and automated PR reviews with Gemini

7. **Agent Observability, Evaluation, and Tuning with Gemini Platform**
   - Tracing, 3-tier verification rubric, FinOps ADK evals, and ongoing tuning

## Notes & Deep Dives

- See [`../JOURNEY-RUBRIC-AND-EVALS.md`](../JOURNEY-RUBRIC-AND-EVALS.md) for the full 3-tier rubric and ADK eval journey log.
