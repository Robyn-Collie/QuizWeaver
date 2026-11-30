"""
Reusable quiz generation function for QuizWeaver.

Extracts the core quiz generation logic from main.py:handle_generate()
into a function that can be called by both the CLI and the web frontend.
Uses MockLLMProvider by default for zero-cost development.

Run tests with: python -m pytest tests/test_quiz_generator.py -v
"""

import copy
import json
import logging
from typing import List, Optional

from sqlalchemy.orm import Session

from src.agents import run_agentic_pipeline
from src.classroom import get_class
from src.cognitive_frameworks import validate_distribution
from src.database import Question, Quiz
from src.llm_provider import ProviderError

logger = logging.getLogger(__name__)


def generate_quiz(
    session: Session,
    class_id: int,
    config: dict,
    num_questions: int = 20,
    grade_level: Optional[str] = None,
    sol_standards: Optional[List[str]] = None,
    cognitive_framework: Optional[str] = None,
    cognitive_distribution: Optional[dict] = None,
    difficulty: int = 3,
    provider_name: Optional[str] = None,
    topics: str = "",
    content_text: str = "",
    question_types: Optional[List[str]] = None,
    context_pack_id: Optional[int] = None,
) -> Optional[Quiz]:
    """
    Generate a quiz for a given class using the agentic pipeline.

    Args:
        session: SQLAlchemy session (caller is responsible for lifecycle)
        class_id: ID of the Class to generate for
        config: Application config dict (must include llm.provider)
        num_questions: Number of questions to request (default 20)
        grade_level: Override grade level; falls back to class grade_level,
                     then config default
        sol_standards: List of SOL standards to target; falls back to config
        cognitive_framework: "blooms" or "dok" or None
        cognitive_distribution: dict mapping level number to question count
        difficulty: Difficulty level 1-5 (default 3)
        provider_name: Override provider (e.g., "openai", "mock"). If None,
                       uses config default.
        topics: Comma-separated topics string (e.g., "cell transport, osmosis")
        content_text: Free-text content/instructions for quiz generation
        question_types: List of allowed question types (e.g., ["mc", "tf", "short_answer"])
        context_pack_id: Optional saved context pack (ADR 0004) for this class. When given,
                         its reviewed pieces replace the class context built from lesson logs.

    Returns:
        A Quiz ORM object with questions attached, or None on failure
    """
    # Apply provider override if specified
    run_config = config
    if provider_name:
        run_config = copy.deepcopy(config)
        run_config["llm"]["provider"] = provider_name

    # Validate class exists
    class_obj = get_class(session, class_id)
    if class_obj is None:
        logger.warning("generate_quiz: class_id=%s not found", class_id)
        return None

    # Load the selected context pack; it must belong to this class
    pack = None
    if context_pack_id is not None:
        from src.context_pack import get_pack

        pack = get_pack(session, context_pack_id, class_id)
        if pack is None:
            logger.warning("generate_quiz: context pack %s not found for class %s", context_pack_id, class_id)
            return None

    # Resolve grade level: explicit arg > class > config default
    resolved_grade = grade_level
    if resolved_grade is None:
        resolved_grade = class_obj.grade_level
    if resolved_grade is None:
        resolved_grade = config.get("generation", {}).get("default_grade_level", "7th Grade Science")

    # Resolve SOL standards: explicit arg > config default
    resolved_sol = sol_standards
    if resolved_sol is None and pack is not None and pack.standard_codes and pack.piece("standards").included:
        resolved_sol = list(pack.standard_codes)
    if resolved_sol is None:
        resolved_sol = config.get("generation", {}).get("sol_standards", [])

    # Validate cognitive distribution if provided
    validated_framework = cognitive_framework
    validated_distribution = cognitive_distribution
    if cognitive_framework and cognitive_distribution:
        is_valid, error_msg = validate_distribution(cognitive_framework, cognitive_distribution, num_questions)
        if not is_valid:
            logger.warning("generate_quiz: invalid cognitive distribution: %s", error_msg)
            validated_framework = None
            validated_distribution = None

    # Build style profile
    resolved_question_types = question_types or ["mc", "tf"]
    style_profile = {
        "grade_level": resolved_grade,
        "sol_standards": resolved_sol,
        "num_questions": num_questions,
        "cognitive_framework": validated_framework,
        "cognitive_distribution": validated_distribution,
        "difficulty": difficulty,
        "provider": run_config.get("llm", {}).get("provider", "mock"),
        "model": run_config.get("llm", {}).get("model"),
        "topics": topics,
        "question_types": resolved_question_types,
    }
    if pack is not None:
        style_profile["context_pack_id"] = pack.id

    # Create quiz record with status "generating"
    quiz_title = config.get("generation", {}).get("quiz_title", "Generated Quiz")
    new_quiz = Quiz(
        title=quiz_title,
        class_id=class_id,
        status="generating",
        style_profile=json.dumps(style_profile),
    )
    session.add(new_quiz)
    session.commit()

    # Build content_summary from user-provided topics + content_text
    content_parts = []
    if content_text:
        content_parts.append(content_text)
    if topics:
        content_parts.append(f"Topics: {topics}")
    content_summary = "\n\n".join(content_parts)

    # Build generation context
    context = {
        "content_summary": content_summary,
        "user_provided_content": bool(content_text or topics),
        "structured_data": [],
        "retake_text": "",
        "num_questions": num_questions,
        "images": [],
        "image_ratio": run_config.get("generation", {}).get("target_image_ratio", 0.0),
        "grade_level": resolved_grade,
        "sol_standards": resolved_sol,
        "cognitive_framework": validated_framework,
        "cognitive_distribution": validated_distribution,
        "difficulty": difficulty,
    }
    if pack is not None:
        context["context_pack"] = pack.to_dict()
    # Only include question_types in context when explicitly provided
    if question_types:
        context["question_types"] = resolved_question_types

    # Run the agentic pipeline (enriches context with class lessons/knowledge)
    generation_metadata = None
    try:
        pipeline_result = run_agentic_pipeline(run_config, context, class_id=class_id, web_mode=True)
        # Unpack tuple (questions, metadata)
        if isinstance(pipeline_result, tuple) and len(pipeline_result) == 2:
            questions_data, generation_metadata = pipeline_result
        else:
            # Backward compat: old callers may return a plain list
            questions_data = pipeline_result
    except ProviderError:
        # Let ProviderError propagate to the caller with its user_message intact
        new_quiz.status = "failed"
        session.commit()
        raise
    except Exception as e:
        logger.error("generate_quiz: pipeline crashed: %s", e)
        new_quiz.status = "failed"
        session.commit()
        return None

    if not questions_data:
        logger.warning("generate_quiz: pipeline returned no questions")
        new_quiz.status = "failed"
        session.commit()
        return None

    # Store questions
    for idx, q_data in enumerate(questions_data):
        question_record = Question(
            quiz_id=new_quiz.id,
            question_type=q_data.get("type"),
            title=q_data.get("title"),
            text=q_data.get("text"),
            points=q_data.get("points"),
            sort_order=idx,
            data=q_data,
        )
        session.add(question_record)

    # Check if critic approved the quiz
    critic_approved = True
    if generation_metadata and isinstance(generation_metadata, dict):
        metrics = generation_metadata.get("metrics", {})
        critic_approved = metrics.get("approved", True)

    new_quiz.status = "generated" if critic_approved else "needs_review"
    if generation_metadata:
        new_quiz.generation_metadata = json.dumps(generation_metadata)
    session.commit()

    # Refresh to populate the questions relationship
    session.refresh(new_quiz)

    return new_quiz
