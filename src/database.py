import os
from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

Base = declarative_base()


class Lesson(Base):
    """Represents ingested lesson content from documents.

    Attributes:
        id: Primary key.
        source_file: Path to the source document (unique).
        content: Full text content extracted from the document.
        page_data: JSON structure containing per-page content and metadata.
        ingestion_method: Method used for ingestion (e.g., 'pdf', 'docx', 'multimodal').
        created_at: Timestamp when the lesson was ingested.
        assets: Relationship to associated Asset objects (images, etc.).
    """

    __tablename__ = "lessons"
    id = Column(Integer, primary_key=True)
    source_file = Column(String, unique=True)
    content = Column(Text)
    page_data = Column(JSON)
    ingestion_method = Column(String)
    created_at = Column(DateTime, default=datetime.utcnow)
    assets = relationship("Asset", back_populates="lesson")


class Asset(Base):
    """Represents media assets extracted from lessons (images, diagrams, etc.).

    Attributes:
        id: Primary key.
        lesson_id: Foreign key to the parent Lesson.
        asset_type: Type of asset (e.g., 'image', 'diagram', 'chart').
        path: File system path to the extracted asset (unique).
        created_at: Timestamp when the asset was extracted.
        lesson: Relationship to the parent Lesson object.
    """

    __tablename__ = "assets"
    id = Column(Integer, primary_key=True)
    lesson_id = Column(Integer, ForeignKey("lessons.id"))
    asset_type = Column(String)  # e.g., 'image'
    path = Column(String, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    lesson = relationship("Lesson", back_populates="assets")


class Class(Base):
    """Represents a class/block that a teacher manages.

    Attributes:
        id: Primary key.
        name: Display name of the class (e.g., "Block A", "Period 3").
        grade_level: Grade level of students (e.g., "8th Grade").
        subject: Subject area (e.g., "Algebra", "Biology").
        standards: JSON array of standards to track (e.g., ["SOL 7.1", "SOL 7.2"]).
        config: JSON object for class-specific configuration (assumed_knowledge, etc.).
        created_at: Timestamp when the class was created.
        updated_at: Timestamp of last update.
        lesson_logs: Relationship to LessonLog objects tracking lessons taught.
        quizzes: Relationship to Quiz objects generated for this class.
        performance_data: Relationship to PerformanceData objects for this class.
    """

    __tablename__ = "classes"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    grade_level = Column(String)
    subject = Column(String)
    standards = Column(JSON)  # Array of standards (e.g., ["SOL 7.1", "SOL 7.2"])
    config = Column(JSON)  # Class-specific config (assumed_knowledge, etc.)
    # Teacher the class section belongs to; NULL = shared (pre-017 classes). See ADR 0006.
    # No ondelete="SET NULL": that would turn a removed teacher's classes into shared ones.
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    lesson_logs = relationship("LessonLog", back_populates="class_obj")
    quizzes = relationship("Quiz", back_populates="class_obj")
    performance_data = relationship("PerformanceData", back_populates="class_obj")
    study_sets = relationship("StudySet", back_populates="class_obj")
    roster_entries = relationship("RosterEntry", back_populates="class_obj", cascade="all, delete-orphan")
    context_packs = relationship("ContextPackRecord", back_populates="class_obj", cascade="all, delete-orphan")
    model_lab_comparisons = relationship("ModelLabComparison", back_populates="class_obj", cascade="all, delete-orphan")


class LessonLog(Base):
    """Tracks lessons taught to each class.

    Attributes:
        id: Primary key.
        class_id: Foreign key to the Class this lesson was taught to.
        date: Date the lesson was taught.
        content: Full text description of lesson content.
        topics: JSON array of extracted topics covered.
        depth: Depth of coverage (1-5 scale: introduced to expert).
        standards_addressed: JSON array of standards covered in this lesson.
        notes: Teacher observations and notes about the lesson.
        created_at: Timestamp when the log was created.
        class_obj: Relationship to the parent Class object.
    """

    __tablename__ = "lesson_logs"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    date = Column(Date, default=date.today, nullable=False)
    content = Column(Text, nullable=False)  # Lesson content
    topics = Column(JSON)  # Array of extracted topics
    depth = Column(Integer, default=1)  # 1-5: introduced to expert
    standards_addressed = Column(JSON)  # Array of standards covered
    notes = Column(Text)  # Teacher observations/notes
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    class_obj = relationship("Class", back_populates="lesson_logs")


class PerformanceData(Base):
    """Tracks class performance on assessments (placeholder for Phase 2).

    Attributes:
        id: Primary key.
        class_id: Foreign key to the Class being assessed.
        quiz_id: Foreign key to the associated Quiz (nullable).
        topic: Topic being assessed.
        avg_score: Average score for the class (0.0 to 1.0 scale).
        weak_areas: JSON array of specific weak points identified.
        date: Date of the assessment.
        created_at: Timestamp when the performance data was recorded.
        class_obj: Relationship to the parent Class object.
        quiz: Relationship to the associated Quiz object.
    """

    __tablename__ = "performance_data"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    quiz_id = Column(Integer, ForeignKey("quizzes.id", ondelete="SET NULL"))
    topic = Column(String, nullable=False)
    avg_score = Column(Float)  # 0.0 to 1.0
    weak_areas = Column(JSON)  # Array of specific weak points
    standard = Column(String)  # e.g., "SOL 7.1"
    source = Column(String, default="manual_entry")  # csv_upload, manual_entry, quiz_score
    sample_size = Column(Integer, default=0)  # number of students
    date = Column(Date, default=date.today, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    class_obj = relationship("Class", back_populates="performance_data")
    quiz = relationship("Quiz", back_populates="performance_data")


class Quiz(Base):
    """Represents a generated quiz.

    Attributes:
        id: Primary key.
        title: Title of the quiz.
        class_id: Foreign key to the Class this quiz is for (nullable for legacy quizzes).
        parent_quiz_id: FK to source quiz if this is a reading-level variant.
        reading_level: Reading level for variants (ell, below_grade, on_grade, advanced).
        status: Generation status (pending, generating, generated, failed, complete).
        style_profile: JSON object containing analyzed style from original quiz.
        created_at: Timestamp when the quiz was created.
        class_obj: Relationship to the parent Class object.
        questions: Relationship to Question objects in this quiz.
        feedback: Relationship to FeedbackLog objects for this quiz.
        performance_data: Relationship to PerformanceData objects for this quiz.
        parent_quiz: Relationship to the source quiz (for variants).
        variants: Relationship to variant quizzes derived from this quiz.
    """

    __tablename__ = "quizzes"
    id = Column(Integer, primary_key=True)
    title = Column(String)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="SET NULL"))  # New field
    parent_quiz_id = Column(Integer, ForeignKey("quizzes.id", ondelete="SET NULL"))
    reading_level = Column(String)  # ell, below_grade, on_grade, advanced
    status = Column(String, default="pending")  # pending, generating, generated, failed, complete
    style_profile = Column(JSON)
    generation_metadata = Column(Text)  # JSON: prompt summary, critic feedback, metrics
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    class_obj = relationship("Class", back_populates="quizzes")
    questions = relationship("Question", back_populates="quiz")
    feedback = relationship("FeedbackLog", back_populates="quiz")
    performance_data = relationship("PerformanceData", back_populates="quiz")
    study_sets = relationship("StudySet", back_populates="quiz")
    parent_quiz = relationship("Quiz", remote_side=[id], backref="variants")


class Question(Base):
    """Represents an individual question within a quiz.

    Attributes:
        id: Primary key.
        quiz_id: Foreign key to the parent Quiz.
        question_type: Type of question (mc, tf, ma, etc.).
        title: Optional title or label for the question.
        text: The question text.
        points: Point value assigned to this question.
        data: JSON object containing question details (options, correct_index, is_true, image_ref, etc.).
        quiz: Relationship to the parent Quiz object.
    """

    __tablename__ = "questions"
    id = Column(Integer, primary_key=True)
    quiz_id = Column(Integer, ForeignKey("quizzes.id"))
    question_type = Column(String)  # mc, tf, ma, etc.
    title = Column(String)
    text = Column(Text)
    points = Column(Float)
    sort_order = Column(Integer, default=0)
    saved_to_bank = Column(Integer, default=0)  # 0=not saved, 1=saved to question bank
    data = Column(JSON)  # For options, correct_index, is_true, image_ref, etc.
    quiz = relationship("Quiz", back_populates="questions")


class StudySet(Base):
    """Represents a set of study materials (flashcards, study guide, etc.).

    Attributes:
        id: Primary key.
        class_id: Foreign key to the Class this study set belongs to.
        quiz_id: Optional FK to a Quiz used as source material.
        title: Title of the study set.
        material_type: Type of material (flashcard, study_guide, vocabulary, review_sheet).
        status: Generation status (pending, generating, generated, failed).
        config: JSON object with generation config used.
        created_at: Timestamp when the study set was created.
        cards: Relationship to StudyCard objects with cascade delete.
        class_obj: Relationship to the parent Class object.
        quiz: Relationship to the source Quiz object.
    """

    __tablename__ = "study_sets"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    quiz_id = Column(Integer, ForeignKey("quizzes.id", ondelete="SET NULL"))
    title = Column(String, nullable=False)
    material_type = Column(String, nullable=False)  # flashcard, study_guide, vocabulary, review_sheet
    status = Column(String, default="pending")  # pending, generating, generated, failed
    config = Column(Text)  # JSON text
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    class_obj = relationship("Class", back_populates="study_sets")
    quiz = relationship("Quiz", back_populates="study_sets")
    cards = relationship("StudyCard", back_populates="study_set", cascade="all, delete-orphan")


class StudyCard(Base):
    """Represents a single card/section within a study set.

    Attributes:
        id: Primary key.
        study_set_id: Foreign key to the parent StudySet.
        card_type: Type of card (flashcard, section, term, fact).
        sort_order: Display order within the set.
        front: Term, heading, or question side.
        back: Definition, content, or answer side.
        data: JSON text for extras (tags, examples, part_of_speech, etc.).
        study_set: Relationship to the parent StudySet object.
    """

    __tablename__ = "study_cards"
    id = Column(Integer, primary_key=True)
    study_set_id = Column(Integer, ForeignKey("study_sets.id", ondelete="CASCADE"), nullable=False)
    card_type = Column(String, nullable=False)  # flashcard, section, term, fact
    sort_order = Column(Integer, default=0)
    front = Column(Text)  # term / heading
    back = Column(Text)  # definition / content
    data = Column(Text)  # JSON text for extras

    # Relationships
    study_set = relationship("StudySet", back_populates="cards")


class FeedbackLog(Base):
    """Logs feedback on quizzes from critics or teachers.

    Attributes:
        id: Primary key.
        quiz_id: Foreign key to the Quiz being reviewed.
        source: Source of feedback ('critic_agent' or 'teacher').
        feedback_text: Full text of the feedback provided.
        created_at: Timestamp when the feedback was recorded.
        quiz: Relationship to the parent Quiz object.
    """

    __tablename__ = "feedback_logs"
    id = Column(Integer, primary_key=True)
    quiz_id = Column(Integer, ForeignKey("quizzes.id"))
    source = Column(String)  # 'critic_agent' or 'teacher'
    feedback_text = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    quiz = relationship("Quiz", back_populates="feedback")


class Rubric(Base):
    """Represents a scoring rubric aligned to a quiz.

    Attributes:
        id: Primary key.
        quiz_id: Foreign key to the Quiz this rubric is for.
        title: Title of the rubric.
        status: Generation status (pending, generating, generated, failed).
        config: JSON text with generation config used.
        created_at: Timestamp when the rubric was created.
        quiz: Relationship to the parent Quiz object.
        criteria: Relationship to RubricCriterion objects with cascade delete.
    """

    __tablename__ = "rubrics"
    id = Column(Integer, primary_key=True)
    quiz_id = Column(Integer, ForeignKey("quizzes.id", ondelete="CASCADE"), nullable=False)
    title = Column(String, nullable=False)
    status = Column(String, default="pending")  # pending, generating, generated, failed
    config = Column(Text)  # JSON text
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    quiz = relationship("Quiz", backref="rubrics")
    criteria = relationship("RubricCriterion", back_populates="rubric", cascade="all, delete-orphan")


class User(Base):
    """Represents an authenticated user (teacher or admin).

    Attributes:
        id: Primary key.
        username: Unique login name.
        password_hash: Werkzeug-generated password hash.
        display_name: Friendly name shown in the UI.
        role: User role (default "teacher", or "admin").
        created_at: Timestamp when the user was created.
    """

    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False)
    password_hash = Column(String, nullable=False)
    display_name = Column(String)
    role = Column(String, default="teacher")
    created_at = Column(DateTime, default=datetime.utcnow)


class Standard(Base):
    """Represents an educational standard (e.g., Virginia SOL, CCSS, NGSS, TEKS).

    Standards are DETERMINISTIC data -- rule-based, not AI-generated.
    They serve as the source of truth for alignment in quizzes, rubrics,
    and analytics.

    Attributes:
        id: Primary key.
        code: Unique standard code (e.g., "SOL 8.3").
        description: Short description of the standard.
        subject: Subject area (e.g., "Mathematics", "English", "Science").
        grade_band: Grade range (e.g., "6-8", "9-12", "K-2").
        strand: Curriculum strand or category.
        full_text: Full official text of the standard.
        source: Origin framework (e.g., "Virginia SOL", "Common Core").
        version: Version/year of the standard set.
        standard_set: Key identifying the standard set (e.g., "sol", "ccss_ela", "ngss").
        created_at: Timestamp when the record was created.
    """

    __tablename__ = "standards"
    id = Column(Integer, primary_key=True)
    # Legacy column from migration 001; mirrors 'code' for backward compat
    standard_id = Column(String, nullable=True)
    code = Column(String, unique=True, nullable=False)
    description = Column(Text, nullable=False)
    subject = Column(String, nullable=False)
    grade_band = Column(String)
    strand = Column(String)
    full_text = Column(Text)
    source = Column(String, default="Virginia SOL")
    version = Column(String)
    standard_set = Column(String, default="sol")
    essential_knowledge = Column(Text)
    essential_understandings = Column(Text)
    essential_skills = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    excerpts = relationship("StandardExcerpt", back_populates="standard", cascade="all, delete-orphan")


class LessonPlan(Base):
    """Represents an AI-generated lesson plan.

    Attributes:
        id: Primary key.
        class_id: Foreign key to the Class this plan is for.
        title: Title of the lesson plan.
        topics: JSON array of topics covered.
        standards: JSON array of standards aligned to.
        grade_level: Grade level for the lesson.
        duration_minutes: Planned lesson duration in minutes.
        plan_data: JSON object containing all plan sections.
        status: Plan status (draft, finalized, generating, failed).
        created_at: Timestamp when the plan was created.
    """

    __tablename__ = "lesson_plans"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    title = Column(Text, nullable=False)
    topics = Column(Text)  # JSON
    standards = Column(Text)  # JSON
    grade_level = Column(Text)
    duration_minutes = Column(Integer, default=50)
    plan_data = Column(Text, nullable=False)  # JSON — full plan content
    status = Column(Text, default="draft")  # draft, finalized, generating, failed
    created_at = Column(DateTime, default=datetime.utcnow)
    generation_metadata = Column(Text)  # JSON — Glass Box info, e.g. the context pack used

    # Relationships
    class_obj = relationship("Class", backref="lesson_plans")


class RubricCriterion(Base):
    """Represents a single criterion row within a rubric.

    Attributes:
        id: Primary key.
        rubric_id: Foreign key to the parent Rubric.
        sort_order: Display order within the rubric.
        criterion: What is being assessed (e.g., "Scientific Vocabulary").
        description: Detailed description of the criterion.
        max_points: Maximum points for this criterion.
        levels: JSON text with proficiency level descriptors
                (array of {level, label, description}).
        rubric: Relationship to the parent Rubric object.
    """

    __tablename__ = "rubric_criteria"
    id = Column(Integer, primary_key=True)
    rubric_id = Column(Integer, ForeignKey("rubrics.id", ondelete="CASCADE"), nullable=False)
    sort_order = Column(Integer, default=0)
    criterion = Column(Text, nullable=False)  # What's being assessed
    description = Column(Text)  # Detailed description
    max_points = Column(Float, default=5.0)
    levels = Column(Text)  # JSON: [{level, label, description}]

    # Relationships
    rubric = relationship("Rubric", back_populates="criteria")


class SourceDocument(Base):
    """Represents an official document used to populate standards data.

    Tracks provenance: which PDF/document was ingested, when, and
    provides a file hash for verification that the source hasn't changed.

    Attributes:
        id: Primary key.
        filename: Unique filename of the source document.
        title: Human-readable title of the document.
        url: Optional URL where the document can be downloaded.
        standard_set: Key identifying the standard set (e.g., "sol", "ccss_ela").
        version: Version or year of the document.
        download_date: Date the document was downloaded (ISO string).
        file_hash: SHA-256 hash of the file for integrity verification.
        page_count: Number of pages in the document.
        created_at: Timestamp when the record was created.
        excerpts: Relationship to StandardExcerpt objects from this document.
    """

    __tablename__ = "source_documents"
    id = Column(Integer, primary_key=True)
    filename = Column(String, unique=True, nullable=False)
    title = Column(String, nullable=False)
    url = Column(String)
    standard_set = Column(String)
    version = Column(String)
    download_date = Column(String)
    file_hash = Column(String)
    page_count = Column(Integer)
    created_at = Column(DateTime)

    # Relationships
    excerpts = relationship("StandardExcerpt", back_populates="source_document")


class StandardExcerpt(Base):
    """Represents an excerpt from a source document linked to a standard.

    Provides page-level provenance so teachers can verify that a
    standard's essential knowledge, skills, or understanding came
    directly from official curriculum documentation.

    Attributes:
        id: Primary key.
        standard_id: Foreign key to the Standard this excerpt supports.
        source_document_id: Foreign key to the SourceDocument it came from.
        content_type: Type of content (e.g., "essential_knowledge", "full_text").
        source_page: Page number in the source document.
        source_excerpt: The verbatim text extracted from the document.
        sort_order: Display order when multiple excerpts exist.
        created_at: Timestamp when the record was created.
        standard: Relationship to the Standard object.
        source_document: Relationship to the SourceDocument object.
    """

    __tablename__ = "standard_excerpts"
    id = Column(Integer, primary_key=True)
    standard_id = Column(Integer, ForeignKey("standards.id", ondelete="CASCADE"), nullable=False)
    source_document_id = Column(Integer, ForeignKey("source_documents.id", ondelete="CASCADE"), nullable=False)
    content_type = Column(String, nullable=False)
    source_page = Column(Integer, nullable=False)
    source_excerpt = Column(Text, nullable=False)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime)

    # Relationships
    standard = relationship("Standard", back_populates="excerpts")
    source_document = relationship("SourceDocument", back_populates="excerpts")


class RosterEntry(Base):
    """A student name on a class roster, kept only so the privacy guard can redact it.

    Roster names never leave the machine: every outbound language-model
    request is scanned and these names are swapped for pseudonyms
    ("Student A") before sending.

    Attributes:
        id: Primary key.
        class_id: Foreign key to the class section.
        display_name: The name as the teacher would write it ("Maria Lopez").
        created_at: When the entry was added.
    """

    __tablename__ = "roster_entries"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    display_name = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    class_obj = relationship("Class", back_populates="roster_entries")


class NeverSendTerm(Base):
    """A teacher-chosen word or phrase the privacy guard always redacts.

    Attributes:
        id: Primary key.
        term: The exact text to redact (matched case-insensitively, whole word).
        created_at: When the term was added.
    """

    __tablename__ = "never_send_terms"
    id = Column(Integer, primary_key=True)
    term = Column(String, nullable=False, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class ContextPackRecord(Base):
    """A saved context pack for one class section (see ``src/context_pack.py``).

    ``data`` holds the serialized pack: its pieces, which are included, and
    the standard codes it targets. Packs are validated before saving so they
    hold no roster names, contact details, ID numbers or per-student needs.

    Attributes:
        id: Primary key.
        class_id: The class section this pack belongs to.
        name: Teacher-chosen name, unique within the class.
        data: JSON from ``ContextPack.to_dict()``.
        created_at / updated_at: Timestamps.
    """

    __tablename__ = "context_packs"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False)
    data = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)
    class_obj = relationship("Class", back_populates="context_packs")


class ModelLabComparison(Base):
    """A saved Model Lab comparison for one class section (see ``src/model_lab.py``).

    ``data`` holds the comparison: per route its policy tag, status, generated
    questions, harness metrics, cost and latency, plus the plain-language
    notes and the context pack's summary (labels and token counts). It holds
    no prompt text.
    """

    __tablename__ = "model_lab_comparisons"
    id = Column(Integer, primary_key=True)
    class_id = Column(Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    context_pack_id = Column(Integer, ForeignKey("context_packs.id", ondelete="SET NULL"), nullable=True)
    pack_name = Column(String, nullable=False, default="")
    data = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    class_obj = relationship("Class", back_populates="model_lab_comparisons")


class GatewayUsage(Base):
    """One language-model request recorded by the model gateway.

    Used for per-teacher monthly budget caps and for the Model Lab's cost and
    latency comparisons. Holds no prompt or response text.
    """

    __tablename__ = "gateway_usage"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    route = Column(String, nullable=False)
    model = Column(String, nullable=False)
    policy = Column(String, nullable=False)
    task = Column(String, nullable=False)
    input_tokens = Column(Integer, default=0)
    output_tokens = Column(Integer, default=0)
    cost_usd = Column(Float, default=0.0)
    latency_ms = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class ApiToken(Base):
    """A personal access token for the REST API (ADR 0006).

    Only the SHA-256 hash of the token is stored. ``token_prefix`` (the first
    characters) lets a teacher tell their tokens apart in the list.
    """

    __tablename__ = "api_tokens"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False)
    token_prefix = Column(String, nullable=False)
    token_hash = Column(String, nullable=False, unique=True)
    scope = Column(String, nullable=False, default="read")  # "read" or "write"
    created_at = Column(DateTime, default=datetime.utcnow)
    last_used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)


class OAuthIdentity(Base):
    """A Google or Microsoft account linked to a teacher (ADR 0008).

    The identity is ``(provider, subject)``, where ``subject`` is the ID
    token's ``sub`` claim. Sign-in never looks an identity up by email.
    """

    __tablename__ = "oauth_identities"
    __table_args__ = (
        UniqueConstraint("provider", "subject", name="uq_oauth_identity"),
        UniqueConstraint("user_id", "provider", name="uq_oauth_identity_user_provider"),
        Index("idx_oauth_identities_user", "user_id"),
    )
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    provider = Column(String, nullable=False)
    subject = Column(String, nullable=False)
    email = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_login_at = Column(DateTime, nullable=True)


def get_database_url(db_path=None, url=None):
    """Resolve the database connection URL.

    Priority order:
    1. Explicit ``url`` parameter (highest)
    2. ``DATABASE_URL`` environment variable
    3. SQLite file at ``db_path`` (lowest / default)

    Args:
        db_path: Path to a SQLite database file (used as fallback).
        url: Explicit database URL to use.

    Returns:
        A database URL string suitable for ``create_engine()``.

    Raises:
        ValueError: If neither ``url``, ``DATABASE_URL``, nor ``db_path``
            is provided.
    """
    if url:
        return url

    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url

    if db_path:
        return f"sqlite:///{db_path}"

    raise ValueError(
        "No database connection configured. Provide db_path, url, or set the DATABASE_URL environment variable."
    )


def get_dialect(engine):
    """Return the dialect name for a SQLAlchemy engine.

    Args:
        engine: A SQLAlchemy Engine instance.

    Returns:
        Dialect name string, e.g. ``'sqlite'`` or ``'postgresql'``.
    """
    return engine.dialect.name


def get_engine(db_path=None, url=None):
    """Returns a SQLAlchemy engine for the specified database.

    Supports SQLite (default, zero-config) and PostgreSQL (opt-in via
    ``DATABASE_URL`` environment variable or explicit ``url`` parameter).

    Priority order for resolving the connection:
    1. Explicit ``url`` keyword argument
    2. ``DATABASE_URL`` environment variable
    3. SQLite file at ``db_path``

    For PostgreSQL connections, connection pooling is configured
    automatically (pool_size=5, max_overflow=10).  For SQLite the
    default pool behaviour is used (StaticPool / NullPool).

    Args:
        db_path: Path to a SQLite database file (default behaviour).
        url: Explicit database URL.  Overrides both ``db_path`` and
            ``DATABASE_URL``.

    Returns:
        SQLAlchemy Engine instance connected to the database.
    """
    database_url = get_database_url(db_path=db_path, url=url)

    # PostgreSQL: enable connection pooling
    if database_url.startswith("postgresql"):
        try:
            return create_engine(
                database_url,
                pool_size=5,
                max_overflow=10,
                pool_pre_ping=True,
            )
        except Exception as exc:
            # Provide a helpful message when psycopg2 is not installed
            if "psycopg2" in str(exc) or "No module named" in str(exc):
                raise ImportError(
                    "PostgreSQL support requires the psycopg2 driver. Install it with: pip install psycopg2-binary"
                ) from exc
            raise

    # SQLite (default)
    return create_engine(database_url)


def init_db(engine):
    """Creates all tables in the database if they don't exist.

    Args:
        engine: SQLAlchemy Engine instance to use for table creation.
    """
    Base.metadata.create_all(engine)


def get_session(engine):
    """Returns a new database session.

    Args:
        engine: SQLAlchemy Engine instance to bind the session to.

    Returns:
        SQLAlchemy Session instance for database operations.
    """
    Session = sessionmaker(bind=engine)
    return Session()
