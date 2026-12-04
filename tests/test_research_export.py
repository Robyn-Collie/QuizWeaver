"""Tests for the aggregate-only research export (ADR 0009).

All data here is synthetic and generated in the tests. Covers small-group
suppression, complementary suppression (no differencing attack), the closed
output vocabulary (no identifiers, as a property over random synthetic sets),
the minimum-group-size floor, ownership, and the CLI, web and API adapters.
"""

import argparse
import io
import itertools
import json
import random
import zipfile
from datetime import date, timedelta

import pytest

from src.cognitive_frameworks import BLOOMS_LEVELS, DOK_LEVELS
from src.database import Class, PerformanceData, Question, Quiz, RosterEntry, Standard, User
from src.services import RequestContext, ServiceError, research
from src.services.research import (
    KNOWN_TYPES,
    NO_STANDARD,
    OTHER_LABEL,
    OTHER_SECTIONS_LABEL,
    OTHER_TYPE,
    ROW_COLUMNS,
    SCORE_BANDS,
    TOTAL_LABEL,
    UNKNOWN_STANDARD,
    UNTAGGED_BLOOMS,
    UNTAGGED_DOK,
    UNTYPED,
    ResearchExportRequest,
    ResearchFileRequest,
    _Agg,
    _protect,
)

CATALOG = ["SYN.1", "SYN.2", "SYN.3", "SYN.4"]


# ---------------------------------------------------------------------------
# Synthetic data helpers
# ---------------------------------------------------------------------------


def make_teacher(session, username):
    user = User(username=username, password_hash="x")
    session.add(user)
    session.commit()
    return user


def make_class(session, owner_id, name="Synthetic Period 1"):
    c = Class(name=name, grade_level="8th Grade", subject="Science", standards="[]", config="{}", owner_id=owner_id)
    session.add(c)
    session.commit()
    return c


def add_questions(session, class_obj, count, qtype="mc", standard=None, blooms=None, dok=None, text="Synthetic?"):
    quiz = Quiz(title=f"Synthetic quiz {class_obj.id}", class_id=class_obj.id, status="generated", style_profile="{}")
    session.add(quiz)
    session.commit()
    for i in range(count):
        data = {"type": qtype, "text": text}
        if standard is not None:
            data["standard"] = standard
        if blooms is not None:
            data.update(cognitive_framework="blooms", cognitive_level_number=blooms)
        elif dok is not None:
            data.update(cognitive_framework="dok", cognitive_level_number=dok)
        session.add(Question(quiz_id=quiz.id, question_type=qtype, text=f"{text} {i}", points=1, data=data))
    session.commit()
    return quiz


def add_record(session, class_obj, score, size, standard=None, topic="Synthetic topic", when=None):
    session.add(
        PerformanceData(
            class_id=class_obj.id,
            topic=topic,
            avg_score=score,
            sample_size=size,
            standard=standard,
            weak_areas=json.dumps(["synthetic weak area"]),
            date=when or date(2026, 3, 4),
        )
    )
    session.commit()


def seed_catalog(session):
    for code in CATALOG:
        session.add(Standard(standard_id=code, code=code, description=f"Synthetic standard {code}", subject="Science"))
    session.commit()


def ctx(session, teacher_id=None, source="web", config=None, scopes=("read", "write")):
    return RequestContext(teacher_id=teacher_id, session=session, config=config or {}, source=source, scopes=scopes)


def table(export, name):
    return next(t for t in export.tables if t.name == name)


def rows(export, name):
    return {r.group: r for r in table(export, name).rows}


@pytest.fixture
def world(db_session):
    session, _ = db_session
    seed_catalog(session)
    alice = make_teacher(session, "alice_synthetic")
    bob = make_teacher(session, "bob_synthetic")
    return session, alice, bob


# ---------------------------------------------------------------------------
# Small groups are suppressed
# ---------------------------------------------------------------------------


class TestSmallGroups:
    def test_small_category_is_bucketed_and_suppressed_with_a_complement(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_questions(session, c, 25, qtype="mc")
        add_questions(session, c, 3, qtype="tf")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        by_type = rows(export, "questions_by_type")
        assert "tf" not in by_type  # the small category never appears by name
        assert by_type[OTHER_LABEL].suppressed
        assert by_type["mc"].suppressed  # complement: else Other = 28 - 25
        assert by_type[TOTAL_LABEL].n == 28
        stats = next(s for s in export.manifest.suppression if s.table == "questions_by_type")
        assert (stats.bucketed_categories, stats.primary_suppressed, stats.complementary_suppressed) == (1, 1, 1)

    def test_tight_complement_suppresses_the_whole_table(self, world):
        """12 + 3: hiding both leaves 15, and knowing mc >= 10 pins Other to 1-5. Hide it all."""
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_questions(session, c, 12, qtype="mc")
        add_questions(session, c, 3, qtype="tf")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert [(r.group, r.suppressed) for r in table(export, "questions_by_type").rows] == [(TOTAL_LABEL, True)]

    def test_large_groups_are_published(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_questions(session, c, 12, qtype="mc", standard="SYN.1")
        add_questions(session, c, 10, qtype="tf", standard="SYN.2")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        by_type = rows(export, "questions_by_type")
        assert (by_type["mc"].n, by_type["tf"].n, by_type[TOTAL_LABEL].n) == (12, 10, 22)
        assert by_type["mc"].percent == pytest.approx(54.5)
        assert not any(r.suppressed for r in by_type.values())
        assert rows(export, "questions_by_standard")["SYN.1"].n == 12

    def test_whole_table_below_minimum_shows_only_a_hidden_total(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_questions(session, c, 4, qtype="mc")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        t = table(export, "questions_by_type")
        assert [(r.group, r.suppressed, r.n) for r in t.rows] == [(TOTAL_LABEL, True, None)]

    def test_performance_cell_needs_k_students(self, world):
        session, alice, _ = world
        big = make_class(session, alice.id, "Synthetic big")
        small = make_class(session, alice.id, "Synthetic small")
        for std in ("SYN.1", "SYN.2"):
            add_record(session, big, 0.8, 25, standard=std)
            add_record(session, big, 0.6, 25, standard=std)
        add_record(session, small, 0.9, 4, standard="SYN.3")
        add_record(session, small, 0.7, 4, standard="SYN.3")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        perf = rows(export, "performance_by_standard")
        assert "SYN.3" not in perf
        assert perf[OTHER_LABEL].suppressed and perf[OTHER_LABEL].mean_score is None
        sections = rows(export, "performance_by_section")
        assert sections[OTHER_SECTIONS_LABEL].suppressed
        # the large section is the only complement available
        assert sum(1 for r in sections.values() if r.suppressed) == 2

    def test_single_record_is_never_published(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_record(session, c, 0.75, 40, standard="SYN.1")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert [r.group for r in table(export, "performance_by_standard").rows] == [TOTAL_LABEL]
        assert table(export, "performance_by_standard").rows[0].suppressed

    def test_distinct_students_are_not_overcounted_across_topics(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        for topic in range(5):  # five topics, the same 6 students: 30 results, 6 students
            add_record(session, c, 0.8, 6, standard="SYN.1", topic=f"Synthetic {topic}")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert table(export, "performance_by_standard").rows[-1].suppressed

    def test_weighted_mean_and_week_only_period(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_record(session, c, 0.5, 10, standard="SYN.1", when=date(2026, 3, 2))
        add_record(session, c, 1.0, 30, standard="SYN.1", when=date(2026, 3, 20))
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert rows(export, "performance_by_standard")["SYN.1"].mean_score == pytest.approx(87.5)
        assert export.manifest.period_first_week == "2026-W10"
        assert export.manifest.period_last_week == "2026-W12"

    def test_records_without_sample_size_are_excluded_and_counted(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_record(session, c, 0.5, 0)
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert export.manifest.excluded_records["performance_records_without_sample_size"] == 1

    def test_period_hidden_when_no_performance_is_published(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_record(session, c, 0.5, 4, standard="SYN.1", when=date(2026, 3, 2))
        add_record(session, c, 0.6, 4, standard="SYN.1", when=date(2026, 3, 9))
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert export.manifest.period_first_week is None and export.manifest.period_last_week is None

    def test_shared_cohort_across_sections_is_not_double_counted(self, world):
        """The same 6 students in two sections (two subjects) must not pass as 12."""
        session, alice, _ = world
        science = make_class(session, alice.id, "Synthetic science")
        maths = make_class(session, alice.id, "Synthetic maths")
        for c in (science, maths):
            add_record(session, c, 0.7, 6, standard="SYN.1")
            add_record(session, c, 0.8, 6, standard="SYN.1")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert table(export, "performance_by_standard").rows[-1].suppressed

    def test_unsafe_catalog_codes_are_never_labels(self, world):
        session, alice, _ = world
        codes = ("=HYPERLINK(1)", "Total", "Other stuff", "Section 2", "x" * 60, "Avery Quill, class notes!")
        for code in codes:
            session.add(Standard(standard_id=code[:50], code=code, description="Synthetic", subject="Science"))
        session.commit()
        c = make_class(session, alice.id)
        for code in codes:
            add_questions(session, c, 10, standard=code)
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert [r.group for r in table(export, "questions_by_standard").rows] == [UNKNOWN_STANDARD, TOTAL_LABEL]

    def test_out_of_range_score_is_excluded_not_an_error(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_record(session, c, 1.7, 20)
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        assert export.manifest.excluded_records["performance_records_with_invalid_score"] == 1


# ---------------------------------------------------------------------------
# Complementary suppression: no differencing attack
# ---------------------------------------------------------------------------


def _random_cells(rng, unit):
    cells = {}
    for i in range(rng.randint(1, 9)):
        agg = _Agg()
        if unit == "questions":
            for _ in range(rng.choice([1, 2, 3, 5, 8, 9, 10, 11, 15, 40])):
                agg.add_question()
        else:
            for _ in range(rng.randint(1, 4)):
                agg.add_record(rng.randint(1, 6), rng.random(), rng.choice([1, 3, 5, 9, 12, 30]))
        cells[f"cat{i}"] = agg
    return cells


class TestComplementarySuppression:
    @pytest.mark.parametrize("unit", ["questions", "students"])
    @pytest.mark.parametrize("k", [10, 13, 25])
    def test_differencing_never_narrows_a_small_group(self, unit, k):
        """Total minus published cells, less k for each other hidden cell, still leaves >= k.

        An attacker knows every named hidden cell was at least the minimum
        (else it would have been bucketed), so "Other" is at most
        hidden_union - m * k. That bound must not rule out any small value.
        """
        rng = random.Random(f"{unit}-{k}")
        limits = research._additive_thresholds(unit, k)
        for _ in range(400):
            cells = _random_cells(rng, unit)
            t, stats = _protect("t", "", unit, dict(cells), k)
            if stats.whole_table_suppressed:
                assert [r.group for r in t.rows] == [TOTAL_LABEL]
                continue
            plan = research._chained_plan(cells, unit, k)
            published = [label for label in cells if label not in plan.bucket and label not in plan.hidden]
            for label in published:  # every published cell meets the minimum on its own
                assert not research._small(cells[label], unit, k)
            if not plan.other_hidden:
                assert not plan.hidden
                if plan.bucket:
                    assert not research._small(research._union(cells, plan.bucket), unit, k)
                continue
            union = research._union(cells, plan.bucket | plan.hidden).additive(unit)
            for key, limit in limits.items():
                assert union[key] - len(plan.hidden) * limit >= limit
            assert sum(1 for r in t.rows if r.suppressed) == 1 + len(plan.hidden)

    @pytest.mark.parametrize("unit", ["questions", "students"])
    def test_raising_the_minimum_never_publishes_what_was_hidden(self, unit):
        """Exports at any two minimums are nested, so they cannot be differenced."""
        rng = random.Random(f"nested-{unit}")
        ks = (10, 11, 13, 15, 16, 20, 40)
        for _ in range(250):
            cells = _random_cells(rng, unit)
            plans = {k: research._chained_plan(cells, unit, k) for k in ks}
            for low, high in itertools.pairwise(ks):
                a, b = plans[low], plans[high]
                if a.whole:
                    assert b.whole
                if b.whole:
                    continue
                assert a.bucket <= b.bucket
                assert a.hidden <= b.hidden | b.bucket
                if a.other_hidden:
                    assert b.other_hidden
                assert set(cells) - b.bucket - b.hidden <= set(cells) - a.bucket - a.hidden

    def test_reviewer_counterexample_for_two_raised_minimums(self):
        """A=10, B=15, C=20, D=100: k=16 must not publish C after k=15 hid it."""
        cells = {}
        for label, size in (("A", 10), ("B", 15), ("C", 20), ("D", 100)):
            cells[label] = _Agg()
            for _ in range(size):
                cells[label].add_question()
        p15 = research._chained_plan(cells, "questions", 15)
        p16 = research._chained_plan(cells, "questions", 16)
        assert "C" in p15.hidden
        assert p16.whole or "C" in p16.hidden | p16.bucket

    def test_other_is_never_the_only_hidden_cell(self):
        """A one-student group over many records has enough student results but must still be complemented."""
        cells = {"tiny": _Agg(), "big": _Agg()}
        for _ in range(10):
            cells["tiny"].add_record(1, 0.3, 1)
        for _ in range(3):
            cells["big"].add_record(2, 0.8, 40)
        t, stats = _protect("t", "", "students", cells, 10)
        hidden = [r for r in t.rows if r.suppressed]
        assert stats.whole_table_suppressed or len(hidden) >= 2

    def test_differencing_counts_from_the_published_csv(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_questions(session, c, 30, qtype="mc")
        add_questions(session, c, 11, qtype="tf")
        add_questions(session, c, 2, qtype="essay")
        add_questions(session, c, 1, qtype="matching")
        result = research.export_research(ctx(session, alice.id), ResearchFileRequest(format="csv"))
        zf = zipfile.ZipFile(io.BytesIO(result.content))
        lines = list(__import__("csv").DictReader(io.StringIO(zf.read("research_export.csv").decode())))
        by_type = [r for r in lines if r["table"] == "questions_by_type"]
        total = int(next(r["n"] for r in by_type if r["group"] == TOTAL_LABEL))
        published = sum(int(r["n"]) for r in by_type if r["group"] != TOTAL_LABEL and r["suppressed"] == "False")
        assert total - published >= 10
        assert sum(1 for r in by_type if r["suppressed"] == "True") >= 2


# ---------------------------------------------------------------------------
# No identifiers, ever: a property over random synthetic data sets
# ---------------------------------------------------------------------------


def _allowed_labels(table_name):
    levels_b = {f"{lvl['number']}. {lvl['name']}" for lvl in BLOOMS_LEVELS}
    levels_d = {f"{lvl['number']}. {lvl['name']}" for lvl in DOK_LEVELS}
    common = {TOTAL_LABEL, OTHER_LABEL}
    if table_name.endswith("_standard"):
        return common | set(CATALOG) | {NO_STANDARD, UNKNOWN_STANDARD}
    if table_name == "questions_by_blooms":
        return common | levels_b | {UNTAGGED_BLOOMS}
    if table_name == "questions_by_dok":
        return common | levels_d | {UNTAGGED_DOK}
    if table_name == "questions_by_type":
        return common | set(KNOWN_TYPES) | {OTHER_TYPE, UNTYPED}
    if table_name == "performance_by_score_band":
        return common | {band[0] for band in SCORE_BANDS}
    if table_name == "performance_by_section":
        return None  # checked by pattern
    raise AssertionError(f"Unexpected table {table_name}")


def _seed_random(session, rng, owner_id):
    """A random synthetic data set full of identifying-looking free text."""
    secrets_seen = []
    for c_i in range(rng.randint(1, 5)):
        name = f"Zq{rng.randrange(10**6)}x Period {c_i}"
        c = make_class(session, owner_id, name)
        secrets_seen.append(name)
        roster_name = f"Studentname{rng.randrange(10**6)}"
        session.add(RosterEntry(class_id=c.id, display_name=roster_name))
        session.commit()
        secrets_seen.append(roster_name)
        for _ in range(rng.randint(0, 4)):
            text = f"Freetext{rng.randrange(10**6)} about {roster_name}"
            secrets_seen.append(text)
            add_questions(
                session,
                c,
                rng.randint(1, 25),
                qtype=rng.choice(["mc", "tf", "essay", f"weird{rng.randrange(99)}", ""]),
                standard=rng.choice(CATALOG + [None, f"Freestd{rng.randrange(10**6)} {roster_name}"]),
                blooms=rng.choice([None, 1, 2, 3, 4, 5, 6]),
                text=text,
            )
        for _ in range(rng.randint(0, 12)):
            topic = f"Topic{rng.randrange(10**6)} {roster_name}"
            secrets_seen.append(topic)
            add_record(
                session,
                c,
                rng.random(),
                rng.choice([0, 1, 4, 9, 15, 28]),
                standard=rng.choice(CATALOG + [None, roster_name]),
                topic=topic,
                when=date(2026, 1, 5) + timedelta(days=rng.randrange(200)),
            )
    return secrets_seen


class TestNoIdentifiers:
    @pytest.mark.parametrize("seed", range(12))
    def test_random_synthetic_sets_only_produce_allowed_columns_and_labels(self, world, seed):
        session, alice, _ = world
        rng = random.Random(seed)
        secret_strings = _seed_random(session, rng, alice.id)
        k = rng.choice([10, 10, 12, 20])
        for fmt in ("csv", "json"):
            result = research.export_research(ctx(session, alice.id), ResearchFileRequest(min_group_size=k, format=fmt))
            zf = zipfile.ZipFile(io.BytesIO(result.content))
            assert sorted(zf.namelist()) == sorted(["manifest.json", f"research_export.{fmt}"])
            for info in zf.infolist():
                assert info.date_time == (1980, 1, 1, 0, 0, 0)
            blob = b"".join(zf.read(n) for n in zf.namelist()).decode("utf-8")
            for s in secret_strings:
                assert s not in blob
            assert "alice_synthetic" not in blob

            if fmt == "csv":
                reader = __import__("csv").DictReader(io.StringIO(zf.read("research_export.csv").decode()))
                assert tuple(reader.fieldnames) == ROW_COLUMNS
                data_rows = list(reader)
            else:
                payload = json.loads(zf.read("research_export.json"))
                assert set(payload) == {"tables"}
                data_rows = []
                for t in payload["tables"]:
                    assert set(t) == {"name", "description", "unit", "rows"}
                    for r in t["rows"]:
                        assert set(r) == set(ROW_COLUMNS) - {"table"}
                        data_rows.append({"table": t["name"], **r})
            for r in data_rows:
                allowed = _allowed_labels(r["table"])
                if allowed is None:
                    assert r["group"] in {TOTAL_LABEL, OTHER_SECTIONS_LABEL} or (
                        r["group"].startswith("Section ") and r["group"][8:].isdigit()
                    )
                else:
                    assert r["group"] in allowed, (r["table"], r["group"])

            manifest = json.loads(zf.read("manifest.json"))
            assert manifest["min_group_size"] == k
            assert manifest["model_calls"] == 0
            for key in ("period_first_week", "period_last_week", "generated_week"):
                if manifest[key] is not None:
                    assert len(manifest[key]) == 8 and manifest[key][4:6] == "-W"

    def test_section_labels_are_not_class_ids(self, world):
        session, alice, _ = world
        classes = [make_class(session, alice.id, f"Synthetic {i}") for i in range(3)]
        for c in classes:
            add_record(session, c, 0.7, 20, standard="SYN.1")
            add_record(session, c, 0.8, 20, standard="SYN.2")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        labels = [r.group for r in table(export, "performance_by_section").rows]
        assert labels == ["Section 1", "Section 2", "Section 3", TOTAL_LABEL]


# ---------------------------------------------------------------------------
# The minimum group size can only be raised
# ---------------------------------------------------------------------------


class TestMinimumFloor:
    @pytest.mark.parametrize("k", [0, 1, 5, 9])
    def test_below_default_is_refused(self, world, k):
        session, alice, _ = world
        with pytest.raises(ServiceError) as exc:
            research.research_summary(ctx(session, alice.id), ResearchExportRequest(min_group_size=k))
        assert exc.value.code == "invalid_request"
        assert "only be raised" in exc.value.user_message

    def test_config_can_raise_the_floor_but_not_lower_it(self, world):
        session, alice, _ = world
        raised = ctx(session, alice.id, config={"research": {"min_group_size": 15}})
        with pytest.raises(ServiceError):
            research.research_summary(raised, ResearchExportRequest(min_group_size=12))
        assert research.research_summary(raised, ResearchExportRequest(min_group_size=15)).manifest.min_group_size == 15
        assert research.research_summary(raised, ResearchExportRequest()).manifest.min_group_size == 15
        huge = ctx(session, alice.id, config={"research": {"min_group_size": 5000}})
        assert research.research_summary(huge, ResearchExportRequest()).manifest.min_group_size == 1000
        lowered = ctx(session, alice.id, config={"research": {"min_group_size": 3}})
        with pytest.raises(ServiceError):
            research.research_summary(lowered, ResearchExportRequest(min_group_size=5))

    def test_raised_minimum_suppresses_more(self, world):
        session, alice, _ = world
        c = make_class(session, alice.id)
        add_questions(session, c, 12, qtype="mc")
        add_questions(session, c, 12, qtype="tf")
        low = research.research_summary(ctx(session, alice.id), ResearchExportRequest(min_group_size=10))
        high = research.research_summary(ctx(session, alice.id), ResearchExportRequest(min_group_size=13))
        assert not rows(low, "questions_by_type")["mc"].suppressed
        assert "mc" not in rows(high, "questions_by_type")  # both fall below 13 and are combined


# ---------------------------------------------------------------------------
# Ownership: a teacher exports only the classes they can see
# ---------------------------------------------------------------------------


class TestOwnership:
    def test_teacher_exports_only_their_own_classes(self, world):
        session, alice, bob = world
        a = make_class(session, alice.id, "Synthetic Alice")
        b = make_class(session, bob.id, "Synthetic Bob")
        add_questions(session, a, 20, qtype="mc")
        add_questions(session, b, 20, qtype="essay")
        for _ in range(2):
            add_record(session, b, 0.4, 30, standard="SYN.4")
        export = research.research_summary(ctx(session, alice.id), ResearchExportRequest())
        by_type = rows(export, "questions_by_type")
        assert "essay" not in by_type and by_type[TOTAL_LABEL].n == 20
        # Alice's class plus any shared (unowned) class, never Bob's
        assert export.manifest.class_sections == session.query(Class).filter(Class.owner_id.is_(None)).count() + 1
        assert table(export, "performance_by_standard").rows[-1].suppressed  # Bob's records are not there

        bob_export = research.research_summary(ctx(session, bob.id), ResearchExportRequest())
        assert "mc" not in rows(bob_export, "questions_by_type")

    def test_cli_operator_sees_every_class(self, world):
        session, alice, bob = world
        add_questions(session, make_class(session, alice.id), 10, qtype="mc")
        add_questions(session, make_class(session, bob.id), 10, qtype="essay")
        export = research.research_summary(ctx(session, None, source="cli"), ResearchExportRequest())
        assert rows(export, "questions_by_type")[TOTAL_LABEL].n == 20

    def test_service_is_read_only_and_calls_no_model(self):
        for fn in (research.research_summary, research.export_research):
            assert fn.service_info.access == "reads"
            assert fn.service_info.task is None

    def test_read_scope_is_enough(self, world):
        session, alice, _ = world
        research.research_summary(ctx(session, alice.id, source="api", scopes=("read",)), ResearchExportRequest())


# ---------------------------------------------------------------------------
# Adapters: CLI, web page, REST API
# ---------------------------------------------------------------------------


class TestAdapters:
    def _seed(self, session):
        alice = make_teacher(session, "alice_synthetic")
        bob = make_teacher(session, "bob_synthetic")
        a = make_class(session, alice.id, "Synthetic Alice")
        b = make_class(session, bob.id, "Synthetic Bob")
        add_questions(session, a, 15, qtype="mc")
        add_questions(session, b, 15, qtype="essay")
        return alice, bob

    def test_cli_writes_zip_and_refuses_low_minimum(self, db_session, tmp_path, capsys):
        from src.cli.research_commands import handle_research_export

        session, db_path = db_session
        self._seed(session)
        config = {"paths": {"database_file": db_path}, "llm": {"provider": "mock"}}
        out = tmp_path / "export.zip"
        handle_research_export(
            config, argparse.Namespace(min_group_size=10, format="json", output=str(out), summary=False)
        )
        assert "[OK]" in capsys.readouterr().out
        assert "manifest.json" in zipfile.ZipFile(out).namelist()

        handle_research_export(config, argparse.Namespace(min_group_size=5, format="csv", output=None, summary=False))
        assert "[FAIL]" in capsys.readouterr().out

        handle_research_export(config, argparse.Namespace(min_group_size=10, format="csv", output=None, summary=True))
        assert "questions_by_type" in capsys.readouterr().out

    def test_web_page_and_download(self, make_flask_app):
        ids = {}

        def seed(session):
            alice, _ = self._seed(session)
            ids["alice"] = alice.id

        app = make_flask_app(seed_fn=seed)
        client = app.test_client()
        assert client.get("/settings/research").status_code in (302, 303)
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = ids["alice"]
            sess["username"] = "alice_synthetic"
        page = client.get("/settings/research")
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert "research-questions_by_type" in html and "essay" not in html
        low = client.get("/settings/research?min_group_size=3")
        assert "only be raised" in low.get_data(as_text=True)
        dl = client.get("/settings/research/download?format=json")
        assert dl.status_code == 200 and dl.mimetype == "application/zip"
        assert "research_export.json" in zipfile.ZipFile(io.BytesIO(dl.data)).namelist()
        bad = client.get("/settings/research/download?min_group_size=2")
        assert bad.status_code == 303

    def test_api_read_token_gets_summary_and_file(self, make_flask_app):
        from src.services import tokens as token_services

        ids = {}

        def seed(session):
            alice, _ = self._seed(session)
            c = RequestContext(teacher_id=alice.id, session=session, config={}, source="web")
            ids["read"] = token_services.create_token(
                c, token_services.CreateTokenRequest(name="r", scope="read")
            ).token

        app = make_flask_app(seed_fn=seed)
        client = app.test_client()
        headers = {"Authorization": f"Bearer {ids['read']}"}
        resp = client.get("/api/v1/research/summary", headers=headers)
        assert resp.status_code == 200
        body = resp.get_json()
        by_type = next(t for t in body["tables"] if t["name"] == "questions_by_type")
        assert {r["group"] for r in by_type["rows"]} == {"mc", TOTAL_LABEL}
        assert body["manifest"]["min_group_size"] == 10

        resp = client.get("/api/v1/research/export?format=csv&min_group_size=12", headers=headers)
        assert resp.status_code == 200 and resp.mimetype == "application/zip"

        resp = client.get("/api/v1/research/summary?min_group_size=4", headers=headers)
        assert resp.status_code == 400
        assert resp.get_json()["error"]["code"] == "invalid_request"

        assert client.get("/api/v1/research/summary").status_code == 401
