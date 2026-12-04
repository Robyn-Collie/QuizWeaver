"""
Tests for all CLI command modules in src/cli/.

Tests each handler function directly with a temporary database,
mock config, and argparse.Namespace objects.
"""

import argparse
import json
import os
import tempfile

import pytest

from src.classroom import create_class
from src.database import (
    LessonPlan,
    Question,
    Quiz,
    Rubric,
    StudySet,
    get_engine,
    get_session,
    init_db,
)
from src.lesson_tracker import log_lesson

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def temp_db():
    """Create a temporary database and return (engine, session, db_path)."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db_path = tmp.name
    engine = get_engine(db_path)
    init_db(engine)
    session = get_session(engine)
    yield engine, session, db_path
    session.close()
    engine.dispose()
    try:
        os.remove(db_path)
    except OSError:
        pass


@pytest.fixture
def mock_config(temp_db):
    """Return a config dict pointing to the temp database with mock provider."""
    _, _, db_path = temp_db
    return {
        "paths": {"database_file": db_path},
        "llm": {"provider": "mock"},
        "generation": {"default_grade_level": "7th Grade"},
    }


@pytest.fixture
def sample_class(temp_db):
    """Create a sample class and return its ID."""
    _, session, _ = temp_db
    cls = create_class(session, name="Test Class", grade_level="7th Grade", subject="Science")
    return cls.id


@pytest.fixture
def sample_quiz(temp_db, sample_class):
    """Create a sample quiz with questions and return its ID."""
    _, session, _ = temp_db
    quiz = Quiz(
        title="Test Quiz",
        class_id=sample_class,
        status="generated",
        style_profile=json.dumps({"grade_level": "7th Grade", "sol_standards": ["SOL 7.1"]}),
    )
    session.add(quiz)
    session.commit()

    # Add questions
    for i in range(3):
        q_data = {
            "type": "mc",
            "text": f"Question {i + 1}: What is the answer?",
            "options": ["Option A", "Option B", "Option C", "Option D"],
            "correct_index": 0,
            "correct_answer": "Option A",
            "cognitive_level": "Remember",
            "cognitive_framework": "blooms",
        }
        q = Question(
            quiz_id=quiz.id,
            question_type="mc",
            text=q_data["text"],
            points=5,
            sort_order=i,
            data=json.dumps(q_data),
        )
        session.add(q)
    session.commit()
    return quiz.id


@pytest.fixture
def sample_lesson(temp_db, sample_class):
    """Create a sample lesson and return its ID."""
    _, session, _ = temp_db
    lesson = log_lesson(
        session,
        class_id=sample_class,
        content="Today we learned about photosynthesis.",
        topics=["photosynthesis"],
        notes="Good class participation",
    )
    return lesson.id


# ---------------------------------------------------------------------------
# Quiz Commands Tests
# ---------------------------------------------------------------------------


class TestListQuizzes:
    def test_list_quizzes_empty(self, mock_config, capsys):
        from src.cli.quiz_commands import handle_list_quizzes

        args = argparse.Namespace(class_id=None)
        handle_list_quizzes(mock_config, args)
        out = capsys.readouterr().out
        assert "No quizzes found" in out

    def test_list_quizzes_with_data(self, mock_config, sample_quiz, capsys):
        from src.cli.quiz_commands import handle_list_quizzes

        args = argparse.Namespace(class_id=None)
        handle_list_quizzes(mock_config, args)
        out = capsys.readouterr().out
        assert "Test Quiz" in out
        assert "Total: 1" in out

    def test_list_quizzes_filter_class(self, mock_config, sample_quiz, capsys):
        from src.cli.quiz_commands import handle_list_quizzes

        # Filter by a non-existent class
        args = argparse.Namespace(class_id=999)
        handle_list_quizzes(mock_config, args)
        out = capsys.readouterr().out
        assert "No quizzes found" in out


class TestViewQuiz:
    def test_view_quiz_not_found(self, mock_config, capsys):
        from src.cli.quiz_commands import handle_view_quiz

        args = argparse.Namespace(quiz_id=999, show_answers=False)
        handle_view_quiz(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_view_quiz_basic(self, mock_config, sample_quiz, capsys):
        from src.cli.quiz_commands import handle_view_quiz

        args = argparse.Namespace(quiz_id=sample_quiz, show_answers=False)
        handle_view_quiz(mock_config, args)
        out = capsys.readouterr().out
        assert "Test Quiz" in out
        assert "Question 1" in out

    def test_view_quiz_with_answers(self, mock_config, sample_quiz, capsys):
        from src.cli.quiz_commands import handle_view_quiz

        args = argparse.Namespace(quiz_id=sample_quiz, show_answers=True)
        handle_view_quiz(mock_config, args)
        out = capsys.readouterr().out
        assert "Answer: Option A" in out


class TestExportQuiz:
    def test_export_quiz_csv(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.quiz_commands import handle_export_quiz

        out_file = str(tmp_path / "test.csv")
        args = argparse.Namespace(quiz_id=sample_quiz, fmt="csv", output=out_file)
        handle_export_quiz(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert os.path.exists(out_file)
        content = open(out_file, encoding="utf-8").read()
        assert "Question" in content

    def test_export_quiz_docx(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.quiz_commands import handle_export_quiz

        out_file = str(tmp_path / "test.docx")
        args = argparse.Namespace(quiz_id=sample_quiz, fmt="docx", output=out_file)
        handle_export_quiz(mock_config, args)
        assert os.path.exists(out_file)
        assert os.path.getsize(out_file) > 0

    def test_export_quiz_gift(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.quiz_commands import handle_export_quiz

        out_file = str(tmp_path / "test.gift.txt")
        args = argparse.Namespace(quiz_id=sample_quiz, fmt="gift", output=out_file)
        handle_export_quiz(mock_config, args)
        assert os.path.exists(out_file)
        content = open(out_file, encoding="utf-8").read()
        assert "::Q1::" in content

    def test_export_quiz_pdf(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.quiz_commands import handle_export_quiz

        out_file = str(tmp_path / "test.pdf")
        args = argparse.Namespace(quiz_id=sample_quiz, fmt="pdf", output=out_file)
        handle_export_quiz(mock_config, args)
        assert os.path.exists(out_file)
        assert os.path.getsize(out_file) > 0

    def test_export_quiz_qti(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.quiz_commands import handle_export_quiz

        out_file = str(tmp_path / "test.qti.zip")
        args = argparse.Namespace(quiz_id=sample_quiz, fmt="qti", output=out_file)
        handle_export_quiz(mock_config, args)
        assert os.path.exists(out_file)
        assert os.path.getsize(out_file) > 0

    def test_export_quiz_not_found(self, mock_config, capsys):
        from src.cli.quiz_commands import handle_export_quiz

        args = argparse.Namespace(quiz_id=999, fmt="csv", output=None)
        handle_export_quiz(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


# ---------------------------------------------------------------------------
# Study Commands Tests
# ---------------------------------------------------------------------------


class TestGenerateStudy:
    def test_generate_flashcard(self, mock_config, sample_class, capsys):
        from src.cli.study_commands import handle_generate_study

        args = argparse.Namespace(
            class_id=sample_class,
            material_type="flashcard",
            quiz_id=None,
            topic="photosynthesis",
            title=None,
        )
        handle_generate_study(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "flashcard" in out.lower()

    def test_generate_study_guide(self, mock_config, sample_class, capsys):
        from src.cli.study_commands import handle_generate_study

        args = argparse.Namespace(
            class_id=sample_class,
            material_type="study_guide",
            quiz_id=None,
            topic="cells",
            title=None,
        )
        handle_generate_study(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out


class TestExportStudy:
    def test_export_study_not_found(self, mock_config, capsys):
        from src.cli.study_commands import handle_export_study

        args = argparse.Namespace(study_set_id=999, fmt="csv", output=None)
        handle_export_study(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_export_study_csv(self, mock_config, sample_class, capsys, tmp_path):
        """Generate then export a study set."""
        from src.cli import get_db_session
        from src.cli.study_commands import handle_export_study, handle_generate_study

        # Generate
        gen_args = argparse.Namespace(
            class_id=sample_class,
            material_type="flashcard",
            quiz_id=None,
            topic="photosynthesis",
            title="Test Flashcards",
        )
        handle_generate_study(mock_config, gen_args)

        # Find the created study set
        _, session = get_db_session(mock_config)
        study_set = session.query(StudySet).first()
        session.close()
        assert study_set is not None

        # Export
        out_file = str(tmp_path / "test.csv")
        export_args = argparse.Namespace(study_set_id=study_set.id, fmt="csv", output=out_file)
        handle_export_study(mock_config, export_args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert os.path.exists(out_file)


# ---------------------------------------------------------------------------
# Rubric Commands Tests
# ---------------------------------------------------------------------------


class TestGenerateRubric:
    def test_generate_rubric(self, mock_config, sample_quiz, capsys):
        from src.cli.rubric_commands import handle_generate_rubric

        args = argparse.Namespace(quiz_id=sample_quiz, title=None)
        handle_generate_rubric(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "Rubric" in out

    def test_generate_rubric_quiz_not_found(self, mock_config, capsys):
        from src.cli.rubric_commands import handle_generate_rubric

        args = argparse.Namespace(quiz_id=999, title=None)
        handle_generate_rubric(mock_config, args)
        out = capsys.readouterr().out
        assert "Failed" in out or "Error" in out


class TestExportRubric:
    def test_export_rubric_not_found(self, mock_config, capsys):
        from src.cli.rubric_commands import handle_export_rubric

        args = argparse.Namespace(rubric_id=999, fmt="csv", output=None)
        handle_export_rubric(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_export_rubric_csv(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli import get_db_session
        from src.cli.rubric_commands import handle_export_rubric, handle_generate_rubric

        # Generate
        gen_args = argparse.Namespace(quiz_id=sample_quiz, title=None)
        handle_generate_rubric(mock_config, gen_args)

        # Find the rubric
        _, session = get_db_session(mock_config)
        rubric = session.query(Rubric).first()
        session.close()
        assert rubric is not None

        # Export
        out_file = str(tmp_path / "rubric.csv")
        export_args = argparse.Namespace(rubric_id=rubric.id, fmt="csv", output=out_file)
        handle_export_rubric(mock_config, export_args)
        capsys.readouterr()
        assert os.path.exists(out_file)


# ---------------------------------------------------------------------------
# Analytics Commands Tests
# ---------------------------------------------------------------------------


class TestImportPerformance:
    def test_import_performance(self, mock_config, sample_class, capsys, tmp_path):
        from src.cli.analytics_commands import handle_import_performance

        # Create CSV file
        csv_path = str(tmp_path / "perf.csv")
        with open(csv_path, "w") as f:
            f.write("topic,score,date,standard\n")
            f.write("photosynthesis,75,2025-03-15,SOL 7.1\n")
            f.write("cell division,60,2025-03-16,SOL 7.2\n")

        args = argparse.Namespace(
            class_id=sample_class,
            csv_file=csv_path,
            quiz_id=None,
        )
        handle_import_performance(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "2 records" in out

    def test_import_performance_file_not_found(self, mock_config, sample_class, capsys):
        from src.cli.analytics_commands import handle_import_performance

        args = argparse.Namespace(
            class_id=sample_class,
            csv_file="/nonexistent/path.csv",
            quiz_id=None,
        )
        handle_import_performance(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


class TestAnalytics:
    def test_analytics_empty(self, mock_config, sample_class, capsys):
        from src.cli.analytics_commands import handle_analytics

        args = argparse.Namespace(class_id=sample_class, fmt="text")
        handle_analytics(mock_config, args)
        out = capsys.readouterr().out
        assert "Analytics for" in out

    def test_analytics_json(self, mock_config, sample_class, capsys):
        from src.cli.analytics_commands import handle_analytics

        args = argparse.Namespace(class_id=sample_class, fmt="json")
        handle_analytics(mock_config, args)
        out = capsys.readouterr().out
        data = json.loads(out)
        assert "summary" in data
        assert "gaps" in data

    def test_analytics_class_not_found(self, mock_config, capsys):
        from src.cli.analytics_commands import handle_analytics

        args = argparse.Namespace(class_id=999, fmt="text")
        handle_analytics(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


class TestReteach:
    def test_reteach_no_data(self, mock_config, sample_class, capsys):
        from src.cli.analytics_commands import handle_reteach

        args = argparse.Namespace(class_id=sample_class, max_suggestions=5)
        handle_reteach(mock_config, args)
        out = capsys.readouterr().out
        # Either "on track" or empty suggestions
        assert "on track" in out or "Re-teach" in out or "No reteach" in out


# ---------------------------------------------------------------------------
# Lesson Plan Commands Tests
# ---------------------------------------------------------------------------


class TestGenerateLessonPlan:
    def test_generate_lesson_plan(self, mock_config, sample_class, capsys):
        from src.cli.lesson_plan_commands import handle_generate_lesson_plan

        args = argparse.Namespace(
            class_id=sample_class,
            topics="photosynthesis,cellular respiration",
            standards=None,
            duration=50,
        )
        handle_generate_lesson_plan(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out

    def test_generate_lesson_plan_with_standards(self, mock_config, sample_class, capsys):
        from src.cli.lesson_plan_commands import handle_generate_lesson_plan

        args = argparse.Namespace(
            class_id=sample_class,
            topics="photosynthesis",
            standards="SOL 7.1,SOL 7.2",
            duration=45,
        )
        handle_generate_lesson_plan(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out


class TestExportLessonPlan:
    def test_export_lesson_plan_not_found(self, mock_config, capsys):
        from src.cli.lesson_plan_commands import handle_export_lesson_plan

        args = argparse.Namespace(plan_id=999, fmt="pdf", output=None)
        handle_export_lesson_plan(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_export_lesson_plan_pdf(self, mock_config, sample_class, capsys, tmp_path):
        from src.cli import get_db_session
        from src.cli.lesson_plan_commands import handle_export_lesson_plan, handle_generate_lesson_plan

        # Generate
        gen_args = argparse.Namespace(
            class_id=sample_class,
            topics="photosynthesis",
            standards=None,
            duration=50,
        )
        handle_generate_lesson_plan(mock_config, gen_args)

        # Find the plan
        _, session = get_db_session(mock_config)
        plan = session.query(LessonPlan).first()
        session.close()
        assert plan is not None

        # Export
        out_file = str(tmp_path / "plan.pdf")
        export_args = argparse.Namespace(plan_id=plan.id, fmt="pdf", output=out_file)
        handle_export_lesson_plan(mock_config, export_args)
        capsys.readouterr()
        assert os.path.exists(out_file)


# ---------------------------------------------------------------------------
# Template Commands Tests
# ---------------------------------------------------------------------------


class TestExportTemplate:
    def test_export_template(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.template_commands import handle_export_template

        out_file = str(tmp_path / "template.json")
        args = argparse.Namespace(quiz_id=sample_quiz, output=out_file)
        handle_export_template(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert os.path.exists(out_file)
        # Verify it's valid JSON
        with open(out_file) as f:
            template = json.load(f)
        assert "template_version" in template
        assert len(template["questions"]) == 3

    def test_export_template_not_found(self, mock_config, capsys):
        from src.cli.template_commands import handle_export_template

        args = argparse.Namespace(quiz_id=999, output=None)
        handle_export_template(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


class TestImportTemplate:
    def test_import_template(self, mock_config, sample_quiz, sample_class, capsys, tmp_path):
        from src.cli.template_commands import handle_export_template, handle_import_template

        # Export first
        template_file = str(tmp_path / "template.json")
        export_args = argparse.Namespace(quiz_id=sample_quiz, output=template_file)
        handle_export_template(mock_config, export_args)
        capsys.readouterr()

        # Import
        import_args = argparse.Namespace(
            template_file=template_file,
            class_id=sample_class,
            title="Imported Quiz",
        )
        handle_import_template(mock_config, import_args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "Imported Quiz" in out

    def test_import_template_file_not_found(self, mock_config, sample_class, capsys):
        from src.cli.template_commands import handle_import_template

        args = argparse.Namespace(
            template_file="/nonexistent.json",
            class_id=sample_class,
            title=None,
        )
        handle_import_template(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_import_template_invalid_json(self, mock_config, sample_class, capsys, tmp_path):
        from src.cli.template_commands import handle_import_template

        bad_file = str(tmp_path / "bad.json")
        with open(bad_file, "w") as f:
            f.write("{not valid json")
        args = argparse.Namespace(
            template_file=bad_file,
            class_id=sample_class,
            title=None,
        )
        handle_import_template(mock_config, args)
        out = capsys.readouterr().out
        assert "Invalid JSON" in out


# ---------------------------------------------------------------------------
# Class Commands Tests
# ---------------------------------------------------------------------------


class TestEditClass:
    def test_edit_class(self, mock_config, sample_class, capsys):
        from src.cli.class_commands import handle_edit_class

        args = argparse.Namespace(
            class_id=sample_class,
            name="Updated Class",
            grade="8th Grade",
            subject="Biology",
        )
        handle_edit_class(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "Updated Class" in out

    def test_edit_class_not_found(self, mock_config, capsys):
        from src.cli.class_commands import handle_edit_class

        args = argparse.Namespace(class_id=999, name="X", grade=None, subject=None)
        handle_edit_class(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


class TestDeleteClass:
    def test_delete_class_with_confirm(self, mock_config, temp_db, capsys):
        from src.cli.class_commands import handle_delete_class

        _, session, _ = temp_db
        cls = create_class(session, name="Deletable Class")
        args = argparse.Namespace(class_id=cls.id, confirm=True)
        handle_delete_class(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out

    def test_delete_class_not_found(self, mock_config, capsys):
        from src.cli.class_commands import handle_delete_class

        args = argparse.Namespace(class_id=999, confirm=True)
        handle_delete_class(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


class TestDeleteLesson:
    def test_delete_lesson_with_confirm(self, mock_config, sample_lesson, capsys):
        from src.cli.class_commands import handle_delete_lesson

        args = argparse.Namespace(lesson_id=sample_lesson, confirm=True)
        handle_delete_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out

    def test_delete_lesson_not_found(self, mock_config, capsys):
        from src.cli.class_commands import handle_delete_lesson

        args = argparse.Namespace(lesson_id=999, confirm=True)
        handle_delete_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


# ---------------------------------------------------------------------------
# Standards Commands Tests
# ---------------------------------------------------------------------------


class TestBrowseStandards:
    def test_browse_standards_empty(self, mock_config, capsys):
        from src.cli.standards_commands import handle_browse_standards

        args = argparse.Namespace(standard_set=None, search=None, subject=None, grade_band=None)
        handle_browse_standards(mock_config, args)
        out = capsys.readouterr().out
        # Either shows standards or says none loaded
        assert "standards" in out.lower() or "No standards" in out

    def test_browse_standards_with_search(self, mock_config, capsys):
        from src.cli.standards_commands import handle_browse_standards

        args = argparse.Namespace(standard_set=None, search="photosynthesis", subject=None, grade_band=None)
        handle_browse_standards(mock_config, args)
        # Just verifying it doesn't crash
        capsys.readouterr()


# ---------------------------------------------------------------------------
# Provider Commands Tests
# ---------------------------------------------------------------------------


class TestProviderInfo:
    def test_provider_info(self, mock_config, capsys):
        from src.cli.provider_commands import handle_provider_info

        args = argparse.Namespace()
        handle_provider_info(mock_config, args)
        out = capsys.readouterr().out
        assert "mock" in out.lower()
        assert "Current provider" in out


# ---------------------------------------------------------------------------
# Variant Commands Tests
# ---------------------------------------------------------------------------


class TestGenerateVariant:
    def test_generate_variant(self, mock_config, sample_quiz, capsys):
        from src.cli.variant_commands import handle_generate_variant

        args = argparse.Namespace(
            quiz_id=sample_quiz,
            reading_level="ell",
            title=None,
        )
        handle_generate_variant(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "ell" in out.lower()

    def test_generate_variant_quiz_not_found(self, mock_config, capsys):
        from src.cli.variant_commands import handle_generate_variant

        args = argparse.Namespace(quiz_id=999, reading_level="ell", title=None)
        handle_generate_variant(mock_config, args)
        out = capsys.readouterr().out
        assert "Failed" in out or "Error" in out


# ---------------------------------------------------------------------------
# Topic Commands Tests
# ---------------------------------------------------------------------------


class TestGenerateTopics:
    def test_generate_topics(self, mock_config, sample_class, capsys):
        from src.cli.topic_commands import handle_generate_topics

        args = argparse.Namespace(
            class_id=sample_class,
            topics="photosynthesis,cell division",
            count=5,
            title=None,
        )
        handle_generate_topics(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out or "Error" in out  # May fail gracefully in mock


# ---------------------------------------------------------------------------
# CLI Module Helpers Tests
# ---------------------------------------------------------------------------


class TestCLIHelpers:
    def test_get_db_session(self, mock_config):
        from src.cli import get_db_session

        engine, session = get_db_session(mock_config)
        assert session is not None
        session.close()

    def test_resolve_class_id_from_args(self, mock_config, temp_db):
        from src.cli import resolve_class_id

        _, session, _ = temp_db
        args = argparse.Namespace(class_id=42)
        assert resolve_class_id(mock_config, args, session) == 42

    def test_resolve_class_id_from_config(self, mock_config, temp_db):
        from src.cli import resolve_class_id

        _, session, _ = temp_db
        mock_config["active_class_id"] = 7
        args = argparse.Namespace(class_id=None)
        assert resolve_class_id(mock_config, args, session) == 7

    def test_resolve_class_id_default(self, mock_config, temp_db):
        from src.cli import resolve_class_id

        _, session, _ = temp_db
        args = argparse.Namespace(class_id=None)
        assert resolve_class_id(mock_config, args, session) == 1


# ---------------------------------------------------------------------------
# Registration Tests - verify each register function adds subparsers
# ---------------------------------------------------------------------------


class TestRegistration:
    def _make_parser(self):
        parser = argparse.ArgumentParser()
        return parser.add_subparsers(dest="command")

    def test_register_quiz_commands(self):
        from src.cli.quiz_commands import register_quiz_commands

        sp = self._make_parser()
        register_quiz_commands(sp)

    def test_register_study_commands(self):
        from src.cli.study_commands import register_study_commands

        sp = self._make_parser()
        register_study_commands(sp)

    def test_register_rubric_commands(self):
        from src.cli.rubric_commands import register_rubric_commands

        sp = self._make_parser()
        register_rubric_commands(sp)

    def test_register_analytics_commands(self):
        from src.cli.analytics_commands import register_analytics_commands

        sp = self._make_parser()
        register_analytics_commands(sp)

    def test_register_lesson_plan_commands(self):
        from src.cli.lesson_plan_commands import register_lesson_plan_commands

        sp = self._make_parser()
        register_lesson_plan_commands(sp)

    def test_register_template_commands(self):
        from src.cli.template_commands import register_template_commands

        sp = self._make_parser()
        register_template_commands(sp)

    def test_register_class_commands(self):
        from src.cli.class_commands import register_class_commands

        sp = self._make_parser()
        register_class_commands(sp)

    def test_register_standards_commands(self):
        from src.cli.standards_commands import register_standards_commands

        sp = self._make_parser()
        register_standards_commands(sp)

    def test_register_provider_commands(self):
        from src.cli.provider_commands import register_provider_commands

        sp = self._make_parser()
        register_provider_commands(sp)

    def test_register_variant_commands(self):
        from src.cli.variant_commands import register_variant_commands

        sp = self._make_parser()
        register_variant_commands(sp)

    def test_register_topic_commands(self):
        from src.cli.topic_commands import register_topic_commands

        sp = self._make_parser()
        register_topic_commands(sp)


# ---------------------------------------------------------------------------
# main.py Handler Tests (8 untested commands)
# ---------------------------------------------------------------------------


class TestHandleIngest:
    """Tests for handle_ingest() in main.py."""

    def test_ingest_success(self, mock_config, capsys):
        from unittest.mock import patch

        from main import handle_ingest

        with patch("main.ingest_content") as mock_ingest:
            handle_ingest(mock_config)
            mock_ingest.assert_called_once()

        out = capsys.readouterr().out
        assert "[OK] Ingestion complete." in out
        assert "Starting Content Ingestion" in out

    def test_ingest_calls_with_session_and_config(self, mock_config):
        from unittest.mock import patch

        from main import handle_ingest

        with patch("main.ingest_content") as mock_ingest:
            handle_ingest(mock_config)
            args = mock_ingest.call_args
            # First arg is session, second is config
            assert args[0][1] == mock_config


class TestHandleGenerate:
    """Tests for handle_generate() in main.py."""

    def test_generate_success(self, mock_config, sample_class, temp_db, capsys, tmp_path):
        from unittest.mock import patch

        from main import handle_generate

        mock_config["active_class_id"] = sample_class
        mock_config["generation"]["quiz_title"] = "Test Quiz"
        mock_config["generation"]["default_grade_level"] = "7th Grade"
        mock_config["generation"]["sol_standards"] = ["SOL 7.1"]
        mock_config["generation"]["interactive_review"] = False
        mock_config["paths"]["quiz_output_dir"] = str(tmp_path)
        mock_config["qti"] = {"pdf_filename_template": "quiz_{timestamp}.pdf"}

        mock_questions = [
            {
                "type": "mc",
                "text": "What is photosynthesis?",
                "options": ["A", "B", "C", "D"],
                "correct_index": 0,
                "correct_answer": "A",
                "points": 5,
            }
        ]
        mock_metadata = {"prompt_summary": "test"}

        args = argparse.Namespace(count=5, grade=None, sol=None, no_interactive=True, class_id=None)

        with (
            patch("main.get_retake_analysis", return_value=("retake text", 5, 2, 0.4)),
            patch(
                "main.run_agentic_pipeline",
                return_value=(mock_questions, mock_metadata),
            ),
            patch("main.generate_pdf_preview"),
            patch("main.create_qti_package", return_value=str(tmp_path / "out.zip")),
        ):
            handle_generate(mock_config, args)

        out = capsys.readouterr().out
        assert "Starting Quiz Generation" in out
        assert "Successfully generated 1 questions" in out
        assert "[OK] Generation complete!" in out

    def test_generate_no_questions(self, mock_config, sample_class, temp_db, capsys):
        from unittest.mock import patch

        from main import handle_generate

        mock_config["active_class_id"] = sample_class
        mock_config["generation"]["quiz_title"] = "Test Quiz"
        mock_config["generation"]["default_grade_level"] = "7th Grade"
        mock_config["generation"]["sol_standards"] = []
        mock_config["generation"]["interactive_review"] = False

        args = argparse.Namespace(count=5, grade=None, sol=None, no_interactive=True, class_id=None)

        with (
            patch("main.get_retake_analysis", return_value=("retake text", 5, 0, 0.0)),
            patch("main.run_agentic_pipeline", return_value=([], {})),
        ):
            handle_generate(mock_config, args)

        out = capsys.readouterr().out
        assert "failed to generate valid questions" in out

    def test_generate_with_count_override(self, mock_config, sample_class, temp_db, capsys, tmp_path):
        from unittest.mock import patch

        from main import handle_generate

        mock_config["active_class_id"] = sample_class
        mock_config["generation"]["quiz_title"] = "Test Quiz"
        mock_config["generation"]["default_grade_level"] = "7th Grade"
        mock_config["generation"]["sol_standards"] = []
        mock_config["generation"]["interactive_review"] = False
        mock_config["paths"]["quiz_output_dir"] = str(tmp_path)
        mock_config["qti"] = {"pdf_filename_template": "quiz_{timestamp}.pdf"}

        mock_questions = [
            {
                "type": "mc",
                "text": f"Q{i}",
                "options": ["A", "B"],
                "correct_index": 0,
                "correct_answer": "A",
                "points": 1,
            }
            for i in range(10)
        ]

        args = argparse.Namespace(count=10, grade="8th Grade", sol=["SOL 8.1"], no_interactive=True, class_id=None)

        with (
            patch("main.get_retake_analysis", return_value=("retake text", 5, 0, 0.0)),
            patch(
                "main.run_agentic_pipeline",
                return_value=(mock_questions, {}),
            ),
            patch("main.generate_pdf_preview"),
            patch("main.create_qti_package", return_value=str(tmp_path / "out.zip")),
        ):
            handle_generate(mock_config, args)

        out = capsys.readouterr().out
        assert "8th Grade" in out
        assert "SOL 8.1" in out
        assert "Targeting 10 questions" in out


class TestHandleNewClass:
    """Tests for handle_new_class() in main.py."""

    def test_new_class_basic(self, mock_config, capsys):
        from unittest.mock import patch

        from main import handle_new_class

        args = argparse.Namespace(
            name="7th Grade Science - Block A",
            grade="7th Grade",
            subject="Science",
            standards=None,
        )
        # Mock input() to avoid blocking
        with patch("builtins.input", return_value="no"):
            handle_new_class(mock_config, args)

        out = capsys.readouterr().out
        assert "Class created" in out
        assert "7th Grade Science - Block A" in out
        assert "Grade: 7th Grade" in out
        assert "Subject: Science" in out

    def test_new_class_with_standards(self, mock_config, capsys):
        from unittest.mock import patch

        from main import handle_new_class

        args = argparse.Namespace(
            name="Bio Class",
            grade=None,
            subject=None,
            standards="SOL 7.1,SOL 7.2",
        )
        with patch("builtins.input", return_value="no"):
            handle_new_class(mock_config, args)

        out = capsys.readouterr().out
        assert "Class created" in out
        assert "Bio Class" in out

    def test_new_class_set_active(self, mock_config, capsys):
        from unittest.mock import patch

        from main import handle_new_class

        args = argparse.Namespace(
            name="Active Class",
            grade=None,
            subject=None,
            standards=None,
        )
        with (
            patch("builtins.input", return_value="yes"),
            patch("main.set_active_class", return_value=True) as mock_set,
        ):
            handle_new_class(mock_config, args)
            mock_set.assert_called_once()

        out = capsys.readouterr().out
        assert "Active class set to" in out

    def test_new_class_eof_on_input(self, mock_config, capsys):
        from unittest.mock import patch

        from main import handle_new_class

        args = argparse.Namespace(
            name="EOF Class",
            grade=None,
            subject=None,
            standards=None,
        )
        with patch("builtins.input", side_effect=EOFError):
            handle_new_class(mock_config, args)

        out = capsys.readouterr().out
        assert "Class created" in out
        assert "EOF Class" in out


class TestHandleListClasses:
    """Tests for handle_list_classes() in main.py."""

    def test_list_classes_empty(self, mock_config, capsys):
        from main import handle_list_classes

        args = argparse.Namespace()
        handle_list_classes(mock_config, args)
        out = capsys.readouterr().out
        assert "No classes found" in out

    def test_list_classes_with_data(self, mock_config, sample_class, capsys):
        from main import handle_list_classes

        args = argparse.Namespace()
        handle_list_classes(mock_config, args)
        out = capsys.readouterr().out
        assert "Test Class" in out
        assert "ID" in out
        assert "* = active class" in out

    def test_list_classes_active_marker(self, mock_config, sample_class, capsys):
        from main import handle_list_classes

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace()
        handle_list_classes(mock_config, args)
        out = capsys.readouterr().out
        # Active class marker should appear
        assert "*" in out
        assert "Test Class" in out


class TestHandleSetClass:
    """Tests for handle_set_class() in main.py."""

    def test_set_class_success(self, mock_config, sample_class, capsys):
        from unittest.mock import patch

        from main import handle_set_class

        args = argparse.Namespace(class_id=str(sample_class))
        with patch("main.set_active_class", return_value=True) as mock_set:
            handle_set_class(mock_config, args)
            mock_set.assert_called_once_with("config.yaml", sample_class)

        out = capsys.readouterr().out
        assert "Active class set to" in out
        assert "Test Class" in out

    def test_set_class_not_found(self, mock_config, capsys):
        from main import handle_set_class

        args = argparse.Namespace(class_id="999")
        handle_set_class(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_set_class_config_update_fails(self, mock_config, sample_class, capsys):
        from unittest.mock import patch

        from main import handle_set_class

        args = argparse.Namespace(class_id=str(sample_class))
        with patch("main.set_active_class", return_value=False):
            handle_set_class(mock_config, args)

        out = capsys.readouterr().out
        assert "Could not update config.yaml" in out


class TestHandleLogLesson:
    """Tests for handle_log_lesson() in main.py."""

    def test_log_lesson_with_text(self, mock_config, sample_class, capsys):
        from main import handle_log_lesson

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            text="Today we covered photosynthesis and cellular respiration",
            file=None,
            notes="Great class",
            topics=None,
        )
        handle_log_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "Lesson logged for" in out
        assert "Test Class" in out

    def test_log_lesson_with_topics_override(self, mock_config, sample_class, capsys):
        from main import handle_log_lesson

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            text="Today we learned about cells",
            file=None,
            notes=None,
            topics="cells,organelles",
        )
        handle_log_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "Lesson logged for" in out

    def test_log_lesson_with_file(self, mock_config, sample_class, capsys, tmp_path):
        from main import handle_log_lesson

        mock_config["active_class_id"] = sample_class
        lesson_file = str(tmp_path / "lesson.txt")
        with open(lesson_file, "w") as f:
            f.write("Detailed lesson about photosynthesis")

        args = argparse.Namespace(
            class_id=None,
            text=None,
            file=lesson_file,
            notes=None,
            topics=None,
        )
        handle_log_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "Lesson logged for" in out

    def test_log_lesson_file_not_found(self, mock_config, sample_class, capsys):
        from main import handle_log_lesson

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            text=None,
            file="/nonexistent/lesson.txt",
            notes=None,
            topics=None,
        )
        handle_log_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "File not found" in out

    def test_log_lesson_no_content(self, mock_config, sample_class, capsys):
        from main import handle_log_lesson

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            text=None,
            file=None,
            notes=None,
            topics=None,
        )
        handle_log_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "Provide lesson content" in out

    def test_log_lesson_class_not_found(self, mock_config, capsys):
        from main import handle_log_lesson

        mock_config["active_class_id"] = 999
        args = argparse.Namespace(
            class_id=None,
            text="Some lesson content",
            file=None,
            notes=None,
            topics=None,
        )
        handle_log_lesson(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out


class TestHandleListLessons:
    """Tests for handle_list_lessons() in main.py."""

    def test_list_lessons_empty(self, mock_config, sample_class, capsys):
        from main import handle_list_lessons

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            last=None,
            date_from=None,
            date_to=None,
            topic=None,
        )
        handle_list_lessons(mock_config, args)
        out = capsys.readouterr().out
        assert "Lessons for" in out
        assert "No lessons found" in out

    def test_list_lessons_with_data(self, mock_config, sample_class, sample_lesson, capsys):
        from main import handle_list_lessons

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            last=None,
            date_from=None,
            date_to=None,
            topic=None,
        )
        handle_list_lessons(mock_config, args)
        out = capsys.readouterr().out
        assert "Lessons for" in out
        assert "Total lessons: 1" in out
        assert "photosynthesis" in out

    def test_list_lessons_class_not_found(self, mock_config, capsys):
        from main import handle_list_lessons

        mock_config["active_class_id"] = 999
        args = argparse.Namespace(
            class_id=None,
            last=None,
            date_from=None,
            date_to=None,
            topic=None,
        )
        handle_list_lessons(mock_config, args)
        out = capsys.readouterr().out
        assert "not found" in out

    def test_list_lessons_with_last_filter(self, mock_config, sample_class, sample_lesson, capsys):
        from main import handle_list_lessons

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            last=30,
            date_from=None,
            date_to=None,
            topic=None,
        )
        handle_list_lessons(mock_config, args)
        out = capsys.readouterr().out
        assert "Lessons for" in out
        # The lesson was just created, so it should appear in last 30 days
        assert "Total lessons: 1" in out

    def test_list_lessons_with_topic_filter(self, mock_config, sample_class, sample_lesson, capsys):
        from main import handle_list_lessons

        mock_config["active_class_id"] = sample_class
        args = argparse.Namespace(
            class_id=None,
            last=None,
            date_from=None,
            date_to=None,
            topic="photosynthesis",
        )
        handle_list_lessons(mock_config, args)
        out = capsys.readouterr().out
        assert "Lessons for" in out


class TestHandleCostSummary:
    """Tests for handle_cost_summary() in main.py."""

    def test_cost_summary_no_calls(self, capsys):
        from unittest.mock import patch

        from main import handle_cost_summary

        args = argparse.Namespace()
        with patch(
            "main.get_cost_summary",
            return_value={"total_calls": 0, "total_cost": 0.0},
        ):
            handle_cost_summary(None, args)

        out = capsys.readouterr().out
        assert "No API calls recorded" in out
        assert "mock provider" in out.lower() or "zero cost" in out.lower()

    def test_cost_summary_with_data(self, capsys):
        from unittest.mock import patch

        from main import handle_cost_summary

        mock_stats = {
            "total_calls": 5,
            "total_cost": 0.0123,
            "total_input_tokens": 5000,
            "total_output_tokens": 2000,
            "by_provider": {"gemini": {"calls": 5, "cost": 0.0123}},
            "by_day": {"2025-03-15": {"calls": 5, "cost": 0.0123}},
        }
        args = argparse.Namespace()
        with (
            patch("main.get_cost_summary", return_value=mock_stats),
            patch("main.format_cost_report", return_value="=== Cost Report ===\nTotal: $0.0123") as mock_fmt,
        ):
            handle_cost_summary(None, args)
            mock_fmt.assert_called_once_with(mock_stats)

        out = capsys.readouterr().out
        assert "Cost Report" in out


# ---------------------------------------------------------------------------
# main.py Helper Tests
# ---------------------------------------------------------------------------


class TestMainHelpers:
    """Tests for _resolve_class_id and _get_db_session in main.py."""

    def test_resolve_class_id_from_args(self, mock_config, temp_db):
        from main import _resolve_class_id

        _, session, _ = temp_db
        args = argparse.Namespace(class_id=42)
        assert _resolve_class_id(mock_config, args, session) == 42

    def test_resolve_class_id_from_config(self, mock_config, temp_db):
        from main import _resolve_class_id

        _, session, _ = temp_db
        mock_config["active_class_id"] = 7
        args = argparse.Namespace(class_id=None)
        assert _resolve_class_id(mock_config, args, session) == 7

    def test_resolve_class_id_default(self, mock_config, temp_db):
        from main import _resolve_class_id

        _, session, _ = temp_db
        args = argparse.Namespace(class_id=None)
        assert _resolve_class_id(mock_config, args, session) == 1

    def test_resolve_class_id_no_class_attr(self, mock_config, temp_db):
        from main import _resolve_class_id

        _, session, _ = temp_db
        args = argparse.Namespace()  # No class_id attribute
        assert _resolve_class_id(mock_config, args, session) == 1

    def test_get_db_session(self, mock_config):
        from main import _get_db_session

        engine, session = _get_db_session(mock_config)
        assert session is not None
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# User Commands Tests
# ---------------------------------------------------------------------------


class TestAddUser:
    def test_add_user_success(self, mock_config, temp_db, capsys, monkeypatch):
        from src.cli.user_commands import handle_add_user

        passwords = iter(["testpass123", "testpass123"])
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))

        args = argparse.Namespace(username="niki", display_name="Niki", role="teacher")
        handle_add_user(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "niki" in out

    def test_add_user_duplicate(self, mock_config, temp_db, capsys, monkeypatch):
        from src.cli.user_commands import handle_add_user

        passwords = iter(["testpass123", "testpass123", "testpass123", "testpass123"])
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))

        args = argparse.Namespace(username="dupeuser", display_name=None, role="teacher")
        handle_add_user(mock_config, args)
        # Second call — duplicate
        handle_add_user(mock_config, args)
        out = capsys.readouterr().out
        assert "[FAIL]" in out
        assert "already exists" in out

    def test_add_user_password_mismatch(self, mock_config, temp_db, capsys, monkeypatch):
        from src.cli.user_commands import handle_add_user

        passwords = iter(["testpass123", "differentpass"])
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))

        args = argparse.Namespace(username="baduser", display_name=None, role="teacher")
        handle_add_user(mock_config, args)
        out = capsys.readouterr().out
        assert "[FAIL]" in out
        assert "do not match" in out

    def test_add_user_password_too_short(self, mock_config, temp_db, capsys, monkeypatch):
        from src.cli.user_commands import handle_add_user

        passwords = iter(["short"])
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))

        args = argparse.Namespace(username="shortpw", display_name=None, role="teacher")
        handle_add_user(mock_config, args)
        out = capsys.readouterr().out
        assert "[FAIL]" in out
        assert "8 characters" in out

    def test_add_user_admin_role(self, mock_config, temp_db, capsys, monkeypatch):
        from src.cli.user_commands import handle_add_user

        passwords = iter(["adminpass123", "adminpass123"])
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))

        args = argparse.Namespace(username="adminuser", display_name="Admin", role="admin")
        handle_add_user(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "admin" in out


# ---------------------------------------------------------------------------
# Reload Standards Command Tests
# ---------------------------------------------------------------------------


class TestReloadStandards:
    def test_reload_specific_set(self, mock_config, temp_db, capsys):
        from src.cli.standards_commands import handle_reload_standards

        args = argparse.Namespace(standard_set="sol", force=False)
        handle_reload_standards(mock_config, args)
        out = capsys.readouterr().out
        assert "Virginia SOL" in out
        assert "[OK]" in out

    def test_reload_all_sets(self, mock_config, temp_db, capsys):
        from src.cli.standards_commands import handle_reload_standards

        args = argparse.Namespace(standard_set=None, force=False)
        handle_reload_standards(mock_config, args)
        out = capsys.readouterr().out
        assert "[OK]" in out

    def test_reload_idempotent(self, mock_config, temp_db, capsys):
        """Running reload twice without --force should show 'up to date' on second run."""
        from src.cli.standards_commands import handle_reload_standards

        args = argparse.Namespace(standard_set="sol", force=False)
        # First load
        handle_reload_standards(mock_config, args)
        capsys.readouterr()  # clear

        # Second load — standards already exist, no new curriculum content
        handle_reload_standards(mock_config, args)
        out = capsys.readouterr().out
        assert "already up to date" in out

    def test_reload_force_overwrites(self, temp_db, capsys):
        """With --force, curriculum content should be overwritten."""
        from src.database import Standard
        from src.standards import bulk_import_standards

        _, session, _ = temp_db

        # Insert a standard with EK already set
        data = [
            {
                "code": "TEST.1",
                "description": "Test standard",
                "subject": "Science",
                "standard_set": "sol",
                "essential_knowledge": ["original EK"],
            }
        ]
        bulk_import_standards(session, data)
        std = session.query(Standard).filter_by(code="TEST.1").first()
        assert json.loads(std.essential_knowledge) == ["original EK"]

        # Try to update without force — should NOT overwrite
        new_data = [
            {
                "code": "TEST.1",
                "description": "Test standard",
                "subject": "Science",
                "standard_set": "sol",
                "essential_knowledge": ["updated EK"],
            }
        ]
        count = bulk_import_standards(session, new_data, force_update=False)
        assert count == 0  # no change — EK already set
        session.refresh(std)
        assert json.loads(std.essential_knowledge) == ["original EK"]

        # Update WITH force — should overwrite
        count = bulk_import_standards(session, new_data, force_update=True)
        assert count == 1
        session.refresh(std)
        assert json.loads(std.essential_knowledge) == ["updated EK"]


# ---------------------------------------------------------------------------
# Privacy guard commands (roster, never-send, privacy-check)
# ---------------------------------------------------------------------------


class TestPrivacyCommands:
    def test_privacy_check_text(self, mock_config, capsys):
        from src.cli.privacy_commands import handle_privacy_check

        handle_privacy_check(mock_config, argparse.Namespace(text="Write aq@example.org", file=None))
        out = capsys.readouterr().out
        assert "Write [EMAIL-1]" in out
        assert "[EMAIL-1]: Looks like an email address" in out

    def test_privacy_check_uses_roster(self, mock_config, sample_class, capsys, tmp_path):
        from src.cli.privacy_commands import handle_privacy_check, handle_roster

        names = tmp_path / "names.txt"
        names.write_text("Avery Quill\n", encoding="utf-8")
        handle_roster(mock_config, argparse.Namespace(class_id=sample_class, set_file=str(names)))
        handle_privacy_check(mock_config, argparse.Namespace(text="Avery Quill asked", file=None))
        out = capsys.readouterr().out
        assert "Student A asked" in out

    def test_roster_set_and_list(self, mock_config, sample_class, tmp_path, capsys):
        from src.cli.privacy_commands import handle_roster

        names = tmp_path / "names.txt"
        names.write_text("Avery Quill\nWill Tamsin\n", encoding="utf-8")
        handle_roster(mock_config, argparse.Namespace(class_id=sample_class, set_file=str(names)))
        handle_roster(mock_config, argparse.Namespace(class_id=sample_class, set_file=None))
        out = capsys.readouterr().out
        assert "[OK]" in out
        assert "2 name(s) saved" in out
        assert "Will Tamsin" in out

    def test_roster_class_not_found(self, mock_config, capsys):
        from src.cli.privacy_commands import handle_roster

        handle_roster(mock_config, argparse.Namespace(class_id=999, set_file=None))
        assert "not found" in capsys.readouterr().out

    def test_never_send_add_remove(self, mock_config, capsys):
        from src.cli.privacy_commands import handle_never_send

        handle_never_send(mock_config, argparse.Namespace(add="Lantern Hollow", remove=None))
        handle_never_send(mock_config, argparse.Namespace(add=None, remove="Lantern Hollow"))
        out = capsys.readouterr().out
        assert "[OK] Added." in out
        assert "[OK] Removed." in out


# ---------------------------------------------------------------------------
# Service-layer commands (ADR 0003, ADR 0006)
# ---------------------------------------------------------------------------


def _gen_args(class_id, **overrides):
    args = {
        "class_id": class_id,
        "count": 3,
        "grade": None,
        "topics": "photosynthesis",
        "notes_file": None,
        "standards": None,
        "types": "mc,tf",
        "difficulty": 3,
        "provider": None,
    }
    args.update(overrides)
    return argparse.Namespace(**args)


class TestServiceLayerCommands:
    def test_generate_quiz_with_mock(self, mock_config, sample_class, capsys):
        from src.cli.quiz_commands import handle_generate_quiz

        handle_generate_quiz(mock_config, _gen_args(sample_class))
        out = capsys.readouterr().out
        assert "[OK] Generated quiz" in out
        assert "view-quiz" in out

    def test_generate_quiz_unknown_class(self, mock_config, capsys):
        from src.cli.quiz_commands import handle_generate_quiz

        handle_generate_quiz(mock_config, _gen_args(999))
        assert "[FAIL] Class not found." in capsys.readouterr().out

    def test_generate_quiz_paid_route_declined_uses_mock(self, mock_config, sample_class, capsys, monkeypatch):
        from src.cli.quiz_commands import handle_generate_quiz

        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        monkeypatch.setattr("builtins.input", lambda: "no")
        handle_generate_quiz(mock_config, _gen_args(sample_class, count=2, provider="gemini"))
        out = capsys.readouterr().out
        assert "Switching to mock provider" in out
        assert "[OK] Generated quiz" in out

    def test_regenerate_question(self, mock_config, temp_db, sample_quiz, capsys):
        from src.cli.quiz_commands import handle_regenerate_question

        _, session, _ = temp_db
        qid = session.query(Question).filter_by(quiz_id=sample_quiz).first().id
        handle_regenerate_question(mock_config, argparse.Namespace(question_id=qid, notes="harder"))
        assert f"[OK] Question {qid} regenerated" in capsys.readouterr().out

    def test_regenerate_missing_question(self, mock_config, capsys):
        from src.cli.quiz_commands import handle_regenerate_question

        handle_regenerate_question(mock_config, argparse.Namespace(question_id=9999, notes=""))
        assert "[FAIL] Question not found." in capsys.readouterr().out

    def test_quiz_levels(self, mock_config, sample_quiz, capsys):
        from src.cli.quiz_commands import handle_quiz_levels

        handle_quiz_levels(mock_config, argparse.Namespace(quiz_id=sample_quiz))
        out = capsys.readouterr().out
        assert "3 question(s)" in out
        assert "Remember" in out and "(100.0%)" in out

    def test_export_student_copy(self, mock_config, sample_quiz, capsys, tmp_path):
        from src.cli.quiz_commands import handle_export_quiz

        out_file = str(tmp_path / "student.csv")
        handle_export_quiz(
            mock_config, argparse.Namespace(quiz_id=sample_quiz, fmt="csv", output=out_file, student=True)
        )
        assert "[OK]" in capsys.readouterr().out
        assert os.path.exists(out_file)

    def test_readability(self, mock_config, capsys):
        from src.cli.tools_commands import handle_readability

        handle_readability(
            mock_config,
            argparse.Namespace(text="Cells are small. They make up all living things.", file=None, grade="7"),
        )
        out = capsys.readouterr().out
        assert "[OK] Flesch-Kincaid grade level" in out
        assert "Grade 7 Lexile band: 970L-1120L" in out

    def test_readability_empty(self, mock_config, capsys):
        from src.cli.tools_commands import handle_readability

        handle_readability(mock_config, argparse.Namespace(text="  ", file=None, grade=None))
        assert "[FAIL]" in capsys.readouterr().out

    def test_search_bank(self, mock_config, temp_db, sample_quiz, capsys):
        from src.cli.tools_commands import handle_search_bank

        _, session, _ = temp_db
        q = session.query(Question).filter_by(quiz_id=sample_quiz).first()
        q.saved_to_bank = 1
        session.commit()
        handle_search_bank(mock_config, argparse.Namespace(search="answer", q_type=None, limit=10))
        assert "Total: 1 saved question(s)" in capsys.readouterr().out

    def test_search_bank_empty(self, mock_config, capsys):
        from src.cli.tools_commands import handle_search_bank

        handle_search_bank(mock_config, argparse.Namespace(search="", q_type=None, limit=10))
        assert "No saved questions found." in capsys.readouterr().out

    def test_lookup_standard_missing(self, mock_config, capsys):
        from src.cli.standards_commands import handle_lookup_standard

        handle_lookup_standard(mock_config, argparse.Namespace(code="NOPE 0.0"))
        assert "[FAIL] Standard not found." in capsys.readouterr().out

    def test_api_token_lifecycle(self, mock_config, temp_db, capsys):
        from src.cli.tools_commands import handle_api_token
        from src.database import ApiToken
        from src.web.auth import create_user

        _, session, _ = temp_db
        create_user(session, "cli_teacher", "longpassword1")

        def run(**kw):
            base = {"user": "cli_teacher", "name": None, "scope": "read", "token_id": None}
            base.update(kw)
            handle_api_token(mock_config, argparse.Namespace(**base))
            return capsys.readouterr().out

        out = run(action="create", name="laptop", scope="write")
        assert "[OK] Created write token" in out
        secret = [line.strip() for line in out.splitlines() if line.strip().startswith("qw_")][0]
        session.expire_all()
        row = session.query(ApiToken).one()
        assert secret not in (row.token_hash, row.token_prefix)

        out = run(action="list")
        assert "laptop" in out and "active" in out and secret not in out

        assert "[OK] Revoked token" in run(action="revoke", token_id=row.id)
        assert "revoked" in run(action="list")

    def test_api_token_unknown_user(self, mock_config, capsys):
        from src.cli.tools_commands import handle_api_token

        handle_api_token(
            mock_config, argparse.Namespace(action="list", user="nobody", name=None, scope="read", token_id=None)
        )
        assert "[FAIL] No user named 'nobody'." in capsys.readouterr().out

    def test_oauth_links_list_and_unlink(self, mock_config, temp_db, capsys):
        from src.cli.tools_commands import handle_oauth_links
        from src.database import OAuthIdentity
        from src.web.auth import create_user

        _, session, _ = temp_db
        user = create_user(session, "cli_teacher", "longpassword1")
        session.add(OAuthIdentity(user_id=user.id, provider="google", subject="sub-1", email="t@school.example"))
        session.commit()

        def run(**kw):
            base = {"user": "cli_teacher", "provider": None}
            base.update(kw)
            handle_oauth_links(mock_config, argparse.Namespace(**base))
            return capsys.readouterr().out

        out = run(action="list")
        assert "OAuth sign-in: off" in out and "Google" in out and "t@school.example" in out
        assert "[FAIL] --provider is required" in run(action="unlink")
        assert "[OK] Unlinked Google" in run(action="unlink", provider="google")
        assert "No linked accounts." in run(action="list")
        assert "[FAIL]" in run(action="unlink", provider="google")
        assert "[FAIL] No user named 'nobody'." in run(action="list", user="nobody")


# ---------------------------------------------------------------------------
# Context pack commands (ADR 0004)
# ---------------------------------------------------------------------------


def _pack_args(command, class_id, **kw):
    base = {"pack_command": command, "class_id": class_id, "pack_id": None, "standards": None}
    if command == "save":
        base.update({"name": "Unit pack", "needs": None, "notes": None, "exclude": []})
    base.update(kw)
    return argparse.Namespace(**base)


class TestContextPackCommands:
    def test_show_draft_prints_meters_and_preview(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(mock_config, _pack_args("show", sample_class))
        out = capsys.readouterr().out
        assert "(draft, not saved)" in out
        assert "Why:" in out
        assert "$0.00000 per request" in out
        assert "Exactly what the model receives" in out

    def test_save_list_show_delete(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(
            mock_config,
            _pack_args("save", sample_class, needs="About a third are English learners.", notes="Use lab terms"),
        )
        handle_context_pack(mock_config, _pack_args("list", sample_class))
        out = capsys.readouterr().out
        assert "[OK] Saved context pack 'Unit pack' (ID: 1)" in out
        assert "[1] Unit pack" in out

        handle_context_pack(mock_config, _pack_args("show", sample_class, pack_id=1))
        assert "Use lab terms" in capsys.readouterr().out

        handle_context_pack(mock_config, _pack_args("delete", sample_class, pack_id=1))
        assert "[OK] Deleted" in capsys.readouterr().out

    def test_save_refuses_per_student_needs(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(mock_config, _pack_args("save", sample_class, needs="He needs a scribe."))
        out = capsys.readouterr().out
        assert "[FAIL] Pack not saved" in out
        assert "Class needs" in out

    def test_exclude_piece(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(
            mock_config, _pack_args("save", sample_class, notes="Keep this out", exclude=["teacher_notes"])
        )
        handle_context_pack(mock_config, _pack_args("show", sample_class, pack_id=1))
        assert "[excluded] Teacher notes" in capsys.readouterr().out

    def test_pack_from_other_class_not_found(self, mock_config, sample_class, temp_db, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        _, session, _ = temp_db
        other = create_class(session, name="Other Class").id
        handle_context_pack(mock_config, _pack_args("save", sample_class))
        handle_context_pack(mock_config, _pack_args("show", other, pack_id=1))
        handle_context_pack(mock_config, _pack_args("delete", other, pack_id=1))
        out = capsys.readouterr().out
        assert out.count("not found for this class") == 2

    def test_class_not_found(self, mock_config, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(mock_config, _pack_args("list", 999))
        assert "not found" in capsys.readouterr().out

    def test_lesson_plan_with_context_pack(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack
        from src.cli.lesson_plan_commands import handle_generate_lesson_plan

        handle_context_pack(mock_config, _pack_args("save", sample_class))
        args = argparse.Namespace(class_id=sample_class, topics="cells", standards=None, duration=50, context_pack_id=1)
        handle_generate_lesson_plan(mock_config, args)
        assert "[OK] Generated lesson plan" in capsys.readouterr().out

    def test_main_dispatches_context_pack(self, mock_config, sample_class, monkeypatch, tmp_path, capsys):
        import yaml

        import main

        (tmp_path / "config.yaml").write_text(yaml.safe_dump(mock_config), encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["main.py", "context-pack", "list", "--class", str(sample_class)])
        main.main()
        assert "Context packs for Test Class: 0" in capsys.readouterr().out

    def test_update_keeps_fields_not_given(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(mock_config, _pack_args("save", sample_class, notes="Keep me"))
        handle_context_pack(mock_config, _pack_args("save", sample_class, name="Renamed", pack_id=1))
        handle_context_pack(mock_config, _pack_args("show", sample_class, pack_id=1))
        out = capsys.readouterr().out
        assert "Context pack: Renamed (ID: 1)" in out
        assert "Keep me" in out

    def test_pack_zero_is_not_a_draft(self, mock_config, sample_class, capsys):
        from src.cli.context_pack_commands import handle_context_pack

        handle_context_pack(mock_config, _pack_args("show", sample_class, pack_id=0))
        assert "not found for this class" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Evaluation harness (eval run / compare / baseline / list)
# ---------------------------------------------------------------------------


def _eval_args(*argv):
    from src.cli.eval_commands import register_eval_commands

    parser = argparse.ArgumentParser()
    register_eval_commands(parser.add_subparsers(dest="command"))
    return parser.parse_args(["eval", *argv])


class TestEvalCommands:
    def test_list_shows_sets(self, mock_config, capsys):
        from src.cli.eval_commands import handle_eval

        assert handle_eval(mock_config, _eval_args("list")) == 0
        out = capsys.readouterr().out
        assert "ms-science-classic-texts (v1): 10 cases" in out

    def test_run_mock_with_gate_passes(self, mock_config, capsys):
        from src.cli.eval_commands import handle_eval

        code = handle_eval(mock_config, _eval_args("run", "--set", "ela-literature-6-8", "--no-save", "--gate"))
        out = capsys.readouterr().out
        assert code == 0
        assert "[PASS] No regressions" in out
        assert "deterministic_pass" in out

    def test_run_saves_baseline_and_compares(self, mock_config, tmp_path, capsys, monkeypatch):
        from src.cli.eval_commands import handle_eval
        from src.evaluation import results as store

        monkeypatch.setattr(store, "BASELINES_DIR", tmp_path / "baselines")
        out_file = tmp_path / "run.json"
        assert handle_eval(mock_config, _eval_args("run", "--set", "dickinson", "--no-save")) == 2  # unknown set
        assert handle_eval(mock_config, _eval_args("run", "--set", "ela-literature-6-8", "--out", str(out_file))) == 0
        assert out_file.exists()
        assert handle_eval(mock_config, _eval_args("baseline", str(out_file))) == 0
        assert (tmp_path / "baselines" / "ela-literature-6-8" / "v1" / "mock.json").exists()
        assert handle_eval(mock_config, _eval_args("compare", str(out_file))) == 0
        assert handle_eval(mock_config, _eval_args("compare", str(out_file), str(out_file))) == 0
        out = capsys.readouterr().out
        assert "[OK] Baseline" in out
        assert "change" in out

    def test_gate_fails_on_regression(self, mock_config, tmp_path, capsys, monkeypatch):
        import json as _json

        from src.cli.eval_commands import handle_eval
        from src.evaluation import results as store

        monkeypatch.setattr(store, "BASELINES_DIR", tmp_path)
        committed = store.load_baseline(
            "ela-literature-6-8", 1, "mock", baselines_dir=store.REPO_ROOT / "evals" / "baselines"
        )
        committed["metrics"]["schema_valid_rate"] = 1.0  # pretend the baseline was better
        path = tmp_path / "ela-literature-6-8" / "v1" / "mock.json"
        path.parent.mkdir(parents=True)
        path.write_text(_json.dumps(committed), encoding="utf-8")
        code = handle_eval(mock_config, _eval_args("run", "--set", "ela-literature-6-8", "--no-save", "--gate"))
        out = capsys.readouterr().out
        assert code == 1
        assert "[FAIL] schema_valid_rate" in out

    def test_partial_run_cannot_become_baseline(self, mock_config, tmp_path, capsys):
        from src.cli.eval_commands import handle_eval

        out_file = tmp_path / "part.json"
        handle_eval(
            mock_config, _eval_args("run", "--set", "ela-literature-6-8", "--limit", "2", "--out", str(out_file))
        )
        assert handle_eval(mock_config, _eval_args("baseline", str(out_file))) == 1
        assert "Only a complete run" in capsys.readouterr().out

    def test_unknown_route_is_reported(self, mock_config, capsys):
        from src.cli.eval_commands import handle_eval

        code = handle_eval(
            mock_config, _eval_args("run", "--set", "ela-literature-6-8", "--route", "nope", "--no-save")
        )
        assert code == 2
        assert "Unknown model route" in capsys.readouterr().out

    def test_timeout_and_retries_reach_the_provider(self, mock_config, capsys, fake_litellm):
        import json as _json

        from src.cli.eval_commands import handle_eval

        fake_litellm.reply = _json.dumps([])
        args = _eval_args(
            "run",
            "--set",
            "ela-literature-6-8",
            "--route",
            "local-ollama",
            "--limit",
            "1",
            "--timeout",
            "33",
            "--retries",
            "0",
            "--temperature",
            "0.1",
            "--no-save",
        )
        assert handle_eval(mock_config, args) == 0
        assert fake_litellm.last["timeout"] == 33.0
        assert fake_litellm.last["num_retries"] == 0
        assert fake_litellm.last["temperature"] == 0.1

    def test_gate_command_runs_every_baselined_set(self, mock_config, capsys):
        from src.cli.eval_commands import handle_eval

        assert handle_eval(mock_config, _eval_args("gate")) == 0
        out = capsys.readouterr().out
        assert "ms-science-classic-texts@v1 on mock" in out
        assert "[PASS] Eval gate passed for every set." in out

    def test_gate_command_fails_for_set_without_baseline(self, mock_config, tmp_path, capsys, monkeypatch):
        from src.cli.eval_commands import handle_eval
        from src.evaluation import results as store

        monkeypatch.setattr(store, "BASELINES_DIR", tmp_path)
        assert handle_eval(mock_config, _eval_args("gate")) == 1
        assert "has no baseline" in capsys.readouterr().out

    def test_compare_refuses_a_lone_baseline_file(self, mock_config, capsys):
        from src.cli.eval_commands import handle_eval
        from src.evaluation import results as store

        path = store.baseline_path("ela-literature-6-8", 1, "mock")
        assert handle_eval(mock_config, _eval_args("compare", str(path))) == 2
        assert "pass a result file" in capsys.readouterr().out

    def test_baseline_tolerance_is_checked(self, mock_config, tmp_path, capsys):
        from src.cli.eval_commands import handle_eval

        out_file = tmp_path / "run.json"
        handle_eval(mock_config, _eval_args("run", "--set", "ela-literature-6-8", "--out", str(out_file)))
        for bad in ("2", "-0.1", "nan"):
            assert handle_eval(mock_config, _eval_args("baseline", str(out_file), "--tolerance", bad)) == 2
        assert "--tolerance must be" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# MCP server command (ADR 0007)
# ---------------------------------------------------------------------------


class TestMcpCommand:
    def test_mcp_is_registered(self):
        from src.cli.mcp_commands import register_mcp_commands

        parser = argparse.ArgumentParser()
        register_mcp_commands(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["mcp", "--user", "alice", "--read-only"])
        assert (args.command, args.user, args.read_only) == ("mcp", "alice", True)

    def test_mcp_needs_an_identity(self, mock_config, monkeypatch, capsys):
        from src.cli.mcp_commands import handle_mcp

        monkeypatch.delenv("QUIZWEAVER_MCP_TOKEN", raising=False)
        assert handle_mcp(mock_config, argparse.Namespace(user=None, read_only=False)) == 2
        captured = capsys.readouterr()
        assert "[FAIL]" in captured.err
        assert captured.out == ""  # stdout belongs to the MCP protocol

    def test_mcp_starts_the_server_as_the_user(self, mock_config, monkeypatch, capsys):
        from src.cli import mcp_commands

        started = {}
        monkeypatch.delenv("QUIZWEAVER_MCP_TOKEN", raising=False)
        monkeypatch.setattr(mcp_commands, "serve_stdio", lambda config, identity: started.update(identity=identity))
        assert mcp_commands.handle_mcp(mock_config, argparse.Namespace(user="alice", read_only=True)) == 0
        assert started["identity"].username == "alice"
        assert started["identity"].read_only is True
        assert capsys.readouterr().out == ""


# Model Lab commands (ADR 0010)
# ---------------------------------------------------------------------------


def _lab_args(command, class_id, **kw):
    base = {"lab_command": command, "class_id": class_id}
    if command in ("plan", "run"):
        base.update(
            {"pack_id": 1, "count": 2, "types": ["mc", "tf"], "framework": None, "difficulty": 3, "critic": False}
        )
    if command == "run":
        base.update({"routes": ["mock", "local-test"], "yes": False})
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def lab_config(mock_config, temp_db, sample_class):
    from src.context_pack import draft_pack, save_pack

    _, session, _ = temp_db
    save_pack(session, draft_pack(session, sample_class, name="Lab pack"))
    cfg = dict(mock_config)
    cfg["llm"] = {
        "provider": "mock",
        "routes": {
            "local-test": {"model": "ollama_chat/qwen-test", "policy": "local", "api_base": "http://localhost:11434"},
            "cloud-test": {"model": "openai/gpt-4o-mini", "policy": "standard", "api_key": "test-key-not-real"},
        },
    }
    return cfg


class TestModelLabCommands:
    def test_plan_lists_routes_policy_and_refusals(self, lab_config, sample_class, capsys):
        from src.cli.model_lab_commands import handle_model_lab

        lab_config["gateway"] = {"task_policies": {"quiz_generation": "local"}}
        handle_model_lab(lab_config, _lab_args("plan", sample_class))
        out = capsys.readouterr().out
        assert "Policy floor for this request: local" in out
        assert "local-test" in out and "$0 (free)" in out
        assert "cloud-test" in out and "[REFUSED]" in out

    def test_run_list_show_delete(self, lab_config, sample_class, capsys, fake_litellm):
        from src.cli.model_lab_commands import handle_model_lab

        fake_litellm.reply = '[{"type": "mc", "text": "What does a cell membrane do?", "options": ["Controls what enters", "Makes food", "Stores DNA", "Moves the cell"], "correct_index": 0, "points": 1}]'
        handle_model_lab(lab_config, _lab_args("run", sample_class))
        out = capsys.readouterr().out
        assert "[OK] Saved comparison 1" in out
        assert "Why the outputs differ:" in out
        assert "What does a cell membrane do?" in out

        handle_model_lab(lab_config, _lab_args("list", sample_class))
        assert "[1]" in capsys.readouterr().out
        handle_model_lab(lab_config, _lab_args("show", sample_class, comparison_id=1))
        assert "Route B: local-test" in capsys.readouterr().out
        handle_model_lab(lab_config, _lab_args("delete", sample_class, comparison_id=1))
        assert "[OK] Deleted comparison 1." in capsys.readouterr().out

    def test_paid_route_needs_confirmation(self, lab_config, sample_class, capsys, fake_litellm, monkeypatch):
        from src.cli.model_lab_commands import handle_model_lab

        monkeypatch.setattr("builtins.input", lambda: "no")
        handle_model_lab(lab_config, _lab_args("run", sample_class, routes=["mock", "cloud-test"]))
        out = capsys.readouterr().out
        assert "[WARNING] Paid routes will be called: cloud-test" in out
        assert "[FAIL] Nothing was run." in out
        assert fake_litellm.calls == []

    def test_invalid_request(self, lab_config, sample_class, capsys):
        from src.cli.model_lab_commands import handle_model_lab

        handle_model_lab(lab_config, _lab_args("run", sample_class, routes=["mock"]))
        assert "[FAIL] Comparison not run" in capsys.readouterr().out

    def test_pack_or_comparison_from_other_class_not_found(self, lab_config, sample_class, temp_db, capsys):
        from src.cli.model_lab_commands import handle_model_lab

        _, session, _ = temp_db
        other = create_class(session, name="Other Class").id
        handle_model_lab(lab_config, _lab_args("plan", other))
        assert "not found for this class" in capsys.readouterr().out
        handle_model_lab(lab_config, _lab_args("show", other, comparison_id=1))
        assert "not found for this class" in capsys.readouterr().out
