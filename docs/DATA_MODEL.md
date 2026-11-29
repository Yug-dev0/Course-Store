# AURA CourseStore — Data Models & Schemas

AURA CourseStore maintains structured operational data across relational SQL tables (supporting both SQLite and PostgreSQL) and high-dimensional semantic course representations in ChromaDB.

---

## 1. Relational Database Schema (SQLAlchemy)

Compatible with both **SQLite** (WAL mode) and **PostgreSQL 15+** (psycopg 3 driver).

### `users` Table
Primary user accounts and authentication ledger.
- `id` (INTEGER, Primary Key)
- `email` (VARCHAR, Unique, Indexed)
- `hashed_password` (VARCHAR) — Argon2id / bcrypt hash
- `full_name` (VARCHAR)
- `is_admin` (BOOLEAN, Default False)
- `is_active` (BOOLEAN, Default True)
- `token_version` (INTEGER, Default 0) — Instant revocation: incrementing invalidates existing JWTs
- `password_changed_at` (DATETIME, Nullable) — Single-use reset tokens invalid if issued before this timestamp
- `created_at` / `updated_at` (DATETIME)

### `products` Table
Educational course catalog with search and ranking metadata.
- `id` (INTEGER, Primary Key)
- `title` (VARCHAR, Indexed)
- `category` (VARCHAR, Indexed)
- `level` (VARCHAR, Indexed) — `Beginner`, `Intermediate`, `Advanced`
- `price` (FLOAT)
- `rating` (FLOAT)
- `description` (TEXT)
- `tags` (JSON)
- `prerequisites` (JSON)
- `skills_taught` (JSON)
- `syllabus` (JSON)
- `metadata_json` (JSON) — Instructor bio, duration, language, certificate info
- `is_popular` (BOOLEAN, Default False)
- `is_trending` (BOOLEAN, Default False)
- `embedding_hash` (VARCHAR(64), Nullable) — Tracks vector sync state

### `events` Table
Behavioral interaction audit log.
- `id` (INTEGER, Primary Key)
- `user_id` (INTEGER, Foreign Key `users.id`, Nullable, Indexed)
- `session_id` (VARCHAR, Indexed)
- `event_type` (VARCHAR, Indexed) — `course_view`, `course_click`, `search`, `dwell`, `syllabus_click`, `wishlist_add`, etc.
- `payload_json` (JSON)
- `idempotency_key` (VARCHAR, Unique, Indexed) — Deduplication lock
- `created_at` (DATETIME, Indexed)

### `recommendations` Table
Persisted generated recommendations and narratives.
- `id` (INTEGER, Primary Key)
- `user_id` (INTEGER, Foreign Key `users.id`, Indexed)
- `narrative` (TEXT) — Personalized AIDA story
- `product_ids_json` (JSON) — Ordered recommended course IDs
- `product_reasons_json` (JSON) — Justification bullets per course
- `quality_score` (INTEGER) — 0 to 100 quality grading
- `trigger_reason` (VARCHAR)
- `is_active` (BOOLEAN, Default True)
- `refetch_count` (INTEGER, Default 0)
- `metadata_json` (JSON)
- `created_at` (DATETIME, Indexed)

### `agent_runs` Table
Single-flight concurrency lock and agent observability ledger.
- `id` (INTEGER, Primary Key)
- `user_id` (INTEGER, Foreign Key `users.id`, Indexed)
- `profile_hash` (VARCHAR(64))
- `pending_profile_hash` (VARCHAR(64), Nullable)
- `refresh_requested` (BOOLEAN, Default False)
- `follow_up_count` (INTEGER, Default 0)
- `status` (VARCHAR(20), Default `queued`) — `queued`, `running`, `completed`, `failed`, `skipped`
- `recommendation_id` (INTEGER, Foreign Key `recommendations.id`, Nullable)
- `trigger_reason` (VARCHAR(100))
- `model_used` (VARCHAR(100), Nullable)
- `tokens` (INTEGER, Nullable)
- `cost_usd` (FLOAT, Nullable)
- `latency_ms` (INTEGER, Nullable)
- `retry_count` (INTEGER, Default 0)
- `degraded` (BOOLEAN, Default False)
- `lease_until` (DATETIME, Nullable)
- `last_error` (TEXT, Nullable)
- `created_at` / `updated_at` (DATETIME)
- **Indexes**:
  - `uq_single_flight`: Partial unique index on `user_id` `WHERE status IN ('queued', 'running')`
  - `ix_agent_runs_status_lease`: Composite index on (`status`, `lease_until`) for automated lease sweeps

### `recommendation_outcomes` Table
Tracks user interactions with delivered recommendations.
- `id` (INTEGER, Primary Key)
- `recommendation_id` (INTEGER, Foreign Key `recommendations.id`, Indexed)
- `user_id` (INTEGER, Foreign Key `users.id`, Indexed)
- `product_id` (INTEGER, Foreign Key `products.id`, Indexed)
- `action` (VARCHAR(32)) — `clicked`, `dismissed`, `enrolled`
- `position` (INTEGER)
- `created_at` (DATETIME, Indexed)

### `user_profiles` Table
Evolving learner preferences computed from historical events.
- `id` (INTEGER, Primary Key)
- `user_id` (INTEGER, Foreign Key `users.id`, Unique)
- `interests_json` (JSON)
- `skill_level` (VARCHAR)
- `intent` (VARCHAR)
- `behavior_hash` (VARCHAR)
- `last_calculated_at` (DATETIME)

### `wishlist_items` Table
Saved courses for learners.
- `id` (INTEGER, Primary Key)
- `user_id` (INTEGER, Foreign Key `users.id`, Indexed)
- `product_id` (INTEGER, Foreign Key `products.id`, Indexed)
- `created_at` (DATETIME)
- Unique constraint: (`user_id`, `product_id`)

### `anonymous_sessions` Table
Tracks guest user sessions prior to account registration or login.
- `id` (VARCHAR, Primary Key) — SHA-256 hash of client session cookie
- `user_id` (INTEGER, Foreign Key `users.id`, Nullable, Indexed)
- `created_at` / `last_seen_at` (DATETIME, Indexed)

### `paths` & `path_steps` Tables
Curated and adaptive multi-stage learning paths.
- `paths`: `id`, `title`, `description`, `category`, `difficulty`, `target_role`, `estimated_hours`, `created_at`
- `path_steps`: `id`, `path_id`, `product_id`, `step_order`, `description`, `is_optional`

### `purchases` Table
Course enrollment and transaction records.
- `id` (INTEGER, Primary Key)
- `user_id` (INTEGER, Foreign Key `users.id`, Indexed)
- `product_id` (INTEGER, Foreign Key `products.id`, Indexed)
- `price_paid` (FLOAT)
- `created_at` (DATETIME, Indexed)

---

## 2. ChromaDB Vector Store Schema

- **Collection Name**: `products`
- **Embedding Provider**: Local Sentence Transformers (`sentence-transformers/all-MiniLM-L6-v2`)
- **Vector Dimension**: 384 dimensions (cosine distance metric)
- **Document Text Format**:
  ```text
  Title: {title}. Category: {category}. Level: {level}. Description: {description}. Tags: {tags}. Skills: {skills}
  ```
- **Metadata Fields**:
  - `product_id`: int
  - `title`: str
  - `category`: str
  - `level`: str
  - `price`: float
  - `rating`: float
  - `is_popular`: bool
  - `is_trending`: bool
