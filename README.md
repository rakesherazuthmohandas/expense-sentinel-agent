# Expense Sentinel Agent — Enterprise Multi-Agent Expense Governance Platform

> **AI in 5 Days Assessment Submission — Enterprise Agents Track**
> Strictly synthetic/toy reference implementation containing **zero** internal code, data, credentials, or production URLs.

---

## Problem & Solution

### The Problem
Enterprise finance and compliance teams manually review hundreds of employee expense claims every week. Routine low-value receipts consume hours of analyst effort, while high-value claims, duplicate submissions, watchlisted vendors, prompt-injection payloads hidden inside receipt descriptions, and unredacted PII create serious financial and regulatory risk.

### The Solution
**Expense Sentinel** applies the **"Slicing the Elephant"** multi-agent decomposition pattern on **Google Agent Development Kit (ADK)** and **Google Cloud** (`agents-cli`):

- **Routine compliant claims (`< $100`)** pass parallel policy & fraud verification and settle automatically in milliseconds.
- **High-value (`>= $100`), policy-violating, duplicate, or watchlisted claims** escalate through Pro-tier risk synthesis, automated self-evaluation, and pause at a hard **Human-in-the-Loop (HITL)** approval gate surfaced in an interactive **Manager Approval & AgentOps Dashboard** (`/dashboard`).
- **Every interaction** is protected by runner-wide **Model Armor / prompt-injection guardrails**, scrubbed by active **Cloud DLP + regex/Luhn PII redaction**, logged as **structured JSON Intent-vs-Outcome pairs**, traced end-to-end with **OpenTelemetry**, and persisted in **Cloud SQL / SQLite + Policy Vector Store + Async Memory Bank**.

---

## Architecture

```mermaid
flowchart TD
    U["Employee / Pub/Sub Event / Manager UI"] --> G["EnterpriseSecurityGuardrailPlugin\n(Model Armor + Injection & Session-Poisoning Defense)"]
    G --> C["expense_sentinel_agent\n(Flash Coordinator + PreloadMemoryTool + Compaction)"]
    C --> P["expense_audit_pipeline (SequentialAgent)"]

    subgraph Parallel ["ParallelAgent: parallel_compliance_auditors (Flash Tier)"]
        PA["policy_compliance_auditor\nvalidate_expense_against_policy\ncalculate_per_diem_allowance\nsearch_policy_knowledge_base"]
        FA["fraud_and_vendor_analyst\ndetect_duplicate_expense_claims\nlookup_vendor_risk_profile\nretrieve_employee_expense_history"]
    end

    P --> Parallel
    Parallel --> RS["risk_synthesis_and_planning_agent\n(Pro Tier — Strict RiskAuditReport Schema)"]

    subgraph Loop ["LoopAgent: audit_quality_refinement_loop (max_iterations=2)"]
        SC["self_eval_critic_agent (Pro Tier)"] --> AR["audit_refiner_agent (Flash Tier)"] --> EC["AuditApprovalEscalationChecker (BaseAgent)"]
    end

    RS --> Loop
    Loop --> SE["settlement_execution_agent (Flash Tier)"]
    SE -->|"< $100 & Low Risk"| AA["auto_approve_compliant_expense"]
    SE -->|">= $100 or Flagged"| HITL["escalate_high_value_expense_for_human_approval\n(ADK require_confirmation + ResumabilityConfig Pause)"]
    HITL --> UI["Manager Approval Dashboard (/dashboard)\nApprove / Reject -> record_human_approval_decision"]

    C -.->|"Non-blocking asyncio.Queue"| MEM["AsyncMemoryConsolidator\n(PII Redaction -> SQLite / Vertex AI Memory Bank)"]
    P -.->|"Intent -> Outcome + Spans"| OBS["Structured JSON Logs + OpenTelemetry + BigQuery Analytics"]
```

---

## AgentOps Code Review Matrix (95 / 95 Evidence Map)

| Category | Criterion | Implementation Evidence |
| :--- | :--- | :--- |
| **1. Tool & Interface Design** | **Comprehensive Tool Docstrings** | Every tool in [`app/tools/expense_tools.py`](app/tools/expense_tools.py) and [`app/tools/memory_tools.py`](app/tools/memory_tools.py) defines full Google-style docstrings (`Args:`, `Returns:`, business policy rules, and error recovery behavior). Verified by [`tests/unit/test_tools_and_schemas.py`](tests/unit/test_tools_and_schemas.py). |
| | **Descriptive Naming** | Action-specific tool identifiers: `validate_expense_against_policy`, `calculate_per_diem_allowance`, `detect_duplicate_expense_claims`, `lookup_vendor_risk_profile`, `auto_approve_compliant_expense`, `escalate_high_value_expense_for_human_approval`, `record_human_approval_decision`, `search_policy_knowledge_base`, `retrieve_employee_expense_history`. |
| | **Explicit JSON Schemas** | Strict Pydantic v2 input/output models (`ConfigDict(extra="forbid")`, regex patterns, numeric bounds, custom validators) in [`app/schemas.py`](app/schemas.py), exported via `export_tool_json_schemas()` (`GET /api/schemas`), and enforced on `risk_synthesis_and_planning_agent` via `output_schema=RiskAuditReport`. |
| | **Guided Error Handling** | Every tool returns structured `ToolErrorResponse` (`status="error"`, `error_code`, `recovery_instructions`, `valid_examples`, `retryable`) instead of crashing—e.g. invalid categories or attempting to auto-approve claims `>= $100` guide the LLM to the exact corrective action. |
| **2. Context & Memory** | **Robust System Instructions** | Explicit Agent Constitution & specialist instructions in [`app/prompts.py`](app/prompts.py) defining persona, policy rules, non-negotiable constraints, prompt-injection resistance, and grounded output contracts, safely initialized via `before_agent_callback` (`initialize_session_context`). |
| | **History Compaction** | ADK `EventsCompactionConfig` (`LlmEventSummarizer` on Flash tier) + `ContextCacheConfig` wired onto `App` in [`app/agent.py`](app/agent.py) and [`app/memory/compaction.py`](app/memory/compaction.py), plus deterministic `SlidingWindowTokenCompactor` with PII redaction. |
| | **Persistent Session State** | Cloud SQL PostgreSQL (`DatabaseSessionService`), Vertex AI Sessions (`agentengine://`), and local SQLite persistence in [`app/app_utils/services.py`](app/app_utils/services.py) and [`app/memory/persistent_store.py`](app/memory/persistent_store.py), paired with SQLite-backed TF-IDF [`PolicyVectorStore`](app/memory/vector_store.py) + optional `VertexAiSearchTool`. |
| | **Async Memory Operations** | Non-blocking `AsyncMemoryConsolidator` (`asyncio.Queue` + background `asyncio.create_task()`) in [`app/memory/async_consolidator.py`](app/memory/async_consolidator.py), hooked into ADK `after_agent_callback=schedule_async_memory_consolidation`, plus Vertex AI Memory Bank config in [`app/app_utils/memory_config.py`](app/app_utils/memory_config.py) and `PreloadMemoryTool()`. |
| **3. Orchestration & Logic** | **Multi-Agent Patterns** | Composable ADK architecture in [`app/agent.py`](app/agent.py) combining Root Coordinator (`Agent`), `ParallelAgent` (`parallel_compliance_auditors`), `SequentialAgent` (`expense_audit_pipeline`), `LoopAgent` (`audit_quality_refinement_loop`), and custom `BaseAgent` (`AuditApprovalEscalationChecker`). |
| | **Strategic Model Routing** | [`StrategicModelRouter`](app/routing/model_router.py) routes fast/structured tool calls & compaction to **Flash** (`FAST_MODEL`), routes risk synthesis & self-eval critique to **Pro** (`PRO_MODEL`), and dynamically escalates high-value (`>= $1,000`) or multi-flag claims via `before_model_callback`. |
| | **Guardrails & Policy Plugins** | Runner-wide ADK `BasePlugin`s in [`app/plugins/guardrails.py`](app/plugins/guardrails.py): `EnterpriseSecurityGuardrailPlugin` (Google Cloud Model Armor + prompt-injection/exfiltration/policy-bypass screening + session-poisoning defense) and `SelfEvaluationGuardrailPlugin`. |
| | **Human-in-the-Loop Hooks** | ADK `ResumabilityConfig(is_resumable=True)`, conditional `FunctionTool(..., require_confirmation=requires_human_confirmation_predicate)`, `tool_context.request_confirmation(...)`, durable [`ApprovalWorkflowManager`](app/hitl/approval_manager.py), and interactive Manager Approval Dashboard ([`frontend/static/index.html`](frontend/static/index.html)). |
| **4. Observability & Tracing** | **Structured JSON Logging** | Cloud Logging-compatible [`StructuredJsonFormatter`](app/observability/logging.py) emitting single-line redacted JSON with `severity`, `timestamp`, `trace_id`, `span_id`, `logging.googleapis.com/trace`, and structured metadata—zero `print()` statements in production code. |
| | **Intent vs. Outcome Capture** | [`IntentOutcomeObservabilityPlugin`](app/observability/plugin.py) and `IntentOutcomeTracker` emit correlated `phase="intent"` logs *before* every agent/tool invocation and `phase="outcome"` logs *after* completion with matching `action_id`, latency, and `matched_intent`. |
| | **Distributed Tracing** | OpenTelemetry parent-child span instrumentation in [`app/observability/tracing.py`](app/observability/tracing.py) (Google Cloud Trace & OTLP exporters + `get_fast_api_app(..., otel_to_cloud=True)` + BigQuery Agent Analytics Plugin). |
| | **PII Redaction** | Active two-tier [`PIIRedactor`](app/observability/pii_redactor.py) combining Google Cloud DLP (`deidentify_content`) with always-on regex + Luhn scrubbing across structured logs, session storage, compaction summaries, and async memory writes. |
| **5. Infrastructure & CI/CD** | **Automated Evaluation Suites** | 12-scenario synthetic golden dataset ([`tests/eval/datasets/golden_expense_dataset.json`](tests/eval/datasets/golden_expense_dataset.json)), official `agents-cli` eval config ([`tests/eval/eval_config.yaml`](tests/eval/eval_config.yaml)), and executable CI regression harness ([`tests/eval/run_golden_eval.py`](tests/eval/run_golden_eval.py)). |
| | **Infrastructure as Code** | Scaffolded via **`agents-cli`** ([`agents-cli-manifest.yaml`](agents-cli-manifest.yaml)) with validated Terraform under [`deployment/terraform/single-project/`](deployment/terraform/single-project/) (Cloud Run, Cloud SQL, Secret Manager, Pub/Sub + DLQ, Cloud Monitoring alerts, BigQuery telemetry, least-privilege IAM) and CI/CD pipelines in [`.github/workflows/`](.github/workflows/). |
| | **Secure Secret Management** | Zero hardcoded credentials; runtime resolution via Google Cloud Secret Manager ([`app/security/secrets.py`](app/security/secrets.py)), Cloud Run `secret_key_ref` bindings in Terraform ([`secrets.tf`](deployment/terraform/single-project/secrets.tf)), and automated secret-scan tests ([`tests/unit/test_security_hygiene.py`](tests/unit/test_security_hygiene.py)). |

---

## Quick Start (Local Development & Testing)

### 1. Run Unit Tests, Integration Tests, and Golden-Dataset Evaluations
```bash
# Run all unit & security hygiene tests
python3 -m unittest discover -s tests/unit -p "test_*.py" -v

# Run end-to-end orchestration and HTTP server integration tests
python3 -m unittest discover -s tests/integration -p "test_*.py" -v

# Run the 12-case Golden-Dataset Automated Evaluation Regression Suite
python3 -m tests.eval.run_golden_eval --min-pass-rate 0.95
```

### 2. Launch the Interactive Manager Approval & Observability Dashboard
```bash
# Lightweight zero-extra-deps local dashboard server (http://127.0.0.1:8081/dashboard)
python3 -m app.local_server

# Or run the full ADK + FastAPI + A2A server (with uv / google-adk installed)
uv sync
uv run uvicorn app.fast_api_app:app --host 0.0.0.0 --port 8080 --reload
```

Open **`http://127.0.0.1:8081/dashboard`** to:
- Submit synthetic expense claims using 1-click presets (Routine Meal, High-Value Travel, Watchlist Fraud, Prompt Injection Attack, PII Redaction Demo).
- Approve or reject paused Human-in-the-Loop claims in the **HITL Approval Queue**.
- Inspect live **Intent vs. Outcome** audit records, **OpenTelemetry Traces**, and **Policy Vector Search** clauses.

### 3. Run Official `agents-cli` Playground & Evaluations
```bash
cp .env.example .env
# Set GOOGLE_CLOUD_PROJECT (or GEMINI_API_KEY) in .env

agents-cli playground
agents-cli eval run --config tests/eval/eval_config.yaml --dataset tests/eval/datasets/golden_expense_dataset.json
```

---

## Infrastructure & Deployment (Google Cloud)

### Validate Terraform Configuration
```bash
terraform fmt -check -recursive deployment/terraform/single-project
cd deployment/terraform/single-project
terraform init -backend=false
terraform validate
```

### Provision Infrastructure & Deploy via `agents-cli`
```bash
# 1. Configure Secret Manager values out-of-band (never committed to git)
echo -n "YOUR_API_KEY" | gcloud secrets versions add expense-sentinel-agent-gemini-api-key --data-file=-

# 2. Provision Cloud Run, Cloud SQL, Secret Manager, Pub/Sub, BigQuery & Monitoring via Terraform
agents-cli infra single-project --apply --project YOUR_GCP_PROJECT_ID

# 3. Deploy container via agents-cli (Cloud Run or Agent Runtime)
agents-cli deploy --project YOUR_GCP_PROJECT_ID --region us-central1 --no-confirm-project
```

---

## Security & Privacy Notice
- All employee names (`emp-alex-01`, `emp-maya-02`, `emp-jordan-03`), vendor profiles (`Harbor Bistro Cafe`, `CloudNine Suites`, `ShadowShell Consulting LLC`), receipts, and test PII strings are **100% synthetic**.
- `tests/unit/test_security_hygiene.py` runs automatically in CI to ensure no hardcoded API keys, credentials, or internal URLs are ever committed.
