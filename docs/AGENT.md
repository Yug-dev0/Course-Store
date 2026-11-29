# AURA CourseStore — LangGraph Recommendation Agent Specification

The recommendation engine is orchestrated as a compiled **7-node LangGraph state machine** (`app/agent/graph_v2.py`) equipped with self-correction, query refinement, and narrative grounding validation.

---

## 🔁 Workflow Topology

```mermaid
graph TD
    Start([Trigger Event / Dispatcher]) --> Analyze[1. Analyze Node]
    Analyze --> Retrieve[2. Retrieve Node]
    Retrieve --> Grade{3. Grade Node}
    
    Grade -- "Weak & refine_count < 1" --> Refine[4. Refine Query Node]
    Refine --> Retrieve
    
    Grade -- "Strong / refine_count >= 1" --> Generate[5. Generate Narrative Node]
    Generate --> Validate{6. Validate Node}
    
    Validate -- "Fail & retry_count <= 1" --> Generate
    Validate -- "Pass / retry_count > 1" --> Persist[7. Persist Node]
    Persist --> End([Active Recommendation Delivered])
```

---

## 📊 State Schema (`AgentState`)

The state passed through all nodes in the graph is defined in [`app/agent/state_v2.py`](file:///e:/Projects/aura-coursestore/app/agent/state_v2.py):

```python
class AgentState(TypedDict):
    # Execution Inputs
    user_id: int
    run_id: int
    profile_hash: str
    trigger_reason: str
    
    # Profile & Inferred Strategy (Analyze node)
    profile: Optional[Dict[str, Any]]
    strategy: Optional[str]  # "cold_start" | "progression" | "explorer" | "balanced"
    
    # Retrieval & Ranking (Retrieve node)
    retrieval_query: Optional[str]
    candidates: Optional[List[Dict[str, Any]]]
    retrieval_degraded: bool
    ranked_candidates: Optional[List[Dict[str, Any]]]
    
    # Quality Control & Refinement (Grade & Refine nodes)
    retrieval_quality: Optional[str]  # "strong" | "weak" | "exhausted"
    refine_count: int
    
    # Generation (Generate node)
    narrative: Optional[str]
    product_ids: Optional[List[int]]
    product_reasons: Optional[List[str]]
    llm_cost_usd: Optional[float]
    llm_tokens: Optional[int]
    llm_latency_ms: Optional[int]
    
    # Critique & Validation (Validate node)
    validation_passed: Optional[bool]
    retry_count: int
    critique_feedback: Optional[str]
    
    # Persistence Outputs (Persist node)
    recommendation_id: Optional[int]
    quality_score: Optional[int]
    error_message: Optional[str]
```

---

## 🧩 Node Specifications

### 1. `analyze`
- **Purpose**: Parses recent user behavioral logs (clicks, views, searches, wishlist, dwell time) to extract learner intent.
- **Outputs**:
  - `profile`: Inferred topics of interest, skill level (`Beginner`, `Intermediate`, `Advanced`), intent keywords.
  - `strategy`: Selection of pedagogical strategy (`cold_start`, `progression`, `explorer`, `balanced`).
  - `retrieval_query`: Semantic search query seed.

### 2. `retrieve`
- **Purpose**: Executes hybrid candidate generation (dense vector similarity + lexical BM25).
- **Processing**:
  - Embeds query locally using Sentence Transformers (`sentence-transformers/all-MiniLM-L6-v2`).
  - Queries ChromaDB collection `products`.
  - Combines with BM25 keyword matching across titles, tags, and syllabi.
  - Filters out completed/owned courses and checks prerequisite constraints.
- **Outputs**: `candidates`, `ranked_candidates`, `retrieval_degraded`.

### 3. `grade`
- **Purpose**: Evaluates whether retrieved candidates closely match user intent and skill level.
- **Conditional Routing**:
  - `retrieval_quality == "weak"` and `refine_count < 1` $\rightarrow$ **`refine`** node.
  - `retrieval_quality == "strong"` or refinement limit reached $\rightarrow$ **`generate`** node.

### 4. `refine`
- **Purpose**: Query re-writing and constraint relaxation.
- **Behavior**: Uses Groq LLM to rewrite `retrieval_query` with broader terminology, increments `refine_count`, and loops back to **`retrieve`**.

### 5. `generate`
- **Purpose**: Crafts a personalized, grounded 150–280 word recommendation story.
- **Prompt Architecture**: Follows the **AIDA** framework (Attention, Interest, Desire, Action), adapted to the user's inferred persuasion profile (`analytical`, `social`, `motivational`, `practical`, `hybrid`).
- **Safety**: Only mentions courses present in `ranked_candidates`.

### 6. `validate`
- **Purpose**: Deterministic and LLM-as-judge quality gate.
- **Checks**:
  - Grounding check: Verifies all recommended course IDs exist in the catalog.
  - Content check: Ensures length requirements (100–350 words) and course title references.
- **Conditional Routing**:
  - If validation fails and `retry_count <= 1` $\rightarrow$ loops back to **`generate`** with `critique_feedback`.
  - If validation passes or retry limit reached $\rightarrow$ proceeds to **`persist`**.

### 7. `persist`
- **Purpose**: Commits final recommendation state to database and updates cache.
- **Actions**:
  - Deactivates previous recommendation records for the user.
  - Inserts new active record into `recommendations`.
  - Updates `user_profiles` with latest profile hash and calculated interests.
  - Updates `agent_runs` status to `completed` with token usage and latency.
  - Refreshes in-memory TTL cache (`active_rec:<user_id>`).

---

## ⚡ Inference Configuration (Groq)

Model configuration is managed dynamically in [`app/config.py`](file:///e:/Projects/aura-coursestore/app/config.py):

| Setting | Default Model | Responsibility |
|---|---|---|
| `DEFAULT_CHAT_MODEL` | `llama-3.3-70b-versatile` | Behavioral analysis, query grading, query rewriting |
| `MAIN_CHAT_MODEL` | `llama-3.3-70b-versatile` | Persuasive AIDA narrative generation |
| `DEFAULT_EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Dense vector generation (Local, 384 dimensions) |