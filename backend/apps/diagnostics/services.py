"""Atomic domain services for diagnostic quiz authoring, revisioning, publication, and grading."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.db import transaction
from django.db.models import Count, Prefetch
from django.http import Http404
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.services import record_audit_log
from apps.catalog.models import Subject, Topic
from apps.common.exceptions import ConflictError, DomainValidationError
from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)

QUIZ_IMMUTABLE_DETAIL = (
    "Published or archived quizzes are immutable and cannot be modified or deleted. "
    "Call POST /api/coordinator/quizzes/{id}/create-revision/ to create a new draft revision."
)


def _quiz_detail_queryset():
    """Return a prefetched, annotated DiagnosticQuiz queryset for coordinator detail responses."""
    return (
        DiagnosticQuiz.objects.select_related(
            "subject",
            "created_by",
            "published_by",
            "supersedes",
        )
        .annotate(
            question_count=Count("questions", distinct=True),
            attempt_count=Count("attempts", distinct=True),
        )
        .prefetch_related(
            Prefetch(
                "questions",
                queryset=QuizQuestion.objects.select_related("topic")
                .prefetch_related(
                    Prefetch(
                        "options",
                        queryset=QuizOption.objects.order_by("position", "id"),
                    )
                )
                .order_by("position", "id"),
            )
        )
    )


def _get_annotated_quiz(quiz_id: int) -> DiagnosticQuiz:
    return _quiz_detail_queryset().get(pk=quiz_id)


def _raise_quiz_immutable(quiz: DiagnosticQuiz) -> None:
    raise ConflictError(
        detail=QUIZ_IMMUTABLE_DETAIL,
        code="QUIZ_IMMUTABLE",
        errors={"status": [f"Quiz is currently {quiz.status} and cannot be modified."]},
    )


def _validate_and_normalize_questions(
    *,
    subject_id: int,
    questions_data: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate nested questions/options for subject topic ownership and positions."""
    if not questions_data:
        return []

    topic_ids = {q["topic_id"] for q in questions_data}
    topics_by_id = {
        row["id"]: row["subject_id"]
        for row in Topic.objects.filter(id__in=topic_ids).values("id", "subject_id")
    }

    normalized_questions: list[dict[str, Any]] = []
    seen_q_positions: set[int] = set()
    question_errors: dict[str, Any] = {}

    for q_idx, q_data in enumerate(questions_data):
        q_errs: dict[str, list[str]] = {}
        topic_id = q_data["topic_id"]
        if topic_id not in topics_by_id:
            q_errs.setdefault("topic_id", []).append(f"Topic {topic_id} does not exist.")
        elif topics_by_id[topic_id] != subject_id:
            q_errs.setdefault("topic_id", []).append(
                f"Topic {topic_id} does not belong to quiz subject {subject_id}."
            )

        q_text = (q_data.get("question_text") or "").strip()
        if not q_text:
            q_errs.setdefault("question_text", []).append("Question text cannot be blank.")

        difficulty = q_data.get("difficulty") or QuizQuestion.Difficulty.MEDIUM
        if difficulty not in QuizQuestion.Difficulty.values:
            q_errs.setdefault("difficulty", []).append(
                f"Invalid difficulty '{difficulty}'. Must be EASY, MEDIUM, or HARD."
            )

        position = q_data.get("position")
        if position is None:
            position = q_idx + 1
        if position < 1:
            q_errs.setdefault("position", []).append("Position must be at least 1.")
        elif position in seen_q_positions:
            q_errs.setdefault("position", []).append(
                f"Duplicate question position {position} within the same quiz."
            )
        else:
            seen_q_positions.add(position)

        options_data = q_data.get("options") or []
        seen_opt_positions: set[int] = set()
        normalized_options: list[dict[str, Any]] = []
        correct_count = 0

        for opt_idx, opt_data in enumerate(options_data):
            opt_text = (opt_data.get("option_text") or "").strip()
            if not opt_text:
                q_errs.setdefault("options", []).append(
                    f"Option at index {opt_idx} cannot have blank text."
                )

            opt_pos = opt_data.get("position")
            if opt_pos is None:
                opt_pos = opt_idx + 1
            if opt_pos < 1:
                q_errs.setdefault("options", []).append(
                    f"Option position at index {opt_idx} must be at least 1."
                )
            elif opt_pos in seen_opt_positions:
                q_errs.setdefault("options", []).append(
                    f"Duplicate option position {opt_pos} within question."
                )
            else:
                seen_opt_positions.add(opt_pos)

            is_correct = bool(opt_data.get("is_correct", False))
            if is_correct:
                correct_count += 1

            normalized_options.append(
                {
                    "position": opt_pos,
                    "option_text": opt_text,
                    "is_correct": is_correct,
                }
            )

        if correct_count > 1:
            q_errs.setdefault("options", []).append(
                "A question cannot have more than one correct option."
            )

        if q_errs:
            question_errors[str(q_idx)] = q_errs
        else:
            normalized_questions.append(
                {
                    "topic_id": topic_id,
                    "difficulty": difficulty,
                    "position": position,
                    "question_text": q_text,
                    "options": normalized_options,
                }
            )

    if question_errors:
        first_err = next(iter(question_errors.values()))
        first_msg = next(iter(first_err.values()))[0]
        raise DomainValidationError(
            detail=first_msg,
            code="VALIDATION_ERROR",
            errors={"questions": question_errors},
        )

    return normalized_questions


def _replace_quiz_questions(
    quiz: DiagnosticQuiz,
    normalized_questions: list[dict[str, Any]],
) -> None:
    """Replace all questions and options on a DRAFT quiz in minimal bulk queries."""
    quiz.questions.all().delete()
    if not normalized_questions:
        return

    question_objs = QuizQuestion.objects.bulk_create(
        [
            QuizQuestion(
                quiz=quiz,
                topic_id=q["topic_id"],
                difficulty=q["difficulty"],
                position=q["position"],
                question_text=q["question_text"],
            )
            for q in normalized_questions
        ]
    )

    option_objs: list[QuizOption] = []
    for q_obj, q_data in zip(question_objs, normalized_questions, strict=True):
        for opt in q_data["options"]:
            option_objs.append(
                QuizOption(
                    question=q_obj,
                    position=opt["position"],
                    option_text=opt["option_text"],
                    is_correct=opt["is_correct"],
                )
            )
    if option_objs:
        QuizOption.objects.bulk_create(option_objs)


@transaction.atomic
def create_draft_quiz(
    *,
    actor: User,
    subject_id: int,
    title: str,
    questions: list[dict[str, Any]] | None = None,
) -> DiagnosticQuiz:
    """Create a new DRAFT diagnostic quiz with optional nested questions and options."""
    if not Subject.objects.filter(pk=subject_id).exists():
        raise DomainValidationError(
            detail="Subject does not exist.",
            code="VALIDATION_ERROR",
            errors={"subject_id": ["Subject does not exist."]},
        )

    cleaned_title = title.strip()
    if not cleaned_title:
        raise DomainValidationError(
            detail="Quiz title cannot be blank.",
            code="VALIDATION_ERROR",
            errors={"title": ["Quiz title cannot be blank."]},
        )

    normalized_questions = _validate_and_normalize_questions(
        subject_id=subject_id,
        questions_data=questions or [],
    )

    quiz = DiagnosticQuiz.objects.create(
        subject_id=subject_id,
        created_by=actor,
        title=cleaned_title,
        status=DiagnosticQuiz.Status.DRAFT,
        version=1,
    )
    if normalized_questions:
        _replace_quiz_questions(quiz, normalized_questions)

    return _get_annotated_quiz(quiz.pk)


@transaction.atomic
def update_draft_quiz(
    *,
    quiz_id: int,
    subject_id: int | None = None,
    title: str | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> DiagnosticQuiz:
    """Update a DRAFT diagnostic quiz; blocks PUBLISHED or ARCHIVED quizzes with 409."""
    try:
        quiz = DiagnosticQuiz.objects.select_for_update(of=("self",)).get(pk=quiz_id)
    except DiagnosticQuiz.DoesNotExist as exc:
        raise Http404("Diagnostic quiz not found.") from exc

    if quiz.status != DiagnosticQuiz.Status.DRAFT:
        _raise_quiz_immutable(quiz)

    original_subject_id = quiz.subject_id
    target_subject_id = subject_id if subject_id is not None else original_subject_id
    subject_changed = subject_id is not None and subject_id != original_subject_id
    update_fields: list[str] = []

    if subject_changed:
        if not Subject.objects.filter(pk=target_subject_id).exists():
            raise DomainValidationError(
                detail="Subject does not exist.",
                code="VALIDATION_ERROR",
                errors={"subject_id": ["Subject does not exist."]},
            )
        if quiz.supersedes_id is not None:
            raise DomainValidationError(
                detail="Cannot change the subject of a revision quiz.",
                code="VALIDATION_ERROR",
                errors={"subject_id": ["A quiz revision must belong to the same subject."]},
            )
        quiz.subject_id = target_subject_id
        update_fields.append("subject")

    if title is not None:
        cleaned_title = title.strip()
        if not cleaned_title:
            raise DomainValidationError(
                detail="Quiz title cannot be blank.",
                code="VALIDATION_ERROR",
                errors={"title": ["Quiz title cannot be blank."]},
            )
        quiz.title = cleaned_title
        update_fields.append("title")

    normalized_questions: list[dict[str, Any]] | None = None
    if questions is not None:
        normalized_questions = _validate_and_normalize_questions(
            subject_id=target_subject_id,
            questions_data=questions,
        )
    elif subject_changed:
        mismatched = quiz.questions.exclude(topic__subject_id=target_subject_id).exists()
        if mismatched:
            raise DomainValidationError(
                detail="Existing questions belong to topics from a different subject.",
                code="VALIDATION_ERROR",
                errors={
                    "subject_id": [
                        "Existing questions belong to topics from a different subject."
                    ]
                },
            )

    if update_fields:
        quiz.save(update_fields=update_fields)

    if normalized_questions is not None:
        _replace_quiz_questions(quiz, normalized_questions)

    return _get_annotated_quiz(quiz.pk)


@transaction.atomic
def delete_draft_quiz(*, quiz_id: int) -> None:
    """Delete a DRAFT quiz; blocks PUBLISHED or ARCHIVED quizzes with 409 QUIZ_IMMUTABLE."""
    try:
        quiz = DiagnosticQuiz.objects.select_for_update(of=("self",)).get(pk=quiz_id)
    except DiagnosticQuiz.DoesNotExist as exc:
        raise Http404("Diagnostic quiz not found.") from exc

    if quiz.status != DiagnosticQuiz.Status.DRAFT:
        _raise_quiz_immutable(quiz)

    quiz.delete()


@transaction.atomic
def create_quiz_revision(*, actor: User, quiz_id: int) -> DiagnosticQuiz:
    """Deep-clone a PUBLISHED quiz into a new DRAFT revision while keeping original live."""
    try:
        orig = (
            DiagnosticQuiz.objects.select_for_update(of=("self",))
            .select_related("subject")
            .get(pk=quiz_id)
        )
    except DiagnosticQuiz.DoesNotExist as exc:
        raise Http404("Diagnostic quiz not found.") from exc

    if orig.status != DiagnosticQuiz.Status.PUBLISHED:
        raise ConflictError(
            detail="Only PUBLISHED quizzes can be revised.",
            code="INVALID_QUIZ_STATE",
            errors={"status": [f"Cannot create a revision from a {orig.status} quiz."]},
        )

    orig_questions = list(
        orig.questions.prefetch_related(
            Prefetch("options", queryset=QuizOption.objects.order_by("position", "id"))
        ).order_by("position", "id")
    )

    revision = DiagnosticQuiz.objects.create(
        subject=orig.subject,
        created_by=actor,
        supersedes=orig,
        version=orig.version + 1,
        title=orig.title,
        status=DiagnosticQuiz.Status.DRAFT,
    )

    if orig_questions:
        cloned_questions = QuizQuestion.objects.bulk_create(
            [
                QuizQuestion(
                    quiz=revision,
                    topic_id=q.topic_id,
                    difficulty=q.difficulty,
                    position=q.position,
                    question_text=q.question_text,
                )
                for q in orig_questions
            ]
        )
        cloned_options: list[QuizOption] = []
        for orig_q, cloned_q in zip(orig_questions, cloned_questions, strict=True):
            for opt in orig_q.options.all():
                cloned_options.append(
                    QuizOption(
                        question=cloned_q,
                        position=opt.position,
                        option_text=opt.option_text,
                        is_correct=opt.is_correct,
                    )
                )
        if cloned_options:
            QuizOption.objects.bulk_create(cloned_options)

    return _get_annotated_quiz(revision.pk)


@transaction.atomic
def publish_quiz(*, actor: User, quiz_id: int) -> DiagnosticQuiz:
    """Validate and atomically publish a DRAFT quiz, archiving any superseded version."""
    try:
        quiz = (
            DiagnosticQuiz.objects.select_for_update(of=("self",))
            .select_related("subject")
            .get(pk=quiz_id)
        )
    except DiagnosticQuiz.DoesNotExist as exc:
        raise Http404("Diagnostic quiz not found.") from exc

    if quiz.status != DiagnosticQuiz.Status.DRAFT:
        raise ConflictError(
            detail="Only DRAFT quizzes can be published.",
            code="INVALID_QUIZ_STATE",
            errors={"status": [f"Quiz is currently {quiz.status}."]},
        )

    errors: dict[str, Any] = {}
    if not quiz.title or not quiz.title.strip():
        errors["title"] = ["Quiz title must not be empty."]

    questions = list(
        quiz.questions.select_related("topic")
        .prefetch_related(
            Prefetch("options", queryset=QuizOption.objects.order_by("position", "id"))
        )
        .order_by("position", "id")
    )

    if not questions:
        errors["questions"] = ["Quiz must have at least one question before publication."]
    else:
        q_errors: dict[str, list[str]] = {}
        for q in questions:
            errs: list[str] = []
            if not q.question_text or not q.question_text.strip():
                errs.append("Question text must not be empty.")
            if q.topic.subject_id != quiz.subject_id:
                errs.append(
                    f"Question topic '{q.topic.name}' does not belong to subject "
                    f"'{quiz.subject.code}'."
                )
            opts = list(q.options.all())
            if len(opts) < 2:
                errs.append("Each question must have at least 2 options.")
            correct_count = sum(1 for opt in opts if opt.is_correct)
            if correct_count != 1:
                errs.append(
                    f"Each question must have exactly 1 correct option (found {correct_count})."
                )
            if any(not opt.option_text or not opt.option_text.strip() for opt in opts):
                errs.append("All options must have non-empty text.")
            if errs:
                q_errors[f"position_{q.position}"] = errs
        if q_errors:
            errors["questions"] = q_errors

    if errors:
        first_val = next(iter(errors.values()))
        if isinstance(first_val, dict):
            first_msg = next(iter(first_val.values()))[0]
        else:
            first_msg = first_val[0]
        raise DomainValidationError(
            detail=first_msg,
            code="VALIDATION_ERROR",
            errors=errors,
        )

    if quiz.supersedes_id is not None:
        superseded = DiagnosticQuiz.objects.select_for_update(of=("self",)).get(
            pk=quiz.supersedes_id
        )
        if superseded.status == DiagnosticQuiz.Status.ARCHIVED:
            raise ConflictError(
                detail="The superseded quiz has already been archived by another revision.",
                code="STALE_REVISION",
                errors={"supersedes_id": ["Superseded quiz is already archived."]},
            )
        if superseded.status == DiagnosticQuiz.Status.PUBLISHED:
            superseded.status = DiagnosticQuiz.Status.ARCHIVED
            superseded.save(update_fields=["status"])

    now = timezone.now()
    quiz.status = DiagnosticQuiz.Status.PUBLISHED
    quiz.published_by = actor
    quiz.published_at = now
    quiz.save(update_fields=["status", "published_by", "published_at"])

    record_audit_log(
        user=actor,
        action="QUIZ_PUBLISHED",
        entity_name="DiagnosticQuiz",
        entity_id=quiz.pk,
        summary=f"Published quiz '{quiz.title}' v{quiz.version} ({quiz.subject.code})",
        metadata={
            "quiz_id": quiz.pk,
            "version": quiz.version,
            "subject_code": quiz.subject.code,
            "question_count": len(questions),
            "supersedes_id": quiz.supersedes_id,
        },
    )

    return _get_annotated_quiz(quiz.pk)


@transaction.atomic
def submit_quiz_attempt(
    *,
    student: User,
    quiz_id: int,
    answers: list[dict[str, int]],
) -> QuizAttempt:
    """Validate and atomically grade a student's submission on a PUBLISHED diagnostic quiz."""
    try:
        quiz = (
            DiagnosticQuiz.objects.select_related("subject")
            .prefetch_related(
                Prefetch(
                    "questions",
                    queryset=QuizQuestion.objects.select_related("topic")
                    .prefetch_related("options")
                    .order_by("position", "id"),
                )
            )
            .get(pk=quiz_id)
        )
    except DiagnosticQuiz.DoesNotExist as exc:
        raise Http404("Diagnostic quiz not found.") from exc

    if quiz.status != DiagnosticQuiz.Status.PUBLISHED:
        raise DomainValidationError(
            detail="Only published quizzes can be submitted.",
            code="QUIZ_NOT_PUBLISHED",
            errors={"quiz": [f"Quiz status is {quiz.status}."]},
        )

    questions = list(quiz.questions.all())
    if not questions:
        raise DomainValidationError(
            detail="Quiz has no questions available to grade.",
            code="VALIDATION_ERROR",
            errors={"quiz": ["Quiz has no questions."]},
        )

    questions_by_id = {q.id: q for q in questions}
    options_by_question: dict[int, dict[int, QuizOption]] = {
        q.id: {opt.id: opt for opt in q.options.all()} for q in questions
    }

    seen_question_ids: set[int] = set()
    duplicate_q_ids: list[int] = []
    extra_q_ids: list[int] = []
    invalid_option_errors: list[str] = []
    chosen_pairs: list[tuple[int, QuizOption]] = []

    for item in answers:
        q_id = item["question_id"]
        opt_id = item["option_id"]

        if q_id in seen_question_ids:
            duplicate_q_ids.append(q_id)
            continue
        seen_question_ids.add(q_id)

        if q_id not in questions_by_id:
            extra_q_ids.append(q_id)
            continue

        opt = options_by_question[q_id].get(opt_id)
        if opt is None:
            invalid_option_errors.append(
                f"Option {opt_id} does not belong to question {q_id}."
            )
            continue

        chosen_pairs.append((q_id, opt))

    missing_q_ids = sorted(set(questions_by_id.keys()) - seen_question_ids)

    answer_errors: dict[str, Any] = {}
    if duplicate_q_ids:
        answer_errors["duplicate_questions"] = sorted(set(duplicate_q_ids))
    if extra_q_ids:
        answer_errors["unknown_questions"] = sorted(set(extra_q_ids))
    if missing_q_ids:
        answer_errors["missing_questions"] = missing_q_ids
    if invalid_option_errors:
        answer_errors["invalid_options"] = invalid_option_errors

    if answer_errors:
        if missing_q_ids:
            detail = "Every question in the quiz must be answered."
        elif duplicate_q_ids:
            detail = "Each question in the quiz must be answered exactly once."
        elif extra_q_ids:
            detail = "Submission contains question IDs that do not belong to this quiz."
        else:
            detail = invalid_option_errors[0]
        raise DomainValidationError(
            detail=detail,
            code="VALIDATION_ERROR",
            errors={"answers": answer_errors},
        )

    correct_count = sum(1 for _, opt in chosen_pairs if opt.is_correct)
    total_count = len(questions)
    score = (
        (Decimal(correct_count) * Decimal("100")) / Decimal(total_count)
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    attempt = QuizAttempt.objects.create(
        quiz=quiz,
        student=student,
        score=score,
    )
    QuizAnswer.objects.bulk_create(
        [
            QuizAnswer(
                attempt=attempt,
                question_id=q_id,
                option_id=opt.id,
                is_correct=opt.is_correct,
            )
            for q_id, opt in chosen_pairs
        ]
    )

    return (
        QuizAttempt.objects.select_related("quiz", "quiz__subject")
        .prefetch_related(
            Prefetch(
                "answers",
                queryset=QuizAnswer.objects.select_related(
                    "question",
                    "question__topic",
                    "option",
                ).order_by("question__position", "id"),
            )
        )
        .get(pk=attempt.pk)
    )
