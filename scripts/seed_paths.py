import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import logging

from app.core.database import SessionLocal
from app.models import Product
from app.models.path import Path, PathStep

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Editorial learning paths. Steps reference REAL catalog product TITLES
# (resolved to IDs at runtime) in genuine Beginner -> Intermediate ->
# Advanced progression. Paths are editorial rows — NOT products.
PATHS_DATA = [
    (
        "ai-agents-track",
        "AI Agents Track",
        "From your first GenAI app through production RAG to autonomous multi-agent systems.",
        "AI & Agents",
        [
            "Generative AI Application Development with Python",
            "Advanced Prompt Engineering & Agent Design Patterns",
            "Production RAG Architecture & Vector DB Optimization",
            "Master Class: Agentic AI Systems with LangGraph & LangChain",
            "Building Autonomous Multi-Agent Workflows",
        ],
    ),
    (
        "ml-foundations",
        "Machine Learning Foundations",
        "Math and Python fundamentals, then deep learning, boosting, and RLHF-level systems.",
        "AI & Machine Learning",
        [
            "Math Foundations for Machine Learning: Linear Algebra & Calculus",
            "Python for Data Science & Machine Learning Masterclass",
            "Deep Learning & Neural Networks Fundamentals",
            "Ensemble Methods & Gradient Boosting with XGBoost",
            "Reinforcement Learning from Human Feedback (RLHF)",
        ],
    ),
    (
        "full-stack-developer",
        "Full Stack Developer",
        "Modern frontend architecture, streaming AI interfaces, and real-time backends.",
        "Web Dev",
        [
            "Web Foundations: HTML, CSS & Modern JavaScript",
            "React Hooks & Component Architecture",
            "Streaming Chat Interfaces with React & TypeScript",
            "Full-Stack LLM Applications with FastAPI & React",
            "Real-Time Collaborative Apps with WebSockets & FastAPI",
        ],
    ),
    (
        "mlops-engineer",
        "MLOps Engineer",
        "Containerize, orchestrate, and automate ML lifecycles with Docker, Kubernetes, and CI/CD.",
        "MLOps & Cloud",
        [
            "Docker & Kubernetes for Machine Learning Engineers",
            "Kubernetes & Helm Masterclass for DevOps",
            "MLOps Bootcamp: CI/CD, Model Monitoring & Kubernetes",
            "Event-Driven Microservices with Kafka & gRPC",
        ],
    ),
    (
        "python-engineering",
        "Python Engineering",
        "Script, test, and harden Python — from CLI automation to high-performance services.",
        "Python & Systems",
        [
            "Python Scripting & Command-Line Automation",
            "Python Testing & Quality Assurance with Pytest",
            "Async Python Programming & High-Performance AsyncIO",
            "Test Automation for Web Apps with Playwright & pytest",
            "High-Performance Python: Profiling, Memory & Optimization",
        ],
    ),
    (
        "data-engineer",
        "Data Engineer",
        "SQL and ETL foundations, streaming pipelines, and large-scale analytics with Airflow & Spark.",
        "Data Engineering",
        [
            "SQL Fundamentals: Queries, Joins & Indexes",
            "Introduction to Data Pipelines & ETL Fundamentals",
            "Practical SQL for Data Analysis",
            "Streaming Data Pipelines with Apache Kafka",
            "Data Engineering Pipelines with Apache Airflow & Spark",
        ],
    ),
]


def seed_paths() -> None:
    db = SessionLocal()
    try:
        # Resolve every referenced title up front; fail loudly listing misses.
        all_titles = [t for (_, _, _, _, titles) in PATHS_DATA for t in titles]
        rows = db.query(Product.id, Product.title).filter(Product.title.in_(all_titles)).all()
        title_to_id = {title: pid for (pid, title) in rows}

        missing = sorted({t for t in all_titles if t not in title_to_id})
        if missing:
            logger.error(
                "seed_paths: %d referenced product title(s) not found in the catalog "
                "(run scripts/seed_data.py first or fix the titles below):",
                len(missing),
            )
            for t in missing:
                logger.error("  MISSING TITLE: %s", t)
            raise SystemExit(1)

        created = []
        updated = []
        for slug, title, description, category, step_titles in PATHS_DATA:
            existing = db.query(Path).filter(Path.slug == slug).first()
            if existing:
                # Upgrade in place: replace steps with the current curated
                # sequence (paths are editorial; the catalog may have grown).
                existing.title = title
                existing.description = description
                existing.category = category
                # Delete old rows immediately — cascade-deferred deletes would
                # collide with the new INSERTs on uq_path_step_order.
                db.query(PathStep).filter(PathStep.path_id == existing.id).delete(
                    synchronize_session=False
                )
                db.flush()
                for order, product_title in enumerate(step_titles, start=1):
                    existing.steps.append(
                        PathStep(
                            product_id=title_to_id[product_title],
                            step_order=order,
                        )
                    )
                updated.append(slug)
                continue

            path = Path(
                slug=slug,
                title=title,
                description=description,
                category=category,
            )
            for order, product_title in enumerate(step_titles, start=1):
                path.steps.append(
                    PathStep(
                        product_id=title_to_id[product_title],
                        step_order=order,
                    )
                )
            db.add(path)
            created.append(slug)

        db.commit()

        print()
        print("=" * 72)
        print(f'{"slug":<24} {"category":<24} {"steps":>5}  status')
        print("-" * 72)
        for idx, (slug, _, _, category, step_titles) in enumerate(PATHS_DATA):
            if slug in updated:
                status = "updated"
            elif slug in created:
                status = "created"
            else:
                status = "skipped"
            print(f"{slug:<24} {category:<24} {len(step_titles):>5}  {status}")
        print("-" * 72)
        print(
            f"created: {len(created)} | updated: {len(updated)} | "
            f"total paths defined: {len(PATHS_DATA)}"
        )
        print("=" * 72)
    finally:
        db.close()


if __name__ == "__main__":
    seed_paths()
