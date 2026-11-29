"""Narrative-generation tests (formerly v1 persuasion-style selection).

Ported from the retired v1 pipeline. Current v2 reality: there is a single
GENERATE_NARRATIVE_PROMPT — the five-way persuasion-style taxonomy
(_infer_persuasion_style + per-style prompt variants) was v1-only and is
REMOVED with no v2 equivalent. What survives is the protective intent: the
narrative prompt must be grounded in the ranked shortlist and the user's
profile signals, and the NARRATIVE:/REASONS: contract must be parsed.
"""
from app.agent import nodes_v2


def test_generate_builds_grounded_prompt_and_parses_narrative(monkeypatch):
    """generate() feeds shortlist titles + profile signals to the LLM and
    extracts the narrative from the NARRATIVE: section of the reply."""
    captured = {}

    def _recorder(messages, **kwargs):
        captured["messages"] = messages
        captured.update(kwargs)
        return (
            "NARRATIVE: Python AI Mastery matches your recent deep dives and your "
            "intermediate skill level; LangGraph Masterclass extends it toward "
            "production agent work."
        )

    monkeypatch.setattr(nodes_v2.mesh, "chat", _recorder)
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: True)

    ranked = [
        {"product_id": 1, "title": "Python AI Mastery", "category": "AI & Agents",
         "level": "Intermediate", "final_score": 0.9},
        {"product_id": 2, "title": "LangGraph Masterclass", "category": "AI & Agents",
         "level": "Advanced", "final_score": 0.8},
        {"product_id": 3, "title": "Embeddings 101", "category": "AI & NLP",
         "level": "Beginner", "final_score": 0.7},
    ]
    state = {
        "user_id": 1,
        "profile": {
            "category_scores": {"AI & Agents": 6},
            "skill_scores": {"Python Basics": 4},
            "difficulty_preference": 2.0,
        },
        "ranked_candidates": ranked,
        "retrieval_degraded": False,
    }

    out = nodes_v2.generate(state)

    prompt_content = captured["messages"][0]["content"]
    # Grounding: the prompt carries the actual shortlist titles...
    assert "Python AI Mastery" in prompt_content
    assert "LangGraph Masterclass" in prompt_content
    # ...and the user's dominant profile signals
    assert "AI & Agents" in prompt_content
    assert "Python Basics" in prompt_content
    assert int(captured["max_tokens"]) > 0

    # Output contract: product ids come from deterministic ranking, narrative
    # from the parsed NARRATIVE: section (no prefix leakage).
    assert out["product_ids"] == [1, 2, 3]
    assert out["narrative"].startswith("Python AI Mastery matches")
    assert "NARRATIVE:" not in out["narrative"]
    assert out["retrieval_degraded"] is False


def test_generate_falls_back_to_template_on_llm_failure(monkeypatch):
    """An LLM crash must degrade to the template narrative, never raise."""
    def _boom(messages, **kwargs):
        raise Exception("API connection error")

    monkeypatch.setattr(nodes_v2.mesh, "chat", _boom)
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: True)

    ranked = [
        {"product_id": 5, "title": "Prompt Engineering", "category": "AI & Agents",
         "level": "Intermediate", "final_score": 0.75},
    ]
    out = nodes_v2.generate({"user_id": 1, "profile": {}, "ranked_candidates": ranked,
                             "retrieval_degraded": False})

    assert out["retrieval_degraded"] is True
    assert "Prompt Engineering" in out["narrative"]
    assert out["product_ids"] == [5]
