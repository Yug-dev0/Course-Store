# AURA CourseStore — System Architecture

AURA CourseStore is an agentic, behavior-aware educational course recommendation platform. It transforms browser-level interactions (clicks, dwell time, searches, views, syllabus interactions) into real-time, explainable recommendation narratives using a 7-node LangGraph state machine, hybrid retrieval (ChromaDB + BM25), and Groq ultra-fast LLM inference.

---

## 🏛️ System Architecture Overview

```mermaid
flowchart TD
    subgraph Layer 1: Client & Ingestion
        A[Browser Client / tracker.js] -->|Batched events / 5s| B[FastAPI Ingestion Endpoint]
        B --> EB[Thread-safe Event Buffer Queue]
    end

    subgraph Layer 2: Core Storage & Retrieval
        EB --> DB[Relational DB: SQLite / PostgreSQL]
        DB -->|Dual-Write Product Service| CHROMA[ChromaDB Vector Store]
        CHROMA -->|Dense Vectors 384d| ST[Sentence Transformers Local MiniLM]
        DB --> BM25[BM25 Inverted Lexical Index]
    end

    subgraph Layer 3: Smart Trigger & Dispatcher
        EB --> TE{Smart Trigger Engine}
        TE -->|Cold-Start < 5 events| FALLBACK[Popular / Trending Fallback]
        TE -->|Conditions Met| DISPATCH[Single-Flight Agent Dispatcher]
        TE -->|Cooldown / Unchanged| CACHE[Serve Active Cached Rec]
    end

    subgraph Layer 4: LangGraph 7-Node Agent Workflow
        DISPATCH --> N1[1. Analyze Node]
        N1 -->|Groq: llama-3.3-70b-versatile| N2[2. Retrieve & Rank Node]
        N2 -->|Hybrid: Chroma + BM25| N3{3. Grade Node}
        N3 -->|Weak & Refine < 1| N4[4. Refine Query Node]
        N4 --> N2
        N3 -->|Strong / Refine exhausted| N5[5. Generate Narrative Node]
        N5 -->|AIDA Persuasion Prompt| N6{6. Validate Node}
        N6 -->|Fail & Retry <= 1| N5
        N6 -->|Pass / Retry exhausted| N7[7. Persist Node]
    end

    subgraph Layer 5: Fast Inference Gateway
        N1 --> GROQ[⚡ Groq LPU Gateway]
        N4 --> GROQ
        N5 --> GROQ
        N6 --> GROQ
    end

    subgraph Layer 6: Presentation & Proactive Delivery
        N7 --> DB
        N7 --> TTL[TTL Recommendation Cache]
        TTL --> UI[Jinja2 + CSS Dashboard UI]
        SCHED[APScheduler Daily Digest] -->|Eligible Users| DISPATCH
        SCHED --> SMTP[SMTP Email Service]
    end
```

---

## 🏗️ Architectural Layers & Rationale

### 1. Client Event Tracking & Non-Blocking Ingestion
- **Batched Browser Tracker (`tracker.js`)**: In-memory event batching flushes every 5 seconds or 20 events using `fetch()`, with `navigator.sendBeacon()` as an unload fallback to prevent data loss.
- **Thread-Bound Bounded Event Buffer (`app.core.event_buffer`)**: Queues up to 10,000 events. When full, evicts the oldest items rather than blocking or crashing. Uses dialect-aware batch inserts (`sqlite_insert` with `INSERT OR IGNORE` or `postgres_insert` with `ON CONFLICT DO NOTHING`).

### 2. Dual Relational Database & Hybrid Retrieval
- **Dual Database Support**:
  - **SQLite (Default)**: Zero-configuration local dev and testing hardened with `WAL` journal mode, `foreign_keys=ON`, `busy_timeout=5000ms`, and `synchronous=NORMAL`.
  - **PostgreSQL (Production)**: Connection pooling (`pool_size=5`, `max_overflow=10`, `pool_recycle=300`) and UTC session timezone enforcement (`-c timezone=UTC`).
- **ChromaDB + Local Embeddings**: 384-dimensional dense vectors generated locally via `sentence-transformers/all-MiniLM-L6-v2` (no external API calls for embeddings).
- **BM25 Lexical Matching**: Provides exact-keyword scoring and term frequency matching combined with semantic similarity.

### 3. Smart Trigger Engine & Concurrency Control
- **Cost & Resource Protection**: Evaluates cold-start threshold (5 events), 90-second user cooldowns, daily token spend limits, and SHA-256 profile hash drift before invoking agent runs.
- **Single-Flight Lock**: Utilizes the `agent_runs` table with a partial unique index (`uq_single_flight`) on `user_id WHERE status IN ('queued', 'running')` to prevent duplicate concurrent runs.
- **Stale-Run Sweeper**: Periodically reclaims orphaned runs whose lease expired (`lease_until`).

### 4. LangGraph 7-Node Agentic State Machine
- Strict deterministic bounds: at most **1 retrieval refinement loop** and **1 generation retry**.
- **Analyze**: Inferred intent, skill level, and dynamic learning strategy (`cold_start`, `progression`, `explorer`, `balanced`).
- **Retrieve & Rank**: Prerequisite filtering, hybrid vector/BM25 candidate retrieval, and deterministic deduplication.
- **Grade**: Assesses semantic relevance score. Routes to `refine` if low quality.
- **Refine**: Re-articulates search query and broadens constraints.
- **Generate**: Composes AIDA (Attention, Interest, Desire, Action) narrative tailored to the user's inferred persuasion style (`analytical`, `social`, `motivational`, `practical`, `hybrid`).
- **Validate**: Verifies catalog grounding (hallucination prevention) and word-count quality.
- **Persist**: Stores active recommendation, invalidates stale cache, and updates profile ledger.

### 5. Fast LLM Inference Gateway (Groq)
- Uses **Groq LPU** inference (`llama-3.3-70b-versatile` / `llama-3.1-8b-instant`) via OpenAI-compatible endpoints (`https://api.groq.com/openai/v1`) for sub-second generation and grading.
- Backward-compatible fallback mechanism supports alternative OpenAI-compatible providers.

### 6. Proactive Daily Digest & Observability
- **APScheduler**: Automated daily background job that identifies engaged learners, dispatches recommendations, and builds email digests delivered via SMTP SSL (port 465).
- **Admin Observability**: End-to-end trace auditing per user run (`/admin/agent-trace/{user_id}`) recording latency, token count, cost, and trigger reasons.
