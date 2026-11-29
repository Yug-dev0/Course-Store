# Course Store

> **Behavior-aware learning intelligence and agentic course recommendation platform powered by FastAPI, LangGraph, ChromaDB, BM25, and Groq.**

Course Store observes real-time learner interactions—course views, searches, syllabus expansions, FAQ reads, dwell time, wishlists, and cart activity—and translates those signals into **explainable, prerequisite-checked course recommendations** through a deterministic **7-node LangGraph workflow**.

---

## Core Capabilities

- **Behavior-Aware Telemetry:** Non-blocking client event tracker (`app/static/js/tracking/tracker.js`) batches browser events every 5 seconds (with `navigator.sendBeacon` unload fallback) into a bounded, idempotent `EventBuffer`.
- **Hybrid Retrieval & Prerequisite Filtering:** Combines 384-d local dense embeddings (`sentence-transformers/all-MiniLM-L6-v2` in ChromaDB) with `BM25` lexical scoring and deterministic prerequisite-readiness filtering.
- **7-Node LangGraph Recommendation Agent:**
  `analyze` → `retrieve` → `grade` → (`refine` loop) → `generate` → `validate` → (`retry` loop) → `persist`, with catalog-grounding verification and graceful template fallbacks.
- **5-Gate Smart Trigger Engine & Cost Governance:** Enforces cold-start thresholds, per-user cooldowns, profile-drift hashing, daily LLM budget caps, and database-level single-flight locking (`uq_single_flight`).
- **Explainable Learner Workspace:** Displays active strategy (`cold_start`, `progression`, `explorer`, `balanced`), category affinity bars, per-course fit percentages, recommendation diffs, and full JSON data export.
- **Enterprise Swiss-Grid Frontend:**
  - Sidebar-filtered catalog across 17 disciplines and difficulty levels
  - 12-column learner dashboard with live recommendation polling & daily digest controls
  - Course detail pages with syllabus, prerequisites, instructor bio, FAQ, wishlist, cart, and demo enrollment
  - Guided, prerequisite-aware Learning Paths (`/paths`)
  - Admin Console (`/admin/dashboard`, `/admin/products`, `/admin/agent-runs`, `/admin/trace/{user_id}`) with dual-write catalog CRUD and run/spend/CTR observability

---

## Architecture Overview

```text
Browser (tracker.js)
   │  batched events (5s / 20 events)
   ▼
FastAPI Ingestion (/api/events/batch) ──▶ EventBuffer ──▶ SQLite / PostgreSQL
                                                │
                                                ▼
                                       5-Gate Trigger Engine
                                                │
                                                ▼
                                  Single-Flight Agent Dispatcher
                                                │
                                                ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │                   7-Node LangGraph State Machine                   │
   │  analyze ─▶ retrieve (Chroma + BM25) ─▶ grade ─┬─ weak ─▶ refine   │
   │                                                │                   │
   │                                              strong                │
   │                                                ▼                   │
   │               persist ◀─ validate ◀──────── generate               │
   └────────────────────────────────────────────────────────────────────┘
                                                │
                                                ▼
                            TTL Cache + Dashboard + Daily Digest
```

---

## Tech Stack

| Layer | Technology |
|---|---|
| **Backend** | Python 3.11+, FastAPI, Uvicorn, Pydantic v2 |
| **Agent & LLM** | LangGraph, LangChain, Groq LPU (`llama-3.3-70b-versatile`) |
| **Retrieval** | ChromaDB (`all-MiniLM-L6-v2` local embeddings), `rank-bm25` |
| **Database** | SQLAlchemy 2.0, Alembic (SQLite WAL / PostgreSQL `psycopg` 3) |
| **Frontend** | Jinja2 SSR, Swiss-grid CSS design system, Vanilla JS |
| **Scheduling & Auth** | APScheduler, Argon2id/bcrypt, HttpOnly JWT + `token_version`, Double-submit CSRF |
| **Testing** | Pytest, `pytest-asyncio`, HTTPX |

---

## Quick Start

### 1. Create a virtual environment & install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure environment variables

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Update `JWT_SECRET` in `.env` with the generated secret (at least 32 characters), and optionally add your `GROQ_API_KEY` for live LLM narratives (local vector search and template fallbacks work without an API key).

### 3. Run database migrations & seed initial data

```bash
alembic upgrade head
python -m scripts.seed_data --yes
python -m scripts.seed_paths
```

### 4. Start the application

```bash
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

- **App:** `http://127.0.0.1:8000`
- **Swagger API Docs:** `http://127.0.0.1:8000/docs`
- **ReDoc:** `http://127.0.0.1:8000/redoc`

### Seeded Demo Accounts

| Role | Email | Default Password (`.env`) |
|---|---|---|
| Admin | `admin@coursestore.local` | `admin123456` |
| Demo Learner | `demo@coursestore.local` | `demo123456` |
| Guest | `guest@example.com` | `guest123` |

---

## Running Tests

```bash
pytest -o pythonpath=. tests/ -v
```

For PostgreSQL local testing, start the database container via Docker Compose:

```bash
docker compose up -d postgres
```

---

## Project Structure

```text
.
├── app/
│   ├── agent/          # 7-node LangGraph workflow, state, prompts
│   ├── core/           # Database, embeddings, Chroma vector store, BM25, CSRF, security
│   ├── jobs/           # Stale agent-run lease sweeper
│   ├── models/         # SQLAlchemy models (users, products, events, recommendations, agent_runs, paths, purchases)
│   ├── routers/        # FastAPI routers (auth, products, events, recommendations, wishlist, paths, purchases, admin)
│   ├── scheduler/      # Daily digest scheduler
│   ├── services/       # Retrieval, ranking, signals, trigger engine, dispatcher, email
│   ├── static/         # CSS design system & modular frontend JS
│   └── templates/      # Jinja2 templates (learner pages, components, admin console)
├── docs/               # Architecture, agent, and data model documentation
├── evaluation/         # Retrieval & agent evaluation reports
├── migrations/         # Alembic migration versions
├── scripts/            # Seeding, reindexing, evaluation, and admin scripts
└── tests/              # Automated test suite
```

---

## License

MIT License — see [LICENSE](LICENSE).
