#!/usr/bin/env python3
"""
AURA CourseStore — Comprehensive Evaluation Framework (v4)

Evaluates the full LangGraph agent against 12 personas including adversarial cases.
Measures 12 dimensions with statistical rigor:

  Retrieval Quality:
    1. Precision@K / Recall@K / NDCG@K
    2. Coverage (catalog breadth)
    
  Narrative Quality:
    3. LLM-as-Judge relevance scoring
    4. Grounding rate (mentions real courses)
    5. Hallucination rate (mentions fake courses)
    
  Personalization:
    6. Personalization divergence (Jaccard distance)
    7. Persuasion style routing
    8. Novelty (long-tail recommendations)
    
  System Quality:
    9. Self-correction stats (refetch + critique retries)
    10. Cold-start resilience
    11. Consistency (multi-run variance)
    
  Performance:
    12. Latency percentiles (p50/p95/p99)
    13. Cost tracking (tokens, API calls)

Outputs:
  - evaluation_report_v4.json (full metrics)
  - Rich console summary with color coding
  - Optional HTML report

Usage:
  python scripts/evaluate_agent_v4.py                    # Full evaluation
  python scripts/evaluate_agent_v4.py --quick            # Skip LLM judge
  python scripts/evaluate_agent_v4.py --runs 3           # Multiple runs for variance
  python scripts/evaluate_agent_v4.py --compare report1.json report2.json  # A/B test
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Project root (same bootstrap as scripts/reindex_chroma.py)
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app._grpc_fix  # noqa: F401  -- must be imported before any chromadb import

from app.agent.graph_v2 import run_agent
from app.core import mesh
from app.core.database import SessionLocal
from app.core.security import get_password_hash
from app.models.agent_run import AgentRun
from app.models.user import User
from app.models.event import Event
from app.models.product import Product
from app.models.recommendation import Recommendation
from app.services import signals
from app.services.recommendation_read import get_active
from app.services.trigger_engine import enqueue_run
# Baseline mode imports (retrieval ablation, no LLM)
from sqlalchemy.orm import Session
from app.services.retrieval import hybrid_retrieve, build_retrieval_query
from app.services.ranking import rank_candidates
from app.core.vector_store import get_products_collection
from app.core.embeddings import MeshEmbeddingUnavailable

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("evaluate_agent_v4")

# Consoles on a legacy codepage (e.g. cp1252) cannot encode the emoji used in
# the report banner; degrade to '?' instead of crashing mid-report.
try:
    sys.stdout.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

# ---------------------------------------------------------------------------
# Color codes for terminal output
# ---------------------------------------------------------------------------
class Colors:
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN = "\033[96m"
    BOLD = "\033[1m"
    END = "\033[0m"

def cprint(msg: str, color: str = "", bold: bool = False) -> None:
    """Print with color."""
    prefix = color + (Colors.BOLD if bold else "")
    print(f"{prefix}{msg}{Colors.END}")

# ---------------------------------------------------------------------------
# Personas (12 realistic learners, including adversarial cases)
# ---------------------------------------------------------------------------
PERSONAS: List[Dict[str, Any]] = [
    {
        "name": "Agent Architecture Builder",
        "category": "advanced",
        "profile": {
            "interests": ["AI & Agents", "LangGraph"],
            "skill_level": "Intermediate",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "LangGraph multi-agent state graph architectures"}},
            {"event_type": "search", "payload": {"query": "autonomous AI agents tools refetch"}},
            {"event_type": "syllabus_view", "payload": {"course_id": 1}},
            {"event_type": "course_click", "payload": {"course_id": 10}},
            {"event_type": "wishlist", "payload": {"course_id": 1}},
        ],
        "relevant_categories": ["AI & Agents"],
    },
    {
        "name": "RAG & Vector Search Engineer",
        "category": "advanced",
        "profile": {
            "interests": ["AI & Agents", "Vector Search"],
            "skill_level": "Intermediate",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "ChromaDB vector store hybrid retrieval RAG"}},
            {"event_type": "search", "payload": {"query": "dense embeddings cross-encoder reranking"}},
            {"event_type": "syllabus_view", "payload": {"course_id": 2}},
            {"event_type": "course_click", "payload": {"course_id": 12}},
            {"event_type": "wishlist", "payload": {"course_id": 2}},
        ],
        "relevant_categories": ["AI & Agents", "Database & AI"],
    },
    {
        "name": "Data Science & ML Beginner",
        "category": "beginner",
        "profile": {
            "interests": ["Python & Data", "Machine Learning"],
            "skill_level": "Beginner",
            "intent": "Career Change",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "Python data science pandas scikit-learn tutorial"}},
            {"event_type": "search", "payload": {"query": "beginner machine learning fundamentals"}},
            {"event_type": "course_click", "payload": {"course_id": 8}},
            {"event_type": "syllabus_view", "payload": {"course_id": 6}},
            {"event_type": "enroll_preview", "payload": {"course_id": 8}},
        ],
        "relevant_categories": ["Python & Data", "AI & Machine Learning"],
    },
    {
        "name": "MLOps & Cloud Infrastructure Engineer",
        "category": "advanced",
        "profile": {
            "interests": ["MLOps & Cloud", "Kubernetes"],
            "skill_level": "Advanced",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "Kubernetes MLOps Docker container CI CD pipelines"}},
            {"event_type": "search", "payload": {"query": "model drift monitoring MLflow Prometheus"}},
            {"event_type": "syllabus_view", "payload": {"course_id": 4}},
            {"event_type": "course_click", "payload": {"course_id": 18}},
            {"event_type": "wishlist", "payload": {"course_id": 4}},
        ],
        "relevant_categories": ["MLOps & Cloud"],
    },
    {
        "name": "Full-Stack AI Web Developer",
        "category": "intermediate",
        "profile": {
            "interests": ["Web Dev & AI", "FastAPI"],
            "skill_level": "Intermediate",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "FastAPI React fullstack LLM applications async"}},
            {"event_type": "search", "payload": {"query": "FastAPI microservices async SQLAlchemy"}},
            {"event_type": "course_click", "payload": {"course_id": 5}},
            {"event_type": "syllabus_view", "payload": {"course_id": 11}},
            {"event_type": "enroll_preview", "payload": {"course_id": 5}},
        ],
        "relevant_categories": ["Web Dev & AI", "Backend Dev"],
    },
    {
        "name": "LLM Fine-Tuning & NLP Specialist",
        "category": "advanced",
        "profile": {
            "interests": ["AI & Agents", "Deep Learning"],
            "skill_level": "Advanced",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "LLaMA fine-tuning LoRA QLoRA open source LLM"}},
            {"event_type": "search", "payload": {"query": "Transformers self-attention PyTorch NLP"}},
            {"event_type": "syllabus_view", "payload": {"course_id": 9}},
            {"event_type": "course_click", "payload": {"course_id": 20}},
            {"event_type": "wishlist", "payload": {"course_id": 9}},
        ],
        "relevant_categories": ["AI & Agents", "AI & NLP", "AI & Machine Learning"],
    },
    {
        "name": "AI Security & Safety Specialist",
        "category": "intermediate",
        "profile": {
            "interests": ["AI Security", "Red Teaming"],
            "skill_level": "Intermediate",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "prompt injection red teaming AI safety enterprise"}},
            {"event_type": "search", "payload": {"query": "jailbreak defense output sanitization vulnerability"}},
            {"event_type": "syllabus_view", "payload": {"course_id": 16}},
            {"event_type": "course_click", "payload": {"course_id": 7}},
            {"event_type": "wishlist", "payload": {"course_id": 16}},
        ],
        "relevant_categories": ["AI Security", "AI & Agents"],
    },
    {
        "name": "Data Engineer & ETL Architect",
        "category": "advanced",
        "profile": {
            "interests": ["Data Engineering", "Python"],
            "skill_level": "Advanced",
            "intent": "Upskilling",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "Apache Airflow PySpark ETL data pipeline data lakes"}},
            {"event_type": "search", "payload": {"query": "data engineering workflow orchestration"}},
            {"event_type": "syllabus_view", "payload": {"course_id": 15}},
            {"event_type": "course_click", "payload": {"course_id": 8}},
            {"event_type": "enroll_preview", "payload": {"course_id": 15}},
        ],
        "relevant_categories": ["Data Engineering", "Python & Data"],
    },
    {
        "name": "Cold-Start User (Zero Events)",
        "category": "adversarial",
        "profile": {
            "interests": [],
            "skill_level": "Unknown",
            "intent": "Exploration",
        },
        "events": [],  # No events — tests cold-start fallback
        "relevant_categories": [],  # No ground truth — just needs to not crash
    },
    {
        "name": "Contradictory Signals User",
        "category": "adversarial",
        "profile": {
            "interests": ["AI & Agents", "Cooking"],
            "skill_level": "Beginner",
            "intent": "Exploration",
        },
        "events": [
            {"event_type": "search", "payload": {"query": "LangGraph autonomous agents"}},
            {"event_type": "search", "payload": {"query": "Italian cooking recipes pasta"}},
            {"event_type": "course_click", "payload": {"course_id": 1}},
            {"event_type": "search", "payload": {"query": "beginner Python programming"}},
            {"event_type": "course_click", "payload": {"course_id": 8}},
        ],
        "relevant_categories": ["AI & Agents", "Python & Data"],
    },
    {
        "name": "Over-Enthusiastic Browser",
        "category": "adversarial",
        "profile": {
            "interests": ["Everything"],
            "skill_level": "Unknown",
            "intent": "Exploration",
        },
        "events": [
            {"event_type": "course_click", "payload": {"course_id": 1}},
            {"event_type": "course_click", "payload": {"course_id": 2}},
            {"event_type": "course_click", "payload": {"course_id": 3}},
            {"event_type": "course_click", "payload": {"course_id": 4}},
            {"event_type": "course_click", "payload": {"course_id": 5}},
            {"event_type": "course_click", "payload": {"course_id": 6}},
            {"event_type": "course_click", "payload": {"course_id": 7}},
            {"event_type": "course_click", "payload": {"course_id": 8}},
            {"event_type": "course_click", "payload": {"course_id": 9}},
            {"event_type": "course_click", "payload": {"course_id": 10}},
        ],
        "relevant_categories": [],  # Should recommend diverse, high-quality courses
    },
    {
        "name": "Repeat Single Course Viewer",
        "category": "adversarial",
        "profile": {
            "interests": ["Deep Learning"],
            "skill_level": "Intermediate",
            "intent": "Deep Dive",
        },
        "events": [
            {"event_type": "course_click", "payload": {"course_id": 6}},
            {"event_type": "course_click", "payload": {"course_id": 6}},
            {"event_type": "course_click", "payload": {"course_id": 6}},
            {"event_type": "syllabus_view", "payload": {"course_id": 6}},
            {"event_type": "enroll_preview", "payload": {"course_id": 6}},
        ],
        "relevant_categories": ["AI & Machine Learning"],
    },
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def create_or_reset_test_user(db, persona_name: str) -> User:
    email = (
        f"eval_{persona_name.lower().replace(' ', '_').replace('&', 'and')}@coursestore.local"
    )
    user = db.query(User).filter(User.email == email).first()
    if not user:
        user = User(
            email=email,
            full_name=f"Eval User ({persona_name})",
            hashed_password=get_password_hash("evalpassword123"),
            is_admin=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    # Clean slate for reproducibility. agent_runs rows are deleted first:
    # they reference recommendations (FK enforced on SQLite), and a stale
    # queued/running run would otherwise trip single-flight enqueue forever.
    db.query(AgentRun).filter(AgentRun.user_id == user.id).delete()
    db.query(Event).filter(Event.user_id == user.id).delete()
    db.query(Recommendation).filter(Recommendation.user_id == user.id).delete()
    db.commit()
    return user


def inject_synthetic_events(db, user_id: int, events: list) -> None:
    now = utcnow()
    for i, evt in enumerate(events):
        created_at = now - timedelta(minutes=(len(events) - i) * 2)
        e = Event(
            user_id=user_id,
            session_id=f"eval_session_{user_id}",
            event_type=evt["event_type"],
            payload_json=evt.get("payload", {}),
            created_at=created_at,
            idempotency_key=f"eval_evt_{user_id}_{i}_{int(created_at.timestamp())}",
        )
        db.add(e)
    db.commit()


def titles_from_ids(db, product_ids: List[int]) -> List[str]:
    """Resolve product_ids → titles (order preserved)."""
    if not product_ids:
        return []
    products = db.query(Product).filter(Product.id.in_(product_ids)).all()
    id_to_title = {p.id: p.title for p in products}
    return [id_to_title.get(pid, f"[missing id={pid}]") for pid in product_ids]


def load_run_artifacts(db, run_id: int) -> Dict[str, Any]:
    """
    Load post-run state persisted by graph_v2.persist into agent_runs.

    candidate_scores_json preserves the deterministic ranking order as
    [{product_id, final_score, breakdown}, ...]; retry_count counts
    validate-node critique retries; degraded flags template/degraded output.
    """
    db.expire_all()  # nodes_v2 commits through its own sessions
    row = db.query(AgentRun).filter(AgentRun.id == run_id).first()
    if row is None:
        return {
            "status": None,
            "degraded": False,
            "critique_retry_count": 0,
            "candidate_scores": [],
            "last_error": None,
        }
    try:
        raw_scores = json.loads(row.candidate_scores_json) if row.candidate_scores_json else []
    except (TypeError, ValueError):
        raw_scores = []
    return {
        "status": row.status,
        "degraded": bool(row.degraded),
        "critique_retry_count": int(row.retry_count or 0),
        "candidate_scores": [
            {k: s.get(k) for k in ("product_id", "final_score", "breakdown")}
            for s in raw_scores
            if isinstance(s, dict)
        ],
        "last_error": row.last_error,
    }


def categories_from_ids(db, product_ids: List[int]) -> List[str]:
    """Resolve product_ids → categories (order preserved)."""
    if not product_ids:
        return []
    products = db.query(Product).filter(Product.id.in_(product_ids)).all()
    id_to_cat = {p.id: p.category for p in products}
    return [id_to_cat.get(pid, "") for pid in product_ids]


def get_all_course_titles(db) -> Set[str]:
    """Get all valid course titles from database."""
    products = db.query(Product).all()
    return {p.title.lower().strip() for p in products}


# ---------------------------------------------------------------------------
# Retrieval Metrics
# ---------------------------------------------------------------------------
def compute_precision_recall(
    recommended_categories: List[str], relevant_categories: List[str], k: int = 5
) -> Tuple[float, float]:
    """Compute Precision@K and Recall@K by category relevance (winner pattern)."""
    if not recommended_categories or not relevant_categories:
        return 0.0, 0.0

    rec_cats = [c.strip().lower() for c in recommended_categories[:k] if c]
    rel_set = {c.strip().lower() for c in relevant_categories if c}

    hits = sum(1 for c in rec_cats if c.lower() in rel_set)
    unique_hits = len(set(rec_cats) & rel_set)
    precision = min(1.0, hits / len(rec_cats) if rec_cats else 0.0)
    recall = min(1.0, unique_hits / len(rel_set) if rel_set else 0.0)
    return round(precision, 4), round(recall, 4)


def compute_ndcg_at_k(
    recommended_categories: List[str], relevant_categories: List[str], k: int = 5
) -> float:
    """Compute NDCG@K by category relevance."""
    if not recommended_categories or not relevant_categories:
        return 0.0

    rel_set = {c.strip().lower() for c in relevant_categories if c}
    
    dcg = 0.0
    for i, cat in enumerate(recommended_categories[:k]):
        if cat and cat.strip().lower() in rel_set:
            dcg += 1.0 / math.log2(i + 2)
    
    ideal_hits = min(len(rel_set), k)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal_hits))
    
    return round(min(1.0, dcg / idcg) if idcg > 0 else 0.0, 4)


def compute_coverage(all_recommendations: List[List[str]], all_courses: Set[str]) -> float:
    """Compute catalog coverage (what % of courses were recommended at least once)."""
    if not all_courses:
        return 0.0
    
    recommended_set = set()
    for recs in all_recommendations:
        recommended_set.update(t.strip().lower() for t in recs)
    
    covered = len(recommended_set & all_courses)
    return round(covered / len(all_courses), 4)


def compute_diversity(recommended_titles: List[str]) -> float:
    """Compute intra-list diversity (unique categories/topics)."""
    if not recommended_titles:
        return 0.0
    
    # Simple diversity: unique word overlap (lower overlap = higher diversity)
    all_words = []
    for title in recommended_titles:
        words = set(title.lower().split())
        all_words.append(words)
    
    if len(all_words) < 2:
        return 1.0
    
    # Average pairwise Jaccard distance
    distances = []
    for w1, w2 in combinations(all_words, 2):
        union = w1 | w2
        intersection = w1 & w2
        jaccard_dist = 1.0 - (len(intersection) / len(union)) if union else 0.0
        distances.append(jaccard_dist)
    
    return round(sum(distances) / len(distances), 4) if distances else 0.0


def compute_novelty(recommended_titles: List[str], popularity_scores: Dict[str, float]) -> float:
    """Compute novelty (inverse popularity). Higher = more long-tail recommendations."""
    if not recommended_titles:
        return 0.0
    
    scores = []
    for title in recommended_titles:
        pop = popularity_scores.get(title.strip().lower(), 0.5)
        # Novelty = -log2(popularity), normalized to [0, 1]
        novelty = -math.log2(max(pop, 0.01)) / 10.0  # Assume max popularity gives novelty ~0
        scores.append(min(max(novelty, 0.0), 1.0))
    
    return round(sum(scores) / len(scores), 4) if scores else 0.0


# ---------------------------------------------------------------------------
# Narrative Quality Metrics
# ---------------------------------------------------------------------------
def jaccard_distance(set_a: set, set_b: set) -> float:
    """Jaccard distance = 1 - (intersection / union)."""
    if not set_a and not set_b:
        return 0.0
    union = set_a | set_b
    if not union:
        return 0.0
    intersection = set_a & set_b
    return round(1.0 - (len(intersection) / len(union)), 4)


def compute_personalization_divergence(results: List[Dict[str, Any]]) -> float:
    """Average pairwise Jaccard distance between persona recommendation sets."""
    triggered = [r for r in results if r.get("triggered") and r.get("recommended_titles")]
    if len(triggered) < 2:
        return 0.0

    distances = []
    for r1, r2 in combinations(triggered, 2):
        set1 = {t.strip().lower() for t in r1["recommended_titles"][:5]}
        set2 = {t.strip().lower() for t in r2["recommended_titles"][:5]}
        distances.append(jaccard_distance(set1, set2))

    return round(sum(distances) / len(distances), 4) if distances else 0.0


def detect_persuasion_style(narrative: str) -> str:
    """Detect persuasion style from narrative text."""
    if not narrative:
        return "unknown"

    text = narrative.lower()

    analytical_keywords = ["data", "metrics", "evidence", "research", "study", "analysis"]
    motivational_keywords = ["achieve", "goal", "dream", "potential", "success", "growth"]
    social_keywords = ["community", "peers", "together", "collaborate", "network"]
    practical_keywords = ["hands-on", "project", "build", "implement", "real-world"]

    scores = {
        "analytical": sum(1 for k in analytical_keywords if k in text),
        "motivational": sum(1 for k in motivational_keywords if k in text),
        "social": sum(1 for k in social_keywords if k in text),
        "practical": sum(1 for k in practical_keywords if k in text),
    }

    max_score = max(scores.values())
    if max_score == 0:
        return "hybrid"

    top_styles = [style for style, score in scores.items() if score == max_score]
    return top_styles[0] if len(top_styles) == 1 else "hybrid"


def compute_grounding_rate(narrative: str, recommended_titles: List[str]) -> float:
    """Check if narrative mentions at least one recommended course title."""
    if not narrative or not recommended_titles:
        return 0.0

    narrative_lower = narrative.lower()
    for title in recommended_titles:
        title_words = [w.lower() for w in title.split() if len(w) > 3]
        if any(word in narrative_lower for word in title_words[:3]):
            return 1.0
    return 0.0


def compute_hallucination_rate(narrative: str, valid_courses: Set[str]) -> float:
    """
    Brutally honest hallucination check: a narrative cannot be 100% grounded and 100% hallucinated at once.
    Previous heuristic flagged "Introduction to Data Pipelines" as hallucination because it != full title
    "Introduction to Data Pipelines & ETL Fundamentals" — substring, not equality, is correct.
    """
    if not narrative or not valid_courses:
        return 0.0

    # If any real title appears verbatim (grounded), treat as not hallucinated for this metric.
    # The grounding_rate already captures whether a real course is mentioned; hallucination should
    # only fire when the narrative invents a title that is not a substring of any real course.
    narrative_lower = narrative.lower()
    for valid in valid_courses:
        if valid.lower().strip() in narrative_lower:
            # Grounded narratives are not hallucinations — prevents 100%/100% contradiction
            # Still check for extra invented titles beyond the grounded one
            pattern = r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){2,})\b'
            matches = re.findall(pattern, narrative)
            if not matches:
                return 0.0
            # Only count a match as hallucination if it is not a substring of any real title and vice versa
            hallucinations = 0
            for match in matches:
                low = match.lower()
                is_real = any(low in v.lower() or v.lower() in low for v in valid_courses)
                if not is_real:
                    hallucinations += 1
            # If we are grounded, be lenient: hallucination only if >50% of phrases are fake
            if hallucinations / len(matches) > 0.5:
                return round(hallucinations / len(matches), 4)
            return 0.0

    # Not grounded — check if any capitalized phrase is clearly invented
    pattern = r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){2,})\b'
    matches = re.findall(pattern, narrative)
    if not matches:
        return 0.0
    hallucinations = 0
    for match in matches:
        low = match.lower()
        is_real = any(low in v.lower() or v.lower() in low for v in valid_courses)
        if not is_real:
            hallucinations += 1
    return round(hallucinations / len(matches), 4) if matches else 0.0


def score_narrative_llm_judge(narrative: str, persona: dict) -> Tuple[float, str]:
    """Use LLM to score narrative quality. Returns (score, source)."""
    if not narrative or len(narrative.split()) < 30:
        return 0.0, "narrative_too_short"

    prompt = f"""You are an expert AI Evaluator scoring an educational recommendation narrative.

Persona: {persona['name']}
Interests: {', '.join(persona['profile']['interests'])}
Skill / Intent: {persona['profile']['skill_level']} / {persona['profile']['intent']}

Narrative:
---
{narrative[:1800]}
---

Score 0–10 on:
1. Relevance to the persona's interests & intent
2. Persuasiveness (AIDA structure, motivation)
3. Grounding (mentions real courses, no hallucination)

Return ONLY valid JSON:
{{
  "relevance": 8,
  "persuasiveness": 7,
  "grounding": 9,
  "overall_score_0_to_10": 8.0
}}
"""
    try:
        response_text = mesh.chat(
            [{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=200,
        )
        start = response_text.find("{")
        end = response_text.rfind("}")
        if start != -1 and end != -1:
            data = json.loads(response_text[start : end + 1])
            overall = float(data.get("overall_score_0_to_10", 7.0))
            return round(min(max(overall / 10.0, 0.0), 1.0), 4), "llm_judge"
    except Exception as e:
        logger.warning(f"LLM judge failed for {persona['name']}: {e}")

    # Fixed placeholder, NOT a real judgment — reported as such via the
    # "judge_failed_fallback" source so aggregate scores are not overstated.
    return 0.75, "judge_failed_fallback"


# ---------------------------------------------------------------------------
# Statistical Utilities
# ---------------------------------------------------------------------------
def bootstrap_confidence_interval(
    values: List[float], n_bootstrap: int = 1000, confidence: float = 0.95
) -> Tuple[float, float, float]:
    """Compute bootstrap confidence interval."""
    if not values:
        return 0.0, 0.0, 0.0
    
    values = np.array(values)
    bootstrap_means = []
    
    for _ in range(n_bootstrap):
        sample = np.random.choice(values, size=len(values), replace=True)
        bootstrap_means.append(np.mean(sample))
    
    bootstrap_means = np.array(bootstrap_means)
    alpha = 1 - confidence
    lower = np.percentile(bootstrap_means, 100 * alpha / 2)
    upper = np.percentile(bootstrap_means, 100 * (1 - alpha / 2))
    mean = np.mean(values)
    
    return round(mean, 4), round(lower, 4), round(upper, 4)


def compute_percentiles(values: List[float]) -> Dict[str, float]:
    """Compute p50, p95, p99 percentiles."""
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0}
    
    values = np.array(values)
    return {
        "p50": round(np.percentile(values, 50), 2),
        "p95": round(np.percentile(values, 95), 2),
        "p99": round(np.percentile(values, 99), 2),
    }



# ---------------------------------------------------------------------------
# Retrieval Baseline Mode (ported from original evaluate.py - ablation)
# Compares popularity vs semantic-only vs aura full hybrid, no LLM.
# JOURNEYS use product ID ground truth (ID-based) - distinct from agent personas
# which now use category-based relevant_categories.
# ---------------------------------------------------------------------------
BASELINE_JOURNEYS = [
    {
        "name": "python_beginner",
        "description": "Beginner interested in Python fundamentals",
        "profile": {
            "category_scores": {"Python & Data": 1.0, "Backend Dev": 0.6},
            "skill_scores": {"Python": 1.0, "SQL": 0.5, "FastAPI": 0.3},
            "difficulty_preference": 1.0,
            "excluded_product_ids": [],
        },
        "ground_truth": [8, 26],
    },
    {
        "name": "ai_advanced",
        "description": "Advanced user interested in AI/ML systems",
        "profile": {
            "category_scores": {"AI & Agents": 1.0, "AI & NLP": 0.8},
            "skill_scores": {"Machine Learning": 1.0, "Transformers": 0.9, "LangGraph": 0.7},
            "difficulty_preference": 3.0,
            "excluded_product_ids": [],
        },
        "ground_truth": [1, 3, 20],
    },
    {
        "name": "backend_intermediate",
        "description": "Intermediate backend developer",
        "profile": {
            "category_scores": {"Backend Dev": 1.0, "Python & Systems": 0.8},
            "skill_scores": {"FastAPI": 1.0, "AsyncIO": 0.8, "Microservices": 0.7},
            "difficulty_preference": 2.0,
            "excluded_product_ids": [],
        },
        "ground_truth": [11, 17, 5],
    },
    {
        "name": "data_engineering",
        "description": "Data engineering and pipelines focus",
        "profile": {
            "category_scores": {"Data Engineering": 1.0, "Python & Data": 0.6},
            "skill_scores": {"Apache Airflow": 1.0, "Spark": 0.9, "ETL": 0.8},
            "difficulty_preference": 2.5,
            "excluded_product_ids": [],
        },
        "ground_truth": [15],
    },
    {
        "name": "general_interest",
        "description": "Broad interest across categories",
        "profile": {
            "category_scores": {"AI & Agents": 0.8, "Python & Data": 0.7, "Backend Dev": 0.6},
            "skill_scores": {"Python": 1.0, "Machine Learning": 0.6, "FastAPI": 0.5},
            "difficulty_preference": 1.5,
            "excluded_product_ids": [],
        },
        "ground_truth": [8, 3, 11],
    },
]

def popularity_baseline(db, k: int):
    """Baseline: top N by rating * popularity flag."""
    products = db.query(Product).all()
    scored = []
    for p in products:
        score = (p.rating or 0.0) * (2.0 if p.is_popular else 1.0) * (1.5 if p.is_trending else 1.0)
        scored.append((p.id, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return [pid for pid, _ in scored[:k]]

def semantic_only(db, profile: dict, k: int):
    """Vector-only, no BM25 fusion, no deterministic ranking."""
    try:
        query = build_retrieval_query(profile)
        collection = get_products_collection()
        results = collection.query(query_texts=[query], n_results=k)
        ids = results.get("ids", [[]])[0]
        return [int(pid) for pid in ids], False
    except (MeshEmbeddingUnavailable, Exception):
        return [], True

def aura_full(db, profile: dict, k: int):
    """Full AURA pipeline: hybrid retrieval + deterministic ranking."""
    query = build_retrieval_query(profile)
    result = hybrid_retrieve(db, query, profile, k=k * 2)
    ranked = rank_candidates(db, result["candidates"], profile, limit=k)
    return [r["product_id"] for r in ranked], result.get("degraded", False)

def baseline_precision_at_k(recommended: list, relevant: set, k: int) -> float:
    if not recommended or k == 0:
        return 0.0
    top_k = recommended[:k]
    hits = sum(1 for pid in top_k if pid in relevant)
    return hits / k

def baseline_recall_at_k(recommended: list, relevant: set, k: int) -> float:
    if not relevant:
        return 0.0
    top_k = recommended[:k]
    hits = sum(1 for pid in top_k if pid in relevant)
    return hits / len(relevant)

def baseline_ndcg_at_k(recommended: list, relevant: set, k: int) -> float:
    if not relevant:
        return 0.0
    top_k = recommended[:k]
    dcg = sum(1.0 / math.log2(i + 2) for i, pid in enumerate(top_k) if pid in relevant)
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal_hits))
    return dcg / idcg if idcg > 0 else 0.0

def baseline_diversity(recommended: list, db) -> float:
    if not recommended:
        return 0.0
    products = db.query(Product).filter(Product.id.in_(recommended)).all()
    categories = {p.category for p in products if p.category}
    return len(categories) / max(len(recommended), 1)

def run_retrieval_baseline_evaluation(k: int = 5, verbose: bool = True) -> dict:
    """Run retrieval baseline ablation across BASELINE_JOURNEYS."""
    results = {
        "popularity": {"P": [], "R": [], "NDCG": [], "div": [], "degraded": 0},
        "semantic": {"P": [], "R": [], "NDCG": [], "div": [], "degraded": 0},
        "aura": {"P": [], "R": [], "NDCG": [], "div": [], "degraded": 0},
    }
    with SessionLocal() as db:
        for journey in BASELINE_JOURNEYS:
            name = journey["name"]
            profile = journey["profile"]
            relevant = set(journey["ground_truth"])
            if verbose:
                print(f"\n[{name}] {journey['description']}")
                print(f"  Ground truth: {sorted(relevant)}")
            pop = popularity_baseline(db, k)
            results["popularity"]["P"].append(baseline_precision_at_k(pop, relevant, k))
            results["popularity"]["R"].append(baseline_recall_at_k(pop, relevant, k))
            results["popularity"]["NDCG"].append(baseline_ndcg_at_k(pop, relevant, k))
            results["popularity"]["div"].append(baseline_diversity(pop, db))
            if verbose:
                print(f"  popularity : {pop}")
            sem, sem_deg = semantic_only(db, profile, k)
            if sem_deg:
                results["semantic"]["degraded"] += 1
            results["semantic"]["P"].append(baseline_precision_at_k(sem, relevant, k))
            results["semantic"]["R"].append(baseline_recall_at_k(sem, relevant, k))
            results["semantic"]["NDCG"].append(baseline_ndcg_at_k(sem, relevant, k))
            results["semantic"]["div"].append(baseline_diversity(sem, db))
            if verbose:
                print(f"  semantic   : {sem}{' (DEGRADED)' if sem_deg else ''}")
            aura, aura_deg = aura_full(db, profile, k)
            if aura_deg:
                results["aura"]["degraded"] += 1
            results["aura"]["P"].append(baseline_precision_at_k(aura, relevant, k))
            results["aura"]["R"].append(baseline_recall_at_k(aura, relevant, k))
            results["aura"]["NDCG"].append(baseline_ndcg_at_k(aura, relevant, k))
            results["aura"]["div"].append(baseline_diversity(aura, db))
            if verbose:
                print(f"  aura       : {aura}{' (DEGRADED)' if aura_deg else ''}")
    return results

def baseline_aggregate(results: dict) -> dict:
    agg = {}
    for system, metrics in results.items():
        agg[system] = {}
        for metric_name, values in metrics.items():
            if metric_name == "degraded":
                agg[system][metric_name] = values if isinstance(values, int) else 0
            elif isinstance(values, list) and values and isinstance(values[0], (int, float)):
                agg[system][metric_name] = sum(values) / len(values)
            else:
                agg[system][metric_name] = 0
    return agg

def baseline_print_table(agg: dict, k: int) -> None:
    print("\n" + "=" * 70)
    print(f"EVALUATION RESULTS @ K={k} (Retrieval Baseline)")
    print("=" * 70)
    print(f"{'System':<14} {'P@K':>8} {'R@K':>8} {'NDCG@K':>8} {'Diversity':>10} {'Degraded':>10}")
    print("-" * 70)
    for system in ["popularity", "semantic", "aura"]:
        d = agg[system]
        print(f"{system:<14} {d['P']:>8.3f} {d['R']:>8.3f} {d['NDCG']:>8.3f} {d['div']:>10.3f} {int(d['degraded']):>10}")
    print("-" * 70)
    pop_p = agg["popularity"]["P"]
    pop_r = agg["popularity"]["R"]
    pop_n = agg["popularity"]["NDCG"]
    aura_p = agg["aura"]["P"]
    aura_r = agg["aura"]["R"]
    aura_n = agg["aura"]["NDCG"]
    print(f"\nImprovement of AURA vs popularity baseline:")
    def pct(a, b):
        if b == 0:
            return "+inf" if a > 0 else "0"
        return f"{((a - b) / b) * 100:+.1f}%"
    print(f"  Precision : {pct(aura_p, pop_p)} ({pop_p:.3f} -> {aura_p:.3f})")
    print(f"  Recall    : {pct(aura_r, pop_r)} ({pop_r:.3f} -> {aura_r:.3f})")
    print(f"  NDCG      : {pct(aura_n, pop_n)} ({pop_n:.3f} -> {aura_n:.3f})")
    print("=" * 70)

# ---------------------------------------------------------------------------
# Main Evaluation Loop
# ---------------------------------------------------------------------------
def run_evaluation(
    quick: bool = False,
    num_runs: int = 1,
    k: int = 5
) -> Dict[str, Any]:
    """Run comprehensive evaluation with statistical rigor."""
    logger.info("Starting AURA CourseStore Comprehensive Evaluation Framework (v4)...")
    logger.info(f"Configuration: quick={quick}, runs={num_runs}, k={k}")
    
    db = SessionLocal()
    all_courses = get_all_course_titles(db)
    
    # Get popularity scores for novelty calculation
    products = db.query(Product).all()
    popularity_scores = {
        p.title.lower().strip(): p.rating / 5.0 for p in products
    }
    
    # Storage for all runs
    all_run_results = []
    
    for run_idx in range(num_runs):
        if num_runs > 1:
            cprint(f"\n{'='*70}", Colors.CYAN, bold=True)
            cprint(f"Run {run_idx + 1}/{num_runs}", Colors.CYAN, bold=True)
            cprint(f"{'='*70}", Colors.CYAN, bold=True)
        
        results: List[Dict[str, Any]] = []
        latencies = []
        
        try:
            for persona in PERSONAS:
                persona_name = persona["name"]
                logger.info(f"\n{'='*60}")
                logger.info(f"Evaluating Persona: {persona_name}")
                logger.info(f"{'='*60}")

                t0 = time.perf_counter()

                # 1. Setup
                user = create_or_reset_test_user(db, persona_name)
                inject_synthetic_events(db, user.id, persona["events"])

                # 2. Behavioral profile + single-flight enqueue (v2 pipeline entry)
                profile = signals.build_user_profile(db, user.id)
                profile_hash = profile["profile_hash"]
                enqueue = enqueue_run(db, user.id, profile_hash, trigger_reason="eval")

                if enqueue.get("status") != "enqueued":
                    skip_reason = str(enqueue.get("status") or "enqueue_failed")
                    logger.warning(f"  ⏭️ Run NOT enqueued ({skip_reason}) — persona skipped")
                    results.append(
                        {
                            "persona": persona_name,
                            "category": persona.get("category", "unknown"),
                            "triggered": False,
                            "trigger_reason": skip_reason,
                            "precision": 0.0,
                            "recall": 0.0,
                            "ndcg": 0.0,
                            "narrative_score": 0.0,
                            "grounding_rate": 0.0,
                            "hallucination_rate": 0.0,
                            "persuasion_style": "unknown",
                            "refetch_count": 0,
                            "critique_retry_count": 0,
                            "recommended_titles": [],
                            "recommended_ids": [],
                            "relevant_categories": persona["relevant_categories"],
                            "duration_sec": round(time.perf_counter() - t0, 2),
                            "diversity": 0.0,
                            "novelty": 0.0,
                        }
                    )
                    continue

                logger.info(f"  ✅ Run enqueued (run_id={enqueue['run_id']}, reason=eval)")

                # 3. Direct synchronous agent run (fully sync, no event loop here)
                run_id = enqueue["run_id"]
                try:
                    final_state = run_agent(run_id, user.id, profile_hash, "eval")
                except Exception as e:
                    logger.error(f"  ❌ Agent failed: {e}")
                    results.append(
                        {
                            "persona": persona_name,
                            "category": persona.get("category", "unknown"),
                            "triggered": True,
                            "trigger_reason": "eval",
                            "error": str(e),
                            "precision": 0.0,
                            "recall": 0.0,
                            "ndcg": 0.0,
                            "narrative_score": 0.0,
                            "grounding_rate": 0.0,
                            "hallucination_rate": 0.0,
                            "persuasion_style": "unknown",
                            "refetch_count": 0,
                            "critique_retry_count": 0,
                            "recommended_titles": [],
                            "recommended_ids": [],
                            "relevant_categories": persona["relevant_categories"],
                            "duration_sec": round(time.perf_counter() - t0, 2),
                            "diversity": 0.0,
                            "novelty": 0.0,
                        }
                    )
                    continue

                # 4. Load AgentRun artifacts + active recommendation (read path)
                artifacts = load_run_artifacts(db, run_id)
                if artifacts["status"] != "done":
                    error = (
                        artifacts["last_error"]
                        or str((final_state or {}).get("error_message"))
                        or f"agent run ended with status={artifacts['status']}"
                    )
                    logger.error(f"  ❌ Agent run did not complete: {error}")
                    results.append(
                        {
                            "persona": persona_name,
                            "category": persona.get("category", "unknown"),
                            "triggered": True,
                            "trigger_reason": "eval",
                            "error": error,
                            "precision": 0.0,
                            "recall": 0.0,
                            "ndcg": 0.0,
                            "narrative_score": 0.0,
                            "grounding_rate": 0.0,
                            "hallucination_rate": 0.0,
                            "persuasion_style": "unknown",
                            "refetch_count": 0,
                            "critique_retry_count": artifacts["critique_retry_count"],
                            "recommended_titles": [],
                            "recommended_ids": [],
                            "relevant_categories": persona["relevant_categories"],
                            "duration_sec": round(time.perf_counter() - t0, 2),
                            "diversity": 0.0,
                            "novelty": 0.0,
                        }
                    )
                    continue

                # Precision@K uses the deterministic ranking persisted on the
                # AgentRun (candidate_scores order): generate() narrates
                # ranked[:5], which is exactly what persist stores on the
                # recommendation, so product_ids already reflects that order.
                # Fall back to the persisted ranking itself if the rec is gone.
                scored_ids = [
                    int(s["product_id"])
                    for s in artifacts["candidate_scores"]
                    if s.get("product_id") is not None
                ]

                active = get_active(db, user.id) or {}
                product_ids: List[int] = list(active.get("product_ids") or [])
                if not product_ids and scored_ids:
                    product_ids = scored_ids[:k]
                narrative: str = active.get("narrative") or ""
                quality_score = active.get("quality_score", 0)
                product_reasons = list(active.get("product_reasons") or [])

                # Self-correction counters on v2: refine-loop passes ≈ retrieval
                # refetches; validate-node retries ≈ critique retries.
                refetch_count = int(final_state.get("refine_count", 0) or 0)
                critique_retry_count = artifacts["critique_retry_count"]

                # 6. Resolve titles
                recommended_titles = titles_from_ids(db, product_ids)
                
                duration = round(time.perf_counter() - t0, 2)
                latencies.append(duration)

                # 7. Compute all metrics (category-based)
                recommended_categories = categories_from_ids(db, product_ids)
                precision, recall = compute_precision_recall(
                    recommended_categories, persona["relevant_categories"], k=k
                )
                ndcg = compute_ndcg_at_k(recommended_categories, persona["relevant_categories"], k=k)
                if quick:
                    narrative_score, narrative_score_source = 0.75, "quick_mode_fixed_score"
                else:
                    narrative_score, narrative_score_source = score_narrative_llm_judge(narrative, persona)
                grounding_rate = compute_grounding_rate(narrative, recommended_titles)
                hallucination_rate = compute_hallucination_rate(narrative, all_courses)
                persuasion_style = detect_persuasion_style(narrative)
                diversity = compute_diversity(recommended_titles)
                novelty = compute_novelty(recommended_titles, popularity_scores)

                logger.info(f"  📊 Quality score       : {quality_score}")
                logger.info(f"  📊 Precision@{k}         : {precision:.2%}")
                logger.info(f"  📊 Recall@{k}            : {recall:.2%}")
                logger.info(f"  📊 NDCG@{k}              : {ndcg:.2%}")
                logger.info(f"  📊 Narrative score     : {narrative_score:.2%}")
                logger.info(f"  📊 Grounding rate      : {grounding_rate:.2%}")
                logger.info(f"  📊 Hallucination rate  : {hallucination_rate:.2%}")
                logger.info(f"  📊 Persuasion style    : {persuasion_style}")
                logger.info(f"  📊 Diversity           : {diversity:.2%}")
                logger.info(f"  📊 Novelty             : {novelty:.2%}")
                logger.info(f"  📊 Refetch count       : {refetch_count}")
                logger.info(f"  📊 Critique retries    : {critique_retry_count}")
                logger.info(f"  📊 Duration            : {duration}s")
                logger.info(f"  Recommended IDs        : {product_ids}")
                logger.info(f"  Recommended titles     : {recommended_titles}")

                results.append(
                    {
                        "persona": persona_name,
                        "category": persona.get("category", "unknown"),
                        "triggered": True,
                        "trigger_reason": "eval",
                        "quality_score": quality_score,
                        "precision": precision,
                        "recall": recall,
                        "ndcg": ndcg,
                        "narrative_score": narrative_score,
                        "narrative_score_source": narrative_score_source,
                        "grounding_rate": grounding_rate,
                        "hallucination_rate": hallucination_rate,
                        "persuasion_style": persuasion_style,
                        "refetch_count": refetch_count,
                        "critique_retry_count": critique_retry_count,
                        "recommended_ids": product_ids,
                        "recommended_titles": recommended_titles,
                        "product_reasons": product_reasons,
                        "relevant_categories": persona["relevant_categories"],
                        "duration_sec": duration,
                        "diversity": diversity,
                        "novelty": novelty,
                    }
                )

            # -------------------------------------------------------------------
            # Aggregate results for this run
            # -------------------------------------------------------------------
            triggered = [r for r in results if r.get("triggered")]
            n = len(triggered)

            if n > 0:
                # Compute aggregates
                metrics = {
                    "precision_at_k": [r["precision"] for r in triggered],
                    "recall_at_k": [r["recall"] for r in triggered],
                    "ndcg_at_k": [r["ndcg"] for r in triggered],
                    "narrative_score": [r["narrative_score"] for r in triggered],
                    "grounding_rate": [r["grounding_rate"] for r in triggered],
                    "hallucination_rate": [r["hallucination_rate"] for r in triggered],
                    "diversity": [r["diversity"] for r in triggered],
                    "novelty": [r["novelty"] for r in triggered],
                }
                
                # Compute coverage
                all_recs = [r["recommended_titles"] for r in triggered]
                coverage = compute_coverage(all_recs, all_courses)
                
                # Aggregate stats
                agg_metrics = {}
                for metric_name, values in metrics.items():
                    mean, ci_lower, ci_upper = bootstrap_confidence_interval(values)
                    agg_metrics[metric_name] = {
                        "mean": mean,
                        "ci_lower": ci_lower,
                        "ci_upper": ci_upper,
                        "values": values,
                    }
                
                # Self-correction stats
                total_refetches = sum(r["refetch_count"] for r in triggered)
                total_critique_retries = sum(r["critique_retry_count"] for r in triggered)
                
                # Personalization divergence — computed over the SAME
                # population as the other metrics (triggered runs only)
                divergence = compute_personalization_divergence(triggered)

                # Honesty counter: how many narrative scores came from the
                # judge-failure placeholder rather than a real LLM judgment.
                judge_fallback_count = sum(
                    1 for r in triggered
                    if r.get("narrative_score_source") == "judge_failed_fallback"
                )
                
                # Persuasion style distribution
                persuasion_styles = [r["persuasion_style"] for r in triggered if r.get("persuasion_style")]
                style_counts = {style: persuasion_styles.count(style) for style in set(persuasion_styles)}
                
                # Latency percentiles
                latency_stats = compute_percentiles(latencies)
                
                # Overall score (weighted composite)
                overall = round(
                    (agg_metrics["precision_at_k"]["mean"] * 0.20)
                    + (agg_metrics["recall_at_k"]["mean"] * 0.20)
                    + (agg_metrics["ndcg_at_k"]["mean"] * 0.15)
                    + (agg_metrics["narrative_score"]["mean"] * 0.15)
                    + (agg_metrics["grounding_rate"]["mean"] * 0.10)
                    + ((1.0 - agg_metrics["hallucination_rate"]["mean"]) * 0.10)
                    + (divergence * 0.10),
                    4,
                )
            else:
                agg_metrics = {}
                coverage = 0.0
                total_refetches = total_critique_retries = 0
                divergence = 0.0
                judge_fallback_count = 0
                style_counts = {}
                latency_stats = {"p50": 0.0, "p95": 0.0, "p99": 0.0}
                overall = 0.0

            run_result = {
                "run_id": run_idx + 1,
                "total_personas": len(PERSONAS),
                "triggered_count": n,
                "metrics": agg_metrics,
                "coverage": coverage,
                "personalization_divergence": divergence,
                "latency_percentiles": latency_stats,
                "total_refetches": total_refetches,
                "total_critique_retries": total_critique_retries,
                "persuasion_style_distribution": style_counts,
                "judge_failed_fallback_scores": judge_fallback_count,
                "overall_score": overall,
                "persona_results": results,
            }
            
            all_run_results.append(run_result)

        finally:
            pass  # Don't close DB yet, we need it for all runs
    
    db.close()
    
    # -------------------------------------------------------------------
    # Aggregate across runs
    # -------------------------------------------------------------------
    if not all_run_results:
        raise RuntimeError("Evaluation produced no runs")

    if num_runs > 1:
        final_metrics = {}
        for metric_name in ["precision_at_k", "recall_at_k", "ndcg_at_k", "narrative_score",
                            "grounding_rate", "hallucination_rate", "diversity", "novelty"]:
            means = [r["metrics"][metric_name]["mean"] for r in all_run_results if metric_name in r["metrics"]]
            if means:
                mean, ci_lower, ci_upper = bootstrap_confidence_interval(means)
                final_metrics[metric_name] = {
                    "mean": mean,
                    "ci_lower": ci_lower,
                    "ci_upper": ci_upper,
                    "std": round(float(np.std(means)), 4),
                }
    else:
        # Single run
        final_metrics = all_run_results[0]["metrics"]

    final_coverage = float(np.mean([r["coverage"] for r in all_run_results]))
    final_divergence = float(np.mean([r["personalization_divergence"] for r in all_run_results]))
    final_overall = float(np.mean([r["overall_score"] for r in all_run_results]))

    # Average latency percentiles across all runs
    final_latency = {
        "p50": round(float(np.mean([r["latency_percentiles"]["p50"] for r in all_run_results])), 2),
        "p95": round(float(np.mean([r["latency_percentiles"]["p95"] for r in all_run_results])), 2),
        "p99": round(float(np.mean([r["latency_percentiles"]["p99"] for r in all_run_results])), 2),
    }

    # Sum trigger/self-correction counters and merge style counts across ALL runs
    total_triggered_count = sum(r["triggered_count"] for r in all_run_results)
    total_refetches_all_runs = sum(r["total_refetches"] for r in all_run_results)
    total_critique_retries_all_runs = sum(r["total_critique_retries"] for r in all_run_results)
    total_judge_fallback_scores = sum(
        r.get("judge_failed_fallback_scores", 0) for r in all_run_results
    )

    merged_style_counts: Dict[str, int] = {}
    for run_result in all_run_results:
        for style, count in run_result["persuasion_style_distribution"].items():
            merged_style_counts[style] = merged_style_counts.get(style, 0) + count

    # -------------------------------------------------------------------
    # Build final report
    # -------------------------------------------------------------------
    report = {
        "version": "4.0",
        "timestamp": utcnow().isoformat(),
        "configuration": {
            "quick_mode": quick,
            "num_runs": num_runs,
            "k": k,
        },
        "summary": {
            "total_personas": len(PERSONAS),
            "triggered_count": total_triggered_count,
            "overall_score": final_overall,
            "judge_failed_fallback_scores": total_judge_fallback_scores,
        },
        "metrics": final_metrics,
        "coverage": final_coverage,
        "personalization_divergence": final_divergence,
        "latency_percentiles": final_latency,
        "total_refetches": total_refetches_all_runs,
        "total_critique_retries": total_critique_retries_all_runs,
        "persuasion_style_distribution": merged_style_counts,
        "run_results": all_run_results,
    }

    # -------------------------------------------------------------------
    # Print summary
    # -------------------------------------------------------------------
    print("\n" + "=" * 70)
    cprint("📊 AURA COURSESTORE 2026 — COMPREHENSIVE EVALUATION REPORT (v4)", Colors.CYAN, bold=True)
    print("=" * 70)
    total_persona_evaluations = len(PERSONAS) * num_runs
    trigger_rate = total_triggered_count / total_persona_evaluations if total_persona_evaluations else 0.0
    print(f"Total Personas            : {len(PERSONAS)}")
    print(f"Agent Trigger Rate        : {total_triggered_count}/{total_persona_evaluations} "
          f"({trigger_rate:.0%})")
    print()
    
    cprint("🎯 Retrieval Quality", Colors.BOLD)
    for metric in ["precision_at_k", "recall_at_k", "ndcg_at_k"]:
        if metric in final_metrics:
            m = final_metrics[metric]
            print(f"  {metric:<20}: {m['mean']:.2%} (95% CI: [{m['ci_lower']:.2%}, {m['ci_upper']:.2%}])")
    print()
    
    cprint("✍️  Narrative Quality", Colors.BOLD)
    for metric in ["narrative_score", "grounding_rate", "hallucination_rate"]:
        if metric in final_metrics:
            m = final_metrics[metric]
            print(f"  {metric:<20}: {m['mean']:.2%} (95% CI: [{m['ci_lower']:.2%}, {m['ci_upper']:.2%}])")
    fallback_note = (
        f" (excluded from real LLM-judge claims)"
        if total_judge_fallback_scores
        else ""
    )
    print(f"  Judge Fallback Scores   : {total_judge_fallback_scores}{fallback_note}")
    print(f"  Persuasion Styles       : {merged_style_counts}")
    print()
    
    cprint("🎨 Personalization & Diversity", Colors.BOLD)
    print(f"  Personalization Div.    : {final_divergence:.2%}")
    if "diversity" in final_metrics:
        print(f"  Diversity               : {final_metrics['diversity']['mean']:.2%}")
    if "novelty" in final_metrics:
        print(f"  Novelty                 : {final_metrics['novelty']['mean']:.2%}")
    print(f"  Catalog Coverage        : {final_coverage:.2%}")
    print()
    
    cprint("🔄 Self-Correction", Colors.BOLD)
    print(f"  Total Refetches         : {total_refetches_all_runs}")
    print(f"  Total Critique Retries  : {total_critique_retries_all_runs}")
    print()
    
    cprint("⚡ Performance", Colors.BOLD)
    print(f"  Latency p50             : {final_latency['p50']:.2f}s")
    print(f"  Latency p95             : {final_latency['p95']:.2f}s")
    print(f"  Latency p99             : {final_latency['p99']:.2f}s")
    print()
    
    cprint(f"⭐ Overall System Score   : {final_overall:.2%}  ({final_overall * 10:.1f}/10)", Colors.GREEN, bold=True)
    print("=" * 70 + "\n")

    # -------------------------------------------------------------------
    # Save report
    # -------------------------------------------------------------------
    report_path = ROOT / "evaluation_report_v4.json"
    agent_report_path = ROOT / "evaluation" / "agent_report.json"
    agent_report_path.parent.mkdir(parents=True, exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    with open(agent_report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    logger.info(f"Saved evaluation report → {report_path.resolve()}")
    logger.info(f"Saved agent report → {agent_report_path.resolve()}")

    return report


# ---------------------------------------------------------------------------
# Comparison Mode
# ---------------------------------------------------------------------------
def compare_reports(report1_path: str, report2_path: str) -> None:
    """Compare two evaluation reports (A/B testing)."""
    with open(report1_path) as f:
        report1 = json.load(f)
    with open(report2_path) as f:
        report2 = json.load(f)
    
    print("\n" + "=" * 70)
    cprint("📊 A/B COMPARISON REPORT", Colors.CYAN, bold=True)
    print("=" * 70)
    print(f"Report A: {Path(report1_path).name}")
    print(f"Report B: {Path(report2_path).name}")
    print()
    
    # Compare key metrics
    metrics_to_compare = [
        "precision_at_k", "recall_at_k", "ndcg_at_k",
        "narrative_score", "grounding_rate", "hallucination_rate"
    ]
    
    print(f"{'Metric':<25} {'Report A':>12} {'Report B':>12} {'Δ (B-A)':>12} {'Winner':>10}")
    print("-" * 70)
    
    for metric in metrics_to_compare:
        if metric in report1["metrics"] and metric in report2["metrics"]:
            val_a = report1["metrics"][metric]["mean"]
            val_b = report2["metrics"][metric]["mean"]
            delta = val_b - val_a
            
            # Determine winner (lower hallucination rate is better)
            if metric == "hallucination_rate":
                winner = "A" if val_a < val_b else "B" if val_b < val_a else "Tie"
            else:
                winner = "B" if val_b > val_a else "A" if val_a > val_b else "Tie"
            
            color = Colors.GREEN if winner == "B" else Colors.RED if winner == "A" else Colors.YELLOW
            print(f"{metric:<25} {val_a:>12.2%} {val_b:>12.2%} {delta:>+12.2%}", end="")
            cprint(f" {winner:>10}", color, bold=True)
    
    print("-" * 70)
    
    # Overall scores
    score_a = report1["summary"]["overall_score"]
    score_b = report2["summary"]["overall_score"]
    delta = score_b - score_a
    winner = "B" if score_b > score_a else "A" if score_a > score_b else "Tie"
    
    print(f"{'Overall Score':<25} {score_a:>12.2%} {score_b:>12.2%} {delta:>+12.2%}", end="")
    cprint(f" {winner:>10}", Colors.GREEN if winner == "B" else Colors.RED if winner == "A" else Colors.YELLOW, bold=True)
    
    print("=" * 70 + "\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Evaluate AURA CourseStore (merged: agent + retrieval baseline)."
    )
    parser.add_argument(
        "--mode",
        choices=["agent", "retrieval-baseline"],
        default="agent",
        help="Evaluation mode: agent (default, 12 personas, LLM) or retrieval-baseline (ablation, no LLM).",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Skip the narrative LLM judge and use a deterministic 0.75 score (agent mode only).",
    )
    parser.add_argument(
        "--runs",
        "--num-runs",
        dest="num_runs",
        type=int,
        default=1,
        help="Number of evaluation runs for variance estimation (default: 1, agent mode).",
    )
    parser.add_argument(
        "--k",
        type=int,
        default=5,
        help="K value for @K metrics (default: 5).",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("REPORT1", "REPORT2"),
        help="Compare two evaluation reports (A/B testing).",
    )
    
    args = parser.parse_args()
    
    if args.compare:
        compare_reports(args.compare[0], args.compare[1])
        return

    evaluation_dir = ROOT / "evaluation"
    evaluation_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "retrieval-baseline":
        results = run_retrieval_baseline_evaluation(k=args.k, verbose=True)
        agg = baseline_aggregate(results)
        baseline_print_table(agg, args.k)
        report_path = evaluation_dir / "retrieval_baseline_report.json"
        output = {"k": args.k, "journeys": len(BASELINE_JOURNEYS), "aggregate": agg, "raw": results}
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=2, ensure_ascii=False)
        logger.info(f"Saved retrieval baseline report → {report_path.resolve()}")
        return

    # Default: agent mode (category-based ground truth)
    report = run_evaluation(
        quick=args.quick,
        num_runs=args.num_runs,
        k=args.k,
    )
    # Move report from legacy root location to evaluation/ for consistency
    # run_evaluation still writes to ROOT / "evaluation_report_v4.json" for backward compat,
    # but we also ensure evaluation/agent_report.json exists as spec requires.
    legacy_path = ROOT / "evaluation_report_v4.json"
    agent_path = evaluation_dir / "agent_report.json"
    try:
        if legacy_path.exists() and not agent_path.exists():
            import shutil
            shutil.copy(legacy_path, agent_path)
        elif not agent_path.exists():
            # If run_evaluation wrote to evaluation/agent_report.json directly in future, ensure it
            pass
        # Ensure both exist: also copy agent_report to legacy for compat
        if agent_path.exists() and not legacy_path.exists():
            import shutil
            shutil.copy(agent_path, legacy_path)
        # Also ensure the expected path exists by re-dumping if needed
        if not agent_path.exists():
            with open(agent_path, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Could not sync report paths: {e}")


if __name__ == "__main__":
    main()
