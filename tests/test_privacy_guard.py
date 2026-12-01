"""Tests for the privacy guard (src/privacy_guard.py, src/privacy_terms.py).

All names, emails and numbers here are synthetic.
"""

import json

import pytest

from src.database import Class, NeverSendTerm, RosterEntry
from src.privacy_guard import (
    CATEGORY_ADDRESS,
    CATEGORY_EMAIL,
    CATEGORY_ID,
    CATEGORY_NEVER_SEND,
    CATEGORY_ROSTER,
    PrivacyGuard,
    RedactionSession,
    build_guard,
    clear_redaction_log,
    get_redaction_log,
    summarize_redactions,
)
from src.privacy_terms import (
    PrivateTermsUnavailableError,
    add_never_send,
    get_roster,
    list_never_send,
    load_private_terms,
    remove_never_send,
    set_never_send,
    set_roster,
)

ROSTER = ["Avery Quill", "Jo Ann Brightwater", "Will Tamsin"]


def redact(text, roster=ROSTER, never=()):
    guard = PrivacyGuard(roster_names=roster, never_send=never)
    parts, session = guard.redact_parts([text])
    return parts[0], session


# ---------------------------------------------------------------------------
# Pattern rules
# ---------------------------------------------------------------------------


class TestPatterns:
    def test_email_redacted(self):
        out, s = redact("Contact aquill42@example.org today")
        assert "aquill42@example.org" not in out
        assert "[EMAIL-1]" in out
        assert s.summary()["by_category"] == {CATEGORY_EMAIL: 1}

    @pytest.mark.parametrize(
        "phone",
        ["(804) 555-0199", "804-555-0199", "804.555.0199", "+1 804 555 0199", "1-804-555-0199"],
    )
    def test_phone_formats_redacted(self, phone):
        out, _ = redact(f"Call {phone} after school")
        assert phone not in out
        assert "[PHONE-1]" in out

    @pytest.mark.parametrize(
        "text,value",
        [
            ("student ID 4412 missed it", "4412"),
            ("Student # 882 was absent", "882"),
            ("lunch number 99812", "99812"),
            ("ID: 123456", "123456"),
            ("account 12345678 on file", "12345678"),
            ("SSN 123-45-6789", "123-45-6789"),
        ],
    )
    def test_id_numbers_redacted(self, text, value):
        out, s = redact(text)
        assert value not in out
        assert s.summary()["by_category"].get(CATEGORY_ID) == 1

    @pytest.mark.parametrize(
        "address",
        ["123 Oak Street", "45 N Maple Ave", "9 Cedar Hill Rd, Apt 4", "1600 Sunset Blvd"],
    )
    def test_addresses_redacted(self, address):
        out, s = redact(f"Lives at {address} near school")
        assert address not in out
        assert s.summary()["by_category"].get(CATEGORY_ADDRESS) == 1

    @pytest.mark.parametrize(
        "text",
        [
            "SOL 7.1 and SOL LS.4 cover cells",
            "Standards for the 2023-2024 school year",
            "A cell has about 1,000,000 ribosomes",
            "Pi is 3.14159265",
            "Answer 42 questions in 45 minutes",
            "NGSS MS-LS1-6 and CCSS.MATH.CONTENT.7.RP.A.2",
            "The year 1776 matters",
            "Chapter 12 covers 300 pages",
        ],
    )
    def test_lesson_content_left_alone(self, text):
        out, s = redact(text, roster=[])
        assert out == text
        assert s.summary()["total"] == 0


# ---------------------------------------------------------------------------
# Roster names and pseudonyms
# ---------------------------------------------------------------------------


class TestRoster:
    def test_full_name_any_case(self):
        out, _ = redact("avery quill and AVERY QUILL")
        assert "avery" not in out.lower()
        assert out == "Student A and Student A"

    def test_parts_share_pseudonym(self):
        out, _ = redact("Avery Quill did well. Avery asked about Quill's notes.")
        assert out == "Student A did well. Student A asked about Student A's notes."

    def test_multiword_name(self):
        out, _ = redact("Jo Ann Brightwater and Brightwater")
        assert out == "Student A and Student A"

    def test_lowercase_common_word_kept(self):
        out, _ = redact("We will review. Will Tamsin will lead.")
        assert out == "We will review. Student A will lead."

    def test_short_parts_not_matched_alone(self):
        # "Jo" is under 3 letters, so on its own it is not treated as a name
        out, _ = redact("Jo is short for many names")
        assert out == "Jo is short for many names"

    def test_distinct_students_get_distinct_pseudonyms(self):
        out, _ = redact("Avery Quill helped Will Tamsin")
        assert out == "Student A helped Student B"

    def test_existing_pseudonym_in_text_is_reserved(self):
        out, s = redact("Student A answered; Avery Quill did not")
        assert out == "Student A answered; Student B did not"
        assert s.restore(out) == "Student A answered; Avery Quill did not"

    def test_name_inside_word_not_matched(self):
        out, _ = redact("Quillfeather is not a roster name")
        assert out == "Quillfeather is not a roster name"

    def test_no_roster_no_name_redaction(self):
        out, _ = redact("Avery Quill", roster=[])
        assert out == "Avery Quill"


# ---------------------------------------------------------------------------
# Never-send list
# ---------------------------------------------------------------------------


class TestNeverSend:
    def test_term_redacted_case_insensitive(self):
        out, s = redact(
            "Welcome to Lantern Hollow Middle! lantern hollow middle rocks", never=["Lantern Hollow Middle"]
        )
        assert "lantern" not in out.lower()
        assert out.count("[PRIVATE-1]") == 2
        assert s.summary()["by_category"] == {CATEGORY_NEVER_SEND: 2}

    def test_term_not_matched_inside_word(self):
        out, _ = redact("Bluejays and Jays", never=["Jay"])
        assert out == "Bluejays and Jays"


# ---------------------------------------------------------------------------
# Restore and summary
# ---------------------------------------------------------------------------


class TestRestoreAndSummary:
    def test_round_trip(self):
        text = "Avery Quill (aq@example.org, 804-555-0101) and Will Tamsin"
        out, s = redact(text)
        reply = f"Questions for {out}"
        assert s.restore(reply) == f"Questions for {text}"

    def test_restore_prefers_full_name(self):
        # Whichever surface form came first, the pseudonym restores as the full name.
        out, s = redact("Avery wrote this. Avery Quill agreed.")
        assert s.restore("Student A") == "Avery Quill"
        out2, s2 = redact("Avery Quill wrote this. Avery agreed.")
        assert s2.restore("Student A") == "Avery Quill"

    def test_restore_does_not_clobber_longer_placeholder(self):
        s = RedactionSession()
        names = [f"Name{i}" for i in range(28)]
        for n in names:
            s.placeholder_for(CATEGORY_ROSTER, n)
        assert s.restore("Student AB and Student A") == "Name27 and Name0"

    def test_summary_has_no_original_values(self):
        _, s = redact("Avery Quill aq@example.org 804-555-0101 ID 4412 123 Oak Street", never=["Lantern"])
        dumped = json.dumps(s.summary())
        for secret in ["Avery", "Quill", "aq@example.org", "804-555-0101", "4412", "Oak Street"]:
            assert secret not in dumped
        assert {p["placeholder"] for p in s.summary()["placeholders"]} >= {"Student A", "[EMAIL-1]"}

    def test_non_text_parts_counted_unscanned(self):
        guard = PrivacyGuard(roster_names=ROSTER)
        parts, s = guard.redact_parts(["Avery Quill", {"type": "image", "source": {}}, b"bytes"])
        assert parts[0] == "Student A"
        assert parts[1] == {"type": "image", "source": {}}
        assert s.unscanned_parts == 2

    def test_text_dict_parts_redacted(self):
        guard = PrivacyGuard(roster_names=ROSTER)
        parts, _ = guard.redact_parts([{"type": "text", "text": "Avery Quill"}])
        assert parts[0] == {"type": "text", "text": "Student A"}

    def test_summarize_redactions_merges_calls(self):
        a = {"by_category": {"email": 1}, "placeholders": [{"placeholder": "[EMAIL-1]"}], "unscanned_parts": 1}
        b = {"by_category": {"email": 2, "phone": 1}, "placeholders": [{"placeholder": "[EMAIL-1]"}]}
        merged = summarize_redactions([a, b])
        assert merged["guarded_calls"] == 2
        assert merged["total"] == 4
        assert merged["by_category"] == {"email": 3, "phone": 1}
        assert len(merged["placeholders"]) == 1
        assert merged["unscanned_parts"] == 1

    def test_deterministic(self):
        text = "Avery Quill, Will Tamsin, aq@example.org, 804-555-0101"
        assert redact(text)[0] == redact(text)[0]


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _make_class(session, name="Block 1"):
    cls = Class(name=name, grade_level="7th Grade", subject="Science")
    session.add(cls)
    session.commit()
    return cls


class TestStorage:
    def test_set_and_get_roster(self, db_session):
        session, _ = db_session
        cls = _make_class(session)
        saved = set_roster(session, cls.id, ["Avery Quill", "  ", "avery quill", "Will  Tamsin"])
        assert saved == ["Avery Quill", "Will Tamsin"]
        assert get_roster(session, cls.id) == ["Avery Quill", "Will Tamsin"]

    def test_set_roster_replaces(self, db_session):
        session, _ = db_session
        cls = _make_class(session)
        set_roster(session, cls.id, ["Avery Quill"])
        set_roster(session, cls.id, ["Will Tamsin"])
        assert get_roster(session, cls.id) == ["Will Tamsin"]

    def test_roster_isolated_per_class(self, db_session):
        session, _ = db_session
        a, b = _make_class(session, "A"), _make_class(session, "B")
        set_roster(session, a.id, ["Avery Quill"])
        set_roster(session, b.id, ["Will Tamsin"])
        assert get_roster(session, a.id) == ["Avery Quill"]
        assert get_roster(session, b.id) == ["Will Tamsin"]

    def test_set_roster_unknown_class(self, db_session):
        session, _ = db_session
        with pytest.raises(ValueError):
            set_roster(session, 9999, ["Avery Quill"])

    def test_roster_deleted_with_class(self, db_session):
        from src.classroom import delete_class

        session, _ = db_session
        cls = _make_class(session)
        set_roster(session, cls.id, ["Avery Quill"])
        assert delete_class(session, cls.id)
        assert session.query(RosterEntry).count() == 0

    def test_never_send_crud(self, db_session):
        session, _ = db_session
        assert add_never_send(session, "Lantern Hollow")
        assert not add_never_send(session, "lantern hollow")
        assert not add_never_send(session, "   ")
        assert list_never_send(session) == ["Lantern Hollow"]
        assert remove_never_send(session, "LANTERN HOLLOW")
        assert not remove_never_send(session, "Lantern Hollow")
        assert set_never_send(session, ["b", "a", "A"]) == ["b", "a"]
        assert session.query(NeverSendTerm).count() == 2

    def test_load_private_terms_all_classes(self, db_session):
        session, path = db_session
        a, b = _make_class(session, "A"), _make_class(session, "B")
        set_roster(session, a.id, ["Avery Quill"])
        set_roster(session, b.id, ["Will Tamsin"])
        set_never_send(session, ["Lantern Hollow"])
        roster, never = load_private_terms({"paths": {"database_file": path}})
        assert sorted(roster) == ["Avery Quill", "Will Tamsin"]
        assert never == ["Lantern Hollow"]

    def test_load_without_db_is_patterns_only(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        assert load_private_terms({}) == ([], [])
        assert load_private_terms({"paths": {"database_file": str(tmp_path / "missing.db")}}) == ([], [])

    def test_load_premigration_db_is_patterns_only(self, tmp_path, monkeypatch):
        import sqlite3

        monkeypatch.delenv("DATABASE_URL", raising=False)
        path = tmp_path / "old.db"
        sqlite3.connect(path).execute("CREATE TABLE classes (id INTEGER PRIMARY KEY)").connection.close()
        assert load_private_terms({"paths": {"database_file": str(path)}}) == ([], [])

    def test_load_fails_closed_on_read_error(self, db_session, monkeypatch):
        from sqlalchemy.exc import OperationalError

        session, path = db_session

        def boom(*a, **k):
            raise OperationalError("SELECT", {}, Exception("database is locked"))

        monkeypatch.setattr("src.privacy_terms.get_session", boom)
        with pytest.raises(PrivateTermsUnavailableError) as exc:
            load_private_terms({"paths": {"database_file": path}})
        assert "did not send" in exc.value.user_message

    def test_build_guard_uses_stored_terms(self, db_session):
        session, path = db_session
        cls = _make_class(session)
        set_roster(session, cls.id, ["Avery Quill"])
        guard = build_guard({"paths": {"database_file": path}})
        parts, _ = guard.redact_parts(["Avery Quill"])
        assert parts == ["Student A"]


# ---------------------------------------------------------------------------
# Provider integration
# ---------------------------------------------------------------------------


@pytest.fixture
def echo_provider_cls():
    from src.llm_provider import LLMProvider

    class EchoProvider(LLMProvider):
        provider_label = "echo"

        def __init__(self):
            self.seen = []

        def _generate(self, prompt_parts, json_mode=False):
            self.seen.append(list(prompt_parts))
            return "Reply about " + " ".join(p for p in prompt_parts if isinstance(p, str))

        def prepare_image_context(self, image_path):
            return image_path

    return EchoProvider


class TestProviderIntegration:
    def test_generate_redacts_and_restores(self, echo_provider_cls):
        p = echo_provider_cls()
        p.privacy_guard = PrivacyGuard(roster_names=ROSTER)
        out = p.generate(["Write about Avery Quill"])
        assert p.seen == [["Write about Student A"]]
        assert out == "Reply about Write about Avery Quill"

    def test_default_guard_still_applies_patterns(self, echo_provider_cls):
        p = echo_provider_cls()
        p.generate(["Email aq@example.org"])
        assert p.seen == [["Email [EMAIL-1]"]]

    def test_generate_records_redaction(self, echo_provider_cls):
        clear_redaction_log()
        p = echo_provider_cls()
        p.privacy_guard = PrivacyGuard(roster_names=ROSTER)
        p.generate(["Avery Quill"])
        log = get_redaction_log()
        assert log[-1]["provider"] == "echo"
        assert log[-1]["by_category"] == {CATEGORY_ROSTER: 1}

    def test_get_provider_attaches_roster_guard(self, db_session):
        from src.llm_provider import get_provider

        session, path = db_session
        cls = _make_class(session)
        set_roster(session, cls.id, ["Avery Quill"])
        provider = get_provider({"llm": {"provider": "mock"}, "paths": {"database_file": path}})
        parts, _ = provider.privacy_guard.redact_parts(["Avery Quill"])
        assert parts == ["Student A"]

    def test_orchestrator_metadata_reports_redactions(self, db_session):
        from src.agents import Orchestrator

        session, path = db_session
        cls = _make_class(session)
        set_roster(session, cls.id, ["Avery Quill"])
        config = {
            "llm": {"provider": "mock"},
            "paths": {"database_file": path},
            "agent_loop": {"max_retries": 1},
        }
        orch = Orchestrator(config, web_mode=True)
        _, meta = orch.run(
            {
                "content_summary": "Avery Quill asked how mitochondria make energy.",
                "num_questions": 2,
                "grade_level": "7th Grade",
                "sol_standards": [],
                "lesson_logs": [],
            }
        )
        pg = meta["prompt_summary"]["privacy_redactions"]
        assert pg["guarded_calls"] >= 1
        assert pg["by_category"].get(CATEGORY_ROSTER, 0) >= 1
        assert "Avery" not in json.dumps(pg)


# ---------------------------------------------------------------------------
# Web routes
# ---------------------------------------------------------------------------


class TestWebRoster:
    def test_roster_get(self, flask_client):
        resp = flask_client.get("/classes/1/roster")
        assert resp.status_code == 200
        assert b"never sent to a model provider" in resp.data

    def test_roster_post_saves(self, flask_client, flask_app):
        resp = flask_client.post("/classes/1/roster", data={"roster": "Avery Quill\nWill Tamsin\n\n"})
        assert resp.status_code == 303
        with flask_app.app_context():
            from src.web.blueprints.helpers import _get_session

            assert get_roster(_get_session(), 1) == ["Avery Quill", "Will Tamsin"]

    def test_roster_unknown_class_404(self, flask_client):
        assert flask_client.get("/classes/999/roster").status_code == 404

    def test_roster_requires_login(self, anon_flask_client):
        assert anon_flask_client.get("/classes/1/roster").status_code == 303

    def test_class_detail_links_roster(self, flask_client):
        resp = flask_client.get("/classes/1")
        assert b"/classes/1/roster" in resp.data


class TestWebPrivacySettings:
    def test_privacy_page(self, flask_client):
        resp = flask_client.get("/settings/privacy")
        assert resp.status_code == 200
        assert b"Never-send list" in resp.data

    def test_privacy_requires_login(self, anon_flask_client):
        assert anon_flask_client.get("/settings/privacy").status_code == 303

    def test_save_never_send(self, flask_client, flask_app):
        resp = flask_client.post("/settings/privacy", data={"action": "save", "never_send": "Lantern Hollow\n"})
        assert resp.status_code == 303
        with flask_app.app_context():
            from src.web.blueprints.helpers import _get_session

            assert list_never_send(_get_session()) == ["Lantern Hollow"]

    def test_check_preview_uses_roster(self, flask_client):
        flask_client.post("/classes/1/roster", data={"roster": "Avery Quill"})
        resp = flask_client.post(
            "/settings/privacy", data={"action": "check", "sample": "Avery Quill emailed aq@example.org"}
        )
        assert resp.status_code == 200
        preview = resp.data.split(b'id="privacy-preview"')[1]
        assert b"Student A emailed [EMAIL-1]" in preview
        assert b"aq@example.org" not in preview

    def test_settings_links_privacy(self, flask_client):
        assert b"/settings/privacy" in flask_client.get("/settings").data


class TestQuizDetailGlassBox:
    def test_privacy_section_rendered(self, flask_app, flask_client):
        from src.database import Quiz
        from src.web.blueprints.helpers import _get_session

        with flask_app.app_context():
            session = _get_session()
            quiz = session.query(Quiz).first()
            quiz.generation_metadata = json.dumps(
                {
                    "prompt_summary": {
                        "grade_level": "7th Grade",
                        "privacy_redactions": {
                            "guarded_calls": 2,
                            "total": 1,
                            "by_category": {"roster_name": 1},
                            "placeholders": [
                                {"category": "roster_name", "placeholder": "Student A", "reason": "Matches a name"}
                            ],
                            "unscanned_parts": 0,
                        },
                    }
                }
            )
            session.commit()
            quiz_id = quiz.id
        resp = flask_client.get(f"/quizzes/{quiz_id}")
        assert b"Privacy Guard" in resp.data
        assert b"Student A" in resp.data


# ---------------------------------------------------------------------------
# Cases found in cross-vendor review
# ---------------------------------------------------------------------------


class TestReviewFindings:
    def test_shared_first_name_gets_its_own_pseudonym(self):
        out, s = redact("Maria Lopez and Maria Chen. Maria asked.", roster=["Maria Lopez", "Maria Chen"])
        assert out == "Student A and Student B. Student C asked."
        assert s.restore(out) == "Maria Lopez and Maria Chen. Maria asked."

    def test_email_with_roster_name_is_one_email(self):
        out, s = redact("Write to maria.lopez@example.org", roster=["Maria Lopez"])
        assert out == "Write to [EMAIL-1]"
        assert s.restore(out) == "Write to maria.lopez@example.org"

    def test_address_with_roster_name_is_one_address(self):
        out, _ = redact("Meet at 123 Lincoln Street", roster=["Abe Lincoln"])
        assert out == "Meet at [ADDRESS-1]"

    def test_roster_word_does_not_match_inside_placeholder(self):
        out, _ = redact("Lantern Hollow and Private", roster=["Private"], never=["Lantern Hollow"])
        assert out == "[PRIVATE-1] and Student A"

    def test_reservation_spans_all_parts(self):
        guard = PrivacyGuard(roster_names=["Avery Quill"])
        parts, s = guard.redact_parts(["Avery Quill", "Compare with Student A"])
        assert parts == ["Student B", "Compare with Student A"]
        assert s.restore("Student B vs Student A") == "Avery Quill vs Student A"

    def test_existing_bracket_placeholder_reserved(self):
        out, s = redact("See [EMAIL-1] then aq@example.org")
        assert out == "See [EMAIL-1] then [EMAIL-2]"
        assert s.restore(out) == "See [EMAIL-1] then aq@example.org"

    def test_partial_name_restores_full_name(self):
        out, s = redact("Avery asked first.")
        assert out == "Student A asked first."
        assert s.restore("Student A") == "Avery Quill"

    def test_restore_json_safe(self):
        out, s = redact('Team "Night Owls" won', roster=[], never=['"Night Owls"'])
        reply = '{"text": "' + out + ' again"}'
        restored = s.restore(reply, json_safe=True)
        import json as _json

        assert _json.loads(restored)["text"] == 'Team "Night Owls" won again'

    @pytest.mark.parametrize(
        "text,value",
        [
            ("Call 804-555-0199.", "804-555-0199"),
            ("Call (804)-555-0199 now", "(804)-555-0199"),
            ("Call 555-0199 now", "555-0199"),
        ],
    )
    def test_more_phone_shapes(self, text, value):
        out, _ = redact(text)
        assert value not in out

    @pytest.mark.parametrize("address", ["123 5th Ave", "77 NW Elm Street", "PO Box 4411", "P.O. Box 12"])
    def test_more_address_shapes(self, address):
        out, _ = redact(f"Send it to {address} please")
        assert address not in out

    @pytest.mark.parametrize("value", ["STU1234567", "S-445566", "ab123456"])
    def test_letter_prefixed_ids(self, value):
        out, _ = redact(f"Record {value} updated")
        assert value not in out

    def test_all_caps_name_part(self):
        out, _ = redact("QUILL was absent")
        assert out == "Student A was absent"

    def test_underscore_joined_name(self):
        out, _ = redact("user avery_quill logged in")
        assert "avery" not in out.lower() and "quill" not in out.lower()

    def test_letter_prefix_rule_leaves_standards_alone(self):
        text = "SOL LS.4, MS-LS1-6, CCSS.ELA-LITERACY.RL.7.1, NGSS HS-PS2-1, COVID19"
        out, _ = redact(text, roster=[])
        assert out == text

    def test_partial_roster_table_still_loads(self, db_session):
        import sqlite3

        session, path = db_session
        cls = _make_class(session)
        set_roster(session, cls.id, ["Avery Quill"])
        session.close()
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE never_send_terms")
        conn.commit()
        conn.close()
        roster, never = load_private_terms({"paths": {"database_file": path}})
        assert roster == ["Avery Quill"] and never == []
