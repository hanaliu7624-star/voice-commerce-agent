# Voice Commerce Agent

A deterministic, multi-channel conversational AI agent for e-commerce customer support — built with **LangGraph**, **FastAPI**, **SQLite tool-calling**, **policy RAG**, and **decoupled voice I/O** (Web Voice UI + optional LiveKit Voice Console).

All three interfaces (Web UI, CLI, and LiveKit Console) share a single `CommerceAgent` core engineered for **zero-hallucination factual grounding**, **customer-level data isolation**, **full per-turn JSON trace observability**, and **automated golden-set evaluation**.

> **Language Note:** The seeded synthetic database, policy corpus, and prompts are written in Chinese (tested with OpenAI-compatible LLM/embedding/audio endpoints), while the LangGraph state machine, intent-action taxonomy, isolation controls, and evaluation harness are language-agnostic.

---

## Architecture

```mermaid
flowchart TD
    subgraph Channels["Multi-Channel Entrypoints"]
        WEB["FastAPI Web UI (Text + Voice, :7860)"]
        CLI["Interactive CLI (/trace)"]
        LK["LiveKit Voice Console (Silero VAD, llm=None)"]
    end

    subgraph VoiceIO["Decoupled Voice Layer (I/O Only)"]
        ASR["ASR / STT (Browser Speech / whisper-1)"]
        TTS["TTS (Browser Speech / tts-1)"]
    end

    subgraph Core["CommerceAgent — LangGraph StateGraph"]
        ROUTE["route_node\n19 Intents -> 7 Code-Enforced Actions\nConfidence Thresholds: 0.85 / 0.60"]
        RESOLVE["resolve_order_id\nRegex Order Extraction + Session Memory\nMulti-Order Disambiguation"]
        TOOLS["tools_node\nCustomer-Scoped SQLite Queries\n(Orders, Payments, Shipments, Refunds)"]
        RAG["retrieve_node\nPolicy Markdown Chunks + Cosine Top-K"]
        GEN["generate_node\nDeterministic Tool Formatter /\nGrounded LLM / Clarification / Escalation"]
    end

    TRACE[("traces/trace_id.json — Per-Turn Audit Trail")]

    WEB --> ASR
    LK --> ASR
    ASR --> ROUTE
    WEB --> ROUTE
    CLI --> ROUTE

    ROUTE -->|"TOOL / TOOL_AND_RAG"| RESOLVE
    ROUTE -->|"RAG"| RAG
    ROUTE -->|"DIRECT / CLARIFICATION / ESCALATION / FALLBACK"| GEN

    RESOLVE -->|"Resolved"| TOOLS
    RESOLVE -->|"Ambiguous"| GEN
    TOOLS -->|"TOOL_AND_RAG"| RAG
    TOOLS -->|"TOOL"| GEN
    RAG --> GEN

    GEN --> TRACE
    GEN --> TTS
    GEN --> CLI
    TTS --> WEB
    TTS --> LK
```

---

## Core Design Principles & Guardrails

1. **Strict Separation of Policies vs. Live Facts**
   - **RAG (`voice_commerce/rag.py`)** handles business rules (`domain/policies/` covering shipping, payment, return, and refund policies) via Markdown section chunking, dense embeddings, and cosine similarity Top-K retrieval.
   - **Tools (`voice_commerce/tools.py`)** handle live transactional state (orders, payments, shipments, refunds) from SQLite. The model is prohibited from inventing facts not returned by tools.

2. **Deterministic Intent-to-Action Policy (`domain/intents.py`)**
   - The LLM classifies each query into **19 structured intents** with a confidence score, while **code deterministically enforces the execution action** (`TOOL`, `RAG`, `TOOL_AND_RAG`, `DIRECT`, `CLARIFICATION`, `ESCALATION`, `FALLBACK`).
   - Confidence thresholds prevent silent guessing: `< 0.60` routes to `FALLBACK`, `0.60–0.85` routes to `CLARIFICATION`, and `>= 0.85` executes.

3. **Zero-Hallucination Grounding & Edge-Case Refusals**
   - Order IDs (`ORD\d{5}`) and `"latest"` references are extracted via deterministic pattern matching on the raw user utterance so the router cannot hallucinate order numbers or bypass disambiguation.
   - Pure factual `TOOL` turns are formatted deterministically from structured SQLite outputs rather than free-form LLM paraphrasing.
   - Explicit guardrails enforce safe boundaries: **cancelled orders refuse to give an ETA**, ambiguous multi-order queries trigger `CLARIFICATION`, and complaints/human-support requests escalate cleanly via `ESCALATION` without fabricating resolutions.

4. **Customer-Level Authorization Isolation**
   - Every SQL tool (`get_order`, `get_delivery`, `get_refund`, `get_customer_orders`, `get_customer_refunds`) scopes strictly by the authenticated `customer_id`, preventing cross-customer data leakage (verified by unit tests).

5. **Voice Layer Strictly Decoupled from Business Logic**
   - Both the FastAPI web voice channel and LiveKit console (`llm=None` + `StopResponse()` in `voice_commerce/voice_agent.py`) treat ASR and TTS purely as transport wrappers around `CommerceAgent.ask()`. Audio layers never rewrite grounded answers.

6. **Per-Turn Observability (`traces/`)**
   - Every turn writes a structured JSON artifact (`traces/<trace_id>.json`) capturing `user_query`, `intent`, `confidence`, `entities`, `action`, `retrieved_documents`, `tool_calls`, `final_answer`, `memory`, and `escalated`.

---

## Repository Structure

```text
voice-commerce-agent/
├── domain/
│   ├── intents.py              # 19-intent taxonomy, deterministic action map & thresholds
│   └── policies/               # Markdown policy corpus (shipping, payment, return, refund)
├── voice_commerce/
│   ├── graph.py                # LangGraph StateGraph, CommerceAgent & deterministic guardrails
│   ├── tools.py                # Customer-scoped SQLite query tools
│   ├── rag.py                  # Section chunking, embedding index & NumPy cosine retrieval
│   ├── synth.py                # Seeded synthetic e-commerce dataset generator (100 users, 1,000 orders)
│   ├── trace.py                # Per-turn JSON trace logger
│   ├── web.py                  # FastAPI server (/api/session, /api/chat, /api/voice) + static UI
│   ├── speech.py               # OpenAI-compatible Whisper STT & TTS wrapper
│   ├── voice_agent.py          # Optional LiveKit voice console (Silero VAD + decoupled agent)
│   └── cli.py                  # Interactive terminal client with /trace inspection
├── eval/
│   ├── golden_cases.json       # 10 end-to-end golden test scenarios
│   └── run_eval.py             # Automated eval runner (intent, action, entity, tool & assertion checks)
├── tests/
│   ├── test_synth_tools.py     # Seed reproducibility & cross-customer isolation tests
│   └── test_resolve.py         # Order resolution, refund inference & clarification unit tests
├── scripts/
│   └── generate_data.py        # CLI entrypoint to seed the local SQLite database
└── docs/                       # System architecture, product spec, intent taxonomy & schema docs
```

---

## Quickstart

### 1. Install Dependencies

Requires **Python 3.11+**.

```bash
git clone https://github.com/hanaliu7624-star/voice-commerce-agent.git
cd voice-commerce-agent

python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\activate

pip install -e ".[dev,web]"
# Optional: enable LiveKit local voice console
# pip install -e ".[voice]"
```

### 2. Configure Environment

```bash
cp .env.example .env             # Windows: copy .env.example .env
```

Set your OpenAI-compatible API credentials in `.env`:

| Variable | Purpose | Example |
|---|---|---|
| `LLM_BASE_URL` | OpenAI-compatible `/v1` base URL | `https://api.openai.com/v1` (or DashScope compatible URL) |
| `LLM_API_KEY` | API key for LLM, embeddings & audio | `sk-...` |
| `LLM_MODEL` | Chat model for routing & RAG synthesis | `qwen-plus` / `gpt-4o-mini` |
| `EMBEDDING_MODEL` | Embedding model for policy index | `text-embedding-v3` / `text-embedding-3-small` |
| `STT_MODEL` / `TTS_MODEL` | Audio models (Web fallback & LiveKit) | `whisper-1` / `tts-1` |
| `DEFAULT_CUSTOMER_ID` | Default authenticated session account | `CUS10001` |

### 3. Seed Synthetic Data & Build Policy Index

```bash
python scripts/generate_data.py --seed 42
python -m voice_commerce.cli --rebuild-index
```

This generates a reproducible SQLite database (**100 synthetic customers**, **1,000 orders** with payments, shipments, and refunds) and builds the local vector index over `domain/policies/*.md`.

### 4. Run the Agent

#### Option A: Web Voice & Chat UI (Recommended)

```bash
python -m voice_commerce.web
```

Open [http://127.0.0.1:7860](http://127.0.0.1:7860):
- Send text queries or hold the microphone button to speak (browser microphone API requires `localhost` or `HTTPS`).
- Each assistant bubble displays live `intent` and `trace_id`, matching the JSON audit log in `traces/`.
- Audio playback can be muted via the UI toggle.

> **Security Note:** This web server is designed for local development and demos; do not expose port `7860` directly to the public internet without authentication and TLS.

#### Option B: Interactive CLI

```bash
python -m voice_commerce.cli --customer CUS10001
python -m voice_commerce.cli --query "我的最新订单在哪里？"
```

Use `/trace` inside the CLI to inspect the full JSON trace of the previous turn, or `/quit` to exit.

#### Option C: LiveKit Voice Console (Optional)

```bash
pip install -e ".[voice]"
python -m voice_commerce.voice_agent --smoke --query "我的最新订单在哪里？"
python -m voice_commerce.voice_agent console
python -m voice_commerce.voice_agent console --text
```

---

## Testing & Evaluation

### Unit Tests (Offline, No API Key Required)

```bash
pytest -q
```

Covers deterministic database seeding, **customer-level order isolation** (verifying `CUS10002` cannot read `CUS10001`'s orders), latest-order / single-refund resolution, and multi-order clarification triggers.

### End-to-End Golden Evaluation (`eval/run_eval.py`)

```bash
python eval/run_eval.py
```

Evaluates **10 golden scenarios** in `eval/golden_cases.json` against live LLM + RAG + SQLite execution, asserting:
- Expected `intent`, `action`, and resolved `order_id`
- Required tool invocations (`get_order`, `get_delivery`, `get_refund`)
- Grounded `must_contain` tokens and `must_not_contain` hallucination/leakage checks (including **cancelled-order ETA refusal**, **policy-query order ID non-leakage**, and **multi-turn follow-up context retention**)

---

## Seeded Demo Scenarios (`CUS10001`)

The default demo account `CUS10001` is pre-seeded with five deterministic edge-case orders:

| Order ID | State | What It Demonstrates |
|---|---|---|
| `ORD10001` | `SHIPPED` · Delivery `DELAYED` | Delay detection (`TOOL_AND_RAG`) & multi-turn ETA follow-up |
| `ORD10002` | `PENDING` · Payment `FAILED` | Latest-order resolution & payment failure diagnosis |
| `ORD10003` | `DELIVERED` · Refund `PROCESSING` | Automatic single-refund order inference & refund status lookup |
| `ORD10004` | `CANCELLED` | Guardrail test: explicitly refuses to provide a delivery ETA |
| `ORD10005` | `DELIVERED` (Completed) | Historical completed order & multi-order disambiguation |

---

## Tech Stack

- **Orchestration:** LangGraph (`StateGraph`), LangChain Core, Pydantic v2
- **Backend & Web UI:** FastAPI, Uvicorn, Vanilla JS / HTML / CSS
- **Retrieval & Storage:** SQLite, NumPy cosine similarity, OpenAI-compatible Embeddings
- **Voice Transport:** Web Speech API / OpenAI-compatible Whisper (`whisper-1`) & TTS (`tts-1`), LiveKit Agents + Silero VAD
- **Quality & Observability:** Pytest, Golden-Set E2E Eval Runner, JSON Turn Traces
