"""
Quiz CLI commands: list, view, export, generate, regenerate a question,
Bloom's/DOK levels, and audio generation.

List, view, export, generate-quiz, regenerate-question and quiz-levels call
the shared service layer (ADR 0003), the same functions the web UI and the
REST API use.
"""

import json

from src.cli import cli_context, confirm_paid_route, get_db_session
from src.database import Question, Quiz
from src.services import ServiceError
from src.services import analysis as analysis_services
from src.services import quizzes as quiz_services


def register_quiz_commands(subparsers):
    """Register quiz-related subcommands."""

    # list-quizzes
    p = subparsers.add_parser("list-quizzes", help="List all quizzes.")
    p.add_argument("--class", dest="class_id", type=int, help="Filter by class ID.")

    # view-quiz
    p = subparsers.add_parser("view-quiz", help="Display quiz content in terminal.")
    p.add_argument("quiz_id", type=int, help="Quiz ID to view.")
    p.add_argument("--show-answers", action="store_true", help="Show correct answers.")

    # export-quiz
    p = subparsers.add_parser("export-quiz", help="Export a quiz to file.")
    p.add_argument("quiz_id", type=int, help="Quiz ID to export.")
    p.add_argument(
        "--format",
        dest="fmt",
        required=True,
        choices=list(quiz_services.EXPORT_FORMATS),
        help="Export format.",
    )
    p.add_argument("--output", type=str, help="Output file path.")
    p.add_argument("--student", action="store_true", help="Student copy: no answers or cognitive levels.")

    # generate-quiz (same options as the web form and POST /api/v1/quizzes)
    p = subparsers.add_parser(
        "generate-quiz", help="Generate a draft quiz for a class from topics or notes (Mock by default)."
    )
    p.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    p.add_argument("--count", type=int, default=10, help="Number of questions (1-100, default 10).")
    p.add_argument("--grade", type=str, help="Grade level (defaults to the class's).")
    p.add_argument("--topics", type=str, default="", help="Comma-separated topics.")
    p.add_argument("--notes-file", type=str, help="File with lesson notes or instructions.")
    p.add_argument("--standards", type=str, help="Comma-separated standard codes.")
    p.add_argument("--types", type=str, default="mc,tf", help="Question types, comma-separated (default mc,tf).")
    p.add_argument("--difficulty", type=int, default=3, help="Difficulty 1-5 (default 3).")
    p.add_argument("--provider", type=str, help="Provider override for this quiz.")

    # regenerate-question
    p = subparsers.add_parser("regenerate-question", help="Replace one question with a newly generated one.")
    p.add_argument("question_id", type=int, help="Question ID.")
    p.add_argument("--notes", type=str, default="", help="Guidance for the new question.")

    # quiz-levels
    p = subparsers.add_parser("quiz-levels", help="Count a quiz's questions by Bloom's and DOK level.")
    p.add_argument("quiz_id", type=int, help="Quiz ID.")

    # generate-audio
    p = subparsers.add_parser("generate-audio", help="Generate TTS audio for a quiz.")
    p.add_argument("quiz_id", type=int, help="Quiz ID to generate audio for.")
    p.add_argument("--lang", default="en", help="Language code (default: en).")


def handle_list_quizzes(config, args):
    """List all quizzes with ID, title, class, date, question count."""
    engine, session = get_db_session(config)
    try:
        ctx = cli_context(config, session)
        class_filter = getattr(args, "class_id", None)
        quizzes = []
        page = 1
        while True:
            result = quiz_services.list_quizzes(
                ctx,
                quiz_services.ListQuizzesRequest(
                    class_id=int(class_filter) if class_filter is not None else None, page=page, per_page=100
                ),
            )
            quizzes.extend(result.items)
            if page >= result.total_pages:
                break
            page += 1
        quizzes.sort(key=lambda q: q.id)

        if not quizzes:
            print("No quizzes found.")
            return

        print(f"\n{'ID':>5}  {'Title':<40} {'Class':>5} {'Status':<12} {'Questions':>9}")
        print(f"{'---':>5}  {'---':<40} {'---':>5} {'---':<12} {'---':>9}")

        for q in quizzes:
            title = (q.title or "Untitled")[:38]
            status = (q.status or "")[:10]
            class_id = q.class_id or ""
            print(f"{q.id:>5}  {title:<40} {str(class_id):>5} {status:<12} {q.question_count:>9}")

        print(f"\nTotal: {len(quizzes)} quizzes")
    finally:
        session.close()


def _answer_text(data, options):
    answer = data.get("correct_answer") or data.get("answer", "")
    if not answer:
        idx = data.get("correct_index")
        if idx is not None and options:
            try:
                opt = options[int(idx)]
                answer = opt.get("text", str(opt)) if isinstance(opt, dict) else str(opt)
            except (IndexError, ValueError, TypeError):
                pass
    return answer


def handle_view_quiz(config, args):
    """Display quiz content in terminal."""
    engine, session = get_db_session(config)
    try:
        try:
            quiz = quiz_services.get_quiz(
                cli_context(config, session), quiz_services.GetQuizRequest(quiz_id=args.quiz_id)
            )
        except ServiceError as err:
            if err.code == "not_found":
                print(f"Error: Quiz with ID {args.quiz_id} not found.")
            else:
                print(f"[FAIL] {err.user_message}")
            return

        print(f"\n{quiz.title or 'Untitled Quiz'}")
        print(f"Status: {quiz.status or 'unknown'}  |  Questions: {len(quiz.questions)}")
        print("-" * 60)

        for i, q in enumerate(quiz.questions):
            data = q.data or {}
            q_type = q.type or data.get("type", "mc")
            text = q.text or data.get("text", "")
            print(f"\n{i + 1}. [{q_type.upper()}] ({q.points or 0} pts)")
            print(f"   {text}")

            options = data.get("options", [])
            if q_type in ("mc", "multiple_choice") and options:
                letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                for j, opt in enumerate(options):
                    ltr = letters[j] if j < len(letters) else str(j)
                    opt_text = opt.get("text", str(opt)) if isinstance(opt, dict) else str(opt)
                    print(f"     {ltr}. {opt_text}")

            if args.show_answers:
                answer = _answer_text(data, options)
                if answer:
                    print(f"     >> Answer: {answer}")
    finally:
        session.close()


def handle_export_quiz(config, args):
    """Export a quiz to file."""
    engine, session = get_db_session(config)
    try:
        try:
            result = quiz_services.export_quiz(
                cli_context(config, session),
                quiz_services.ExportQuizRequest(
                    quiz_id=args.quiz_id, format=args.fmt, student_mode=bool(getattr(args, "student", False))
                ),
            )
        except ServiceError as err:
            if err.code == "not_found":
                print(f"Error: Quiz with ID {args.quiz_id} not found.")
            else:
                print(f"[FAIL] {err.user_message}")
            return

        if result.question_count == 0:
            print(f"Error: Quiz {args.quiz_id} has no questions.")
            return

        out_path = args.output or result.filename
        with open(out_path, "wb") as f:
            f.write(result.content)
        print(f"[OK] Exported quiz to: {out_path}")
    finally:
        session.close()


def _split(value):
    return [s.strip() for s in (value or "").split(",") if s.strip()]


def handle_generate_quiz(config, args):
    """Generate a draft quiz through the service layer (privacy guard and gateway included)."""
    content_text = ""
    if getattr(args, "notes_file", None):
        with open(args.notes_file, encoding="utf-8") as f:
            content_text = f.read()
    config, provider = confirm_paid_route(config, args.provider or None)
    engine, session = get_db_session(config)
    try:
        try:
            quiz = quiz_services.generate_quiz(
                cli_context(config, session),
                quiz_services.GenerateQuizRequest(
                    class_id=args.class_id,
                    num_questions=max(1, min(int(args.count), 100)),
                    grade_level=args.grade or None,
                    standards=_split(args.standards) or None,
                    topics=args.topics or "",
                    content_text=content_text,
                    question_types=_split(args.types) or ["mc", "tf"],
                    difficulty=max(1, min(int(args.difficulty), 5)),
                    provider=provider,
                ),
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
        print(f"[OK] Generated quiz {quiz.id}: {quiz.title} ({len(quiz.questions)} questions, status {quiz.status}).")
        print(f"   Review it before students see it: python main.py view-quiz {quiz.id} --show-answers")
    finally:
        session.close()


def handle_regenerate_question(config, args):
    """Replace one question through the service layer."""
    engine, session = get_db_session(config)
    try:
        # Regeneration uses the provider that made the quiz, so ask about that one.
        question = session.get(Question, args.question_id)
        quiz = session.get(Quiz, question.quiz_id) if question and question.quiz_id else None
        profile = quiz_services._style_profile(quiz) if quiz else {}
        quiz_provider = profile.get("provider") if profile.get("provider") not in (None, "mock") else None
        run_config, kept = confirm_paid_route(config, quiz_provider)
        if quiz_provider and kept is None:
            print("[OK] Not regenerated; no money spent.")
            return
        config = run_config
        try:
            q = quiz_services.regenerate_question(
                cli_context(config, session),
                quiz_services.RegenerateQuestionRequest(question_id=args.question_id, teacher_notes=args.notes or ""),
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
        print(f"[OK] Question {q.id} regenerated: {q.text}")
    finally:
        session.close()


def handle_quiz_levels(config, args):
    """Print a quiz's Bloom's and DOK distribution (deterministic, no model call)."""
    engine, session = get_db_session(config)
    try:
        try:
            dist = analysis_services.cognitive_distribution(
                cli_context(config, session),
                analysis_services.CognitiveDistributionRequest(quiz_id=args.quiz_id),
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
        print(f"Quiz {dist.quiz_id}: {dist.total_questions} question(s), {dist.unclassified} without a level")
        for label, levels in (("Bloom's", dist.blooms), ("DOK", dist.dok)):
            print(f"\n{label}:")
            for lvl in levels:
                print(f"   {lvl.number}. {lvl.name:<20} {lvl.count:>3}  ({lvl.percent:.1f}%)")
    finally:
        session.close()


def handle_generate_audio(config, args):
    """Generate TTS audio files for all questions in a quiz."""
    from src.llm_provider import ProviderError
    from src.tts_generator import generate_quiz_audio, get_quiz_audio_dir, tts_unavailable_reason

    reason = tts_unavailable_reason(config)
    if reason:
        print(f"Error: {reason}")
        return

    engine, session = get_db_session(config)
    try:
        quiz = session.query(Quiz).filter_by(id=args.quiz_id).first()
        if not quiz:
            print(f"Error: Quiz with ID {args.quiz_id} not found.")
            return

        questions = session.query(Question).filter_by(quiz_id=quiz.id).order_by(Question.sort_order, Question.id).all()

        if not questions:
            print(f"Error: Quiz {args.quiz_id} has no questions.")
            return

        # Build question dicts for the generator
        question_dicts = []
        for q in questions:
            data = q.data
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (json.JSONDecodeError, ValueError):
                    data = {}
            if not isinstance(data, dict):
                data = {}
            question_dicts.append(
                {"id": q.id, "text": q.text or data.get("text", ""), "options": data.get("options", [])}
            )

        audio_dir = get_quiz_audio_dir(args.quiz_id)
        lang = getattr(args, "lang", "en") or "en"

        try:
            result = generate_quiz_audio(question_dicts, audio_dir, lang=lang, config=config)
        except ProviderError as e:
            # The roster could not be read: nothing was sent.
            print(f"[FAIL] {e.user_message}")
            return
        status = "[OK]" if result.generated else "[FAIL]"
        print(
            f"{status} Generated audio for {len(result.generated)} of {len(question_dicts)} questions in {audio_dir}/"
        )
        if result.truncated:
            print(f"Only the first {len(question_dicts) - result.truncated} questions are voiced.")
        if result.skipped:
            numbers = {q["id"]: i for i, q in enumerate(question_dicts, start=1)}
            print("The privacy guard held back these questions. Nothing from them was sent:")
            for s in result.skipped:
                print(f"   Question {numbers.get(s.question_id, s.question_id)}: {'; '.join(s.reasons)}")
            print("Edit them, or use the browser's Read Aloud button for them.")
        if result.failed:
            print(f"[FAIL] {len(result.failed)} question(s) could not be voiced; see the log.")
    finally:
        session.close()
