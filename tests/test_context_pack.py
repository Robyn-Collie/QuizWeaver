"""Tests for the Context Builder (src/context_pack.py, ADR 0004).

All data is synthetic. No test reaches a real model: Mock is used throughout,
and cost meters are computed from the pricing table, never from an API call.
"""

import json

import pytest

from src.classroom import create_class, delete_class
from src.context_pack import (
    PIECE_GRADE,
    PIECE_NEEDS,
    PIECE_NOTES,
    PIECE_ORDER,
    PIECE_STANDARDS,
    PIECE_TAUGHT,
    ContextPack,
    ContextPackError,
    ContextPiece,
    check_pack,
    delete_pack,
    draft_pack,
    get_pack,
    list_packs,
    meter,
    parse_codes,
    preview,
    save_pack,
)
from src.database import ContextPackRecord, Standard
from src.lesson_tracker import log_lesson
from src.privacy_terms import set_never_send, set_roster

MOCK = {"llm": {"provider": "mock"}}


@pytest.fixture
def setup(db_session):
    """Two classes, a standard, a lesson, and a roster for the first class."""
    session, db_path = db_session
    a = create_class(session, "Period 1", grade_level="7th Grade", subject="Science", standards=["SOL 7.1"])
    b = create_class(session, "Period 2", grade_level="8th Grade", subject="Science")
    # Seeded directly: migrated databases keep the legacy NOT NULL standard_id column.
    session.add(
        Standard(
            standard_id="SOL 7.1",
            code="SOL 7.1",
            description="The student will investigate cell structure.",
            subject="Science",
            grade_band="6-8",
            full_text="Students compare plant and animal cells and explain the role of organelles.",
        )
    )
    session.commit()
    log_lesson(session, a.id, "We studied photosynthesis and cell division.", notes="Avery Quill was absent")
    set_roster(session, a.id, ["Avery Quill", "Jordan Pike"])
    config = {"llm": {"provider": "mock"}, "paths": {"database_file": db_path}}
    return session, a, b, config


def _pack(class_id, **texts):
    return ContextPack(
        name=texts.pop("name", "Unit pack"),
        class_id=class_id,
        pieces=[ContextPiece(kind, text) for kind, text in texts.items()],
    )


# --- The pack object ------------------------------------------------------------


class TestPackObject:
    def test_always_has_every_piece_in_order(self):
        pack = ContextPack(name="x", pieces=[ContextPiece(PIECE_NOTES, "n")])
        assert [p.kind for p in pack.pieces] == list(PIECE_ORDER)
        assert pack.piece(PIECE_NOTES).text == "n"

    def test_round_trips_through_dict_and_json(self):
        pack = _pack(3, grade="Grade: 7", teacher_notes="Probe misconceptions")
        pack.standard_codes = ["SOL 7.1"]
        pack.piece(PIECE_NOTES).included = False
        again = ContextPack.from_dict(json.loads(json.dumps(pack.to_dict())))
        assert again == pack

    def test_unknown_piece_kind_rejected(self):
        with pytest.raises(ContextPackError):
            ContextPiece("system_prompt", "be nice")

    def test_every_piece_has_a_why_line(self):
        for p in ContextPack(name="x").pieces:
            assert p.why and p.label

    def test_render_includes_only_included_nonempty_pieces(self):
        pack = _pack(1, grade="Grade: 7", class_needs="", teacher_notes="Secret plan")
        pack.piece(PIECE_NOTES).included = False
        text = pack.render()
        assert "Grade: 7" in text
        assert "Secret plan" not in text
        assert "Class needs" not in text

    def test_render_empty_when_nothing_sent(self):
        assert ContextPack(name="x").render() == ""

    def test_summary_lists_used_and_excluded_without_text(self):
        pack = _pack(1, grade="Grade: 7", teacher_notes="Use lab vocabulary")
        s = pack.summary()
        assert [u["kind"] for u in s["used"]] == [PIECE_GRADE, PIECE_NOTES]
        assert "Standards" in s["excluded"]
        assert "Use lab vocabulary" not in json.dumps(s)

    def test_parse_codes_dedupes_and_trims(self):
        assert parse_codes("SOL 7.1, SOL 7.2,\nSOL 7.1, ") == ["SOL 7.1", "SOL 7.2"]


# --- Drafting from class data -------------------------------------------------------


class TestDraft:
    def test_draft_uses_class_grade_standards_text_and_lessons(self, setup):
        session, a, _, _ = setup
        pack = draft_pack(session, a.id)
        assert "7th Grade" in pack.piece(PIECE_GRADE).text
        assert pack.standard_codes == ["SOL 7.1"]
        std = pack.piece(PIECE_STANDARDS).text
        assert "investigate cell structure" in std
        assert "organelles" in std  # the standard's full text, not just the code
        assert "photosynthesis" in pack.piece(PIECE_TAUGHT).text

    def test_draft_leaves_out_lesson_notes(self, setup):
        session, a, _, _ = setup
        assert "Avery" not in draft_pack(session, a.id).render()

    def test_draft_teacher_pieces_start_empty(self, setup):
        session, a, _, _ = setup
        pack = draft_pack(session, a.id)
        assert pack.piece(PIECE_NEEDS).text == ""
        assert pack.piece(PIECE_NOTES).text == ""

    def test_unknown_standard_code_says_so(self, setup):
        session, a, _, _ = setup
        pack = draft_pack(session, a.id, standard_codes=["XYZ 1"])
        assert "not in the standards database" in pack.piece(PIECE_STANDARDS).text

    def test_draft_is_saveable(self, setup):
        session, a, _, _ = setup
        assert check_pack(draft_pack(session, a.id), session) == []

    def test_draft_unknown_class(self, setup):
        session, *_ = setup
        with pytest.raises(ContextPackError):
            draft_pack(session, 9999)


# --- Meter ------------------------------------------------------------------------------


class TestMeter:
    def test_mock_route_costs_nothing(self):
        pack = _pack(1, grade="Grade: 7 " * 50)
        m = meter(pack, MOCK)
        assert m["total_cost"] == 0.0
        assert m["total_tokens"] > 0
        assert m["route"]["free"] is True

    def test_cloud_route_costs_input_price(self):
        pack = _pack(1, grade="x" * 4000)
        m = meter(pack, {"llm": {"provider": "gemini"}})
        row = next(r for r in m["pieces"] if r["kind"] == PIECE_GRADE)
        assert row["tokens"] == 1000
        assert row["cost"] == pytest.approx(1000 / 1_000_000 * 0.15)
        assert m["total_cost"] > row["cost"] * 0.99

    def test_excluded_piece_shows_tokens_but_no_cost(self):
        pack = _pack(1, teacher_notes="y" * 400)
        pack.piece(PIECE_NOTES).included = False
        row = next(r for r in meter(pack, {"llm": {"provider": "gemini"}})["pieces"] if r["kind"] == PIECE_NOTES)
        assert row["tokens"] == 100
        assert row["cost"] == 0.0
        assert row["sent"] is False

    def test_local_route_costs_nothing(self):
        config = {
            "llm": {"route": "classroom"},
            "routes": {},
        }
        config["llm"]["routes"] = {
            "classroom": {"model": "ollama/llama3", "policy": "local", "api_base": "http://localhost:11434"}
        }
        m = meter(_pack(1, grade="x" * 4000), config)
        assert m["total_cost"] == 0.0

    def test_unresolvable_route_still_meters_tokens(self):
        m = meter(_pack(1, grade="abcd" * 10), {"llm": {"route": "missing"}})
        assert m["route"] is None
        assert m["total_tokens"] > 0


# --- Privacy checks ------------------------------------------------------------------------


class TestChecks:
    @pytest.mark.parametrize(
        "needs",
        [
            "One student needs extended time.",
            "A student named Sam uses a reader.",
            "She reads two grades below level.",
            "Student 4 has a 504 plan.",
            "Student B needs a word bank.",
            "1 student has an IEP.",
        ],
    )
    def test_per_student_needs_refused(self, setup, needs):
        session, a, _, _ = setup
        problems = check_pack(_pack(a.id, class_needs=needs), session)
        assert any(p.startswith("Class needs:") for p in problems)

    @pytest.mark.parametrize(
        "needs",
        [
            "About a third are English learners, mostly Spanish speakers.",
            "Reading levels range from 4th to 9th grade; most read near grade level.",
            "Several students use read-aloud and extended time.",
        ],
    )
    def test_aggregate_needs_accepted(self, setup, needs):
        session, a, _, _ = setup
        assert check_pack(_pack(a.id, class_needs=needs), session) == []

    def test_roster_name_refused_in_any_piece(self, setup):
        session, a, _, _ = setup
        problems = check_pack(_pack(a.id, teacher_notes="Pair Jordan with a buddy"), session)
        assert any("Teacher notes" in p and "student name" in p.lower() for p in problems)

    def test_roster_name_from_other_class_refused(self, setup):
        session, a, b, _ = setup
        assert check_pack(_pack(b.id, teacher_notes="Avery Quill transferred in"), session)

    def test_problems_never_quote_the_private_value(self, setup):
        session, a, _, _ = setup
        problems = check_pack(_pack(a.id, teacher_notes="Email avery@example.org about Jordan"), session)
        joined = " ".join(problems)
        assert "avery@example.org" not in joined and "Jordan" not in joined

    def test_never_send_term_refused(self, setup):
        session, a, _, _ = setup
        set_never_send(session, ["Riverbend Academy"])
        assert check_pack(_pack(a.id, grade="Grade 7 at Riverbend Academy"), session)

    def test_name_required_and_checked(self, setup):
        session, a, _, _ = setup
        assert "Give the pack a name." in check_pack(_pack(a.id, name="  "), session)
        assert check_pack(_pack(a.id, name="Jordan Pike pack"), session)

    def test_oversized_piece_refused(self, setup):
        session, a, _, _ = setup
        assert check_pack(_pack(a.id, teacher_notes="word " * 2000), session)


# --- Preview ---------------------------------------------------------------------------------


class TestPreview:
    def test_preview_shows_post_redaction_text(self, setup):
        session, a, _, config = setup
        pack = _pack(a.id, teacher_notes="Call 555-123-4567 if needed")
        out = preview(pack, config)
        assert "555-123-4567" in out["original"]
        assert "555-123-4567" not in out["sent"]
        assert out["redactions"]["total"] == 1

    def test_preview_redacts_roster_names(self, setup):
        session, a, _, config = setup
        out = preview(_pack(a.id, teacher_notes="Jordan Pike leads the lab"), config)
        assert "Jordan" not in out["sent"]
        assert "Student A" in out["sent"]


# --- Storage and class isolation ------------------------------------------------------------


class TestStorage:
    def test_save_and_load(self, setup):
        session, a, _, _ = setup
        saved = save_pack(session, draft_pack(session, a.id, name="Cells unit"))
        assert saved.id
        loaded = get_pack(session, saved.id, a.id)
        assert loaded.name == "Cells unit"
        assert loaded.piece(PIECE_STANDARDS).text == saved.piece(PIECE_STANDARDS).text

    def test_pack_not_visible_from_other_class(self, setup):
        session, a, b, _ = setup
        saved = save_pack(session, draft_pack(session, a.id))
        assert get_pack(session, saved.id, b.id) is None
        assert list_packs(session, b.id) == []
        assert delete_pack(session, saved.id, b.id) is False

    def test_update_cannot_move_pack_to_other_class(self, setup):
        session, a, b, _ = setup
        saved = save_pack(session, draft_pack(session, a.id))
        hijack = _pack(b.id, name="moved")
        hijack.id = saved.id
        with pytest.raises(ContextPackError):
            save_pack(session, hijack)
        assert get_pack(session, saved.id, a.id).name == saved.name

    def test_update_in_place(self, setup):
        session, a, _, _ = setup
        saved = save_pack(session, draft_pack(session, a.id))
        saved.piece(PIECE_NOTES).text = "Focus on vocabulary"
        again = save_pack(session, saved)
        assert again.id == saved.id
        assert len(list_packs(session, a.id)) == 1
        assert get_pack(session, saved.id, a.id).piece(PIECE_NOTES).text == "Focus on vocabulary"

    def test_duplicate_name_refused(self, setup):
        session, a, _, _ = setup
        save_pack(session, _pack(a.id, name="Same"))
        with pytest.raises(ContextPackError, match="already has a pack"):
            save_pack(session, _pack(a.id, name="Same"))

    def test_same_name_allowed_in_other_class(self, setup):
        session, a, b, _ = setup
        save_pack(session, _pack(a.id, name="Same"))
        assert save_pack(session, _pack(b.id, name="Same")).id

    def test_invalid_pack_not_saved(self, setup):
        session, a, _, _ = setup
        with pytest.raises(ContextPackError):
            save_pack(session, _pack(a.id, class_needs="He needs a scribe."))
        assert session.query(ContextPackRecord).count() == 0

    def test_deleting_class_deletes_its_packs(self, setup):
        session, a, _, _ = setup
        save_pack(session, draft_pack(session, a.id))
        delete_class(session, a.id)
        assert session.query(ContextPackRecord).count() == 0

    def test_delete(self, setup):
        session, a, _, _ = setup
        saved = save_pack(session, draft_pack(session, a.id))
        assert delete_pack(session, saved.id, a.id)
        assert get_pack(session, saved.id, a.id) is None


# --- Generation -------------------------------------------------------------------------------


class TestGeneration:
    def test_pack_replaces_lesson_log_context(self):
        from src.agents import _build_class_context_section

        pack = _pack(1, grade="Grade: 7", teacher_notes="Probe the light reactions")
        context = {
            "lesson_logs": [{"date": "2026-11-01", "topics": ["volcanoes"]}],
            "context_pack": pack.to_dict(),
        }
        section = _build_class_context_section(context)
        assert "Probe the light reactions" in section
        assert "volcanoes" not in section

    def test_teacher_content_kept_alongside_pack(self):
        from src.agents import _build_class_context_section

        context = {
            "user_provided_content": True,
            "content_summary": "Topics: osmosis",
            "context_pack": _pack(1, grade="Grade: 7").to_dict(),
        }
        section = _build_class_context_section(context)
        assert "osmosis" in section and "Grade: 7" in section

    def test_without_pack_context_unchanged(self):
        from src.agents import _build_class_context_section

        section = _build_class_context_section({"lesson_logs": [{"date": "d", "topics": ["volcanoes"]}]})
        assert "volcanoes" in section
        assert "Context Pack" not in section

    def test_generate_quiz_with_pack_records_glass_box(self, setup):
        from src.quiz_generator import generate_quiz

        session, a, _, config = setup
        config["generation"] = {"quiz_title": "Q"}
        saved = save_pack(session, draft_pack(session, a.id, name="Cells unit"))
        quiz = generate_quiz(session, a.id, config, num_questions=2, context_pack_id=saved.id)
        assert quiz is not None
        meta = json.loads(quiz.generation_metadata)
        cp = meta["prompt_summary"]["context_pack"]
        assert cp["name"] == "Cells unit"
        assert PIECE_STANDARDS in [u["kind"] for u in cp["used"]]
        assert meta["prompt_summary"]["standards"] == ["SOL 7.1"]
        assert meta["prompt_summary"]["topics_from_lessons"] == []  # lesson logs not loaded
        assert json.loads(quiz.style_profile)["context_pack_id"] == saved.id

    def test_generator_prompt_contains_pack(self, setup, monkeypatch):
        from src.llm_provider import MockLLMProvider
        from src.quiz_generator import generate_quiz

        session, a, _, config = setup
        config["generation"] = {"quiz_title": "Q"}
        pack = draft_pack(session, a.id)
        pack.piece(PIECE_NOTES).text = "Use the word chloroplast"
        saved = save_pack(session, pack)
        prompts = []
        original = MockLLMProvider._generate

        def spy(self, parts, json_mode=False):
            prompts.append(" ".join(p for p in parts if isinstance(p, str)))
            return original(self, parts, json_mode)

        monkeypatch.setattr(MockLLMProvider, "_generate", spy)
        generate_quiz(session, a.id, config, num_questions=2, context_pack_id=saved.id)
        assert any("Use the word chloroplast" in p for p in prompts)

    def test_generate_quiz_refuses_other_class_pack(self, setup):
        from src.quiz_generator import generate_quiz

        session, a, b, config = setup
        saved = save_pack(session, draft_pack(session, a.id))
        assert generate_quiz(session, b.id, config, num_questions=2, context_pack_id=saved.id) is None

    def test_generate_quiz_without_pack_has_no_pack_summary(self, setup):
        from src.quiz_generator import generate_quiz

        session, a, _, config = setup
        config["generation"] = {"quiz_title": "Q"}
        quiz = generate_quiz(session, a.id, config, num_questions=2)
        meta = json.loads(quiz.generation_metadata)
        assert meta["prompt_summary"]["context_pack"] is None
        assert "photosynthesis" in meta["prompt_summary"]["topics_from_lessons"]

    def test_lesson_plan_with_pack(self, setup):
        from src.lesson_plan_generator import generate_lesson_plan

        session, a, _, config = setup
        saved = save_pack(session, draft_pack(session, a.id, name="Cells unit"))
        plan = generate_lesson_plan(session, a.id, config, topics=["cells"], context_pack_id=saved.id)
        assert plan is not None
        meta = json.loads(plan.generation_metadata)
        assert meta["context_pack"]["name"] == "Cells unit"
        assert json.loads(plan.standards) == ["SOL 7.1"]

    def test_lesson_plan_prompt_includes_pack(self):
        from types import SimpleNamespace

        from src.lesson_plan_generator import _build_prompt

        cls = SimpleNamespace(name="P1", grade_level="7th", subject="Science")
        prompt = _build_prompt(cls, ["cells"], [], 50, None, context_section="**Class Context Pack**\nNotes")
        assert prompt.index("Class Context Pack") < prompt.index("Return a JSON object")

    def test_lesson_plan_refuses_other_class_pack(self, setup):
        from src.lesson_plan_generator import generate_lesson_plan

        session, a, b, config = setup
        saved = save_pack(session, draft_pack(session, a.id))
        assert generate_lesson_plan(session, b.id, config, context_pack_id=saved.id) is None

    def test_lesson_plan_without_pack_unchanged(self, setup):
        from src.lesson_plan_generator import generate_lesson_plan

        session, a, _, config = setup
        plan = generate_lesson_plan(session, a.id, config, topics=["cells"])
        assert plan.generation_metadata is None


# --- Cross-vendor review follow-ups -------------------------------------------------------------


class TestReviewFixes:
    def test_standard_codes_are_checked(self, setup):
        session, a, _, _ = setup
        pack = _pack(a.id)
        pack.standard_codes = ["Jordan Pike"]
        assert any(p.startswith("Standard codes") for p in check_pack(pack, session))

    def test_codes_are_length_capped(self):
        assert len(parse_codes("x" * 500)[0]) == 40

    def test_describing_words_before_student_still_caught(self, setup):
        session, a, _, _ = setup
        problems = check_pack(_pack(a.id, class_needs="One dyslexic student needs audio."), session)
        assert any(p.startswith("Class needs:") for p in problems)

    def test_unknown_piece_kind_in_stored_data_is_skipped(self):
        data = _pack(1, grade="Grade: 7").to_dict()
        data["pieces"].append({"kind": "from_the_future", "text": "x"})
        assert ContextPack.from_dict(data).piece(PIECE_GRADE).text == "Grade: 7"

    def test_bad_topic_json_does_not_break_draft(self, setup):
        session, a, _, _ = setup
        from src.database import LessonLog

        log = session.query(LessonLog).filter_by(class_id=a.id).first()
        log.topics = "not json"
        session.commit()
        assert "not json" in draft_pack(session, a.id).piece(PIECE_TAUGHT).text

    def test_excluded_standards_piece_does_not_set_targets(self, setup):
        from src.quiz_generator import generate_quiz

        session, a, _, config = setup
        config["generation"] = {"quiz_title": "Q", "sol_standards": []}
        pack = draft_pack(session, a.id)
        pack.piece(PIECE_STANDARDS).included = False
        saved = save_pack(session, pack)
        quiz = generate_quiz(session, a.id, config, num_questions=2, context_pack_id=saved.id)
        assert json.loads(quiz.generation_metadata)["prompt_summary"]["standards"] == []

    def test_pipeline_refuses_pack_from_other_class(self, setup):
        from src.agents import run_agentic_pipeline

        session, a, b, config = setup
        with pytest.raises(ValueError, match="different class"):
            run_agentic_pipeline(config, {"context_pack": _pack(a.id).to_dict()}, class_id=b.id, web_mode=True)

    def test_critic_gets_no_lesson_context_for_empty_pack(self):
        from src.agents import CriticAgent
        from src.llm_provider import MockLLMProvider

        seen = []

        class Spy(MockLLMProvider):
            def _generate(self, parts, json_mode=False):
                seen.append(parts[0])
                return super()._generate(parts, json_mode)

        CriticAgent({}, provider=Spy()).critique([{"text": "q"}], "", "", class_context={"pack_text": ""})
        assert "Class Context" not in seen[0]
